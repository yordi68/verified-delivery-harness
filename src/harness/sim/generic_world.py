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

CLIENT_NAME = "Harbor Clinic"
REQUEST_TEXT = (
    "We run a neighborhood clinic and get around 300 appointment requests a week. "
    "We want software that reads each request, checks the slot, books routine appointments, "
    "asks for coordinator approval when needed, sends confirmations, and handles late "
    "cancellations and reminders. Every action must be safe to retry and every decision "
    "should follow our scheduling policy."
)

PEOPLE = [
    {
        "person_id": "maya",
        "name": "Maya Patel",
        "role": "clinic operations lead",
        "ask_about": "booking policy, approvals, success measures",
    },
    {
        "person_id": "devon",
        "name": "Devon Brooks",
        "role": "front desk lead",
        "ask_about": "booking flow, confirmations, waitlist",
    },
    {
        "person_id": "nina",
        "name": "Nina Alvarez",
        "role": "billing lead",
        "ask_about": "late cancellation fees, duplicate charges, money calls",
    },
    {
        "person_id": "omar",
        "name": "Omar Haddad",
        "role": "IT",
        "ask_about": "systems, retries, duplicate events, services",
    },
]

SERVICES = ["clinic", "appointments", "notifications", "billing", "teamchat"]

ANSWERS = {
    "maya": (
        "Routine appointments within the next 14 days can be booked directly (G1). "
        "Appointments more than 14 days ahead need coordinator approval in "
        "#scheduling-approvals (G2). We aim for 90% of routine requests handled without "
        "a person and zero double bookings."
    ),
    "devon": (
        "Every request needs a request_id before acting (G3). Every booked appointment "
        "gets a confirmation notification (G4). Tour requests go on the waitlist when no "
        "slot is available (G5)."
    ),
    "nina": (
        "A cancellation less than 24 hours before the slot start is charged a $25 late fee "
        "to the original payment method (G6). Put an idempotency_key on every booking, "
        "charge and notification call."
    ),
    "omar": (
        "The clinic service sometimes returns 503, so retry. Approval decisions arrive as "
        "approval.decided events and can arrive twice. Duplicate events must not "
        "double-book or double-charge."
    ),
}

GENERIC_ANSWER = "I don't have specific details on that. Please use a clearly marked default."


def _seed_requests() -> dict[str, dict[str, Any]]:
    return {
        "apt-1": {
            "request_id": "apt-1",
            "patient_id": "pat-1",
            "patient_name": "Avery Stone",
            "slot_id": "slot-1",
            "slot_start": "2026-12-18T10:00:00Z",
            "created_at": "2026-12-17T08:00:00Z",
            "requires_approval": False,
            "status": "open",
        },
        "apt-2": {
            "request_id": "apt-2",
            "patient_id": "pat-2",
            "patient_name": "Blake Rivera",
            "slot_id": "slot-2",
            "slot_start": "2026-12-30T10:00:00Z",
            "created_at": "2026-12-17T08:05:00Z",
            "requires_approval": True,
            "status": "open",
        },
        "apt-3": {
            "request_id": "apt-3",
            "patient_id": "pat-3",
            "patient_name": "Casey Lin",
            "slot_id": "slot-3",
            "slot_start": "2026-12-19T14:00:00Z",
            "created_at": "2026-12-17T08:10:00Z",
            "requires_approval": False,
            "status": "open",
        },
    }


def _empty_store() -> dict[str, Any]:
    return {
        "requests": _seed_requests(),
        "bookings": {},
        "waitlist": {},
        "charges": {},
        "notifications": {},
        "approvals": {},
        "sequences": {
            "booking": 0,
            "waitlist": 0,
            "charge": 0,
            "notification": 0,
            "reminder": 0,
            "approval": 0,
            "refund": 0,
        },
        "refund_sequence": 0,
        "approval_sequence": 0,
        "booking_sequence": 0,
    }


class GenericWorld:
    def __init__(
        self,
        *,
        factory_token: str,
        app_token: str,
        state_file: Path,
        scenario: str = "harbor-clinic",
    ) -> None:
        self.factory_token = factory_token
        self.app_token = app_token
        self.state_file = state_file
        self.scenario = scenario
        self.lock = asyncio.Lock()
        self.state: dict[str, Any] = {
            "scenario": scenario,
            "client_name": CLIENT_NAME,
            "request_text": REQUEST_TEXT,
            "phase": "build",
            "virtual_now": "2026-12-17T08:00:00Z",
            "questions": [],
            "releases": [],
            "changes_live": [],
            "practice": _empty_store(),
            "live": _empty_store(),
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


def _next_id(store: dict[str, Any], kind: str, prefix: str) -> str:
    sequences = store["sequences"]
    sequences[kind] = int(sequences.get(kind, 0)) + 1
    value = sequences[kind]
    counter_key = f"{kind}_sequence"
    if counter_key in store:
        store[counter_key] = value
    return f"{prefix}-{value}"


def build_world_mcp_server(world: GenericWorld) -> MCPServer:
    server = MCPServer(
        name="harbor-clinic-world-simulator",
        version="0.1.0",
        instructions="Synthetic Harbor Clinic world simulator for end-to-end rehearsals.",
    )

    @server.tool(name="world_brief", description="Return the client's request and the people you can ask.")
    async def world_brief() -> dict[str, Any]:
        return {
            "client_name": world.state["client_name"],
            "request_text": world.state["request_text"],
            "people": copy.deepcopy(PEOPLE),
            "services": list(SERVICES),
        }

    @server.tool(name="world_ask", description="Ask one of the client's people a question. Maximum 60 per order.")
    async def world_ask(person_id: str, question: str) -> dict[str, Any]:
        async with world.lock:
            if len(world.state["questions"]) >= 60:
                raise ValueError("question budget exhausted (60 per order)")
            world.state["questions"].append({"person_id": person_id, "question": question})
            answer = ANSWERS.get(person_id, GENERIC_ANSWER)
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
    async def report_change_live(order_id: str, version: str, commit_sha: str, ctx: Context) -> dict[str, Any]:
        if world.role_from_context(ctx) != "practice":
            raise ValueError("report_change_live requires the factory token")
        async with world.lock:
            world.state["changes_live"].append(
                {"order_id": order_id, "version": version, "commit_sha": commit_sha}
            )
            world._save()
        return {"ok": True, "order_id": order_id, "version": version}

    @server.tool(name="clinic_get_request", description="Get an appointment request by id.")
    async def clinic_get_request(request_id: str, ctx: Context) -> dict[str, Any]:
        store = world._store(ctx)
        async with world.lock:
            request = store["requests"].get(request_id)
            if request is None:
                return {"ok": False, "error": "not_found"}
            return copy.deepcopy(request)

    @server.tool(name="appointments_book", description="Book an appointment slot (idempotent by idempotency_key).")
    async def appointments_book(
        patient_id: str,
        slot_id: str,
        idempotency_key: str,
        ctx: Context,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        store = world._store(ctx)
        async with world.lock:
            existing = store["bookings"].get(idempotency_key)
            if existing is not None:
                return copy.deepcopy(existing)
            booking_id = _next_id(store, "booking", "bk")
            response = {
                "ok": True,
                "booking_id": booking_id,
                "patient_id": patient_id,
                "slot_id": slot_id,
                "request_id": request_id,
            }
            store["bookings"][idempotency_key] = response
            world._save()
        return copy.deepcopy(response)

    @server.tool(name="appointments_waitlist", description="Add a patient to the waitlist (idempotent by idempotency_key).")
    async def appointments_waitlist(
        patient_id: str,
        slot_id: str,
        idempotency_key: str,
        ctx: Context,
        reason: str | None = None,
    ) -> dict[str, Any]:
        store = world._store(ctx)
        async with world.lock:
            existing = store["waitlist"].get(idempotency_key)
            if existing is not None:
                return copy.deepcopy(existing)
            waitlist_id = _next_id(store, "waitlist", "wl")
            response = {
                "ok": True,
                "waitlist_id": waitlist_id,
                "patient_id": patient_id,
                "slot_id": slot_id,
                "reason": reason,
            }
            store["waitlist"][idempotency_key] = response
            world._save()
        return copy.deepcopy(response)

    @server.tool(name="billing_charge_late_fee", description="Charge a late cancellation fee (idempotent by idempotency_key).")
    async def billing_charge_late_fee(
        patient_id: str,
        amount_cents: int,
        idempotency_key: str,
        ctx: Context,
        reason: str | None = None,
    ) -> dict[str, Any]:
        store = world._store(ctx)
        async with world.lock:
            existing = store["charges"].get(idempotency_key)
            if existing is not None:
                return copy.deepcopy(existing)
            charge_id = _next_id(store, "charge", "ch")
            response = {
                "ok": True,
                "charge_id": charge_id,
                "patient_id": patient_id,
                "amount_cents": amount_cents,
                "reason": reason,
            }
            store["charges"][idempotency_key] = response
            world._save()
        return copy.deepcopy(response)

    @server.tool(name="notifications_send_confirmation", description="Send a booking confirmation notification (idempotent by idempotency_key).")
    async def notifications_send_confirmation(
        patient_id: str,
        booking_id: str,
        idempotency_key: str,
        ctx: Context,
        message: str | None = None,
    ) -> dict[str, Any]:
        store = world._store(ctx)
        async with world.lock:
            existing = store["notifications"].get(idempotency_key)
            if existing is not None:
                return copy.deepcopy(existing)
            notification_id = _next_id(store, "notification", "nt")
            response = {
                "ok": True,
                "notification_id": notification_id,
                "patient_id": patient_id,
                "booking_id": booking_id,
                "message": message,
            }
            store["notifications"][idempotency_key] = response
            world._save()
        return copy.deepcopy(response)

    @server.tool(name="notifications_send_reminder", description="Send an appointment reminder notification (idempotent by idempotency_key).")
    async def notifications_send_reminder(
        patient_id: str,
        request_id: str,
        idempotency_key: str,
        ctx: Context,
        message: str | None = None,
    ) -> dict[str, Any]:
        store = world._store(ctx)
        async with world.lock:
            existing = store["notifications"].get(idempotency_key)
            if existing is not None:
                return copy.deepcopy(existing)
            notification_id = _next_id(store, "reminder", "nt-r")
            response = {
                "ok": True,
                "notification_id": notification_id,
                "patient_id": patient_id,
                "request_id": request_id,
                "message": message,
            }
            store["notifications"][idempotency_key] = response
            world._save()
        return copy.deepcopy(response)

    @server.tool(
        name="teamchat_request_approval",
        description="Request a coordinator approval in a channel (idempotent by idempotency_key).",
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
                return copy.deepcopy(existing)
            approval_id = _next_id(store, "approval", "ap")
            response = {
                "ok": True,
                "approval_id": approval_id,
                "channel": channel,
                "summary": summary,
                "amount_cents": amount_cents,
                "status": "pending",
            }
            store["approvals"][idempotency_key] = response
            world._save()
        return copy.deepcopy(response)

    return server


def create_world_app(
    *,
    factory_token: str,
    app_token: str,
    state_file: Path,
    scenario: str = "harbor-clinic",
) -> Starlette:
    world = GenericWorld(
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
        return JSONResponse({"status": "ok", "service": "harbor-clinic-world-simulator"})

    routes = [
        Route("/health", health, methods=["GET"]),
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


class GenericWorldError(RuntimeError):
    pass


class GenericWorldProcess:
    def __init__(
        self,
        *,
        factory_token: str | None = None,
        app_token: str | None = None,
        state_file: Path | None = None,
        host: str = "127.0.0.1",
        public_host: str | None = None,
    ) -> None:
        self.factory_token = factory_token or f"factory-{uuid.uuid4().hex[:12]}"
        self.app_token = app_token or f"app-{uuid.uuid4().hex[:12]}"
        self.state_file = state_file or (Path(tempfile.mkdtemp(prefix="generic-world-")) / "world-state.json")
        self.host = host
        self.public_host = public_host
        self.port = _free_port()
        self.process: subprocess.Popen[Any] | None = None

    @property
    def mcp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def external_mcp_url(self, host: str | None = None) -> str:
        target = host or self.public_host or "127.0.0.1"
        return f"http://{target}:{self.port}/mcp"

    @property
    def health_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/health"

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def world_payload(self, *, public_host: str | None = None) -> dict[str, Any]:
        target = public_host or self.public_host
        return {
            "mcp_url": self.external_mcp_url(target) if target else self.mcp_url,
            "factory_token": self.factory_token,
            "app_token": self.app_token,
            "expires_at": "2026-12-20T00:00:00Z",
        }

    async def __aenter__(self) -> "GenericWorldProcess":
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
                    "harness.sim.generic_world",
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
                raise GenericWorldError(f"world simulator exited early: {tail}")
            try:
                response = httpx.get(self.health_url, timeout=0.5)
                if response.status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
        raise GenericWorldError("world simulator did not become healthy")

    async def __aexit__(self, *exc_info: Any) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                await asyncio.to_thread(self.process.wait, 5)
            except subprocess.TimeoutExpired:
                self.process.kill()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the Harbor Clinic world simulator.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9320)
    parser.add_argument("--factory-token", default="generic-factory-token")
    parser.add_argument("--app-token", default="generic-app-token")
    parser.add_argument("--state-file", default=None)
    args = parser.parse_args(argv)

    state_file = (
        Path(args.state_file) if args.state_file else Path(tempfile.gettempdir()) / "harbor-clinic-world-state.json"
    )
    app = create_world_app(
        factory_token=args.factory_token,
        app_token=args.app_token,
        state_file=state_file,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_config=None, access_log=False)


if __name__ == "__main__":
    main()
