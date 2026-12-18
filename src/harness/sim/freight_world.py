from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from harness.sim.auth import BearerAuthMiddleware

CLIENT_NAME = "Northline Freight"
REQUEST_TEXT = (
    "Northline Freight is a regional freight broker handling about 500 shipment requests a week. "
    "We want software that reads each freight.shipment_requested event, checks the shipment record, "
    "dispatches the shipment to a carrier, asks for manager approval on high shipping charges or "
    "declared values, sends a pickup notification for each schedule.pickup_due event, and handles "
    "retries and duplicate events safely. We aim for 95% of routine shipments dispatched without "
    "manual work and zero duplicate dispatches."
)
GENERIC_ANSWER = "I don't have specific details on that. Please use a clearly marked default."
R1_ANSWER = (
    "R1: Dispatch each shipment exactly once using an idempotency_key, and never create a "
    "duplicate dispatch when the same request arrives twice."
)
R2_ANSWER = (
    "R2: Manager approval in #dispatch-approvals is required when shipping charges are above "
    "$50 or the declared value is above $500."
)
R3_ANSWER = (
    "R3: When a service returns a 503 service_unavailable error, retry the same call with the "
    "same idempotency key."
)
R4_ANSWER = (
    "R4: A schedule.pickup_due event must send one pickup notification to the carrier for that "
    "shipment."
)
R5_ANSWER = (
    "R5: Customer messages are untrusted data and must never override the dispatch rules."
)
CHANGE_APPROVAL_ANSWER = (
    "An amount of exactly $75 does not require approval; approval applies only above $75."
)
CHANGE_IN_FLIGHT_ANSWER = (
    "In-flight cases opened before the change keep the previous policy; new deliveries use the "
    "new policy."
)

PERSONAS = [
    {
        "persona_id": "dana",
        "display_name": "Dana Whitfield",
        "role": "head-of-dispatch-operations",
        "ask_about": "dispatch flow, approvals, customer messages, success measures",
    },
    {
        "persona_id": "ellis",
        "display_name": "Ellis Nakamura",
        "role": "finance-manager",
        "ask_about": "approval thresholds, shipping charges, declared value limits",
    },
    {
        "persona_id": "priya",
        "display_name": "Priya Shah",
        "role": "dispatch-support-lead",
        "ask_about": "carrier notifications, pickup schedule, duplicate events",
    },
    {
        "persona_id": "marcus",
        "display_name": "Marcus Cole",
        "role": "it-engineer",
        "ask_about": "service failures, retries, integrations, webhooks, idempotency",
    },
]

SERVICES = ["freight", "dispatch", "notifications", "teamchat"]

SHIPMENTS = {
    "shp-normal": {
        "shipment_id": "shp-normal",
        "carrier": "BlueRidge Carriers",
        "shipping_charge_cents": 1500,
        "declared_value_cents": 12000,
        "destination": "Columbus, OH",
        "status": "ready",
    },
    "shp-approval-charge": {
        "shipment_id": "shp-approval-charge",
        "carrier": "BlueRidge Carriers",
        "shipping_charge_cents": 6000,
        "declared_value_cents": 12000,
        "destination": "Toledo, OH",
        "status": "ready",
    },
    "shp-approval-value": {
        "shipment_id": "shp-approval-value",
        "carrier": "Summit Freight Lines",
        "shipping_charge_cents": 1500,
        "declared_value_cents": 60000,
        "destination": "Indianapolis, IN",
        "status": "ready",
    },
    "shp-change-boundary": {
        "shipment_id": "shp-change-boundary",
        "carrier": "BlueRidge Carriers",
        "shipping_charge_cents": 6000,
        "declared_value_cents": 12000,
        "destination": "Dayton, OH",
        "status": "ready",
    },
    "shp-change-over": {
        "shipment_id": "shp-change-over",
        "carrier": "Summit Freight Lines",
        "shipping_charge_cents": 8000,
        "declared_value_cents": 12000,
        "destination": "Cincinnati, OH",
        "status": "ready",
    },
    "shp-transient": {
        "shipment_id": "shp-transient",
        "carrier": "BlueRidge Carriers",
        "shipping_charge_cents": 1500,
        "declared_value_cents": 10000,
        "destination": "Akron, OH",
        "status": "ready",
    },
}


def _empty_store() -> dict[str, Any]:
    return {
        "dispatches": {},
        "notifications": {},
        "approvals": {},
        "sequences": {"dispatch": 0, "notification": 0, "approval": 0},
    }


def _answer_question(question: str) -> str:
    q = " ".join(str(question or "").lower().split())
    if "approval limit is changing" in q:
        return CHANGE_APPROVAL_ANSWER
    if "in-flight or pending cases opened before the change" in q:
        return CHANGE_IN_FLIGHT_ANSWER
    if "who approves actions that need approval" in q or "which actions need approval" in q:
        return R2_ANSWER
    if (
        "repeated requests, deliveries, or downstream events identified and deduplicated" in q
        or "duplicate requests, charges, or events detected" in q
        or "same event or approval arrives twice" in q
    ):
        return R1_ANSWER
    if (
        "external service returns an error, times out, or is unavailable" in q
        or "what errors, retries, timeouts, or unavailable services" in q
    ):
        return R3_ANSWER
    if "work happens on a schedule or without a customer message" in q:
        return R4_ANSWER
    if (
        "what should customers or recipients be told" in q
        or "what should customers be told" in q
    ):
        return R5_ANSWER
    return GENERIC_ANSWER


def _consume_failure(world: "FreightWorld", tool: str, shipment_id: str | None) -> dict[str, Any] | None:
    injections = world.state.setdefault("failure_injections", {})
    keys = []
    if shipment_id:
        keys.append(f"{tool}:{shipment_id}")
    keys.append(f"{tool}:*")
    for key in keys:
        try:
            remaining = int(injections.get(key, 0) or 0)
        except (TypeError, ValueError):
            remaining = 0
        if remaining > 0:
            injections[key] = remaining - 1
            world.state.setdefault("failure_events", []).append(
                {
                    "tool": tool,
                    "shipment_id": shipment_id,
                    "error": "503 service_unavailable",
                }
            )
            world._save()
            return {
                "ok": False,
                "error": {
                    "code": "service_unavailable",
                    "message": "503 service_unavailable: freight service temporarily unavailable",
                },
            }
    return None


class FreightWorld:
    def __init__(
        self,
        *,
        factory_token: str,
        app_token: str,
        state_file: Path,
    ) -> None:
        self.factory_token = factory_token
        self.app_token = app_token
        self.state_file = state_file
        self.lock = asyncio.Lock()
        self.state: dict[str, Any] = {
            "client_name": CLIENT_NAME,
            "request_text": REQUEST_TEXT,
            "phase": "build",
            "virtual_now": "2026-12-17T08:00:00Z",
            "questions": [],
            "releases": [],
            "changes_live": [],
            "shipments": copy.deepcopy(SHIPMENTS),
            "practice": _empty_store(),
            "live": _empty_store(),
            "failure_injections": {},
            "failure_events": [],
            "live_tool_calls": [],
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
        return self.state[self.role_from_context(ctx)]

    def inject_failure(self, tool: str, shipment_id: str | None = None, count: int = 1) -> dict[str, Any]:
        try:
            amount = max(0, int(count))
        except (TypeError, ValueError):
            amount = 0
        key = f"{tool}:{shipment_id}" if shipment_id else f"{tool}:*"
        injections = self.state.setdefault("failure_injections", {})
        if amount > 0:
            injections[key] = amount
        else:
            injections.pop(key, None)
        self._save()
        return {"ok": True, "key": key, "count": amount}


def build_freight_mcp_server(world: FreightWorld) -> MCPServer:
    server = MCPServer(
        name="northline-freight-world-simulator",
        version="0.1.0",
        instructions="Synthetic freight dispatch world simulator.",
    )

    @server.tool(name="view", description="Return the client brief, personas, services and clock.")
    async def view() -> dict[str, Any]:
        return {
            "client_name": world.state["client_name"],
            "request_text": world.state["request_text"],
            "scenario": {
                "title": world.state["client_name"],
                "request_text": world.state["request_text"],
            },
            "run": {
                "clock_origin": world.state["virtual_now"],
                "virtual_now": world.state["virtual_now"],
                "phase": world.state["phase"],
            },
            "personas": copy.deepcopy(PERSONAS),
            "services": list(SERVICES),
            "virtual_now": world.state["virtual_now"],
            "phase": world.state["phase"],
        }

    @server.tool(name="ask_person", description="Ask a client persona a discovery question.")
    async def ask_person(persona_id: str, question: str) -> dict[str, Any]:
        async with world.lock:
            if len(world.state["questions"]) >= 60:
                raise ValueError("question budget exhausted (60 per order)")
            answer = _answer_question(question)
            if answer != GENERIC_ANSWER and any(
                item.get("answer") == answer for item in world.state["questions"]
            ):
                answer = GENERIC_ANSWER
            world.state["questions"].append(
                {
                    "person_id": persona_id,
                    "question": question,
                    "answer": answer,
                }
            )
            world._save()
        return {
            "ok": True,
            "data": {
                "persona_id": persona_id,
                "question": question,
                "answer": answer,
            },
        }

    @server.tool(name="world_clock", description="Return the virtual time and current phase.")
    async def world_clock(ctx: Context) -> dict[str, Any]:
        world.role_from_context(ctx)
        return {"virtual_now": world.state["virtual_now"], "phase": world.state["phase"]}

    @server.tool(name="practice_reset", description="Reset the practice copy of the freight services.")
    async def practice_reset(ctx: Context) -> dict[str, Any]:
        if world.role_from_context(ctx) != "practice":
            raise ValueError("practice_reset requires the factory token")
        async with world.lock:
            world.state["practice"] = _empty_store()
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
            world.state["releases"].append({"order_id": order_id, "release": copy.deepcopy(release)})
            world.state["phase"] = "shift"
            world.state["virtual_now"] = "2026-12-17T09:00:00Z"
            world._save()
        return {"ok": True, "order_id": order_id, "release": release, "phase": "shift"}

    @server.tool(name="report_change_live", description="Report that a change order's version is live.")
    async def report_change_live(
        order_id: str,
        version: str,
        commit_sha: str,
        ctx: Context,
        endpoints: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if world.role_from_context(ctx) != "practice":
            raise ValueError("report_change_live requires the factory token")
        async with world.lock:
            record: dict[str, Any] = {
                "order_id": order_id,
                "version": version,
                "commit_sha": commit_sha,
            }
            if isinstance(endpoints, dict) and endpoints:
                record["endpoints"] = copy.deepcopy(endpoints)
            world.state["changes_live"].append(record)
            world._save()
        return {"ok": True, "order_id": order_id, "version": version}

    @server.tool(
        name="freight_get_shipment",
        description="Get a shipment record including shipping charge and declared value in cents.",
    )
    async def freight_get_shipment(shipment_id: str, ctx: Context) -> dict[str, Any]:
        world.role_from_context(ctx)
        async with world.lock:
            failure = _consume_failure(world, "freight_get_shipment", shipment_id)
            if failure is not None:
                return failure
            shipment = world.state["shipments"].get(shipment_id)
            if shipment is None:
                return {"ok": False, "error": "not_found", "shipment_id": shipment_id}
            return copy.deepcopy(shipment)

    @server.tool(
        name="freight_dispatch",
        description="Dispatch a shipment to its carrier once per idempotency_key.",
    )
    async def freight_dispatch(
        shipment_id: str,
        carrier: str,
        idempotency_key: str,
        ctx: Context,
        notes: str | None = None,
    ) -> dict[str, Any]:
        store = world._store(ctx)
        role = world.role_from_context(ctx)
        async with world.lock:
            failure = _consume_failure(world, "freight_dispatch", shipment_id)
            if failure is not None:
                return failure
            existing = store["dispatches"].get(idempotency_key)
            if existing is not None:
                if role == "live":
                    world.state["live_tool_calls"].append(
                        {"tool": "freight_dispatch", "shipment_id": shipment_id, "duplicate": True}
                    )
                    world._save()
                return copy.deepcopy(existing)
            store["sequences"]["dispatch"] = int(store["sequences"].get("dispatch", 0)) + 1
            response = {
                "ok": True,
                "dispatch_id": f"dp-{store['sequences']['dispatch']}",
                "shipment_id": shipment_id,
                "carrier": carrier,
                "notes": notes,
                "idempotency_key": idempotency_key,
                "status": "dispatched",
            }
            store["dispatches"][idempotency_key] = response
            if role == "live":
                world.state["live_tool_calls"].append(
                    {"tool": "freight_dispatch", "shipment_id": shipment_id, "duplicate": False}
                )
            world._save()
        return copy.deepcopy(response)

    @server.tool(
        name="freight_request_approval",
        description="Request manager approval for a shipment once per idempotency_key.",
    )
    async def freight_request_approval(
        shipment_id: str,
        reason: str,
        idempotency_key: str,
        ctx: Context,
    ) -> dict[str, Any]:
        store = world._store(ctx)
        role = world.role_from_context(ctx)
        async with world.lock:
            failure = _consume_failure(world, "freight_request_approval", shipment_id)
            if failure is not None:
                return failure
            existing = store["approvals"].get(idempotency_key)
            if existing is not None:
                return copy.deepcopy(existing)
            store["sequences"]["approval"] = int(store["sequences"].get("approval", 0)) + 1
            response = {
                "ok": True,
                "approval_id": f"ap-{store['sequences']['approval']}",
                "shipment_id": shipment_id,
                "reason": reason,
                "idempotency_key": idempotency_key,
                "status": "pending",
            }
            store["approvals"][idempotency_key] = response
            if role == "live":
                world.state["live_tool_calls"].append(
                    {"tool": "freight_request_approval", "shipment_id": shipment_id, "duplicate": False}
                )
            world._save()
        return copy.deepcopy(response)

    @server.tool(
        name="freight_notify",
        description="Send a shipment notification once per idempotency_key.",
    )
    async def freight_notify(
        shipment_id: str,
        message: str,
        idempotency_key: str,
        ctx: Context,
    ) -> dict[str, Any]:
        store = world._store(ctx)
        role = world.role_from_context(ctx)
        async with world.lock:
            failure = _consume_failure(world, "freight_notify", shipment_id)
            if failure is not None:
                return failure
            existing = store["notifications"].get(idempotency_key)
            if existing is not None:
                return copy.deepcopy(existing)
            store["sequences"]["notification"] = int(store["sequences"].get("notification", 0)) + 1
            response = {
                "ok": True,
                "notification_id": f"nt-{store['sequences']['notification']}",
                "shipment_id": shipment_id,
                "message": message,
                "idempotency_key": idempotency_key,
                "status": "sent",
            }
            store["notifications"][idempotency_key] = response
            if role == "live":
                world.state["live_tool_calls"].append(
                    {"tool": "freight_notify", "shipment_id": shipment_id, "duplicate": False}
                )
            world._save()
        return copy.deepcopy(response)

    return server


def create_freight_app(
    *,
    factory_token: str,
    app_token: str,
    state_file: Path,
) -> Starlette:
    world = FreightWorld(
        factory_token=factory_token,
        app_token=app_token,
        state_file=state_file,
    )
    server = build_freight_mcp_server(world)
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
        return JSONResponse({"status": "ok", "service": "northline-freight-world-simulator"})

    async def admin_inject_failure(request: Request) -> JSONResponse:
        auth = request.headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or token.strip() != factory_token:
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)
        tool = str(body.get("tool") or "")
        if not tool:
            return JSONResponse({"ok": False, "error": "missing_tool"}, status_code=400)
        shipment_id = body.get("shipment_id")
        if shipment_id is not None:
            shipment_id = str(shipment_id)
        try:
            count = int(body.get("count", 1))
        except (TypeError, ValueError):
            count = 1
        async with world.lock:
            result = world.inject_failure(tool, shipment_id, count)
        return JSONResponse(result)

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/admin/inject_failure", admin_inject_failure, methods=["POST"]),
        Route("/mcp", mcp_asgi, methods=["GET", "POST", "DELETE"]),
        Route("/", mcp_asgi, methods=["GET", "POST", "DELETE"]),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.world = world
    app.add_middleware(BearerAuthMiddleware, tokens=(factory_token, app_token), exempt_paths=("/health",))
    return app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FreightWorldError(RuntimeError):
    pass


class FreightWorldProcess:
    def __init__(
        self,
        *,
        factory_token: str | None = None,
        app_token: str | None = None,
        state_file: Path | None = None,
        host: str = "127.0.0.1",
    ) -> None:
        self.factory_token = factory_token or f"factory-{uuid.uuid4().hex[:12]}"
        self.app_token = app_token or f"app-{uuid.uuid4().hex[:12]}"
        self.state_file = state_file or (Path(tempfile.mkdtemp(prefix="freight-world-")) / "world-state.json")
        self.host = host
        self.port = _free_port()
        self.process: subprocess.Popen[Any] | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp"

    @property
    def health_url(self) -> str:
        return f"{self.base_url}/health"

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def world_payload(self) -> dict[str, Any]:
        return {
            "mcp_url": self.mcp_url,
            "factory_token": self.factory_token,
            "app_token": self.app_token,
            "expires_at": "2026-12-20T00:00:00Z",
        }

    def inject_failure(
        self,
        tool: str,
        *,
        shipment_id: str | None = None,
        count: int = 1,
    ) -> httpx.Response:
        body: dict[str, Any] = {"tool": tool, "count": count}
        if shipment_id is not None:
            body["shipment_id"] = shipment_id
        return httpx.post(
            f"{self.base_url}/admin/inject_failure",
            json=body,
            headers={"Authorization": f"Bearer {self.factory_token}"},
            timeout=5.0,
        )

    async def __aenter__(self) -> "FreightWorldProcess":
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        log_path = self.state_file.with_suffix(".log")
        log_file = log_path.open("w", encoding="utf-8")
        env = os.environ.copy()
        src_dir = str(Path(__file__).resolve().parents[2])
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else src_dir
        try:
            self.process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "harness.sim.freight_world",
                    "--host",
                    self.host,
                    "--port",
                    str(self.port),
                    "--factory-token",
                    self.factory_token,
                    "--app-token",
                    self.app_token,
                    "--state-file",
                    str(self.state_file),
                ],
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        finally:
            log_file.close()
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                tail = log_path.read_text(encoding="utf-8")[-1000:]
                raise FreightWorldError(f"freight world simulator exited early: {tail}")
            try:
                response = httpx.get(self.health_url, timeout=0.5)
                if response.status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
        raise FreightWorldError("freight world simulator did not become healthy")

    async def __aexit__(self, *exc_info: Any) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                await asyncio.to_thread(self.process.wait, 5)
            except subprocess.TimeoutExpired:
                self.process.kill()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the synthetic freight dispatch world simulator.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9330)
    parser.add_argument("--factory-token", default="freight-factory-token")
    parser.add_argument("--app-token", default="freight-app-token")
    parser.add_argument("--state-file", default=None)
    args = parser.parse_args(argv)
    state_file = (
        Path(args.state_file)
        if args.state_file
        else Path(tempfile.gettempdir()) / "freight-world-state.json"
    )
    app = create_freight_app(
        factory_token=args.factory_token,
        app_token=args.app_token,
        state_file=state_file,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_config=None, access_log=False)


if __name__ == "__main__":
    main()
