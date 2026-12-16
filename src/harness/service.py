"""Application service used by the MCP front door tools."""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ValidationError

from harness.config import Settings
from harness.mcp.schemas import DeliverInput, SubmitOrderInput
from harness.orchestration.orchestrator import Orchestrator
from harness.redaction import register_secret
from harness.runtime.traffic import TrafficRouter
from harness.storage.database import Database

logger = logging.getLogger("harness.service")


class ServiceError(ValueError):
    """Validation or lookup error surfaced as an MCP tool error."""


def _release_version(release: Any) -> str | None:
    """Extract the public release version string from an internal release record."""
    if isinstance(release, dict):
        version = release.get("version")
    elif isinstance(release, str):
        version = release
    else:
        return None
    return version if isinstance(version, str) and version else None


class HarnessService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        orchestrator: Orchestrator,
        traffic: TrafficRouter,
    ) -> None:
        self.settings = settings
        self.db = db
        self.orchestrator = orchestrator
        self.traffic = traffic

    async def describe(self) -> dict[str, Any]:
        return {
            "contract_version": "1",
            "name": self.settings.harness_name,
            "version": self.settings.harness_version,
            "repo_url": self.settings.repo_url,
            "harnesses": ["forge-custom-orchestrator"],
            "models": list(getattr(self.settings, "models_list", [])),
        }

    async def submit_order(self, raw: dict[str, Any]) -> dict[str, Any]:
        try:
            parsed = SubmitOrderInput.model_validate(raw)
        except ValidationError as exc:
            # Never echo raw values here; validation errors can mention inputs.
            fields = ", ".join(".".join(str(part) for part in err["loc"]) for err in exc.errors())
            raise ServiceError(f"invalid submit_order input: {fields}") from exc

        world = parsed.world.model_dump()
        register_secret(world.get("factory_token"))
        register_secret(world.get("app_token"))
        if parsed.model_gateway:
            for key in ("api_key", "key", "token"):
                if isinstance(parsed.model_gateway.get(key), str):
                    register_secret(parsed.model_gateway[key])

        try:
            order, created = await self.db.submit_order_atomic(
                order_id=parsed.order_id,
                run_id=parsed.run_id,
                kind=parsed.kind,
                product_id=parsed.product_id,
                client_name=parsed.client_name,
                request_text=parsed.request_text,
                world=world,
                model_gateway=parsed.model_gateway,
                virtual_now=parsed.virtual_now,
            )
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc

        product_id = order["product_id"]
        # One canonical response for both the first submission and retries with the
        # same order_id so the tool is strictly idempotent on its answer.
        response = {
            "accepted": True,
            "product_id": product_id,
            "message": f"Order {order['order_id']} accepted for product {product_id}",
        }
        if created:
            self.orchestrator.notify()
            logger.info(
                "order_accepted",
                extra={
                    "order_id": parsed.order_id,
                    "run_id": parsed.run_id,
                    "kind": parsed.kind,
                    "product_id": product_id,
                },
            )
        else:
            logger.info("order_duplicate", extra={"order_id": parsed.order_id})

        return response

    async def order_status(self, order_id: str) -> dict[str, Any]:
        order = await self.db.get_order(order_id)
        if order is None:
            raise ServiceError(f"unknown order_id: {order_id}")
        status: dict[str, Any] = {"state": order["state"]}
        stage = order.get("stage")
        if isinstance(stage, str) and stage:
            status["stage"] = stage
        note = order.get("note")
        if isinstance(note, str) and note:
            status["note"] = note
        version = _release_version(order.get("release"))
        if version:
            status["release"] = version
        return status

    async def deliver(self, raw: dict[str, Any]) -> dict[str, Any]:
        try:
            parsed = DeliverInput.model_validate(raw)
        except ValidationError as exc:
            fields = ", ".join(".".join(str(part) for part in err["loc"]) for err in exc.errors())
            raise ServiceError(f"invalid deliver input: {fields}") from exc
        return await self.traffic.deliver(
            product_id=parsed.product_id,
            request_id=parsed.request_id,
            kind=parsed.kind,
            virtual_now=parsed.virtual_now,
            payload=parsed.payload,
        )
