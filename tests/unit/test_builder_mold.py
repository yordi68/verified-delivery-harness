from __future__ import annotations

import json
import subprocess

import pytest

from harness.builders.placeholder import PlaceholderBuilder
from harness.config import Settings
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
    loaded = Settings(_env_file=None)
    loaded.ensure_dirs()
    return loaded


def _order(**overrides):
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


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _git_log(repo):
    lines = _git(repo, "log", "--format=%H%x00%s").strip().splitlines()
    return dict(line.split("\x00", 1) for line in lines)


async def test_build_commits_saved_discovery_mold_content(db: Database, settings: Settings):
    mold_content = {
        "product_id": "refund-desk",
        "version": "1.0.0",
        "rules": [{"id": "r1", "text": "Refunds are allowed within 30 days"}],
        "sources": [{"id": "s1", "type": "world_brief", "title": "Refund policy"}],
        "questions": [{"id": "q1", "text": "Refund window?"}],
        "answers": {"q1": "30 days"},
    }
    saved = await db.save_mold(product_id="refund-desk", version="1.0.0", content=mold_content)
    assert saved["content"] == mold_content

    builder = PlaceholderBuilder(settings, db)
    release = await builder.build(_order(), None)

    assert release["version"] == "1.0.0"
    assert release["commit_sha"]
    assert "1.0.0" in release["notes"]

    repo = settings.products_dir / "refund-desk"
    mold_path = repo / "mold" / "v1.0.0.json"
    committed = json.loads(mold_path.read_text(encoding="utf-8"))
    assert committed == mold_content
    assert not committed.get("placeholder")

    log = _git_log(repo)
    assert release["commit_sha"] in log
    assert log[release["commit_sha"]] == "feat: release 1.0.0 from mold 1.0.0"

    changed_files = _git(
        repo, "show", "--name-only", "--format=", release["commit_sha"]
    ).strip().splitlines()
    assert "mold/v1.0.0.json" in changed_files

    body = _git(repo, "show", "-s", "--format=%B", release["commit_sha"])
    assert "Issue: #1" in body
    assert "Run: run-1" in body
    assert "Order: order-1" in body
    assert "Stage: build" in body
    assert "Mold: 1.0.0" in body


async def test_build_falls_back_to_placeholder_mold_when_none_saved(db: Database, settings: Settings):
    builder = PlaceholderBuilder(settings, db)
    release = await builder.build(_order(), None)

    assert release["version"] == "1.0.0"
    assert release["commit_sha"]

    repo = settings.products_dir / "refund-desk"
    mold_path = repo / "mold" / "v1.0.0.json"
    committed = json.loads(mold_path.read_text(encoding="utf-8"))
    assert committed["placeholder"] is True
    assert committed["product_id"] == "refund-desk"
    assert committed["version"] == "1.0.0"
    assert committed["order_id"] == "order-1"
    assert committed["rules"] == []

    log = _git_log(repo)
    assert release["commit_sha"] in log
    assert log[release["commit_sha"]] == "feat: placeholder release 1.0.0"


async def test_change_order_uses_saved_next_version_mold(db: Database, settings: Settings):
    v1_content = {
        "product_id": "refund-desk",
        "version": "1.0.0",
        "rules": [{"id": "r1", "text": "Refunds within 30 days"}],
        "sources": [{"id": "s1", "type": "world_brief"}],
    }
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=v1_content)

    builder = PlaceholderBuilder(settings, db)
    release_v1 = await builder.build(_order(), None)
    assert release_v1["version"] == "1.0.0"

    v2_content = {
        "product_id": "refund-desk",
        "version": "2.0.0",
        "rules": [
            {"id": "r1", "text": "Refunds within 30 days"},
            {"id": "r2", "text": "Holiday orders extend to 60 days"},
        ],
        "sources": [
            {"id": "s1", "type": "world_brief"},
            {"id": "s2", "type": "change_request", "title": "Holiday policy"},
        ],
    }
    await db.save_mold(product_id="refund-desk", version="2.0.0", content=v2_content)

    release_v2 = await builder.build(
        _order(
            order_id="order-2",
            run_id="run-2",
            kind="change",
            request_text="Holiday policy",
        ),
        release_v1,
    )

    assert release_v2["version"] == "2.0.0"
    assert release_v2["commit_sha"]
    assert release_v2["commit_sha"] != release_v1["commit_sha"]
    assert "2.0.0" in release_v2["notes"]

    repo = settings.products_dir / "refund-desk"
    committed_v1 = json.loads((repo / "mold" / "v1.0.0.json").read_text(encoding="utf-8"))
    committed_v2 = json.loads((repo / "mold" / "v2.0.0.json").read_text(encoding="utf-8"))
    assert committed_v1 == v1_content
    assert committed_v2 == v2_content
    assert not committed_v2.get("placeholder")

    log = _git_log(repo)
    assert release_v1["commit_sha"] in log
    assert release_v2["commit_sha"] in log
    assert log[release_v2["commit_sha"]] == "feat: release 2.0.0 from mold 2.0.0"

    changed_files = _git(
        repo, "show", "--name-only", "--format=", release_v2["commit_sha"]
    ).strip().splitlines()
    assert "mold/v2.0.0.json" in changed_files
