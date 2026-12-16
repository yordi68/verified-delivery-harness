"""The traffic channel: route ``deliver`` calls to the product's live version.

Level 1 deduplication lives here: a repeated ``request_id`` returns the first
stored response and executes nothing again. Every unique delivery records the
release version that served it, both in SQLite and in ``deliveries/*.jsonl``.
"""

from __future__ import annotations

import asyncio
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
            body = await self._forward(active, request_payload)
        except (httpx.TransportError, DeploymentError) as exc:
            # A product process may have died; restart the same release once and retry.
            logger.warning(
                "delivery_forward_retry",
                extra={"request_id": request_id, "product_id": product_id, "error": redact_text(str(exc))},
            )
            try:
                refreshed = await self.manager.start_candidate(active)
                body = await self._forward(refreshed, request_payload)
                active = refreshed
            except Exception as retry_exc:
                return await self._finish(
                    reserved_row=existing,
                    response_status="rejected",
                    served_by_version=None,
                    summary=f"product application unavailable: {redact_text(str(retry_exc))[:200]}",
                    started=started,
                    payload=payload,
                )
        except Exception as exc:
            return await self._finish(
                reserved_row=existing,
                response_status="rejected",
                served_by_version=None,
                summary=f"delivery failed: {redact_text(str(exc))[:200]}",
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

    async def _forward(self, release: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        url = self.manager.product_base_url(release) + "/deliver"
        timeout = httpx.Timeout(self.settings.delivery_timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, dict) else {}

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
