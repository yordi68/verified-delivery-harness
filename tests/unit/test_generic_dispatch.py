from __future__ import annotations

import base64
import json
import sqlite3
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from harness import placeholder_app
from harness.app import create_app
from harness.config import Settings
from harness.runtime import dispatch
from harness.runtime.dispatch import select_product_runtime, select_webhook_handler
from harness.storage.database import SCHEMA

SECRET = "whsec_dGVzdC1zZWNyZXQ="
WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"generic-test-webhook-key-1234").decode("ascii")
DEFAULT_MOLD = {
    "client_name": "Acme Returns",
    "version": "1.0.0",
    "business_objectives": ["Handle customer return requests safely"],
    "rules": [{"id": "R1", "statement": "Always verify the order."}],
    "delivery_types": ["ticket.created", "approval.decided"],
}
GATEWAY_ENV = {
    "SIMHOURS_MODEL_OPENAI_BASE_URL": "https://gateway.example.test/v1",
    "SIMHOURS_MODEL_API_KEY": "test-key",
}


def make_db(
    root: Path,
    *,
    product_id: str = "prod-1",
    version: str = "1.0.0",
    run_id: str = "run-1",
    order_id: str = "order-1",
    client_name: str = "Acme Returns",
    request_text: str = "Handle customer returns",
    with_mold: bool = True,
    model_gateway: dict[str, Any] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "harness.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        now = datetime.now(timezone.utc).isoformat()
        world = {
            "mcp_url": "https://world.example.test/mcp",
            "app_token": "app-token-for-tests",
            "webhook_secret": WEBHOOK_SECRET,
        }
        conn.execute(
            "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, "
            "world_json, model_gateway_json, virtual_now, state, stage, note, release_json, "
            "created_at, updated_at) VALUES (?, ?, 'new_product', ?, ?, ?, ?, ?, ?, 'live', "
            "'live', 'live', NULL, ?, ?)",
            (
                order_id,
                run_id,
                product_id,
                client_name,
                request_text,
                json.dumps(world),
                json.dumps(model_gateway) if model_gateway is not None else None,
                "2026-12-16T08:00:00Z",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO products (product_id, run_id, origin_order_id, client_name, "
            "active_release_id, active_version, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
            (product_id, run_id, order_id, client_name, version, now, now),
        )
        if with_mold:
            conn.execute(
                "INSERT INTO molds (product_id, version, content_json, created_at) "
                "VALUES (?, ?, ?, ?)",
                (product_id, version, json.dumps(DEFAULT_MOLD), now),
            )
        conn.commit()
    finally:
        conn.close()
    return path


class FakeRuntime:
    def __init__(self, *, supports: bool = True) -> None:
        self.supports = supports
        self.checked: list[str] = []

    def supports_product(self, product_id: str) -> bool:
        self.checked.append(product_id)
        return self.supports

    def handle_delivery(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"status": "handled", "summary": "Fake generic runtime handled delivery."}


def ready_probe(
    state: Any, product_id: str, context: Any, environ: Any, **kwargs: Any
) -> dict[str, Any]:
    return {"ready": True, "code": "ready", "reason": "fake gateway ready"}


def unready_probe(
    state: Any, product_id: str, context: Any, environ: Any, **kwargs: Any
) -> dict[str, Any]:
    return {"ready": False, "code": "timeout", "reason": "model gateway request timed out"}


def test_select_product_runtime_routes_halden_like_product_to_halden(tmp_path):
    db_path = make_db(tmp_path, client_name="Halden Trail", request_text="Build a refund desk")
    halden = FakeRuntime()
    generic = FakeRuntime()
    selected = select_product_runtime(
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        environ=GATEWAY_ENV,
    )
    assert selected is halden
    assert generic.checked == []


def test_select_product_runtime_routes_configured_generic_product_to_generic(tmp_path):
    db_path = make_db(tmp_path, client_name="Acme Returns", request_text="Handle customer returns")
    halden = FakeRuntime()
    generic = FakeRuntime()
    selected = select_product_runtime(
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        environ=GATEWAY_ENV,
        readiness_probe=ready_probe,
    )
    assert selected is generic
    assert generic.checked == ["prod-1"]


def test_select_product_runtime_uses_model_gateway_row(tmp_path):
    db_path = make_db(
        tmp_path,
        model_gateway={"base_url": "https://gateway.example.test/v1", "model": "test-model"},
    )
    halden = FakeRuntime()
    generic = FakeRuntime()
    selected = select_product_runtime(
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        environ={},
        readiness_probe=ready_probe,
    )
    assert selected is generic


def test_select_product_runtime_blocks_without_gateway_not_halden(tmp_path):
    db_path = make_db(tmp_path)
    halden = FakeRuntime()
    generic = FakeRuntime()
    selected = select_product_runtime(
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        environ={},
    )
    assert selected is not halden
    assert selected is not generic
    assert selected.code == "not_configured"
    response = selected.handle_delivery({"product_id": "prod-1"})
    assert response["status"] == "deferred"
    assert "not ready" in response["summary"].lower()
    assert "no unsafe action" in response["summary"].lower()


def test_select_product_runtime_blocks_unready_gateway_not_halden(tmp_path):
    db_path = make_db(tmp_path)
    halden = FakeRuntime()
    generic = FakeRuntime()
    selected = select_product_runtime(
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        environ=GATEWAY_ENV,
        readiness_probe=unready_probe,
    )
    assert selected is not halden
    assert selected is not generic
    assert selected.code == "timeout"
    response = selected.handle_delivery({"product_id": "prod-1"})
    assert response["status"] == "deferred"
    assert "timed out" in response["summary"]
    assert generic.checked == ["prod-1"]


def test_select_product_runtime_blocks_without_mold_not_halden(tmp_path):
    db_path = make_db(tmp_path, with_mold=False)
    halden = FakeRuntime()
    generic = FakeRuntime(supports=False)
    selected = select_product_runtime(
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        environ=GATEWAY_ENV,
        readiness_probe=ready_probe,
    )
    assert selected is not halden
    assert selected.code == "mold_unavailable"
    assert "no saved mold" in selected.summary.lower()


def test_select_product_runtime_respects_supports_product(tmp_path):
    db_path = make_db(tmp_path, with_mold=False)
    halden = FakeRuntime()
    generic = FakeRuntime(supports=False)
    selected = select_product_runtime(
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        environ=GATEWAY_ENV,
        readiness_probe=ready_probe,
    )
    assert selected is not halden
    assert selected.code == "mold_unavailable"
    assert generic.checked == ["prod-1"]


async def test_dispatch_readiness_probe_uses_real_gateway_response(tmp_path, monkeypatch):
    from harness.runtime.model_gateway import clear_readiness_cache
    from harness.sim.fake_model_gateway import FakeGatewayProcess

    clear_readiness_cache()
    db_path = make_db(tmp_path)
    halden = FakeRuntime()
    generic = FakeRuntime()
    async with FakeGatewayProcess() as fake_gateway:
        db = sqlite3.connect(db_path)
        try:
            db.execute(
                "UPDATE orders SET model_gateway_json = ? WHERE product_id = 'prod-1'",
                (json.dumps(fake_gateway.order_model_gateway()),),
            )
            db.commit()
        finally:
            db.close()
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", fake_gateway.model)
        selected = select_product_runtime(
            halden_runtime=halden,
            generic_runtime=generic,
            db_path=db_path,
            product_id="prod-1",
            environ={},
        )
        assert selected is generic
        state = fake_gateway.read_state()
        assert state["call_count"] == 1
        cached = select_product_runtime(
            halden_runtime=halden,
            generic_runtime=generic,
            db_path=db_path,
            product_id="prod-1",
            environ={},
        )
        assert cached is generic
        assert fake_gateway.read_state()["call_count"] == 1
    clear_readiness_cache()


def test_model_gateway_readiness_probe_rejects_empty_and_error_responses():
    from harness.runtime.model_gateway import ModelGateway

    empty_gateway = ModelGateway(
        {"openai_base_url": "https://gateway.example.test"},
        environ={},
        transport=lambda url, headers, payload, timeout: {
            "choices": [{"message": {"content": "   "}}]
        },
    )
    empty = empty_gateway.probe_readiness()
    assert empty["ready"] is False
    assert empty["code"] == "empty_response"

    def failing_transport(url, headers, payload, timeout):
        raise TimeoutError("timed out")

    failing_gateway = ModelGateway(
        {"openai_base_url": "https://gateway.example.test"},
        environ={},
        transport=failing_transport,
    )
    failed = failing_gateway.probe_readiness()
    assert failed["ready"] is False
    assert failed["code"] == "timeout"
    assert "timed out" in failed["reason"]

    live_gateway = ModelGateway(
        {"openai_base_url": "https://gateway.example.test"},
        environ={},
        transport=lambda url, headers, payload, timeout: {
            "choices": [{"message": {"content": "FORGE_READY"}}]
        },
    )
    ready = live_gateway.probe_readiness()
    assert ready["ready"] is True
    assert ready["code"] == "ready"
    assert ready["marker"] is True


def test_select_product_runtime_missing_context_blocks_not_halden(tmp_path):
    db_path = make_db(tmp_path)
    halden = FakeRuntime()
    generic = FakeRuntime()
    selected = select_product_runtime(
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=db_path,
        product_id="missing-product",
        environ=GATEWAY_ENV,
    )
    assert selected is not halden
    assert selected is not generic
    assert selected.code == "context_unavailable"
    assert selected.handle_delivery({})["status"] == "deferred"


def test_select_product_runtime_never_raises(tmp_path, monkeypatch):
    db_path = make_db(tmp_path)
    halden = FakeRuntime()
    generic = FakeRuntime()

    def broken_state(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatch, "AppState", broken_state)
    selected = select_product_runtime(
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        environ=GATEWAY_ENV,
    )
    assert selected is not halden
    assert selected is not generic
    assert selected.code == "context_unavailable"

    selected_without_halden = select_product_runtime(
        halden_runtime=None,
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        environ=GATEWAY_ENV,
    )
    assert selected_without_halden is not generic
    assert selected_without_halden.code == "context_unavailable"


def test_select_webhook_handler_routes_by_product_context(tmp_path):
    halden_db = make_db(tmp_path / "halden", client_name="Halden Trail", request_text="Build a refund desk")
    generic_db = make_db(tmp_path / "generic", product_id="generic-product")
    assert select_webhook_handler(db_path=halden_db, product_id="prod-1") == "halden"
    assert select_webhook_handler(db_path=generic_db, product_id="generic-product") == "generic"
    assert select_webhook_handler(db_path=generic_db, product_id="missing-product") == "blocked"


def test_select_webhook_handler_without_mold_or_gateway_routes_generic(tmp_path):
    db_path = make_db(tmp_path, with_mold=False)
    assert select_webhook_handler(db_path=db_path, product_id="prod-1") == "generic"


def test_select_webhook_handler_never_raises(tmp_path, monkeypatch):
    db_path = make_db(tmp_path)

    def broken_state(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatch, "AppState", broken_state)
    assert select_webhook_handler(db_path=db_path, product_id="prod-1") == "blocked"


def test_placeholder_select_runtime_uses_dispatch_and_legacy_fallback(tmp_path, monkeypatch):
    db_path = make_db(
        tmp_path,
        model_gateway={"base_url": "https://gateway.example.test/v1", "model": "test-model"},
    )
    monkeypatch.setattr(dispatch, "_probe_gateway_readiness", ready_probe)
    halden = FakeRuntime()
    generic = FakeRuntime()
    server = types.SimpleNamespace(
        product_id="prod-1",
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=str(db_path),
        runtime=None,
    )
    assert placeholder_app._select_runtime(server, {"product_id": "prod-1"}) is generic
    assert placeholder_app._select_runtime(server, {}) is generic

    legacy = FakeRuntime()
    legacy_server = types.SimpleNamespace(runtime=legacy, product_id="prod-1")
    assert placeholder_app._select_runtime(legacy_server, {"product_id": "prod-1"}) is legacy


def test_public_hook_route_selects_generic_handler(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work"))
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", SECRET)
    monkeypatch.setenv("WORKER_POLL_SECONDS", "0.05")
    monkeypatch.delenv("HARNESS_PUBLIC_URL", raising=False)
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    for name in (
        "SIMHOURS_GIT_REMOTE",
        "SIMHOURS_GIT_TOKEN",
        "SIMHOURS_GIT_AUTO_CREATE",
        "HARNESS_REPO_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    settings.ensure_dirs()
    make_db(
        settings.db_path.parent,
        product_id="generic-product",
        client_name="Acme Returns",
        request_text="Handle customer returns",
    )
    captured: dict[str, Any] = {}
    module = types.ModuleType("harness.runtime.generic_handler")

    def handle_inbound_webhook_generic(product_id, raw_body, headers, *, db_path=None):
        captured["product_id"] = product_id
        captured["raw_body"] = raw_body
        captured["headers"] = headers
        captured["db_path"] = db_path
        return 202, {"accepted": True, "product_id": product_id, "generic": True}

    setattr(module, "handle_inbound_webhook_generic", handle_inbound_webhook_generic)
    monkeypatch.setitem(sys.modules, "harness.runtime.generic_handler", module)
    app = create_app(settings)
    raw_body = b'{"type":"approval.decided","data":{"decision":"approved"}}'
    with TestClient(app) as client:
        response = client.post(
            "/hooks/generic-product",
            content=raw_body,
            headers={
                "webhook-id": "msg_generic_1",
                "content-type": "application/json",
            },
        )
        assert response.status_code == 202
        assert response.json() == {
            "accepted": True,
            "product_id": "generic-product",
            "generic": True,
        }
        assert captured["product_id"] == "generic-product"
        assert captured["raw_body"] == raw_body
        assert captured["db_path"] == str(settings.db_path)


def test_select_product_runtime_deterministic_product_skips_unready_gateway(tmp_path):
    db_path = make_db(tmp_path)

    class DeterministicRuntime(FakeRuntime):
        def supports_deterministic_product(self, product_id):
            return product_id == "prod-1"

    generic = DeterministicRuntime()

    def failing_probe(*_args, **_kwargs):
        raise RuntimeError("gateway probe should not run")

    selected = select_product_runtime(
        halden_runtime=FakeRuntime(),
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        environ={},
        readiness_probe=failing_probe,
    )
    assert selected is generic
