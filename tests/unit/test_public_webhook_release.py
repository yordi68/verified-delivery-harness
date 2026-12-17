from __future__ import annotations

import sys
import types
from typing import Any

import pytest
from starlette.testclient import TestClient

from harness.app import create_app
from harness.builders.placeholder import PlaceholderBuilder
from harness.config import Settings
from harness.deployment.manager import DeploymentManager
from harness.storage.database import Database

SECRET = "whsec_dGVzdC1zZWNyZXQ="


@pytest.fixture
def settings(tmp_path, monkeypatch):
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
    loaded = Settings(_env_file=None)
    loaded.ensure_dirs()
    return loaded


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.initialize()
    yield database
    await database.close()


def _base_order(**overrides: Any) -> dict[str, Any]:
    order = {
        "order_id": "order-1",
        "run_id": "run-1",
        "product_id": "refund-desk",
        "kind": "new_product",
        "client_name": "Halden Trail",
        "request_text": "Build a refund desk",
    }
    order.update(overrides)
    return order


def test_public_url_defaults_and_env_aliases(monkeypatch):
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", SECRET)
    for name in ("HARNESS_PUBLIC_URL", "PUBLIC_URL"):
        monkeypatch.delenv(name, raising=False)
    default = Settings(_env_file=None)
    assert default.public_url == "https://forge.yautomations.com"
    assert default.webhook_url_for("prod-1") == "https://forge.yautomations.com/hooks/prod-1"

    monkeypatch.setenv("PUBLIC_URL", "https://hooks.example.test/")
    assert Settings(_env_file=None).webhook_url_for("prod-1") == (
        "https://hooks.example.test/hooks/prod-1"
    )

    monkeypatch.setenv("HARNESS_PUBLIC_URL", "https://override.example.test")
    assert Settings(_env_file=None).webhook_url_for("prod-1") == (
        "https://override.example.test/hooks/prod-1"
    )


async def test_release_to_public_dict_sanitizes_and_adds_webhook(
    settings: Settings, db: Database
):
    manager = DeploymentManager(settings, db)
    invalid = {
        "product_id": "refund-desk",
        "version": "1.0.0",
        "repo_url": "file:///work/products/refund-desk",
        "commit_sha": "a" * 40,
        "notes": "n" * 2200,
    }
    public = manager.release_to_public_dict(invalid)
    assert public["product_id"] == "refund-desk"
    assert public["version"] == "1.0.0"
    assert public["commit_sha"] == "a" * 40
    assert "repo_url" not in public
    assert public["webhook_url"] == "https://forge.yautomations.com/hooks/refund-desk"
    assert len(public["notes"]) == 1800
    assert set(public) <= {
        "product_id",
        "version",
        "repo_url",
        "commit_sha",
        "image_digest",
        "webhook_url",
        "endpoints",
        "notes",
    }
    assert all(value is not None for value in public.values())

    valid = {
        "product_id": "refund-desk",
        "version": "2.0.0",
        "repo_url": "https://github.com/example/refund-desk",
        "commit_sha": "B" * 40,
        "image_digest": "sha256:" + "c" * 64,
        "notes": "release",
    }
    public_valid = manager.release_to_public_dict(valid)
    assert public_valid["repo_url"] == "https://github.com/example/refund-desk"
    assert public_valid["commit_sha"] == "b" * 40
    assert public_valid["image_digest"] == "sha256:" + "c" * 64
    assert public_valid["webhook_url"].startswith("https://")
    assert public_valid["notes"] == "release"

    # Calling the old static-style shape with an explicit public_url still works.
    public_custom = manager.release_to_public_dict(valid, public_url="https://other.test/")
    assert public_custom["webhook_url"] == "https://other.test/hooks/refund-desk"
    no_webhook = manager.release_to_public_dict(valid, public_url="")
    assert "webhook_url" not in no_webhook


async def test_builder_uses_valid_https_repo_url_not_file_path(
    settings: Settings, db: Database
):
    builder = PlaceholderBuilder(settings, db)
    release = await builder.build(_base_order(), None)
    assert release["repo_url"]
    assert release["repo_url"].startswith("https://")
    assert not release["repo_url"].startswith("file://")

    manager = DeploymentManager(settings, db)
    public = manager.release_to_public_dict(release)
    assert public["repo_url"] == release["repo_url"]
    assert public["webhook_url"].endswith("/hooks/refund-desk")


async def test_spawn_passes_db_path_and_workdir_env(
    settings: Settings, db: Database, monkeypatch
):
    manager = DeploymentManager(settings, db)
    captured: dict[str, Any] = {}

    class DummyProc:
        pid = 4242

        def poll(self) -> None:
            return None

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs["env"]
        return DummyProc()

    monkeypatch.setattr("harness.deployment.manager.subprocess.Popen", fake_popen)
    release = {
        "id": 99,
        "product_id": "prod-1",
        "version": "1.0.0",
        "run_id": "run-1",
        "order_id": "order-1",
    }
    manager._spawn(release, 12345)
    env = captured["env"]
    assert env["HARNESS_DB_PATH"] == str(settings.db_path)
    assert env["HARNESS_WORKDIR"] == str(settings.data_dir)
    assert env["HARNESS_PRODUCT_ID"] == "prod-1"
    assert env["HARNESS_VERSION"] == "1.0.0"
    assert env["HARNESS_PRODUCT_PORT"] == "12345"
    manager._procs.clear()


def test_public_hook_route_bypasses_front_door_auth_and_delegates(
    settings: Settings, monkeypatch
):
    captured: dict[str, Any] = {}
    module = types.ModuleType("harness.runtime.delivery_handler")

    def handle_inbound_webhook(product_id, raw_body, headers, *, db_path=None):
        captured["product_id"] = product_id
        captured["raw_body"] = raw_body
        captured["headers"] = headers
        captured["db_path"] = db_path
        return 201, {"accepted": True, "product_id": product_id}

    module.handle_inbound_webhook = handle_inbound_webhook  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "harness.runtime.delivery_handler", module)
    monkeypatch.setattr("harness.app.select_webhook_handler", lambda **_: "halden")

    app = create_app(settings)
    raw_body = b'{"type":"approval.decided","data":{"decision":"approved"}}'
    with TestClient(app) as client:
        response = client.post(
            "/hooks/prod-1",
            content=raw_body,
            headers={
                "webhook-id": "msg_world_1",
                "x-world-signature": "v1,not-front-door",
                "content-type": "application/json",
            },
        )
        assert response.status_code == 201
        assert response.json() == {"accepted": True, "product_id": "prod-1"}
        assert captured["product_id"] == "prod-1"
        assert captured["raw_body"] == raw_body
        headers_lower = {str(key).lower(): value for key, value in captured["headers"].items()}
        assert headers_lower["webhook-id"] == "msg_world_1"
        assert headers_lower["x-world-signature"] == "v1,not-front-door"
        assert captured["db_path"] == str(settings.db_path)

        # The MCP front door still requires the registration secret signature.
        protected = client.post("/mcp", content=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}')
        assert protected.status_code == 401
        assert protected.json()["error"] == "missing_webhook_id"


def test_public_hook_route_returns_500_when_handler_fails(settings: Settings, monkeypatch):
    module = types.ModuleType("harness.runtime.delivery_handler")

    def broken(*_args, **_kwargs):
        raise RuntimeError("handler failed")

    module.handle_inbound_webhook = broken  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "harness.runtime.delivery_handler", module)
    monkeypatch.setattr("harness.app.select_webhook_handler", lambda **_: "halden")

    app = create_app(settings)
    with TestClient(app) as client:
        response = client.post("/hooks/prod-1", content=b"{}")
        assert response.status_code == 500
        assert "handler failed" not in response.text
