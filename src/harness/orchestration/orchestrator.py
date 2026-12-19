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
from harness.discovery.interviewer import DiscoveryEngine
from harness.evidence.ledger import EvidenceLedger
from harness.integrations.world import WorldClientError, world_client_from_order, world_retry_delay
from harness.orchestration.stages import ensure_transition
from harness.redaction import redact_text
from harness.storage.database import Database
from harness.verification.release_gate import ReleaseGateError, evaluate_candidate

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
        discovery: DiscoveryEngine | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.manager = manager
        self.evidence = evidence
        self.builder = builder or PlaceholderBuilder(settings, db)
        self.discovery = discovery or DiscoveryEngine(settings, db, evidence)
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

    async def _run_stopped(self, run_id: str) -> bool:
        try:
            row = await self.db.get_run(run_id)
        except Exception:
            return False
        return bool(isinstance(row, dict) and str(row.get("status") or "") == "stopped")

    async def process_order(self, order: dict[str, Any]) -> None:
        order_id = order["order_id"]
        state = order["state"]
        current_stage = STAGE_BY_STATE.get(state, state)
        stage_started = time.perf_counter()
        logger.info("order_processing", extra={"order_id": order_id, "state": state, "kind": order["kind"]})
        if await self._run_stopped(str(order.get("run_id") or "")):
            await self.db.update_order(
                order_id,
                state="failed",
                stage="failed",
                note="Run is stopped; no further stage work or actions were taken.",
            )
            return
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
                if await self._run_stopped(str(order.get("run_id") or "")):
                    raise RuntimeError("Run is stopped; no further stage work or actions were taken.")
                stage_started = time.perf_counter()
                active = await self.db.get_active_release(order["product_id"])
                release = await self.builder.build(order, active)
                duration_ms = int((time.perf_counter() - stage_started) * 1000)
                codegen = release.get("codegen") if isinstance(release.get("codegen"), dict) else {}
                issue_ref = release.get("issue_ref")
                model_name = codegen.get("model") if codegen else None
                if release.get("placeholder"):
                    model_name = model_name or None
                await self.evidence.record_stage(
                    run_id=order["run_id"],
                    product_id=order["product_id"],
                    order_id=order_id,
                    stage="build",
                    outcome="succeeded",
                    duration_ms=duration_ms,
                    model=model_name,
                    issue_id=issue_ref,
                    input_tokens=codegen.get("input_tokens"),
                    output_tokens=codegen.get("output_tokens"),
                    cost_usd=codegen.get("cost_usd"),
                    commit_sha=release.get("commit_sha"),
                    details={
                        "version": release["version"],
                        "repo_url": release.get("repo_url"),
                        "issue_id": issue_ref,
                        "issue_file": release.get("issue_file"),
                        "issue_url": release.get("issue_url"),
                        "placeholder": bool(release.get("placeholder")),
                        "codegen": codegen,
                        "codegen_source": codegen.get("source"),
                        "model": codegen.get("model"),
                        "provider": codegen.get("provider"),
                        "input_tokens": codegen.get("input_tokens"),
                        "output_tokens": codegen.get("output_tokens"),
                        "cost_usd": codegen.get("cost_usd"),
                        "pricing_status": codegen.get("pricing_status"),
                        "request_id": codegen.get("request_id"),
                        "manifest": release.get("manifest"),
                        "entrypoint": release.get("entrypoint"),
                        "decision_module": release.get("decision_module"),
                        "decision_hash": release.get("decision_sha256"),
                        "decision_sha256": release.get("decision_sha256"),
                        "manifest_sha256": release.get("manifest_sha256"),
                        "remote_verified": release.get("remote_verified"),
                        "generated_files": release.get("generated_files"),
                        "commit_sha": release.get("commit_sha"),
                        "build_metadata_path": release.get("build_metadata_path"),
                    },
                )
                await self._transition(
                    order,
                    "testing",
                    "verification",
                    f"Health-checking candidate version {release['version']}",
                )
                state = "testing"

            if state == "testing":
                if await self._run_stopped(str(order.get("run_id") or "")):
                    raise RuntimeError("Run is stopped; no further stage work or actions were taken.")
                stage_started = time.perf_counter()
                candidate = await self.db.get_candidate_release_for_order(order_id)
                if candidate is None:
                    raise RuntimeError(f"no candidate release found for order {order_id}")
                candidate = await self.manager.start_candidate(candidate)
                healthy = await self.manager.check_health(candidate)
                remote_verified = None
                verify_remote = getattr(self.manager, "verify_remote_commit", None)
                if callable(verify_remote):
                    remote_verified = await verify_remote(candidate)
                    if remote_verified is False and self.settings.git_remote:
                        raise RuntimeError(
                            f"candidate commit {candidate.get('commit_sha')} is not present on the configured remote"
                        )
                gate_result = await evaluate_candidate(
                    self.settings,
                    self.db,
                    order,
                    candidate,
                    health_ok=healthy,
                )
                duration_ms = int((time.perf_counter() - stage_started) * 1000)
                check_outcomes = {
                    check["name"]: check["outcome"] for check in gate_result["checks"]
                }
                await self.evidence.record_stage(
                    run_id=order["run_id"],
                    product_id=order["product_id"],
                    order_id=order_id,
                    stage="test",
                    outcome="succeeded",
                    duration_ms=duration_ms,
                    commit_sha=candidate.get("commit_sha"),
                    details={
                        "version": candidate["version"],
                        "port": candidate.get("port"),
                        "gate": gate_result["gate"],
                        "checks": gate_result["checks"],
                        "check_outcomes": check_outcomes,
                        "health": healthy,
                        "remote_verified": remote_verified,
                        "release_checkout": candidate.get("release_checkout"),
                    },
                )
                await self._transition(
                    order,
                    "deploying",
                    "deployment",
                    f"Switching traffic to version {candidate['version']}",
                )
                state = "deploying"

            if state == "deploying":
                if await self._run_stopped(str(order.get("run_id") or "")):
                    raise RuntimeError("Run is stopped; no further stage work or actions were taken.")
                stage_started = time.perf_counter()
                candidate = await self.db.get_candidate_release_for_order(order_id)
                if candidate is None:
                    raise RuntimeError(f"no candidate release found for order {order_id}")
                previous = await self.db.get_active_release(order["product_id"])
                activated = await self.manager.activate(candidate)
                try:
                    public_release = self.manager.release_to_public_dict(
                        activated, world=order.get("world")
                    )
                except TypeError:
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
                failure_details: dict[str, Any] = {"error": message}
                if isinstance(exc, ReleaseGateError):
                    gate_checks = exc.result.get("checks") or []
                    failure_details["gate"] = "failed"
                    failure_details["checks"] = gate_checks
                    failure_details["check_outcomes"] = {
                        check["name"]: check["outcome"]
                        for check in gate_checks
                        if isinstance(check, dict) and "name" in check and "outcome" in check
                    }
                await self.evidence.record_stage(
                    run_id=order["run_id"],
                    product_id=order["product_id"],
                    order_id=order_id,
                    stage=failed_stage,
                    outcome="failed",
                    duration_ms=duration_ms,
                    details=failure_details,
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
        attempts = max(1, int(self.settings.world_retries))
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return await fn()
            except Exception as exc:
                last_exc = exc
                if attempt < attempts:
                    await asyncio.sleep(world_retry_delay(attempt))
        assert last_exc is not None
        raise WorldClientError(redact_text(f"{label} failed after retries: {last_exc}")) from last_exc

    async def _discover(self, order: dict[str, Any]) -> dict[str, Any]:
        return await self.discovery.discover(order)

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
