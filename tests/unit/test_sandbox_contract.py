from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from harness import main as harness_main
from harness.app import create_app
from harness.builders import git_remote
from harness.builders.git_remote import push_product_repo, resolve_remote_target
from harness.builders.placeholder import PlaceholderBuilder
from harness.config import Settings
from harness.deployment.manager import DeploymentManager
from harness.redaction import clear_secrets, redact_text
from harness.runtime.app_state import AppState
from harness.runtime.dispatch import select_product_runtime
from harness.runtime.generic_handler import GenericRuntime
from harness.runtime.model_gateway import ModelGateway
from harness.storage.database import Database, SCHEMA

SECRET = "whsec_dGVzdC1zZWNyZXQ="

CLEARED_ENV_KEYS = (
    "PORT",
    "HOST",
    "HARNESS_PUBLIC_URL",
    "PUBLIC_URL",
    "HARNESS_REPO_URL",
    "HARNESS_MODELS",
    "SIMHOURS_MODEL_OPENAI_BASE_URL",
    "SIMHOURS_MODEL_ANTHROPIC_BASE_URL",
    "SIMHOURS_MODEL_BASE_URL",
    "SIMHOURS_MODEL_API_KEY",
    "SIMHOURS_BUDGET_USD",
    "SIMHOURS_MODEL",
    "SIMHOURS_MODEL_NAME",
    "SIMHOURS_GIT_REMOTE",
    "SIMHOURS_GIT_TOKEN",
    "SIMHOURS_GIT_AUTO_CREATE",
    "SIMHOURS_REGISTRATION_SECRET",
    "SIMHOURS_SIGNING_SECRET",
    "signing_secret",
    "registration_secret",
)


@pytest.fixture(autouse=True)
def _clean_redaction():
    clear_secrets()
    yield
    clear_secrets()


def _sandbox_settings(monkeypatch, tmp_path, **values):
    for key in CLEARED_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    env = {
        "SIMHOURS_REGISTRATION_SECRET": SECRET,
        "SIMHOURS_WORKDIR": str(tmp_path / "work"),
    }
    env.update(values)
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    return Settings(_env_file=None)


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _make_product_repo(tmp_path):
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test Builder")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD").strip()


def _make_product_db(
    root,
    *,
    product_id="prod-1",
    version="1.0.0",
    run_id="run-1",
    order_id="order-1",
    client_name="Acme Returns",
    request_text="Handle customer returns",
    with_mold=True,
    model_gateway=None,
):
    root.mkdir(parents=True, exist_ok=True)
    path = root / "harness.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        now = datetime.now(timezone.utc).isoformat()
        world = {
            "mcp_url": "https://world.example.test/mcp",
            "app_token": "app-token-for-tests",
            "webhook_secret": "whsec_dGVzdC13ZWJob29rLXNlY3JldA==",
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
                (
                    product_id,
                    version,
                    json.dumps(
                        {
                            "client_name": client_name,
                            "version": version,
                            "rules": [{"id": "R1", "statement": "Verify the order."}],
                        }
                    ),
                    now,
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return path


def test_settings_reads_sandbox_env_and_workdir_paths(tmp_path, monkeypatch):
    model_key = "sk-sandbox-model-secret-123"
    git_token = "sandbox-git-secret-token-456"
    settings = _sandbox_settings(
        monkeypatch,
        tmp_path,
        PORT="9123",
        HOST="0.0.0.0",
        HARNESS_PUBLIC_URL="https://sandbox.example.test",
        SIMHOURS_MODEL_OPENAI_BASE_URL="https://models.example.test/openai/v1",
        SIMHOURS_MODEL_ANTHROPIC_BASE_URL="https://models.example.test/anthropic/v1",
        SIMHOURS_MODEL_API_KEY=model_key,
        SIMHOURS_BUDGET_USD="12.5",
        SIMHOURS_GIT_REMOTE="file:///tmp/sandbox-remotes",
        SIMHOURS_GIT_TOKEN=git_token,
        SIMHOURS_GIT_AUTO_CREATE="false",
    )
    settings.ensure_dirs()
    data_dir = (tmp_path / "work").resolve()
    assert settings.port == 9123
    assert settings.host == "0.0.0.0"
    assert settings.data_dir == data_dir
    assert settings.db_path == data_dir / "harness.db"
    for path in (
        settings.ledger_dir,
        settings.conversations_dir,
        settings.deliveries_dir,
        settings.reports_dir,
        settings.logs_dir,
        settings.products_dir,
    ):
        assert path.parent == data_dir
        assert path.is_dir()
    assert settings.model_openai_base_url == "https://models.example.test/openai/v1"
    assert settings.model_anthropic_base_url == "https://models.example.test/anthropic/v1"
    assert settings.model_api_key.get_secret_value() == model_key
    assert settings.model_budget_usd == 12.5
    assert settings.git_remote == "file:///tmp/sandbox-remotes"
    assert settings.git_token.get_secret_value() == git_token
    assert settings.git_auto_create is False
    assert model_key not in repr(settings)
    assert git_token not in repr(settings)


def test_cli_serves_front_door_on_port_env(tmp_path, monkeypatch):
    _sandbox_settings(monkeypatch, tmp_path, PORT="9087", HOST="0.0.0.0")
    captured = {}

    def fake_create_app(settings):
        captured["settings"] = settings
        return object()

    def fake_run(app, **kwargs):
        captured["app"] = app
        captured["kwargs"] = kwargs

    monkeypatch.setattr(harness_main, "create_app", fake_create_app)
    monkeypatch.setattr(harness_main.uvicorn, "run", fake_run)
    harness_main.cli([])
    assert captured["settings"].port == 9087
    assert captured["kwargs"]["host"] == "0.0.0.0"
    assert captured["kwargs"]["port"] == 9087


def test_app_serves_health_and_mcp_route_requires_auth(tmp_path, monkeypatch):
    settings = _sandbox_settings(monkeypatch, tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        mcp = client.post("/mcp", content=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}')
        assert mcp.status_code == 401
        root = client.post("/", content=b"{}")
        assert root.status_code == 401


def test_spawn_inherits_sandbox_model_and_git_env(tmp_path, monkeypatch):
    settings = _sandbox_settings(
        monkeypatch,
        tmp_path,
        PORT="9201",
        SIMHOURS_MODEL_OPENAI_BASE_URL="https://models.example.test/openai/v1",
        SIMHOURS_MODEL_ANTHROPIC_BASE_URL="https://models.example.test/anthropic/v1",
        SIMHOURS_MODEL_API_KEY="sk-spawn-secret",
        SIMHOURS_BUDGET_USD="7.25",
        SIMHOURS_GIT_REMOTE="https://git.example.test/org/{product_id}.git",
        SIMHOURS_GIT_TOKEN="git-spawn-secret",
    )
    settings.ensure_dirs()
    db = Database(settings.db_path)
    manager = DeploymentManager(settings, db)
    captured = {}

    class DummyProc:
        pid = 4242

        def poll(self):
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
    assert env["SIMHOURS_MODEL_OPENAI_BASE_URL"] == "https://models.example.test/openai/v1"
    assert env["SIMHOURS_MODEL_ANTHROPIC_BASE_URL"] == "https://models.example.test/anthropic/v1"
    assert env["SIMHOURS_MODEL_API_KEY"] == "sk-spawn-secret"
    assert env["SIMHOURS_BUDGET_USD"] == "7.25"
    assert env["SIMHOURS_GIT_REMOTE"] == "https://git.example.test/org/{product_id}.git"
    assert "SIMHOURS_GIT_TOKEN" not in env
    assert "SIMHOURS_REGISTRATION_SECRET" not in env
    assert env["SIMHOURS_WORKDIR"] == str(tmp_path / "work")
    assert env["HARNESS_DB_PATH"] == str(settings.db_path)
    assert env["HARNESS_WORKDIR"] == str(settings.data_dir)
    assert env["HARNESS_PRODUCT_ID"] == "prod-1"
    assert captured["command"][-1] == "harness.placeholder_app"
    manager._procs.clear()


def test_model_gateway_uses_sandbox_env_when_order_config_absent():
    seen = {}

    def transport(url, headers, payload, timeout):
        seen["url"] = url
        seen["headers"] = headers
        return {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "cost_usd": 0.01},
        }

    gateway = ModelGateway(
        None,
        environ={
            "SIMHOURS_MODEL_OPENAI_BASE_URL": "https://models.example.test/openai/v1",
            "SIMHOURS_MODEL_ANTHROPIC_BASE_URL": "https://models.example.test/anthropic/v1",
            "SIMHOURS_MODEL_API_KEY": "sk-sandbox-model-secret",
            "SIMHOURS_BUDGET_USD": "2.5",
        },
        transport=transport,
    )
    assert gateway.configured
    assert gateway.provider == "openai"
    assert gateway.budget_usd == 2.5
    result = gateway.complete([{"role": "user", "content": "hi"}])
    assert seen["url"] == "https://models.example.test/openai/v1/chat/completions"
    assert seen["headers"]["Authorization"] == "Bearer sk-sandbox-model-secret"
    assert result.cost_usd == 0.01
    assert "sk-sandbox-model-secret" not in redact_text("key sk-sandbox-model-secret")

    anthropic_seen = {}

    def anthropic_transport(url, headers, payload, timeout):
        anthropic_seen["url"] = url
        anthropic_seen["headers"] = headers
        return {"content": [{"type": "text", "text": "ok"}]}

    anthropic = ModelGateway(
        None,
        environ={
            "SIMHOURS_MODEL_ANTHROPIC_BASE_URL": "https://models.example.test/anthropic/v1",
            "SIMHOURS_MODEL_API_KEY": "sk-anthropic-key",
        },
        transport=anthropic_transport,
    )
    assert anthropic.configured
    assert anthropic.provider == "anthropic"
    anthropic.complete([{"role": "user", "content": "hi"}])
    assert anthropic_seen["url"] == "https://models.example.test/anthropic/v1/messages"
    assert anthropic_seen["headers"]["x-api-key"] == "sk-anthropic-key"


def test_order_gateway_url_takes_precedence_over_sandbox_env():
    seen = {}

    def transport(url, headers, payload, timeout):
        seen["url"] = url
        seen["headers"] = headers
        return {"content": [{"type": "text", "text": "ok"}]}

    env = {
        "SIMHOURS_MODEL_OPENAI_BASE_URL": "https://env.example.test/openai/v1",
        "SIMHOURS_MODEL_ANTHROPIC_BASE_URL": "https://env.example.test/anthropic/v1",
        "SIMHOURS_MODEL_API_KEY": "env-key",
    }
    gateway = ModelGateway(
        {
            "anthropic_base_url": "https://order.example.test/v1",
            "api_key": "order-key",
            "model": "claude-order",
        },
        environ=env,
        transport=transport,
    )
    assert gateway.provider == "anthropic"
    result = gateway.complete([{"role": "user", "content": "hi"}])
    assert seen["url"] == "https://order.example.test/v1/messages"
    assert seen["headers"]["x-api-key"] == "order-key"
    assert result.model == "claude-order"

    gateway2 = ModelGateway(
        {"provider": "anthropic", "base_url": "https://order2.example.test/v1"},
        environ=env,
        transport=transport,
    )
    assert gateway2.provider == "anthropic"
    gateway2.complete([{"role": "user", "content": "hi"}])
    assert seen["url"] == "https://order2.example.test/v1/messages"


def test_env_model_gateway_selected_in_product_and_main_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", "https://models.example.test/v1")
    monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "sk-runtime-secret")
    monkeypatch.setenv("SIMHOURS_BUDGET_USD", "3.0")
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work"))
    db_path = _make_product_db(tmp_path / "db")

    class FakeRuntime:
        def supports_product(self, product_id):
            return True

    halden = FakeRuntime()
    generic = FakeRuntime()
    selected = select_product_runtime(
        halden_runtime=halden,
        generic_runtime=generic,
        db_path=db_path,
        product_id="prod-1",
        readiness_probe=lambda state, product_id, context, environ, **kwargs: {
            "ready": True,
            "code": "ready",
            "reason": "test probe ready",
        },
    )
    assert selected is generic

    state = AppState(db_path)
    runtime = GenericRuntime(
        product_id="prod-1",
        db_path=db_path,
        enable_background_retry=False,
    )
    gateway = runtime._get_gateway(state)
    assert gateway is not None
    assert gateway.configured
    assert gateway.provider == "openai"
    assert gateway.budget_usd == 3.0
    assert gateway._url == "https://models.example.test/v1/chat/completions"


async def test_builder_pushes_every_release_to_file_remote_from_env(tmp_path, monkeypatch):
    remote_root = tmp_path / "sandbox-remotes"
    settings = _sandbox_settings(
        monkeypatch,
        tmp_path,
        SIMHOURS_GIT_REMOTE=f"file://{remote_root}",
        HARNESS_REPO_URL="https://github.com/example/harness",
    )
    settings.ensure_dirs()

    def fail_api(*args, **kwargs):
        raise AssertionError("GitHub API must not be called for non-GitHub or tokenless remotes")

    monkeypatch.setattr(git_remote, "_github_api_request", fail_api)
    db = Database(settings.db_path)
    await db.initialize()
    try:
        builder = PlaceholderBuilder(settings, db)
        release_v1 = await builder.build(
            {
                "order_id": "order-1",
                "run_id": "run-1",
                "product_id": "refund-desk",
                "kind": "new_product",
                "client_name": "Acme Returns",
                "request_text": "Build a refund desk",
            },
            None,
        )
        release_v2 = await builder.build(
            {
                "order_id": "order-2",
                "run_id": "run-2",
                "product_id": "refund-desk",
                "kind": "change",
                "client_name": "Acme Returns",
                "request_text": "Change the refund policy",
            },
            release_v1,
        )
        bare = remote_root / "refund-desk.git"
        assert _git(bare, "rev-parse", "--is-bare-repository").strip() == "true"
        assert _git(bare, "rev-parse", "refs/heads/main").strip() == release_v2["commit_sha"]
        ancestor = subprocess.run(
            [
                "git",
                "-C",
                str(bare),
                "merge-base",
                "--is-ancestor",
                release_v1["commit_sha"],
                release_v2["commit_sha"],
            ],
            capture_output=True,
            check=False,
        )
        assert ancestor.returncode == 0
        assert release_v1["repo_url"] == "https://github.com/example/harness"
        assert release_v2["repo_url"] == "https://github.com/example/harness"
        assert (settings.products_dir / "refund-desk" / ".git").is_dir()
        assert settings.db_path.is_file()
    finally:
        await db.close()


def test_local_bare_repo_path_without_git_suffix_is_used_verbatim(tmp_path):
    repo, sha = _make_product_repo(tmp_path)
    bare = tmp_path / "sandbox-bare-repo"
    _git(tmp_path, "init", "--bare", "-q", str(bare))
    resolved = resolve_remote_target(str(bare), "refund-desk")
    assert resolved.kind == "local"
    assert resolved.local_path == bare
    public = push_product_repo(
        repo,
        "refund-desk",
        f"file://{bare}",
        fallback_repo_url="https://github.com/example/harness",
    )
    assert public == "https://github.com/example/harness"
    assert _git(bare, "rev-parse", "refs/heads/main").strip() == sha


def test_https_remote_uses_token_without_github_auto_create(tmp_path, monkeypatch):
    token = "sandbox-git-token-secret-789"
    pushed = []

    def fail_api(*args, **kwargs):
        raise AssertionError("GitHub API must not be called for non-GitHub remotes")

    def fake_push(repo_path, push_target, display, *, secrets):
        pushed.append(
            {
                "repo_path": repo_path,
                "push_target": push_target,
                "display": display,
                "secrets": list(secrets),
            }
        )

    monkeypatch.setattr(git_remote, "_github_api_request", fail_api)
    monkeypatch.setattr(git_remote, "_push_git", fake_push)
    public = push_product_repo(
        tmp_path / "unused",
        "refund-desk",
        "https://git.sandbox.test/org/{product_id}.git",
        token=token,
        auto_create=True,
        fallback_repo_url="https://github.com/example/harness",
    )
    assert public == "https://git.sandbox.test/org/refund-desk"
    assert len(pushed) == 1
    assert pushed[0]["push_target"] == (
        f"https://x-access-token:{token}@git.sandbox.test/org/refund-desk.git"
    )
    assert pushed[0]["display"] == "https://git.sandbox.test/org/refund-desk"
    assert token not in public
    assert token not in pushed[0]["display"]
    assert token not in redact_text(f"token {token}")

    pushed.clear()
    public2 = push_product_repo(
        tmp_path / "unused2",
        "refund-desk",
        "https://git.sandbox.test/org/{product_id}.git",
        token=None,
        auto_create=True,
        fallback_repo_url="https://github.com/example/harness",
    )
    assert public2 == "https://git.sandbox.test/org/refund-desk"
    assert pushed[0]["push_target"] == "https://git.sandbox.test/org/refund-desk.git"
    assert pushed[0]["display"] == "https://git.sandbox.test/org/refund-desk"


def test_dockerfile_serves_front_door_on_port_with_workdir():
    dockerfile = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "SIMHOURS_WORKDIR=/work" in dockerfile
    assert "COPY pyproject.toml README.md ./" in dockerfile
    assert "COPY src ./src" in dockerfile
    assert 'CMD ["python", "-m", "harness.main"]' in dockerfile
