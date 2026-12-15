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
            "models": [],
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

        if created:
            self.orchestrator.notify()
            message = f"Order {parsed.order_id} accepted for product {order['product_id']}"
            logger.info(
                "order_accepted",
                extra={
                    "order_id": parsed.order_id,
                    "run_id": parsed.run_id,
                    "kind": parsed.kind,
                    "product_id": order["product_id"],
                },
            )
        else:
            message = f"Order {parsed.order_id} already accepted; returning existing product {order['product_id']}"
            logger.info("order_duplicate", extra={"order_id": parsed.order_id})

        return {
            "accepted": True,
            "product_id": order["product_id"],
            "message": message,
        }

    async def order_status(self, order_id: str) -> dict[str, Any]:
        order = await self.db.get_order(order_id)
        if order is None:
            raise ServiceError(f"unknown order_id: {order_id}")
        return {
            "state": order["state"],
            "stage": order["stage"],
            "note": order["note"] or "",
            "release": order.get("release"),
        }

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
