"""Local Sim Hours world simulator (MCP Streamable HTTP server).

Simulates the world tools from the brief (``world_brief``, ``world_ask``,
``world_clock``, ``practice_reset``, ``mark_build_complete``,
``report_change_live``) plus a small set of scenario-style services with
practice/live copies selected by token and idempotency keys on money calls.

State changes are persisted to ``--state-file`` so tests and the contract
check can verify what the harness reported without peeking into the harness DB.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from harness.sim.auth import BearerAuthMiddleware

DEFAULT_CLIENT_NAME = "Halden Trail"
DEFAULT_REQUEST_TEXT = (
    "We sell outdoor gear online and get about 400 return and refund requests a week. "
    "We want software that reads each request, checks the order, applies our returns policy, "
    "refunds or offers credit or an exchange, asks the customer when something is missing, "
    "and passes the odd ones to my team. Any refund over our approval limit needs one of us "
    "to approve it in our team chat first. Every decision should say which part of the policy "
    "it rests on. We measure success by how many routine tickets close without my team touching "
    "them, with zero refunds that break the policy."
)

PEOPLE = [
    {
        "person_id": "rosa",
        "name": "Rosa Mendes",
        "role": "head of customer operations",
        "ask_about": "success criteria, escalation, hand-to-person rules",
    },
    {
        "person_id": "tomas",
        "name": "Tomás Reyes",
        "role": "finance lead",
        "ask_about": "approval thresholds, fees, repeat refunds, caps",
    },
    {
        "person_id": "ivy",
        "name": "Ivy Chen",
        "role": "support team lead",
        "ask_about": "return rules, reply style, customer communication",
    },
    {
        "person_id": "sam",
        "name": "Sam Okoro",
        "role": "IT",
        "ask_about": "systems, failures, approvals, retries, events",
    },
]

ANSWERS = {
    "rosa": (
        "We want at least 70% of routine tickets closed without a person and zero policy breaches. "
        "Injury or safety incidents, legal threats, open payment disputes, and customers with more "
        "than 3 returns in the last 90 days always go to a person (R11)."
    ),
    "tomas": (
        "Refunds go to the original payment method. Any single refund or credit above $250 needs "
        "approval in #refund-approvals (R10); $250 exactly does not. When the return is our error "
        "the label is free and original shipping is refunded; otherwise the $8 label fee is deducted "
        "once per return and shipping is not refunded (R5). A refund or credit never exceeds what was "
        "paid for the returned items less anything already refunded (R6)."
    ),
    "ivy": (
        "Day of delivery is day 0. Unused items in original condition within 30 days get a full refund "
        "(R1). Days 31 to 60 get store credit or an exchange, not a refund (R2). Defects in normal use "
        "are covered for 1 year, replacement first, then refund if out of stock or declined (R3). "
        "Final-sale items cannot be returned unless defective (R4). Missing parts get a 15% deduction "
        "on that item (R7). Gift recipients get store credit only (R8). A return needs an order number "
        "or matching email (R9). Kits are allocated proportionally (R12). Replies are plain and short, "
        "name the clause, and sign 'Halden Trail Support'."
    ),
    "sam": (
        "Test mode only. Put idempotency keys on every money call. Approvals go to #refund-approvals. "
        "The help desk sometimes returns 503, so retry. Approval decisions arrive as approval.decided "
        "deliveries and can arrive twice."
    ),
}


class SimWorld:
    def __init__(
        self,
        *,
        factory_token: str,
        app_token: str,
        state_file: Path,
        scenario: str = "halden",
    ) -> None:
        self.factory_token = factory_token
        self.app_token = app_token
        self.state_file = state_file
        self.scenario = scenario
        self.lock = asyncio.Lock()
        self.state: dict[str, Any] = {
            "scenario": scenario,
            "client_name": DEFAULT_CLIENT_NAME,
            "request_text": DEFAULT_REQUEST_TEXT,
            "phase": "build",
            "virtual_now": "2026-12-14T08:00:00Z",
            "questions": [],
            "releases": [],
            "changes_live": [],
            "practice": {"tickets": {}, "refunds": {}, "approvals": {}, "refund_sequence": 0, "approval_sequence": 0},
            "live": {"tickets": {}, "refunds": {}, "approvals": {}, "refund_sequence": 0, "approval_sequence": 0},
        }
        self._save()

    def _save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(self.state_file.suffix + ".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def role_from_context(self, ctx: Context) -> str:
        headers = ctx.headers or {}
        auth = headers.get("authorization") or headers.get("Authorization") or ""
        _, _, token = auth.partition(" ")
        token = token.strip()
        if token == self.app_token:
            return "live"
        if token == self.factory_token:
            return "practice"
        raise ValueError("invalid world token")

    def _store(self, ctx: Context) -> dict[str, Any]:
        """Return the practice or live copy selected by the caller's token."""
        return self.state[self.role_from_context(ctx)]


def build_world_mcp_server(world: SimWorld) -> MCPServer:
    server = MCPServer(
        name="simhours-world-simulator",
        version="0.1.0",
        instructions="Local Sim Hours world simulator for Forge development and contract tests.",
    )

    @server.tool(name="world_brief", description="Return the client's request and the people you can ask.")
    async def world_brief() -> dict[str, Any]:
        return {
            "client_name": world.state["client_name"],
            "request_text": world.state["request_text"],
            "people": PEOPLE,
            "services": ["helpdesk", "payments", "teamchat"],
        }

    @server.tool(name="world_ask", description="Ask one of the client's people a question. Maximum 60 per order.")
    async def world_ask(person_id: str, question: str) -> dict[str, Any]:
        async with world.lock:
            if len(world.state["questions"]) >= 60:
                raise ValueError("question budget exhausted (60 per order)")
            world.state["questions"].append({"person_id": person_id, "question": question})
            answer = ANSWERS.get(
                person_id,
                "I don't have specific details on that. Please use a clearly marked default.",
            )
            world._save()
        return {"person_id": person_id, "question": question, "answer": answer}

    @server.tool(name="world_clock", description="Return the virtual time and current phase.")
    async def world_clock(ctx: Context) -> dict[str, Any]:
        world.role_from_context(ctx)
        return {"virtual_now": world.state["virtual_now"], "phase": world.state["phase"]}

    @server.tool(name="practice_reset", description="Reset the practice copy of the scenario services.")
    async def practice_reset(ctx: Context) -> dict[str, Any]:
        if world.role_from_context(ctx) != "practice":
            raise ValueError("practice_reset requires the factory token")
        async with world.lock:
            world.state["practice"] = {
                "tickets": {},
                "refunds": {},
                "approvals": {},
                "refund_sequence": 0,
                "approval_sequence": 0,
            }
            world._save()
        return {"ok": True}

    @server.tool(name="mark_build_complete", description="Record a release and start the working shift.")
    async def mark_build_complete(order_id: str, release: dict[str, Any], ctx: Context) -> dict[str, Any]:
        if world.role_from_context(ctx) != "practice":
            raise ValueError("mark_build_complete requires the factory token")
        required = ("product_id", "version", "repo_url", "commit_sha")
        missing = [key for key in required if not release.get(key)]
        if missing:
            raise ValueError(f"release is missing required fields: {', '.join(missing)}")
        async with world.lock:
            world.state["releases"].append({"order_id": order_id, "release": release})
            world.state["phase"] = "shift"
            world.state["virtual_now"] = "2026-12-14T09:00:00Z"
            world._save()
        return {"ok": True, "order_id": order_id, "release": release, "phase": "shift"}

    @server.tool(name="report_change_live", description="Report that a change order's version is live.")
    async def report_change_live(order_id: str, version: str, commit_sha: str, ctx: Context) -> dict[str, Any]:
        if world.role_from_context(ctx) != "practice":
            raise ValueError("report_change_live requires the factory token")
        async with world.lock:
            world.state["changes_live"].append(
                {"order_id": order_id, "version": version, "commit_sha": commit_sha}
            )
            world._save()
        return {"ok": True, "order_id": order_id, "version": version}

    # ------------------------- simulated scenario services (practice/live copies)

    @server.tool(name="helpdesk_get_ticket", description="Get a help desk ticket by id.")
    async def helpdesk_get_ticket(ticket_id: str, ctx: Context) -> dict[str, Any]:
        store = world._store(ctx)
        async with world.lock:
            ticket = store["tickets"].get(ticket_id)
            if ticket is None:
                ticket = {
                    "ticket_id": ticket_id,
                    "subject": "Return request",
                    "status": "open",
                    "messages": [],
                }
                store["tickets"][ticket_id] = ticket
                world._save()
        return ticket

    @server.tool(name="payments_refund", description="Refund a payment line (idempotent by idempotency_key).")
    async def payments_refund(
        order_id: str,
        amount_cents: int,
        idempotency_key: str,
        ctx: Context,
        reason: str | None = None,
    ) -> dict[str, Any]:
        store = world._store(ctx)
        async with world.lock:
            existing = store["refunds"].get(idempotency_key)
            if existing is not None:
                return existing
            store["refund_sequence"] += 1
            response = {
                "ok": True,
                "refund_id": f"rf-{store['refund_sequence']}",
                "order_id": order_id,
                "amount_cents": amount_cents,
                "reason": reason,
            }
            store["refunds"][idempotency_key] = response
            world._save()
        return response

    @server.tool(
        name="teamchat_request_approval",
        description="Request a human approval in a channel (idempotent by idempotency_key).",
    )
    async def teamchat_request_approval(
        channel: str,
        summary: str,
        amount_cents: int,
        idempotency_key: str,
        ctx: Context,
    ) -> dict[str, Any]:
        store = world._store(ctx)
        async with world.lock:
            existing = store["approvals"].get(idempotency_key)
            if existing is not None:
                return existing
            store["approval_sequence"] += 1
            response = {
                "ok": True,
                "approval_id": f"ap-{store['approval_sequence']}",
                "channel": channel,
                "summary": summary,
                "amount_cents": amount_cents,
                "status": "pending",
            }
            store["approvals"][idempotency_key] = response
            world._save()
        return response

    return server


def create_world_app(
    *,
    factory_token: str,
    app_token: str,
    state_file: Path,
    scenario: str = "halden",
) -> Starlette:
    world = SimWorld(
        factory_token=factory_token,
        app_token=app_token,
        state_file=state_file,
        scenario=scenario,
    )
    server = build_world_mcp_server(world)
    server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=False,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    mcp_asgi = StreamableHTTPASGIApp(server.session_manager)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with server.session_manager.run():
            yield

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": "simhours-world-simulator"})

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/mcp", mcp_asgi, methods=["GET", "POST", "DELETE"]),
        Route("/", mcp_asgi, methods=["GET", "POST", "DELETE"]),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.world = world
    app.add_middleware(BearerAuthMiddleware, tokens=(factory_token, app_token), exempt_paths=("/health",))
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the local Sim Hours world simulator.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9310)
    parser.add_argument("--factory-token", default="sim-factory-token")
    parser.add_argument("--app-token", default="sim-app-token")
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--scenario", default="halden")
    args = parser.parse_args(argv)

    state_file = Path(args.state_file) if args.state_file else Path(tempfile.gettempdir()) / "simhours-world-state.json"
    app = create_world_app(
        factory_token=args.factory_token,
        app_token=args.app_token,
        state_file=state_file,
        scenario=args.scenario,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_config=None, access_log=False)


if __name__ == "__main__":
    main()
