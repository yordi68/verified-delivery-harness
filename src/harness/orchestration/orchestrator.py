"""Durable, single-worker order orchestrator.

Polls SQLite for resumable orders, walks each through the order state
machine, records a ledger entry per stage, and keeps the previous release
serving traffic while a change order builds. State is persisted after every
transition, so a restart resumes from the stage that was interrupted.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, TypeVar

from harness.builders.placeholder import PlaceholderBuilder
from harness.config import Settings
from harness.deployment.manager import DeploymentManager
from harness.evidence.ledger import EvidenceLedger
from harness.integrations.world import WorldClientError, world_client_from_order
from harness.orchestration.stages import ensure_transition
from harness.redaction import redact_text
from harness.storage.database import Database

logger = logging.getLogger("harness.orchestrator")

T = TypeVar("T")

STAGE_BY_STATE = {
    "queued": "queued",
    "discovering": "discover",
    "building": "build",
    "testing": "test",
    "deploying": "deploy",
    "live": "live",
    "failed": "failed",
}


class Orchestrator:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        manager: DeploymentManager,
        evidence: EvidenceLedger,
        builder: PlaceholderBuilder | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.manager = manager
        self.evidence = evidence
        self.builder = builder or PlaceholderBuilder(settings, db)
        self._wakeup = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        self._stopping = False
        self._task = asyncio.create_task(self._loop(), name="order-worker")
        logger.info("worker_started")

    async def stop(self) -> None:
        self._stopping = True
        self._wakeup.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("worker_stopped")

    def notify(self) -> None:
        self._wakeup.set()

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                order = await self.db.next_resumable_order()
                if order is None:
                    self._wakeup.clear()
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=self.settings.worker_poll_seconds)
                    except asyncio.TimeoutError:
                        pass
                    continue
                await self.process_order(order)
            except asyncio.CancelledError:
                raise
            except Exception:  # keep the worker alive; the order is already marked failed
                logger.exception("worker_loop_error")
                await asyncio.sleep(0.5)

    # ------------------------------------------------------------ processing

    async def process_order(self, order: dict[str, Any]) -> None:
        order_id = order["order_id"]
        state = order["state"]
        current_stage = STAGE_BY_STATE.get(state, state)
        stage_started = time.perf_counter()
        logger.info("order_processing", extra={"order_id": order_id, "state": state, "kind": order["kind"]})
        try:
            if state == "queued":
                await self._transition(order, "discovering", "discovery", "Starting discovery")
                state = "discovering"

            if state == "discovering":
                stage_started = time.perf_counter()
                details = await self._discover(order)
                duration_ms = int((time.perf_counter() - stage_started) * 1000)
                outcome = "succeeded" if not details.get("warnings") else "succeeded_with_warnings"
                await self.evidence.record_stage(
                    run_id=order["run_id"],
                    product_id=order["product_id"],
                    order_id=order_id,
                    stage="discover",
                    outcome=outcome,
                    duration_ms=duration_ms,
                    details=details,
                )
                await self._transition(
                    order, "building", "implementation", f"Building candidate release for {order['product_id']}"
                )
                state = "building"

            if state == "building":
                stage_started = time.perf_counter()
                active = await self.db.get_active_release(order["product_id"])
                release = await self.builder.build(order, active)
                duration_ms = int((time.perf_counter() - stage_started) * 1000)
                await self.evidence.record_stage(
                    run_id=order["run_id"],
                    product_id=order["product_id"],
                    order_id=order_id,
                    stage="build",
                    outcome="succeeded",
                    duration_ms=duration_ms,
                    commit_sha=release.get("commit_sha"),
                    details={"version": release["version"], "repo_url": release.get("repo_url")},
                )
                await self._transition(
                    order,
                    "testing",
                    "verification",
                    f"Health-checking candidate version {release['version']}",
                )
                state = "testing"

            if state == "testing":
                stage_started = time.perf_counter()
                candidate = await self.db.get_candidate_release_for_order(order_id)
                if candidate is None:
                    raise RuntimeError(f"no candidate release found for order {order_id}")
                candidate = await self.manager.start_candidate(candidate)
                healthy = await self.manager.check_health(candidate)
                if not healthy:
                    raise RuntimeError(f"candidate {candidate['version']} failed health check")
                duration_ms = int((time.perf_counter() - stage_started) * 1000)
                await self.evidence.record_stage(
                    run_id=order["run_id"],
                    product_id=order["product_id"],
                    order_id=order_id,
                    stage="test",
                    outcome="succeeded",
                    duration_ms=duration_ms,
                    commit_sha=candidate.get("commit_sha"),
                    details={"version": candidate["version"], "port": candidate.get("port"), "checks": ["health"]},
                )
                await self._transition(
                    order,
                    "deploying",
                    "deployment",
                    f"Switching traffic to version {candidate['version']}",
                )
                state = "deploying"

            if state == "deploying":
                stage_started = time.perf_counter()
                candidate = await self.db.get_candidate_release_for_order(order_id)
                if candidate is None:
                    raise RuntimeError(f"no candidate release found for order {order_id}")
                previous = await self.db.get_active_release(order["product_id"])
                activated = await self.manager.activate(candidate)
                public_release = self.manager.release_to_public_dict(activated)
                action = await self._notify_world(order, activated, public_release)
                duration_ms = int((time.perf_counter() - stage_started) * 1000)
                await self.evidence.record_stage(
                    run_id=order["run_id"],
                    product_id=order["product_id"],
                    order_id=order_id,
                    stage="deploy",
                    outcome="succeeded",
                    duration_ms=duration_ms,
                    commit_sha=activated.get("commit_sha"),
                    details={
                        "version": activated["version"],
                        "previous_version": previous["version"] if previous else None,
                        "world_action": action,
                        "switched_live_at": activated.get("switched_live_at"),
                    },
                )
                ensure_transition(order["state"], "live")
                await self.db.update_order(
                    order_id,
                    state="live",
                    stage="live",
                    note=f"Version {activated['version']} is live",
                    release=public_release,
                )
                logger.info(
                    "order_live",
                    extra={
                        "order_id": order_id,
                        "product_id": order["product_id"],
                        "version": activated["version"],
                        "commit_sha": activated.get("commit_sha"),
                        "kind": order["kind"],
                    },
                )
                return

            if state == "live":
                return
            raise RuntimeError(f"order {order_id} is in an unexpected state: {state}")

        except Exception as exc:
            message = redact_text(str(exc))[:1000]
            failed_state = (await self.db.get_order(order_id) or order)["state"]
            failed_stage = STAGE_BY_STATE.get(failed_state, current_stage)
            duration_ms = int((time.perf_counter() - stage_started) * 1000)
            logger.exception("order_failed", extra={"order_id": order_id, "state": failed_state})
            try:
                await self.evidence.record_stage(
                    run_id=order["run_id"],
                    product_id=order["product_id"],
                    order_id=order_id,
                    stage=failed_stage,
                    outcome="failed",
                    duration_ms=duration_ms,
                    details={"error": message},
                )
                await self.db.update_order(order_id, state="failed", stage="failed", note=message)
            except Exception:
                logger.exception("order_failure_record_failed", extra={"order_id": order_id})

    # --------------------------------------------------------------- helpers

    async def _transition(
        self,
        order: dict[str, Any],
        new_state: str,
        stage: str,
        note: str,
    ) -> None:
        ensure_transition(order["state"], new_state)
        await self.db.update_order(order["order_id"], state=new_state, stage=stage, note=note)
        order["state"] = new_state
        order["stage"] = stage
        order["note"] = note
        logger.info(
            "order_transition",
            extra={"order_id": order["order_id"], "state": new_state, "stage": stage, "note": note},
        )

    async def _with_retries(self, label: str, fn: Callable[[], Awaitable[T]]) -> T:
        last_exc: Exception | None = None
        for attempt in range(1, max(1, self.settings.world_retries) + 1):
            try:
                return await fn()
            except Exception as exc:
                last_exc = exc
                if attempt < self.settings.world_retries:
                    await asyncio.sleep(min(2.0, 0.4 * attempt))
        assert last_exc is not None
        raise WorldClientError(redact_text(f"{label} failed after retries: {last_exc}")) from last_exc

    async def _discover(self, order: dict[str, Any]) -> dict[str, Any]:
        order_id = order["order_id"]
        if order["kind"] == "change":
            await self.evidence.record_conversation_event(
                run_id=order["run_id"],
                order_id=order_id,
                event="change_order_received",
                data={"request_text": order.get("request_text")},
                virtual_now=order.get("virtual_now"),
            )
            return {"mode": "change", "questions_asked": 0, "warnings": []}

        warnings: list[str] = []
        world = order.get("world") or {}
        if not world.get("mcp_url"):
            return {"mode": "placeholder", "questions_asked": 0, "warnings": ["no world mcp_url provided"]}

        try:
            client = world_client_from_order(order, role="factory", timeout_seconds=self.settings.world_call_timeout_seconds)

            brief = await self._with_retries("world_brief", client.world_brief)
            await self.evidence.record_conversation_event(
                run_id=order["run_id"],
                order_id=order_id,
                event="world_brief",
                data=brief,
                virtual_now=order.get("virtual_now"),
            )
            clock = await self._with_retries("world_clock", client.world_clock)
            await self.evidence.record_conversation_event(
                run_id=order["run_id"],
                order_id=order_id,
                event="world_clock",
                data=clock,
                virtual_now=order.get("virtual_now"),
            )
        except WorldClientError as exc:
            message = redact_text(str(exc))[:500]
            warnings.append(message)
            logger.warning("discovery_world_error", extra={"order_id": order_id, "error": message})

        # Placeholder discovery: no stakeholder questions yet (Sprint 3 adds the interviewer).
        return {"mode": "placeholder", "questions_asked": 0, "warnings": warnings}

    async def _notify_world(
        self,
        order: dict[str, Any],
        release: dict[str, Any],
        public_release: dict[str, Any],
    ) -> str:
        world = order.get("world") or {}
        if not world.get("mcp_url"):
            return "skipped_no_world"
        client = world_client_from_order(order, role="factory", timeout_seconds=self.settings.world_call_timeout_seconds)
        if order["kind"] == "change":
            await self._with_retries(
                "report_change_live",
                lambda: client.report_change_live(
                    order["order_id"], release["version"], release.get("commit_sha") or ""
                ),
            )
            return "report_change_live"
        await self._with_retries(
            "mark_build_complete",
            lambda: client.mark_build_complete(order["order_id"], public_release),
        )
        return "mark_build_complete"
