from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness.builders.placeholder import PlaceholderBuilder
from harness.config import Settings
from harness.deployment.manager import DeploymentManager
from harness.storage.database import Database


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
    for name in (
        "SIMHOURS_GIT_REMOTE",
        "SIMHOURS_GIT_TOKEN",
        "SIMHOURS_GIT_AUTO_CREATE",
        "HARNESS_REPO_URL",
        "HARNESS_MODELS",
        "SIMHOURS_MODEL_OPENAI_BASE_URL",
        "SIMHOURS_MODEL_ANTHROPIC_BASE_URL",
        "SIMHOURS_MODEL_API_KEY",
        "SIMHOURS_BUDGET_USD",
    ):
        monkeypatch.delenv(name, raising=False)
    loaded = Settings(_env_file=None)
    loaded.ensure_dirs()
    return loaded


def _order(**overrides):
    order = {
        "order_id": "order-1",
        "run_id": "run-1",
        "product_id": "refund-desk",
        "kind": "new_product",
        "client_name": "Harbor Clinic",
        "request_text": "Build an appointment desk",
    }
    order.update(overrides)
    return order


def _mold(version: str, *, fee_cents: int = 2500) -> dict:
    return {
        "client_name": "Harbor Clinic",
        "product_id": "refund-desk",
        "version": version,
        "rules": [
            {
                "id": "G2",
                "name": "Approval routing",
                "category": "approvals",
                "statement": "Appointments more than 14 days ahead need coordinator approval in #scheduling-approvals (G2).",
                "structured_facts": {"days": [14]},
                "source": {"conversation_id": 1, "event": "world_ask"},
                "is_default": False,
                "reason": "Stated in conversation 1",
            },
            {
                "id": "G6",
                "name": "Fee calculation",
                "category": "financial_rules",
                "statement": f"A cancellation less than 24 hours before the slot start is charged a ${fee_cents / 100:.2f} late fee (G6).",
                "structured_facts": {"amounts_cents": [fee_cents]},
                "source": {"conversation_id": 1, "event": "world_ask"},
                "is_default": False,
                "reason": "Stated in conversation 1",
            },
        ],
    }


async def _build_v1_v2(db: Database, settings: Settings):
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=_mold("1.0.0"))
    builder = PlaceholderBuilder(settings, db)
    release_v1 = await builder.build(_order(), None)
    await db.create_product("refund-desk", "run-1", "order-1", "Harbor Clinic")
    await db.save_mold(
        product_id="refund-desk",
        version="2.0.0",
        content=_mold("2.0.0", fee_cents=1200),
    )
    release_v2 = await builder.build(
        _order(order_id="order-2", run_id="run-2", kind="change"),
        release_v1,
    )
    stored_v1 = await db.get_release(release_v1["id"])
    stored_v2 = await db.get_release(release_v2["id"])
    assert stored_v1 is not None and stored_v2 is not None
    return stored_v1, stored_v2


async def test_release_checkout_is_materialized_per_immutable_commit(db: Database, settings: Settings):
    release_v1, release_v2 = await _build_v1_v2(db, settings)
    manager = DeploymentManager(settings, db)
    checkout_v1 = manager._materialize_release(release_v1)
    checkout_v2 = manager._materialize_release(release_v2)
    assert checkout_v1 is not None and checkout_v2 is not None
    expected_v1 = (
        settings.data_dir
        / "releases"
        / "refund-desk"
        / f"v1.0.0-{release_v1['commit_sha']}"
    )
    expected_v2 = (
        settings.data_dir
        / "releases"
        / "refund-desk"
        / f"v2.0.0-{release_v2['commit_sha']}"
    )
    assert checkout_v1 == expected_v1
    assert checkout_v2 == expected_v2
    assert checkout_v1 != checkout_v2
    assert json.loads((checkout_v1 / "product.json").read_text(encoding="utf-8"))["version"] == "1.0.0"
    assert json.loads((checkout_v2 / "product.json").read_text(encoding="utf-8"))["version"] == "2.0.0"
    assert (checkout_v1 / "mold" / "v1.0.0.json").is_file()
    assert not (checkout_v1 / "mold" / "v2.0.0.json").exists()
    assert (checkout_v2 / "mold" / "v2.0.0.json").is_file()
    assert (checkout_v2 / "mold" / "v1.0.0.json").is_file()
    v1_decision = (checkout_v1 / "app" / "decision.py").read_text(encoding="utf-8")
    v2_decision = (checkout_v2 / "app" / "decision.py").read_text(encoding="utf-8")
    assert "VERSION = '1.0.0'" in v1_decision
    assert "VERSION = '2.0.0'" in v2_decision
    assert (checkout_v1 / "issues" / "issue-1.md").is_file()
    assert (checkout_v2 / "issues" / "issue-2.md").is_file()
    assert release_v1["commit_sha"] != release_v2["commit_sha"]


async def test_spawn_product_release_uses_checkout_cwd_and_env(
    db: Database, settings: Settings, monkeypatch
):
    release_v1, _release_v2 = await _build_v1_v2(db, settings)
    manager = DeploymentManager(settings, db)
    manager._materialize_release(release_v1)
    captured: dict = {}

    class DummyProc:
        pid = 4242

        def poll(self):
            return None

    real_popen = subprocess.Popen

    def fake_popen(command, **kwargs):
        if isinstance(command, (list, tuple)) and command and command[0] == "git":
            return real_popen(command, **kwargs)
        captured["command"] = command
        captured["env"] = kwargs["env"]
        captured["cwd"] = kwargs.get("cwd")
        return DummyProc()

    monkeypatch.setattr("harness.deployment.manager.subprocess.Popen", fake_popen)
    manager._spawn(release_v1, 12345)
    checkout = (
        settings.data_dir
        / "releases"
        / "refund-desk"
        / f"v1.0.0-{release_v1['commit_sha']}"
    )
    assert captured["command"] == [sys.executable, "-m", "app.server"]
    assert captured["cwd"] == str(checkout)
    env = captured["env"]
    assert env["HARNESS_RELEASE_CHECKOUT"] == str(checkout)
    assert env["HARNESS_RELEASE_COMMIT"] == release_v1["commit_sha"]
    assert env["HARNESS_DECISION_MODULE"] == "app.decision"
    assert env["PYTHONPATH"].startswith(f"{checkout}{os.pathsep}")
    harness_src = str(Path(__file__).resolve().parents[2] / "src")
    assert harness_src in env["PYTHONPATH"].split(os.pathsep)
    assert env["HARNESS_PRODUCT_ID"] == "refund-desk"
    assert env["HARNESS_VERSION"] == "1.0.0"
    assert env["HARNESS_PRODUCT_PORT"] == "12345"
    manager._procs.clear()
    manager._checkouts.clear()


async def test_spawn_legacy_release_without_manifest_keeps_placeholder_path(
    db: Database, settings: Settings, monkeypatch
):
    builder = PlaceholderBuilder(settings, db)
    release = await builder.build(_order(product_id="legacy-desk"), None)
    stored = await db.get_release(release["id"])
    assert stored is not None
    manager = DeploymentManager(settings, db)
    monkeypatch.setattr(manager, "_manifest_at_commit", lambda *_: None)
    captured: dict = {}

    class DummyProc:
        pid = 99

        def poll(self):
            return None

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs["env"]
        return DummyProc()

    monkeypatch.setattr("harness.deployment.manager.subprocess.Popen", fake_popen)
    manager._spawn(stored, 12345)
    assert captured["command"] == [sys.executable, "-m", "harness.placeholder_app"]
    assert "HARNESS_RELEASE_CHECKOUT" not in captured["env"]
    assert "HARNESS_DECISION_MODULE" not in captured["env"]
    manager._procs.clear()


async def test_v1_stays_running_while_v2_tested_and_activation_only_flips_db(
    db: Database, settings: Settings, monkeypatch
):
    release_v1, release_v2 = await _build_v1_v2(db, settings)
    await db.create_candidate_release(
        product_id="refund-desk",
        version="0.9.0",
        order_id="order-0",
        run_id="run-0",
        commit_sha=release_v1["commit_sha"],
        repo_url=release_v1["repo_url"],
        notes="legacy",
    )
    await db.activate_release(
        product_id="refund-desk", release_id=release_v1["id"], version="1.0.0"
    )
    manager = DeploymentManager(settings, db)
    manager._materialize_release(release_v1)
    manager._materialize_release(release_v2)
    procs: list = []

    class DummyProc:
        def __init__(self, pid: int):
            self.pid = pid
            self.terminated = False
            self.poll_value = None

        def poll(self):
            return self.poll_value

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            self.poll_value = 0
            return 0

    real_popen = subprocess.Popen

    def fake_popen(command, **kwargs):
        if isinstance(command, (list, tuple)) and command and command[0] == "git":
            return real_popen(command, **kwargs)
        proc = DummyProc(9000 + len(procs))
        procs.append(proc)
        return proc

    async def healthy(release):
        return True

    monkeypatch.setattr("harness.deployment.manager.subprocess.Popen", fake_popen)
    monkeypatch.setattr(manager, "check_health", healthy)
    started_v1 = await manager.start_candidate(release_v1)
    assert started_v1["release_checkout"]
    first_proc = procs[0]
    assert first_proc.terminated is False
    started_v2 = await manager.start_candidate(release_v2)
    assert started_v2["release_checkout"]
    assert len(procs) == 2
    assert first_proc.terminated is False
    assert set(manager._procs) == {release_v1["id"], release_v2["id"]}
    active_before = await db.get_active_release("refund-desk")
    assert active_before is not None and active_before["version"] == "1.0.0"
    activated = await manager.activate(release_v2)
    assert activated["version"] == "2.0.0"
    active_after = await db.get_active_release("refund-desk")
    assert active_after is not None and active_after["id"] == release_v2["id"]
    assert first_proc.terminated is False
    assert manager._procs[release_v1["id"]] is first_proc
    assert manager._procs[release_v2["id"]].terminated is False
    manager._procs.clear()
    manager._checkouts.clear()


async def test_verify_remote_commit_checks_configured_local_remote(
    db: Database, settings: Settings, tmp_path, monkeypatch
):
    remote_root = tmp_path / "remotes"
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", str(remote_root))
    remote_settings = Settings(_env_file=None)
    release, _ = await _build_v1_v2(db, remote_settings)
    manager = DeploymentManager(remote_settings, db)
    assert await manager.verify_remote_commit(release) is True
    missing = {**release, "commit_sha": "f" * 40}
    assert await manager.verify_remote_commit(missing) is False
    no_remote_manager = DeploymentManager(settings, db)
    assert await no_remote_manager.verify_remote_commit(release) is None


async def test_release_to_public_dict_uses_world_inbound_url_base(settings: Settings, db: Database):
    manager = DeploymentManager(settings, db)
    release = {
        "product_id": "refund-desk",
        "version": "1.0.0",
        "repo_url": "https://github.com/example/refund-desk",
        "commit_sha": "a" * 40,
    }
    public = manager.release_to_public_dict(
        release, world={"inbound_url": "https://sandbox.simhours.test/inbound/token"}
    )
    assert public["webhook_url"] == (
        "https://sandbox.simhours.test/inbound/token/hooks/refund-desk"
    )
    full = manager.release_to_public_dict(
        release,
        world={"inbound_url": "https://sandbox.simhours.test/inbound/token/hooks/refund-desk"},
    )
    assert full["webhook_url"] == (
        "https://sandbox.simhours.test/inbound/token/hooks/refund-desk"
    )
    callback = manager.release_to_public_dict(
        release,
        world={"callback": {"base_url": "https://callback.example.test/base"}},
    )
    assert callback["webhook_url"] == (
        "https://callback.example.test/base/hooks/refund-desk"
    )
    default_public = manager.release_to_public_dict(release)
    assert default_public["webhook_url"] == (
        "https://forge.yautomations.com/hooks/refund-desk"
    )
    explicit = manager.release_to_public_dict(
        release,
        public_url="https://override.example.test",
        world={"inbound_url": "https://sandbox.simhours.test/inbound/token"},
    )
    assert explicit["webhook_url"] == "https://override.example.test/hooks/refund-desk"
    run_hook = manager.release_to_public_dict(
        release,
        public_url="https://forge.yautomations.com",
        world={
            "inbound_url": "https://simhours.test/api/hooks/runs/run-123",
            "mcp_url": "https://simhours.test/api/mcp",
        },
    )
    assert run_hook["webhook_url"] == "https://forge.yautomations.com/hooks/refund-desk"
    same_host_callback = manager.release_to_public_dict(
        release,
        public_url="https://forge.yautomations.com",
        world={
            "callback": {"base_url": "https://simhours.test/api"},
            "mcp_url": "https://simhours.test/api/mcp",
        },
    )
    assert same_host_callback["webhook_url"] == (
        "https://forge.yautomations.com/hooks/refund-desk"
    )

async def test_spawn_fails_closed_for_discovered_mold_without_checkout(
    db: Database, settings: Settings, monkeypatch
):
    from harness.deployment.manager import DeploymentError

    builder = PlaceholderBuilder(settings, db)
    mold = _mold("1.0.0")
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=mold)
    release = await builder.build(_order(), None)
    stored = await db.get_release(release["id"])
    assert stored is not None
    manager = DeploymentManager(settings, db)
    monkeypatch.setattr(manager, "_materialize_release", lambda _release: None)
    with pytest.raises(DeploymentError):
        manager._spawn(stored, 12345)


async def test_verify_remote_commit_keeps_old_release_verifiable_after_v2_push(
    db: Database, settings: Settings, tmp_path, monkeypatch
):
    remote_root = tmp_path / "remotes"
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", str(remote_root))
    remote_settings = Settings(_env_file=None)
    release_v1, release_v2 = await _build_v1_v2(db, remote_settings)
    manager = DeploymentManager(remote_settings, db)
    assert await manager.verify_remote_commit(release_v2) is True
    assert await manager.verify_remote_commit(release_v1) is True
