from __future__ import annotations

import asyncio
import json
import threading
import time

import httpx
import pytest

from harness.config import Settings
from harness.evidence.ledger import EvidenceLedger
from harness.runtime.traffic import TrafficRouter
from harness.storage.database import Database
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.initialize()
    yield database
    await database.close()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work"))
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dGVzdC1zZWNyZXQ=")
    loaded = Settings(_env_file=None)
    loaded.ensure_dirs()
    loaded.delivery_timeout_seconds = 0.15
    loaded.product_health_timeout_seconds = 0.5
    return loaded


class _FakeManager:
    def __init__(self, port: int) -> None:
        self.port = port
        self.started = 0

    def product_base_url(self, release: dict) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start_candidate(self, release: dict) -> dict:
        self.started += 1
        return release


async def _create_live_product(db: Database, *, port: int) -> None:
    await db.create_product(
        product_id="live-product",
        run_id="run-1",
        origin_order_id="order-1",
        client_name="Halden Trail",
    )
    release = await db.create_candidate_release(
        product_id="live-product",
        version="1.0.0",
        order_id="order-1",
        run_id="run-1",
        commit_sha="a" * 40,
        repo_url="file:///repo",
        notes="v1",
    )
    await db.activate_release(product_id="live-product", release_id=release["id"], version="1.0.0")
    await db.update_release(release["id"], port=port)


class _SlowProductHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._send(200, {"ok": True, "version": "1.0.0"})
        else:
            self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/deliver":
            self._send(404, {"error": "not_found"})
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        self.server.deliver_calls += 1  # type: ignore[attr-defined]
        self.server.release_event.wait(2.0)  # type: ignore[attr-defined]
        self._send(200, {"status": "handled", "summary": "slow handled"})


async def test_read_timeout_on_healthy_process_does_not_restart_or_report(db, settings):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowProductHandler)
    server.daemon_threads = True  # type: ignore[attr-defined]
    server.deliver_calls = 0  # type: ignore[attr-defined]
    server.release_event = threading.Event()  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = int(server.server_address[1])
        await _create_live_product(db, port=port)
        manager = _FakeManager(port)
        traffic = TrafficRouter(settings, db, manager, EvidenceLedger(settings, db))
        response = await traffic.deliver(
            product_id="live-product",
            request_id="req-slow-timeout",
            kind="ticket.created",
            virtual_now="2026-12-14T09:00:00Z",
            payload={"message": "hello"},
        )
        assert response["status"] == "deferred"
        assert "timed out" in response["summary"]
        assert response["served_by_version"] == "1.0.0"
        assert manager.started == 0
        assert server.deliver_calls == 1  # type: ignore[attr-defined]
        stored = await db.get_delivery("req-slow-timeout")
        assert stored is not None and stored["response"] == response
        # A duplicate request returns the stored response without re-POSTing.
        duplicate = await traffic.deliver(
            product_id="live-product",
            request_id="req-slow-timeout",
            kind="ticket.created",
            virtual_now="2026-12-14T09:00:00Z",
            payload={"message": "hello"},
        )
        assert duplicate == response
        assert manager.started == 0
        assert server.deliver_calls == 1  # type: ignore[attr-defined]
    finally:
        server.release_event.set()  # type: ignore[attr-defined]
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


async def test_connection_failure_restarts_and_retries_once(db, settings, monkeypatch):
    await _create_live_product(db, port=12345)
    manager = _FakeManager(12345)
    traffic = TrafficRouter(settings, db, manager, EvidenceLedger(settings, db))
    calls: list[dict] = []

    async def flaky_forward(release, payload):
        calls.append(release)
        if len(calls) == 1:
            raise httpx.ConnectError("connection refused")
        return {"status": "handled", "summary": "recovered after restart"}

    monkeypatch.setattr(traffic, "_forward", flaky_forward)
    response = await traffic.deliver(
        product_id="live-product",
        request_id="req-connect-retry",
        kind="ticket.created",
        virtual_now="2026-12-14T09:00:00Z",
        payload={"message": "hello"},
    )
    assert response["status"] == "handled"
    assert response["summary"] == "recovered after restart"
    assert manager.started == 1
    assert len(calls) == 2


async def test_timeout_with_unhealthy_process_restarts_and_retries_once(db, settings, monkeypatch):
    await _create_live_product(db, port=12345)
    manager = _FakeManager(12345)
    traffic = TrafficRouter(settings, db, manager, EvidenceLedger(settings, db))
    calls: list[dict] = []

    async def timeout_once_forward(release, payload):
        calls.append(release)
        if len(calls) == 1:
            raise httpx.ReadTimeout("")
        return {"status": "handled", "summary": "recovered after restart"}

    async def unhealthy(_release):
        return False

    monkeypatch.setattr(traffic, "_forward", timeout_once_forward)
    monkeypatch.setattr(traffic, "_health_ok", unhealthy)
    response = await traffic.deliver(
        product_id="live-product",
        request_id="req-timeout-unhealthy",
        kind="ticket.created",
        virtual_now="2026-12-14T09:00:00Z",
        payload={"message": "hello"},
    )
    assert response["status"] == "handled"
    assert response["summary"] == "recovered after restart"
    assert manager.started == 1
    assert len(calls) == 2


async def test_cumulative_deadline_bounds_slow_forward_without_repost(
    db, settings, monkeypatch
):
    await _create_live_product(db, port=12345)
    manager = _FakeManager(12345)
    traffic = TrafficRouter(settings, db, manager, EvidenceLedger(settings, db))
    calls: list[dict] = []

    async def slow_forward(release, payload):
        calls.append(release)
        await asyncio.sleep(5.0)
        return {"status": "handled", "summary": "too late"}

    monkeypatch.setattr(traffic, "_forward", slow_forward)
    budget = settings.delivery_timeout_seconds
    started = time.monotonic()
    response = await traffic.deliver(
        product_id="live-product",
        request_id="req-cumulative-slow",
        kind="ticket.created",
        virtual_now="2026-12-14T09:00:00Z",
        payload={"message": "hello"},
    )
    elapsed = time.monotonic() - started
    assert response["status"] == "deferred"
    assert "timed out" in response["summary"]
    assert len(calls) == 1
    assert manager.started == 0
    assert elapsed <= budget + 0.1


async def test_cumulative_deadline_bounds_connection_failure_slow_restart(
    db, settings, monkeypatch
):
    await _create_live_product(db, port=12345)

    class _SlowStartManager(_FakeManager):
        def __init__(self, port: int) -> None:
            super().__init__(port)
            self.timeouts: list[float | None] = []

        async def start_candidate(self, release: dict, *, timeout_seconds=None):
            self.started += 1
            self.timeouts.append(timeout_seconds)
            # Deliberately ignore the passed timeout to prove the router's
            # hard cumulative cap contains the restart as well.
            await asyncio.sleep(5.0)
            return release

    manager = _SlowStartManager(12345)
    traffic = TrafficRouter(settings, db, manager, EvidenceLedger(settings, db))
    calls: list[dict] = []

    async def connect_fail(release, payload):
        calls.append(release)
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(traffic, "_forward", connect_fail)
    budget = settings.delivery_timeout_seconds
    started = time.monotonic()
    response = await traffic.deliver(
        product_id="live-product",
        request_id="req-cumulative-restart",
        kind="ticket.created",
        virtual_now="2026-12-14T09:00:00Z",
        payload={"message": "hello"},
    )
    elapsed = time.monotonic() - started
    assert response["status"] in {"rejected", "deferred"}
    assert len(calls) == 1
    assert manager.started == 1
    assert manager.timeouts and manager.timeouts[0] is not None
    assert elapsed <= budget + 0.1


async def test_deployment_manager_waits_for_old_process_before_spawn(
    tmp_path, settings, monkeypatch
):
    from harness.deployment.manager import DeploymentManager

    events: list[object] = []

    class _OldProc:
        def __init__(self) -> None:
            self.exited = False

        def poll(self):
            return 0 if self.exited else None

        def terminate(self) -> None:
            events.append("terminate")

        def wait(self, timeout=None):
            events.append(("wait", timeout))
            self.exited = True
            return 0

    class _NewProc:
        pid = 222

        def poll(self):
            return None

    class _FakeDB:
        async def update_release(self, release_id: int, **kwargs) -> None:
            events.append("update_release")

        async def get_release(self, release_id: int) -> dict:
            return {
                "id": release_id,
                "product_id": "prod-1",
                "version": "1.0.0",
                "port": 12345,
            }

    manager = DeploymentManager(settings, _FakeDB())
    old = _OldProc()
    manager._procs[1] = old

    def fake_spawn(release, port):
        events.append("spawn")
        return _NewProc()

    async def healthy(release):
        return True

    monkeypatch.setattr(manager, "_spawn", fake_spawn)
    monkeypatch.setattr(manager, "check_health", healthy)
    result = await manager.start_candidate(
        {"id": 1, "product_id": "prod-1", "version": "1.0.0"},
        timeout_seconds=1.0,
    )
    assert result["product_id"] == "prod-1"
    assert events[0] == "terminate"
    assert isinstance(events[1], tuple) and events[1][0] == "wait"
    assert events.index("spawn") > 1


def test_placeholder_closes_server_before_stopping_reconciler(monkeypatch):
    from harness import placeholder_app

    events: list[str] = []

    class _FakeRuntime:
        def __init__(self, **kwargs) -> None:
            events.append("runtime_init")

        def start_background_reconciler(self) -> None:
            events.append("start_reconciler")

        def stop_background_reconciler(self) -> None:
            events.append("stop_reconciler")

    class _FakeServer:
        def __init__(self, *args, **kwargs) -> None:
            self.runtime = None

        def serve_forever(self, poll_interval: float = 0.1) -> None:
            events.append("serve")

        def server_close(self) -> None:
            events.append("server_close")

    monkeypatch.setattr(placeholder_app, "PlaceholderServer", _FakeServer)
    monkeypatch.setattr(placeholder_app, "HaldenRuntime", _FakeRuntime)
    monkeypatch.setattr(placeholder_app.signal, "signal", lambda *args, **kwargs: None)
    with pytest.raises(SystemExit) as excinfo:
        placeholder_app.main()
    assert excinfo.value.code == 0
    assert events.index("server_close") < events.index("stop_reconciler")
