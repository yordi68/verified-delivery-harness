"""Factory contract v1 MCP tools exposed at the front door."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from harness.config import Settings
from harness.service import HarnessService


def build_mcp_server(service: HarnessService, settings: Settings) -> MCPServer:
    server = MCPServer(
        name=settings.harness_name,
        version=settings.harness_version,
        instructions=(
            "Forge — Verified Delivery Harness front door implementing Factory contract v1. "
            "Use describe, submit_order, order_status and deliver."
        ),
    )

    @server.tool(
        name="describe",
        description="Advertise harness capabilities (Factory contract v1).",
    )
    async def describe() -> dict[str, Any]:
        return await service.describe()

    @server.tool(
        name="submit_order",
        description=(
            "Accept a new product order or a change order, persist it, queue background work, "
            "and return immediately. The same order_id twice is one order."
        ),
    )
    async def submit_order(
        order_id: str,
        run_id: str,
        kind: str,
        world: dict[str, Any],
        client_name: str | None = None,
        request_text: str | None = None,
        product_id: str | None = None,
        virtual_now: str | None = None,
        model_gateway: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await service.submit_order(
            {
                "order_id": order_id,
                "run_id": run_id,
                "kind": kind,
                "product_id": product_id,
                "client_name": client_name,
                "request_text": request_text,
                "world": world,
                "virtual_now": virtual_now,
                "model_gateway": model_gateway,
            }
        )

    @server.tool(
        name="order_status",
        description="Report build progress and the live release for an order.",
    )
    async def order_status(order_id: str) -> dict[str, Any]:
        return await service.order_status(order_id)

    @server.tool(
        name="deliver",
        description=(
            "Route a live delivery to the product's active version. A repeated request_id returns "
            "the first result and changes nothing."
        ),
    )
    async def deliver(
        product_id: str,
        request_id: str,
        kind: str | None = None,
        virtual_now: str | None = None,
        payload: Any = None,
    ) -> dict[str, Any]:
        return await service.deliver(
            {
                "product_id": product_id,
                "request_id": request_id,
                "kind": kind,
                "virtual_now": virtual_now,
                "payload": payload,
            }
        )

    return server
