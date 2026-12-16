"""The traffic channel: route ``deliver`` calls to the product's live version.

Level 1 deduplication lives here: a repeated ``request_id`` returns the first
stored response and executes nothing again. Every unique delivery records the
release version that served it, both in SQLite and in ``deliveries/*.jsonl``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Any

import httpx

from harness.config import Settings
from harness.deployment.manager import DeploymentError, DeploymentManager
from harness.evidence.ledger import EvidenceLedger
from harness.redaction import redact_text
from harness.storage.database import Database, utcnow

logger = logging.getLogger("harness.traffic")

ALLOWED_STATUSES = {"handled", "deferred", "rejected"}
DELIVERY_SUMMARY_MAX_CHARS = 2000
_MIN_FORWARD_BUDGET_SECONDS = 0.05


class _DeliveryBudgetExceeded(Exception):
    """Internal signal that the overall delivery deadline has been exhausted."""


def _accepts_timeout_keyword(func: Any) -> bool:
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return "timeout_seconds" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _forward_error_text(exc: BaseException) -> str:
    detail = ""
    try:
        detail = redact_text(str(exc)).strip()
    except Exception:
        detail = ""
    if not detail:
        detail = "no error message"
    return f"{type(exc).__name__}: {detail}"


def build_delivery_response(
    *,
    request_id: str,
    status: str,
    served_by_version: str | None = None,
    summary: Any = None,
) -> dict[str, Any]:
    """Build the public ``deliver`` output, omitting unset optional fields."""
    response: dict[str, Any] = {"request_id": request_id, "status": status}
    if isinstance(served_by_version, str) and served_by_version:
        response["served_by_version"] = served_by_version
    if summary is not None:
        text = summary if isinstance(summary, str) else str(summary)
        if text:
            response["summary"] = text[:DELIVERY_SUMMARY_MAX_CHARS]
    return response


def _stored_delivery_response(row: dict[str, Any], request_id: str) -> dict[str, Any] | None:
    """Return a contract-shaped response for a stored delivery, normalizing legacy rows."""
    stored = row.get("response")
    if not isinstance(stored, dict):
        return None
    status = stored.get("status")
    if status not in ALLOWED_STATUSES:
        fallback_status = row.get("status")
        if fallback_status in ALLOWED_STATUSES:
            status = fallback_status
        else:
            return None
    stored_request_id = stored.get("request_id")
    if not isinstance(stored_request_id, str) or not stored_request_id:
        stored_request_id = request_id
    served_by = stored.get("served_by_version")
    if not isinstance(served_by, str) or not served_by:
        row_served = row.get("served_by_version")
        served_by = row_served if isinstance(row_served, str) else None
    summary = stored.get("summary") if "summary" in stored else row.get("summary")
    return build_delivery_response(
        request_id=stored_request_id,
        status=status,
        served_by_version=served_by,
        summary=summary,
    )


class TrafficRouter:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        manager: DeploymentManager,
        evidence: EvidenceLedger,
    ) -> None:
        self.settings = settings
        self.db = db
        self.manager = manager
        self.evidence = evidence

    async def deliver(
        self,
        *,
        product_id: str,
        request_id: str,
        kind: str | None,
        virtual_now: str | None,
        payload: Any,
    ) -> dict[str, Any]:
        product = await self.db.get_product(product_id)
        reserved, existing = await self.db.reserve_delivery(
            request_id=request_id,
            product_id=product_id,
            run_id=product.get("run_id") if product else None,
            order_id=product.get("origin_order_id") if product else None,
            kind=kind,
            virtual_now=virtual_now,
            payload=payload,
        )

        if not reserved:
            assert existing is not None
            if existing.get("completed_at") and existing.get("response") is not None:
                stored = _stored_delivery_response(existing, request_id)
                if stored is not None:
                    logger.info(
                        "delivery_duplicate",
                        extra={
                            "request_id": request_id,
                            "product_id": product_id,
                            "served_by": stored.get("served_by_version"),
                        },
                    )
                    return stored
            # Same request_id arrived while the first attempt is still running.
            completed = await self._wait_for_completion(request_id)
            if completed is not None and completed.get("response") is not None:
                stored = _stored_delivery_response(completed, request_id)
                if stored is not None:
                    logger.info(
                        "delivery_duplicate_awaited",
                        extra={"request_id": request_id, "product_id": product_id},
                    )
                    return stored
            return build_delivery_response(
                request_id=request_id,
                status="rejected",
                summary="duplicate delivery is still in progress",
            )

        assert existing is not None
        started = time.perf_counter()
        deadline = started + max(0.05, float(self.settings.delivery_timeout_seconds))
        if product is None:
            return await self._finish(
                reserved_row=existing,
                response_status="rejected",
                served_by_version=None,
                summary=f"unknown product: {product_id}",
                started=started,
                payload=payload,
            )

        active = await self.db.get_active_release(product_id)
        if active is None or not active.get("port"):
            return await self._finish(
                reserved_row=existing,
                response_status="rejected",
                served_by_version=None,
                summary=f"no live version for product {product_id}",
                started=started,
                payload=payload,
            )

        request_payload = {
            "product_id": product_id,
            "request_id": request_id,
            "kind": kind,
            "virtual_now": virtual_now,
            "payload": payload,
        }

        try:
            body = await self._forward_with_budget(active, request_payload, deadline=deadline)
        except _DeliveryBudgetExceeded as exc:
            return await self._finish(
                reserved_row=existing,
                response_status="rejected",
                served_by_version=None,
                summary=f"delivery deadline exceeded before forwarding: {exc}"[:200],
                started=started,
                payload=payload,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError) as exc:
            # Connection failed before the request was delivered to the product:
            # the process may have died, so restart once and retry within budget.
            logger.warning(
                "delivery_forward_retry",
                extra={
                    "request_id": request_id,
                    "product_id": product_id,
                    "error": _forward_error_text(exc),
                    "error_type": type(exc).__name__,
                },
            )
            retry_result = await self._restart_and_retry(
                active=active,
                request_payload=request_payload,
                reserved_row=existing,
                started=started,
                deadline=deadline,
                payload=payload,
                request_id=request_id,
                product_id=product_id,
            )
            if isinstance(retry_result, dict) and retry_result.get("__retry_response__"):
                return retry_result["response"]
            active = retry_result["release"]
            body = retry_result["body"]
        except (httpx.TimeoutException, TimeoutError) as exc:
            remaining = self._remaining(deadline)
            if remaining > _MIN_FORWARD_BUDGET_SECONDS:
                healthy = await self._health_ok_within(active, deadline)
            else:
                # No time left to verify health; treat the attempt as
                # unverifiable rather than risking a duplicate re-POST.
                healthy = True
            logger.warning(
                "delivery_forward_retry",
                extra={
                    "request_id": request_id,
                    "product_id": product_id,
                    "error": _forward_error_text(exc),
                    "error_type": type(exc).__name__,
                    "healthy": healthy,
                    "timeout": True,
                },
            )
            if healthy:
                # The product process is alive (or cannot be verified within the
                # deadline) and may still be doing the work in its request thread;
                # restarting/re-POSTing here would spawn a duplicate delivery.
                # Return a valid deferred response and let the durable
                # handler/reconciler finish the persisted work.
                return await self._finish(
                    reserved_row=existing,
                    response_status="deferred",
                    served_by_version=active.get("version"),
                    summary=(
                        f"Product delivery timed out after {self.settings.delivery_timeout_seconds:g}s "
                        "while the product process remained healthy; no duplicate delivery was sent."
                    ),
                    started=started,
                    payload=payload,
                )
            retry_result = await self._restart_and_retry(
                active=active,
                request_payload=request_payload,
                reserved_row=existing,
                started=started,
                deadline=deadline,
                payload=payload,
                request_id=request_id,
                product_id=product_id,
            )
            if isinstance(retry_result, dict) and retry_result.get("__retry_response__"):
                return retry_result["response"]
            active = retry_result["release"]
            body = retry_result["body"]
        except (httpx.TransportError, DeploymentError) as exc:
            # A product process may have died; restart the same release once and retry.
            logger.warning(
                "delivery_forward_retry",
                extra={
                    "request_id": request_id,
                    "product_id": product_id,
                    "error": _forward_error_text(exc),
                    "error_type": type(exc).__name__,
                },
            )
            retry_result = await self._restart_and_retry(
                active=active,
                request_payload=request_payload,
                reserved_row=existing,
                started=started,
                deadline=deadline,
                payload=payload,
                request_id=request_id,
                product_id=product_id,
            )
            if isinstance(retry_result, dict) and retry_result.get("__retry_response__"):
                return retry_result["response"]
            active = retry_result["release"]
            body = retry_result["body"]
        except Exception as exc:
            return await self._finish(
                reserved_row=existing,
                response_status="rejected",
                served_by_version=None,
                summary=f"delivery failed: {_forward_error_text(exc)[:200]}",
                started=started,
                payload=payload,
            )

        status = body.get("status") if isinstance(body, dict) else None
        if status not in ALLOWED_STATUSES:
            status = "handled"
        summary = body.get("summary") if isinstance(body, dict) else None
        return await self._finish(
            reserved_row=existing,
            response_status=status,
            served_by_version=active["version"],
            summary=str(summary or ""),
            started=started,
            payload=payload,
        )

    @staticmethod
    def _remaining(deadline: float) -> float:
        return max(0.0, deadline - time.perf_counter())

    async def _forward(self, release: dict[str, Any], payload: dict[str, Any], *, timeout_seconds: float | None = None) -> dict[str, Any]:
        url = self.manager.product_base_url(release) + "/deliver"
        budget = self.settings.delivery_timeout_seconds if timeout_seconds is None else timeout_seconds
        timeout = httpx.Timeout(max(0.05, float(budget)))
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, dict) else {}

    async def _forward_with_budget(
        self,
        release: dict[str, Any],
        payload: dict[str, Any],
        *,
        deadline: float,
    ) -> dict[str, Any]:
        remaining = self._remaining(deadline)
        if remaining <= _MIN_FORWARD_BUDGET_SECONDS:
            raise _DeliveryBudgetExceeded("delivery deadline reached before forward")
        forward = self._forward
        if _accepts_timeout_keyword(forward):
            result = forward(release, payload, timeout_seconds=remaining)
        else:
            result = forward(release, payload)
        # Hard cap even for test doubles/custom forward implementations.
        return await asyncio.wait_for(result, timeout=remaining)

    async def _health_ok(self, release: dict[str, Any], *, timeout_seconds: float | None = None) -> bool:
        if not release.get("port"):
            return False
        try:
            base_url = self.manager.product_base_url(release)
        except AttributeError:
            # A minimal manager/test double cannot answer health checks; do
            # not turn an unverifiable timeout into a duplicate restart.
            return True
        except Exception:
            return False
        try:
            url = base_url + "/health"
            health_budget = max(0.2, float(self.settings.product_health_timeout_seconds))
            if timeout_seconds is not None:
                health_budget = max(0.05, min(health_budget, float(timeout_seconds)))
            timeout = httpx.Timeout(health_budget)
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(url)
            if response.status_code != 200:
                return False
            try:
                data = response.json()
            except ValueError:
                return True
            if isinstance(data, dict) and data.get("ok") is False:
                return False
            return True
        except Exception:
            return False

    async def _health_ok_within(self, release: dict[str, Any], deadline: float) -> bool:
        remaining = self._remaining(deadline)
        if remaining <= _MIN_FORWARD_BUDGET_SECONDS:
            return True
        health = self._health_ok
        try:
            if _accepts_timeout_keyword(health):
                result = health(release, timeout_seconds=remaining)
            else:
                result = health(release)
            return bool(await asyncio.wait_for(result, timeout=remaining))
        except TimeoutError:
            # Cannot verify health within budget: stay conservative and avoid a
            # duplicate restart/re-POST.
            return True
        except Exception:
            return False

    async def _start_candidate_within(self, release: dict[str, Any], remaining: float) -> dict[str, Any]:
        reserve = min(max(_MIN_FORWARD_BUDGET_SECONDS, remaining * 0.1), remaining * 0.5)
        start_budget = max(0.01, remaining - reserve)
        start = self.manager.start_candidate
        if _accepts_timeout_keyword(start):
            result = start(release, timeout_seconds=start_budget)
        else:
            result = start(release)
        return await asyncio.wait_for(result, timeout=remaining)

    async def _restart_and_retry(
        self,
        *,
        active: dict[str, Any],
        request_payload: dict[str, Any],
        reserved_row: dict[str, Any],
        started: float,
        deadline: float,
        payload: Any,
        request_id: str,
        product_id: str,
    ) -> dict[str, Any]:
        try:
            remaining = self._remaining(deadline)
            if remaining <= _MIN_FORWARD_BUDGET_SECONDS:
                raise _DeliveryBudgetExceeded("delivery deadline reached before restart")
            refreshed = await self._start_candidate_within(active, remaining)
            body = await self._forward_with_budget(refreshed, request_payload, deadline=deadline)
            return {"release": refreshed, "body": body}
        except Exception as retry_exc:
            response = await self._finish(
                reserved_row=reserved_row,
                response_status="rejected",
                served_by_version=None,
                summary=f"product application unavailable: {_forward_error_text(retry_exc)[:200]}",
                started=started,
                payload=payload,
            )
            return {"__retry_response__": True, "response": response}

    async def _finish(
        self,
        *,
        reserved_row: dict[str, Any],
        response_status: str,
        served_by_version: str | None,
        summary: str,
        started: float,
        payload: Any,
    ) -> dict[str, Any]:
        request_id = reserved_row["request_id"]
        duration_ms = int((time.perf_counter() - started) * 1000)
        response = build_delivery_response(
            request_id=request_id,
            status=response_status,
            served_by_version=served_by_version,
            summary=summary,
        )
        canonical_version = response.get("served_by_version")
        canonical_summary = response.get("summary")
        await self.db.complete_delivery(
            request_id=request_id,
            status=response_status,
            served_by_version=canonical_version,
            summary=canonical_summary,
            response=response,
            duration_ms=duration_ms,
        )
        await self.evidence.record_delivery(
            {
                "request_id": request_id,
                "product_id": reserved_row["product_id"],
                "run_id": reserved_row.get("run_id"),
                "order_id": reserved_row.get("order_id"),
                "kind": reserved_row.get("kind"),
                "virtual_now": reserved_row.get("virtual_now"),
                "status": response_status,
                "served_by_version": canonical_version,
                "summary": canonical_summary,
                "payload": payload,
                "received_at": reserved_row.get("received_at"),
                "completed_at": utcnow(),
                "duration_ms": duration_ms,
            }
        )
        logger.info(
            "delivery_completed",
            extra={
                "request_id": request_id,
                "product_id": reserved_row["product_id"],
                "status": response_status,
                "served_by_version": canonical_version,
                "duration_ms": duration_ms,
            },
        )
        return response

    async def _wait_for_completion(self, request_id: str) -> dict[str, Any] | None:
        deadline = time.monotonic() + self.settings.delivery_timeout_seconds + 2.0
        while time.monotonic() < deadline:
            row = await self.db.get_delivery(request_id)
            if row is not None and row.get("completed_at"):
                return row
            await asyncio.sleep(0.05)
        return await self.db.get_delivery(request_id)
