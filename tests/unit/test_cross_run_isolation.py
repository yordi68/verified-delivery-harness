from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from harness.builders.git_remote import GitRemoteError, push_product_repo
from harness.builders.placeholder import PlaceholderBuilder
from harness.config import Settings
from harness.evidence.exporter import export_artifacts
from harness.storage.database import SCHEMA, Database
from scripts.combine_workspaces import combine_workspaces


def _settings(tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / name))
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dGVzdC1zZWNyZXQ=")
    for key in (
        "SIMHOURS_GIT_REMOTE",
        "SIMHOURS_GIT_TOKEN",
        "SIMHOURS_GIT_AUTO_CREATE",
        "HARNESS_REPO_URL",
        "HARNESS_MODELS",
    ):
        monkeypatch.delenv(key, raising=False)
    loaded = Settings(_env_file=None)
    loaded.ensure_dirs()
    return loaded


def _order(run_id: str, order_id: str = "shared-order") -> dict:
    return {
        "order_id": order_id,
        "run_id": run_id,
        "product_id": "pantry-desk",
        "kind": "new_product",
        "client_name": "Synthetic Pantry",
        "request_text": "Build a box desk",
    }


def _new_workspace(path: Path) -> sqlite3.Connection:
    path.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path / "harness.db")
    conn.executescript(SCHEMA)
    return conn


def _seed_run_workspace(root: Path, run_id: str, *, order_state: str, delivery_summary: str) -> None:
    conn = _new_workspace(root)
    now = "2026-12-17T08:00:00Z"
    try:
        conn.execute(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (run_id, "closed", 5.0, now, now),
        )
        conn.execute(
            "INSERT INTO products (product_id, run_id, origin_order_id, client_name, active_release_id, "
            "active_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("pantry-desk", run_id, "shared-order", "Synthetic Pantry", None, "1.0.0", now, now),
        )
        conn.execute(
            "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, world_json, "
            "model_gateway_json, virtual_now, state, stage, note, release_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "shared-order",
                run_id,
                "new_product",
                "pantry-desk",
                "Synthetic Pantry",
                "Build a box desk",
                "{}",
                "{}",
                now,
                order_state,
                order_state,
                order_state,
                None,
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO releases (product_id, version, order_id, run_id, status, commit_sha, repo_url, "
            "notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "pantry-desk",
                "1.0.0",
                "shared-order",
                run_id,
                "active",
                ("a" if run_id == "run-a" else "b") * 40,
                "https://example.test/pantry-desk",
                "release",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO deliveries (request_id, product_id, run_id, order_id, kind, virtual_now, "
            "payload_json, status, served_by_version, summary, response_json, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "shared-request",
                "pantry-desk",
                run_id,
                "shared-order",
                "customer_request",
                now,
                "{}",
                "handled",
                "1.0.0",
                delivery_summary,
                "{}",
                now,
            ),
        )
        conn.execute(
            "INSERT INTO issues (product_id, issue_ref, title, body, status, url, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "pantry-desk",
                "#1",
                "Order issue",
                f"Order: shared-order\nRun: {run_id}\n<!-- forge-issue order_id=shared-order -->\n"
                f"<!-- forge-issue run_id={run_id} -->\n",
                "open",
                "",
                now,
            ),
        )
        conn.execute(
            "INSERT INTO checks (product_id, version, run_id, order_id, rule_id, check_name, outcome, "
            "details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("pantry-desk", "1.0.0", run_id, "shared-order", "R1", "duplicate_ticket", "passed", "{}", now),
        )
        conn.commit()
    finally:
        conn.close()


def test_combined_workspaces_keep_both_runs_when_ids_collide(tmp_path):
    root_a = tmp_path / "run-a-workspace"
    root_b = tmp_path / "run-b-workspace"
    _seed_run_workspace(root_a, "run-a", order_state="failed", delivery_summary="failed run")
    _seed_run_workspace(root_b, "run-b", order_state="live", delivery_summary="live run")
    out = tmp_path / "combined"
    summary = combine_workspaces([root_a, root_b], out)
    assert summary["counts"]["runs"] == 2
    assert summary["counts"]["orders"] == 2
    assert summary["counts"]["products"] == 2
    assert summary["counts"]["releases"] == 2
    assert summary["counts"]["deliveries"] == 2
    assert summary["counts"]["issues"] == 2
    assert summary["counts"]["checks"] == 2
    conn = sqlite3.connect(out / "harness.db")
    conn.row_factory = sqlite3.Row
    try:
        orders = conn.execute("SELECT order_id, run_id, state FROM orders ORDER BY run_id").fetchall()
        assert [(row["order_id"], row["run_id"], row["state"]) for row in orders] == [
            ("shared-order", "run-a", "failed"),
            ("shared-order", "run-b", "live"),
        ]
        products = conn.execute("SELECT product_id, run_id FROM products ORDER BY run_id").fetchall()
        assert [(row["product_id"], row["run_id"]) for row in products] == [
            ("pantry-desk", "run-a"),
            ("pantry-desk", "run-b"),
        ]
        deliveries = conn.execute("SELECT request_id, run_id, summary FROM deliveries ORDER BY run_id").fetchall()
        assert [(row["request_id"], row["run_id"], row["summary"]) for row in deliveries] == [
            ("shared-request", "run-a", "failed run"),
            ("shared-request", "run-b", "live run"),
        ]
        issues = conn.execute("SELECT issue_ref, body FROM issues ORDER BY id").fetchall()
        assert len(issues) == 2
        assert "run_id=run-a" in issues[0]["body"]
        assert "run_id=run-b" in issues[1]["body"]
    finally:
        conn.close()
    artifacts = tmp_path / "artifacts"
    export_summary = asyncio.run(export_artifacts(out, artifacts))
    assert export_summary["counts"]["orders"] == 2
    assert export_summary["counts"]["products"] == 2
    order_rows = [
        json.loads(line)
        for line in (artifacts / "ledger" / "orders.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert sorted(row["run_id"] for row in order_rows) == ["run-a", "run-b"]
    delivery_rows = [
        json.loads(line)
        for line in (artifacts / "deliveries" / "all_deliveries.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert sorted(row["run_id"] for row in delivery_rows) == ["run-a", "run-b"]


async def test_same_order_id_in_fresh_workspace_creates_new_issue_without_overwriting_first(
    tmp_path, monkeypatch
):
    settings_a = _settings(tmp_path, "work-a", monkeypatch)
    db_a = Database(settings_a.data_dir / "harness.db")
    await db_a.initialize()
    try:
        order_a, created_a = await db_a.submit_order_atomic(
            order_id="shared-order",
            run_id="run-a",
            kind="new_product",
            product_id="pantry-desk",
            client_name="Synthetic Pantry",
            request_text="Build a box desk",
            world=None,
            model_gateway=None,
            virtual_now="2026-12-17T08:00:00Z",
        )
        assert created_a is True and order_a["product_id"] == "pantry-desk"
        release_a = await PlaceholderBuilder(settings_a, db_a).build(_order("run-a"), None)
        issue_a = (await db_a._fetchall("SELECT * FROM issues WHERE product_id = ?", ("pantry-desk",)))[0]
        assert release_a["issue_ref"] == "#1"
        assert "run_id=run-a" in issue_a["body"]
    finally:
        await db_a.close()
    settings_b = _settings(tmp_path, "work-b", monkeypatch)
    db_b = Database(settings_b.data_dir / "harness.db")
    await db_b.initialize()
    try:
        order_b, created_b = await db_b.submit_order_atomic(
            order_id="shared-order",
            run_id="run-b",
            kind="new_product",
            product_id="pantry-desk",
            client_name="Synthetic Pantry",
            request_text="Build a box desk",
            world=None,
            model_gateway=None,
            virtual_now="2026-12-17T08:00:00Z",
        )
        assert created_b is True and order_b["product_id"] == "pantry-desk"
        release_b = await PlaceholderBuilder(settings_b, db_b).build(_order("run-b"), None)
        issue_b = (await db_b._fetchall("SELECT * FROM issues WHERE product_id = ?", ("pantry-desk",)))[0]
        assert release_b["issue_ref"] == "#1"
        assert release_b["commit_sha"] != release_a["commit_sha"]
        assert "run_id=run-b" in issue_b["body"]
    finally:
        await db_b.close()
    conn_a = sqlite3.connect(settings_a.data_dir / "harness.db")
    try:
        row_a = conn_a.execute("SELECT run_id FROM orders WHERE order_id = ?", ("shared-order",)).fetchone()
    finally:
        conn_a.close()
    assert row_a == ("run-a",)
    conn_b = sqlite3.connect(settings_b.data_dir / "harness.db")
    try:
        row_b = conn_b.execute("SELECT run_id FROM orders WHERE order_id = ?", ("shared-order",)).fetchone()
    finally:
        conn_b.close()
    assert row_b == ("run-b",)
    repo_b = settings_b.products_dir / "pantry-desk"
    issue_file = repo_b / "issues" / "issue-1.md"
    assert "run_id=run-b" in issue_file.read_text(encoding="utf-8")


async def test_new_run_with_same_order_id_creates_new_github_issue_not_issue_one(tmp_path, monkeypatch):
    token = "ghp_issue_unique_run_secret"
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", "https://github.com/yordi68/{product_id}.git")
    monkeypatch.setenv("SIMHOURS_GIT_TOKEN", token)
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dGVzdC1zZWNyZXQ=")
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work-a"))
    settings_a = Settings(_env_file=None)
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work-b"))
    settings_b = Settings(_env_file=None)
    for settings in (settings_a, settings_b):
        settings.ensure_dirs()
    issues = [
        {
            "number": 1,
            "html_url": "https://github.com/yordi68/pantry-desk/issues/1",
            "body": "Run: run-a\n<!-- forge-issue order_id=shared-order -->\n<!-- forge-issue run_id=run-a -->\n",
        }
    ]
    posted: list[dict] = []

    class FakeResponse:
        def __init__(self, status_code: int, payload=None):
            self.status_code = status_code
            self._payload = payload if payload is not None else {}

        def json(self):
            return self._payload

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        if method == "GET" and "/issues?" in url:
            return FakeResponse(200, list(issues))
        if method == "POST" and url.endswith("/repos/yordi68/pantry-desk/issues"):
            posted.append(json_body)
            number = len(issues) + 1
            record = {
                "number": number,
                "html_url": f"https://github.com/yordi68/pantry-desk/issues/{number}",
                "body": json_body["body"],
            }
            issues.append(record)
            return FakeResponse(201, record)
        if method == "GET" and url.endswith("/repos/yordi68/pantry-desk"):
            return FakeResponse(200, {"full_name": "yordi68/pantry-desk"})
        raise AssertionError(f"unexpected GitHub API call: {method} {url}")

    monkeypatch.setattr("harness.builders.git_remote._github_api_request", fake_api)
    monkeypatch.setattr(
        "harness.builders.git_remote._push_git",
        lambda repo_path, push_target, display, *, secrets: None,
    )
    db_a = Database(settings_a.data_dir / "harness.db")
    await db_a.initialize()
    try:
        release_a = await PlaceholderBuilder(settings_a, db_a).build(_order("run-a"), None)
        assert release_a["issue_ref"] == "#1"
    finally:
        await db_a.close()
    db_b = Database(settings_b.data_dir / "harness.db")
    await db_b.initialize()
    try:
        release_b = await PlaceholderBuilder(settings_b, db_b).build(_order("run-b"), None)
        assert release_b["issue_ref"] == "#2"
        assert release_b["issue_url"].endswith("/issues/2")
    finally:
        await db_b.close()
    assert len(posted) == 1
    assert "run_id=run-b" in posted[0]["body"]
    assert len(issues) == 2
    assert "run_id=run-a" in issues[0]["body"]


def test_product_git_publishing_to_existing_empty_remote(tmp_path, monkeypatch):
    repo = tmp_path / "product"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("product\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Forge", "-c", "user.email=forge@example.test", "commit", "-q", "-m", "init"],
        check=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    existing_bare = tmp_path / "remotes" / "pantry-desk.git"
    existing_bare.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-q", "-b", "master", str(existing_bare)], check=True)
    public = push_product_repo(
        repo,
        "pantry-desk",
        str(tmp_path / "remotes"),
        auto_create=False,
    )
    assert public
    head = subprocess.run(
        ["git", "--git-dir", str(existing_bare), "rev-parse", "refs/heads/main"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head == sha
    empty_dir = tmp_path / "remotes" / "empty-dir-product.git"
    empty_dir.mkdir()
    push_product_repo(repo, "empty-dir-product", str(empty_dir), auto_create=False)
    head2 = subprocess.run(
        ["git", "--git-dir", str(empty_dir), "rev-parse", "refs/heads/main"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head2 == sha


async def test_existing_run_issue_is_not_overwritten_by_new_run_same_order_id(tmp_path, monkeypatch):
    settings = _settings(tmp_path, "work-same-db", monkeypatch)
    db = Database(settings.data_dir / "harness.db")
    await db.initialize()
    try:
        await db._write(
            "INSERT INTO issues (product_id, issue_ref, title, body, status, url, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "pantry-desk",
                "#1",
                "Original attempt",
                "Order: shared-order\nRun: run-a\n<!-- forge-issue order_id=shared-order -->\n"
                "<!-- forge-issue run_id=run-a -->\n",
                "open",
                "https://github.com/yordi68/pantry-desk/issues/1",
                "2026-12-16T08:00:00Z",
            ),
        )
        release = await PlaceholderBuilder(settings, db).build(_order("run-b"), None)
        assert release["issue_ref"] == "#2"
        rows = await db._fetchall("SELECT * FROM issues WHERE product_id = ? ORDER BY id", ("pantry-desk",))
        assert len(rows) == 2
        assert rows[0]["issue_ref"] == "#1"
        assert "run_id=run-a" in rows[0]["body"]
        assert "into" not in rows[0]["body"]
        assert rows[1]["issue_ref"] == "#2"
        assert "run_id=run-b" in rows[1]["body"]
        issue_one = settings.products_dir / "pantry-desk" / "issues" / "issue-1.md"
        issue_two = settings.products_dir / "pantry-desk" / "issues" / "issue-2.md"
        assert "run_id=run-b" in issue_two.read_text(encoding="utf-8")
        assert not issue_one.exists() or "run_id=run-a" in issue_one.read_text(encoding="utf-8")
    finally:
        await db.close()


def test_private_archive_verification_reports_safe_fresh_volume_state(tmp_path):
    from scripts.verify_private_archive import ArchiveVerificationError, verify_archive

    archive = tmp_path / "private-archive"
    archive.mkdir()
    db_path = archive / "harness.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHEMA)
        now = "2026-12-17T08:00:00Z"
        conn.execute(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("run-old", "closed", 5.0, now, now),
        )
        conn.execute(
            "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, "
            "world_json, model_gateway_json, virtual_now, state, stage, note, release_json, created_at, updated_at) "
            "VALUES (?, ?, 'new_product', ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
            (
                "order-old",
                "run-old",
                "pantry-desk",
                "Synthetic Pantry",
                "Build",
                "{}",
                "{}",
                now,
                "failed",
                "failed",
                "failed",
                now,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    result = verify_archive(archive, require_fresh_safe=True)
    assert result["integrity_check"] == "ok"
    assert result["safe_for_fresh_volume"] is True
    assert result["open_runs"] == []
    assert result["active_orders"] == 0
    assert result["counts"]["runs"] == 1
    assert result["counts"]["orders"] == 1
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE runs SET status = 'open' WHERE run_id = 'run-old'")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ArchiveVerificationError):
        verify_archive(archive, require_fresh_safe=True)
    result_again = verify_archive(archive)
    assert result_again["safe_for_fresh_volume"] is False
    assert result_again["open_runs"] == ["run-old"]


async def test_builder_publishes_to_existing_empty_local_repo(tmp_path, monkeypatch):
    remote_root = tmp_path / "remotes"
    bare = remote_root / "pantry-desk.git"
    bare.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-q", "-b", "master", str(bare)], check=True)
    _settings(tmp_path, "work-empty-remote", monkeypatch)
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", str(remote_root))
    settings = Settings(_env_file=None)
    db = Database(settings.data_dir / "harness.db")
    await db.initialize()
    try:
        release = await PlaceholderBuilder(settings, db).build(_order("run-empty-remote"), None)
        assert release["commit_sha"]
        head = subprocess.run(
            ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/main"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert head == release["commit_sha"]
        subject = subprocess.run(
            ["git", "--git-dir", str(bare), "show", "-s", "--format=%s", head],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert "release" in subject
    finally:
        await db.close()
