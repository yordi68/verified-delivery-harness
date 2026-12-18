from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from harness.builders.placeholder import BuilderError, PlaceholderBuilder
from harness.builders.product_codegen import generate_decision_source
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
    for name in (
        "SIMHOURS_GIT_REMOTE",
        "SIMHOURS_GIT_TOKEN",
        "SIMHOURS_GIT_AUTO_CREATE",
        "HARNESS_REPO_URL",
        "HARNESS_MODELS",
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
        "rules": [{"id": "r1", "text": "Appointments within 30 days can be booked directly"}],
        "sources": [{"id": "s1", "type": "world_brief", "title": "Appointment policy"}],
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
        "rules": [{"id": "r1", "text": "Appointments within 30 days can be booked directly"}],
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
            {"id": "r1", "text": "Appointments within 30 days can be booked directly"},
            {"id": "r2", "text": "Holiday appointments extend to 60 days"},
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


async def test_build_pushes_main_to_local_bare_remote(
    db: Database, settings: Settings, tmp_path, monkeypatch
):
    remote_root = tmp_path / "remotes"
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", str(remote_root))
    remote_settings = Settings(_env_file=None)
    builder = PlaceholderBuilder(remote_settings, db)

    release_v1 = await builder.build(_order(), None)
    bare = remote_root / "refund-desk.git"
    assert (bare / "HEAD").exists()
    assert _git(bare, "rev-parse", "--is-bare-repository").strip() == "true"
    assert _git(bare, "rev-parse", "refs/heads/main").strip() == release_v1["commit_sha"]

    release_v2 = await builder.build(
        _order(order_id="order-2", run_id="run-2", kind="change"),
        release_v1,
    )
    assert release_v2["version"] == "2.0.0"
    assert _git(bare, "rev-parse", "refs/heads/main").strip() == release_v2["commit_sha"]
    assert subprocess.run(
        ["git", "-C", str(bare), "merge-base", "--is-ancestor", release_v1["commit_sha"], release_v2["commit_sha"]],
        capture_output=True,
        check=False,
    ).returncode == 0

    body = _git(bare, "show", "-s", "--format=%B", release_v2["commit_sha"])
    assert "Mold: 2.0.0" in body
    assert "Stage: build" in body

    for release in (release_v1, release_v2):
        assert re.fullmatch(r"[0-9a-f]{40}", release["commit_sha"])
        assert release["repo_url"] == "https://github.com/yordi68/verified-delivery-harness"
        stored = await db.get_release(release["id"])
        assert stored is not None
        assert stored["repo_url"] == release["repo_url"]

    product = remote_settings.products_dir / "refund-desk"
    config = (product / ".git" / "config").read_text(encoding="utf-8")
    assert "refund-desk.git" not in config
    assert "token" not in config.lower()


async def test_build_remote_push_failure_raises_builder_error_before_release(
    db: Database, settings: Settings, tmp_path, monkeypatch
):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", str(blocker))
    remote_settings = Settings(_env_file=None)
    builder = PlaceholderBuilder(remote_settings, db)

    with pytest.raises(BuilderError) as excinfo:
        await builder.build(_order(), None)

    assert "cannot create local git remote" in str(excinfo.value)
    assert await db.get_candidate_release_for_order("order-1") is None
    assert await db.list_releases() == []
    assert "whsec_" not in str(excinfo.value)


async def test_build_github_template_tokenizes_push_and_records_public_url(
    db: Database, settings: Settings, monkeypatch, caplog
):
    token = "ghp_builder_secret_token_123456"
    monkeypatch.setenv(
        "SIMHOURS_GIT_REMOTE", "https://github.com/yordi68/{product_id}.git"
    )
    monkeypatch.setenv("SIMHOURS_GIT_TOKEN", token)
    remote_settings = Settings(_env_file=None)
    api_calls: list[tuple[str, str, dict | None]] = []
    pushed: list[tuple[object, str, str]] = []

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict | None = None) -> None:
            self.status_code = status_code
            self._payload = payload or {}

        def json(self):
            return self._payload

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        api_calls.append((method, url, json_body))
        if method == "GET" and url.endswith("/repos/yordi68/refund-desk"):
            return FakeResponse(404, {"message": "Not Found"})
        if method == "GET" and url.endswith("/user"):
            return FakeResponse(200, {"login": "yordi68"})
        if method == "POST" and url.endswith("/user/repos"):
            assert json_body == {
                "name": "refund-desk",
                "private": False,
                "auto_init": False,
            }
            return FakeResponse(201, {"full_name": "yordi68/refund-desk"})
        if method == "GET" and "/issues?" in url:
            return FakeResponse(200, [])
        if method == "POST" and url.endswith("/repos/yordi68/refund-desk/issues"):
            assert json_body["title"]
            assert "<!-- forge-issue order_id=order-1 -->" in json_body["body"]
            return FakeResponse(
                201,
                {"number": 7, "html_url": "https://github.com/yordi68/refund-desk/issues/7"},
            )
        raise AssertionError(f"unexpected GitHub API call: {method} {url}")

    def fake_push(repo_path, push_target, display, *, secrets):
        pushed.append((repo_path, push_target, display))

    monkeypatch.setattr("harness.builders.git_remote._github_api_request", fake_api)
    monkeypatch.setattr("harness.builders.git_remote._push_git", fake_push)

    with caplog.at_level(logging.INFO):
        builder = PlaceholderBuilder(remote_settings, db)
        release = await builder.build(_order(), None)

    assert release["repo_url"] == "https://github.com/yordi68/refund-desk"
    assert "ghp_" not in release["repo_url"]
    assert release["issue_ref"] == "#7"
    assert release["issue_url"] == "https://github.com/yordi68/refund-desk/issues/7"
    assert release["issue_file"] == "issues/issue-7.md"
    assert len(pushed) == 1
    assert pushed[0][1] == (
        f"https://x-access-token:{token}@github.com/yordi68/refund-desk.git"
    )
    assert pushed[0][2] == "https://github.com/yordi68/refund-desk"
    assert any(method == "POST" and url.endswith("/user/repos") for method, url, _ in api_calls)
    assert any(method == "POST" and url.endswith("/issues") for method, url, _ in api_calls)
    product = remote_settings.products_dir / "refund-desk"
    body = _git(product, "show", "-s", "--format=%B", release["commit_sha"])
    assert "Issue: #7" in body
    assert (product / "issues" / "issue-7.md").is_file()
    issues = await db._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
    assert len(issues) == 1 and issues[0]["issue_ref"] == "#7"
    assert issues[0]["url"] == "https://github.com/yordi68/refund-desk/issues/7"
    sidecar = json.loads(Path(release["build_metadata_path"]).read_text(encoding="utf-8"))
    assert sidecar["issue_url"] == "https://github.com/yordi68/refund-desk/issues/7"
    config = (product / ".git" / "config").read_text(encoding="utf-8")
    assert token not in config
    assert "x-access-token" not in config

    stored = await db.get_release(release["id"])
    assert stored is not None
    assert stored["repo_url"] == release["repo_url"]
    assert token not in str(stored)
    assert token not in caplog.text


def _harbor_mold(
    *,
    product_id: str = "refund-desk",
    version: str = "1.0.0",
    fee_cents: int = 2500,
    fee_waived: bool = False,
    approval_required: bool = True,
) -> dict:
    fee_statement = (
        "The late cancellation fee is waived during the holiday period (G6)."
        if fee_waived
        else f"A cancellation less than 24 hours before the slot start is charged a "
        f"${fee_cents / 100:.2f} late fee to the original payment method (G6)."
    )
    approval_statement = (
        "Appointments more than 14 days ahead need coordinator approval in #scheduling-approvals (G2)."
        if approval_required
        else "Appointments more than 14 days ahead no longer need coordinator approval (G2)."
    )
    return {
        "client_name": "Harbor Clinic",
        "product_id": product_id,
        "version": version,
        "rules": [
            {
                "id": "G1",
                "name": "Direct booking",
                "category": "eligibility",
                "statement": "Routine appointments within the next 14 days can be booked directly (G1).",
                "structured_facts": {"days": 14},
                "source": {"conversation_id": 4, "event": "world_ask"},
                "is_default": False,
                "reason": "Stated in conversation 4",
            },
            {
                "id": "G2",
                "name": "Approval routing",
                "category": "approvals",
                "statement": approval_statement,
                "structured_facts": {"days": [14], "keywords": ["approval"]},
                "source": {"conversation_id": 4, "event": "world_ask"},
                "is_default": False,
                "reason": "Stated in conversation 4",
            },
            {
                "id": "G4",
                "name": "Confirmation",
                "category": "communications",
                "statement": "Every booked appointment gets a confirmation notification (G4).",
                "structured_facts": {},
                "source": {"conversation_id": 7, "event": "world_ask"},
                "is_default": False,
                "reason": "Stated in conversation 7",
            },
            {
                "id": "G6",
                "name": "Fee calculation",
                "category": "financial_rules",
                "statement": fee_statement,
                "structured_facts": {"amounts_cents": [fee_cents]},
                "source": {"conversation_id": 10, "event": "world_ask"},
                "is_default": False,
                "reason": "Stated in conversation 10",
            },
            {
                "id": "R2",
                "name": "Idempotency",
                "category": "duplicate_events",
                "statement": "Put an idempotency_key on every booking, charge and notification call.",
                "structured_facts": {"keywords": ["idempotency"]},
                "source": {"conversation_id": 10, "event": "world_ask"},
                "is_default": False,
                "reason": "Stated in conversation 10",
            },
        ],
        "sources": [{"id": "s1", "type": "world_brief"}],
        "questions": [{"id": "q1", "text": "What are the rules?"}],
        "answers": {"q1": "See rules"},
    }


def _fresh_checkout(repo: Path, commit_sha: str, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", commit_sha],
        capture_output=True,
        check=True,
    ).stdout
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tf:
        tf.extractall(destination, filter="data")
    return destination


async def test_discovery_mold_builds_forge_product_layout_and_fallback_metadata(
    db: Database, settings: Settings
):
    mold = _harbor_mold()
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=mold)
    order = _order()
    order["product_id"] = "refund-desk"
    builder = PlaceholderBuilder(settings, db)
    release = await builder.build(order, None)

    repo = settings.products_dir / "refund-desk"
    committed_mold = json.loads((repo / "mold" / "v1.0.0.json").read_text(encoding="utf-8"))
    assert committed_mold == mold
    manifest = json.loads((repo / "product.json").read_text(encoding="utf-8"))
    assert manifest == {
        "schema": "forge-product-v1",
        "product_id": "refund-desk",
        "version": "1.0.0",
        "entrypoint": "app.server",
        "decision_module": "app.decision",
        "mold": "mold/v1.0.0.json",
        "rules": ["G1", "G2", "G4", "G6", "R2"],
        "issue_ref": "#1",
    }
    assert (repo / "app" / "__init__.py").read_text(encoding="utf-8") == ""
    server = (repo / "app" / "server.py").read_text(encoding="utf-8")
    assert "from harness.runtime.product_server import main" in server
    assert 'if __name__ == "__main__":' in server
    decision_source = (repo / "app" / "decision.py").read_text(encoding="utf-8")
    assert "def evaluate(delivery, facts):" in decision_source
    assert "PRODUCT_ID = 'refund-desk'" in decision_source
    assert "RULE_IDS = ('G1', 'G2', 'G4', 'G6', 'R2')" in decision_source
    assert "import os" not in decision_source
    assert "import subprocess" not in decision_source
    issue_file = repo / "issues" / "issue-1.md"
    assert issue_file.is_file()
    issue_text = issue_file.read_text(encoding="utf-8")
    assert "Order: order-1" in issue_text
    assert "Run: run-1" in issue_text
    assert "<!-- forge-issue order_id=order-1 -->" in issue_text
    readme = (repo / "README.md").read_text(encoding="utf-8")
    assert "python -m app.server" in readme
    assert "HARNESS_RELEASE_CHECKOUT" in readme
    body = _git(repo, "show", "-s", "--format=%B", release["commit_sha"])
    assert "Issue: #1" in body
    changed = _git(repo, "show", "--name-only", "--format=", release["commit_sha"]).splitlines()
    assert {
        "mold/v1.0.0.json",
        "product.json",
        "app/__init__.py",
        "app/decision.py",
        "app/server.py",
        "issues/issue-1.md",
        "README.md",
    } <= set(changed)
    codegen = release["codegen"]
    assert codegen["source"] == "deterministic_template"
    assert codegen["model"] == "deterministic-template"
    assert codegen["outcome"] == "fallback_no_gateway"
    assert codegen["input_tokens"] == 0
    assert codegen["output_tokens"] == 0
    assert codegen["cost_usd"] == 0.0
    assert codegen["decision_sha256"] == hashlib.sha256(
        decision_source.encode("utf-8")
    ).hexdigest()
    assert release["issue_ref"] == "#1"
    assert release["placeholder"] is False
    assert release["manifest"]["entrypoint"] == "app.server"
    assert release["build_metadata_path"] and Path(release["build_metadata_path"]).is_file()
    issues = await db._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
    assert len(issues) == 1
    assert issues[0]["issue_ref"] == "#1"
    assert "Order: order-1" in issues[0]["body"]


async def test_build_with_configured_gateway_calls_model_and_isolates_prompt(
    db: Database, settings: Settings, tmp_path, monkeypatch
):
    mold = _harbor_mold()
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=mold)
    examiner_path = settings.examiner_dir / "refund-desk" / "v1.0.0.json"
    examiner_path.parent.mkdir(parents=True, exist_ok=True)
    examiner_path.write_text('{"secret_case": "EXAMINER-ONLY-CASE-9911"}', encoding="utf-8")
    secret_key = "sk-builder-model-secret-7788"
    git_token = "ghp_builder_git_secret_4455"
    monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", secret_key)
    monkeypatch.setenv("SIMHOURS_GIT_TOKEN", git_token)
    captured_messages: list[list[dict]] = []
    expected_source = generate_decision_source(mold)

    class FakeModel:
        model = "fake-model"
        provider = "fake"
        configured = True

        def complete(self, messages, **kwargs):
            captured_messages.append(messages)

            class Result:
                text = expected_source
                model = "fake-model"
                provider = "fake"
                input_tokens = 12
                output_tokens = 7
                cost_usd = 0.002

            return Result()

    builder = PlaceholderBuilder(settings, db, codegen_gateway=FakeModel())
    release = await builder.build(_order(), None)
    assert len(captured_messages) == 1
    messages = captured_messages[0]
    combined = "\n".join(message["content"] for message in messages)
    assert "EXAMINER-ONLY-CASE-9911" not in combined
    assert str(settings.examiner_dir) not in combined
    assert secret_key not in combined
    assert git_token not in combined
    assert "Client mold JSON:" in combined
    assert "Public contract JSON:" in combined
    assert "Routine appointments within the next 14 days" in combined
    assert "charged a $25.00 late fee" in combined
    assert "world_tools" in combined
    codegen = release["codegen"]
    assert codegen["source"] == "model"
    assert codegen["model"] == "fake-model"
    assert codegen["input_tokens"] == 12
    assert codegen["output_tokens"] == 7
    assert codegen["cost_usd"] == 0.002
    assert codegen["outcome"] == "succeeded"
    assert codegen["duration_ms"] >= 0
    assert codegen["prompt_inputs"] == ["client_mold", "public_contract"]
    repo = settings.products_dir / "refund-desk"
    assert (repo / "app" / "decision.py").read_text(encoding="utf-8") == expected_source
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build'")
    assert len(calls) == 1
    assert calls[0]["model"] == "fake-model"
    assert calls[0]["input_tokens"] == 12
    assert calls[0]["output_tokens"] == 7
    assert abs(float(calls[0]["cost_usd"]) - 0.002) < 1e-9
    assert calls[0]["outcome"] == "succeeded"


async def test_build_with_gateway_invalid_output_falls_back_with_label(
    db: Database, settings: Settings
):
    mold = _harbor_mold()
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=mold)

    class BadModel:
        model = "bad-model"
        provider = "fake"
        configured = True

        def complete(self, messages, **kwargs):
            class Result:
                text = "this is not python"
                model = "bad-model"
                provider = "fake"
                input_tokens = 5
                output_tokens = 2
                cost_usd = 0.001

            return Result()

    builder = PlaceholderBuilder(settings, db, codegen_gateway=BadModel())
    release = await builder.build(_order(), None)
    codegen = release["codegen"]
    assert codegen["source"] == "deterministic_template_after_invalid_model_output"
    assert codegen["outcome"] == "invalid_model_output_fallback"
    assert codegen["model"] == "bad-model"
    assert codegen["input_tokens"] == 5
    assert codegen["output_tokens"] == 2
    assert codegen["cost_usd"] == 0.001
    assert codegen["model_called"] is True
    repo = settings.products_dir / "refund-desk"
    assert "def evaluate(delivery, facts):" in (repo / "app" / "decision.py").read_text(encoding="utf-8")


async def test_issue_reused_on_retry_and_commit_uses_real_issue_number(
    db: Database, settings: Settings, tmp_path, monkeypatch
):
    remote_root = tmp_path / "remotes"
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", str(remote_root))
    remote_settings = Settings(_env_file=None)
    mold = _harbor_mold()
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=mold)
    attempts = {"n": 0}

    def flaky_push(repo_path, push_target, display, *, secrets):
        attempts["n"] += 1
        if attempts["n"] == 1:
            from harness.builders.git_remote import GitRemoteError

            raise GitRemoteError("simulated push failure")

    monkeypatch.setattr("harness.builders.git_remote._push_git", flaky_push)
    builder = PlaceholderBuilder(remote_settings, db)
    with pytest.raises(BuilderError):
        await builder.build(_order(), None)
    issues_after_failure = await db._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
    assert len(issues_after_failure) == 1
    first_ref = issues_after_failure[0]["issue_ref"]
    release = await builder.build(_order(), None)
    issues_after_retry = await db._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
    assert len(issues_after_retry) == 1
    assert issues_after_retry[0]["issue_ref"] == first_ref
    assert release["issue_ref"] == first_ref
    assert attempts["n"] == 2
    repo = remote_settings.products_dir / "refund-desk"
    body = _git(repo, "show", "-s", "--format=%B", release["commit_sha"])
    assert f"Issue: {first_ref}" in body
    assert (repo / "issues" / f"issue-{first_ref.lstrip('#')}.md").is_file()


async def test_build_github_auto_create_disabled_skips_api_and_uses_local_issue(
    db: Database, settings: Settings, monkeypatch
):
    token = "ghp_no_autocreate_secret_999"
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", "https://github.com/yordi68/{product_id}.git")
    monkeypatch.setenv("SIMHOURS_GIT_TOKEN", token)
    monkeypatch.setenv("SIMHOURS_GIT_AUTO_CREATE", "false")
    remote_settings = Settings(_env_file=None)
    pushed: list[str] = []

    def fail_api(*args, **kwargs):
        raise AssertionError("GitHub API must not be called when auto_create is false")

    def fake_push(repo_path, push_target, display, *, secrets):
        pushed.append(push_target)

    monkeypatch.setattr("harness.builders.git_remote._github_api_request", fail_api)
    monkeypatch.setattr("harness.builders.git_remote._push_git", fake_push)
    builder = PlaceholderBuilder(remote_settings, db)
    mold = _harbor_mold()
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=mold)
    release = await builder.build(_order(), None)
    assert release["issue_ref"] == "#1"
    assert pushed and pushed[0] == (
        f"https://x-access-token:{token}@github.com/yordi68/refund-desk.git"
    )
    repo = remote_settings.products_dir / "refund-desk"
    assert (repo / "issues" / "issue-1.md").is_file()
    assert token not in str(release)
    assert release["issue_url"] == ""
    issues = await db._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
    assert len(issues) == 1
    assert issues[0]["url"] == ""


async def test_github_issue_url_persists_and_returns_on_retry_and_reuse(
    db: Database, settings: Settings, monkeypatch
):
    token = "ghp_issue_url_secret_2345"
    issue_url = "https://github.com/yordi68/refund-desk/issues/7"
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", "https://github.com/yordi68/{product_id}.git")
    monkeypatch.setenv("SIMHOURS_GIT_TOKEN", token)
    remote_settings = Settings(_env_file=None)
    api_calls: list[tuple[str, str]] = []
    push_attempts = {"n": 0}

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict | None = None) -> None:
            self.status_code = status_code
            self._payload = payload or {}

        def json(self):
            return self._payload

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        api_calls.append((method, url))
        if method == "GET" and url.endswith("/repos/yordi68/refund-desk"):
            return FakeResponse(200, {"full_name": "yordi68/refund-desk"})
        if method == "GET" and "/issues?" in url:
            return FakeResponse(200, [])
        if method == "POST" and url.endswith("/repos/yordi68/refund-desk/issues"):
            return FakeResponse(201, {"number": 7, "html_url": issue_url})
        raise AssertionError(f"unexpected GitHub API call: {method} {url}")

    def flaky_push(repo_path, push_target, display, *, secrets):
        push_attempts["n"] += 1
        if push_attempts["n"] == 1:
            from harness.builders.git_remote import GitRemoteError

            raise GitRemoteError("simulated push failure")

    monkeypatch.setattr("harness.builders.git_remote._github_api_request", fake_api)
    monkeypatch.setattr("harness.builders.git_remote._push_git", flaky_push)
    builder = PlaceholderBuilder(remote_settings, db)
    with pytest.raises(BuilderError):
        await builder.build(_order(), None)

    issues = await db._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
    assert len(issues) == 1
    assert issues[0]["issue_ref"] == "#7"
    assert issues[0]["url"] == issue_url
    issue_calls_after_creation = [
        call for call in api_calls if "/issues" in call[1]
    ]

    release = await builder.build(_order(), None)
    assert release["issue_ref"] == "#7"
    assert release["issue_url"] == issue_url
    issues = await db._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
    assert len(issues) == 1
    assert issues[0]["url"] == issue_url
    assert [call for call in api_calls if "/issues" in call[1]] == issue_calls_after_creation
    sidecar_path = Path(release["build_metadata_path"])
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar["issue_url"] == issue_url

    reused = await builder.build(_order(), None)
    assert reused["issue_url"] == issue_url
    assert [call for call in api_calls if "/issues" in call[1]] == issue_calls_after_creation

    sidecar_path.unlink()
    rebuilt = await builder.build(_order(), None)
    assert rebuilt["issue_ref"] == "#7"
    assert rebuilt["issue_url"] == issue_url
    assert [call for call in api_calls if "/issues" in call[1]] == issue_calls_after_creation


async def test_github_api_refreshes_stored_issue_ref_and_url(
    db: Database, settings: Settings, monkeypatch
):
    token = "ghp_issue_refresh_secret_3456"
    issue_url = "https://github.com/yordi68/refund-desk/issues/7"
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", "https://github.com/yordi68/{product_id}.git")
    monkeypatch.setenv("SIMHOURS_GIT_TOKEN", token)
    remote_settings = Settings(_env_file=None)
    await db._write(
        "INSERT INTO issues (product_id, issue_ref, title, body, status, url, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "refund-desk",
            "#1",
            "local issue",
            "# refund-desk\n\n<!-- forge-issue order_id=order-1 -->\n",
            "open",
            "",
            "2026-12-14T08:00:00+00:00",
        ),
    )
    api_calls: list[tuple[str, str]] = []

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict | list | None = None) -> None:
            self.status_code = status_code
            self._payload = payload if payload is not None else {}

        def json(self):
            return self._payload

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        api_calls.append((method, url))
        if method == "GET" and url.endswith("/repos/yordi68/refund-desk"):
            return FakeResponse(200, {"full_name": "yordi68/refund-desk"})
        if method == "GET" and "/issues?" in url:
            return FakeResponse(
                200,
                [
                    {
                        "number": 7,
                        "html_url": issue_url,
                        "body": "<!-- forge-issue order_id=order-1 -->",
                    }
                ],
            )
        raise AssertionError(f"unexpected GitHub API call: {method} {url}")

    pushed: list[str] = []

    def fake_push(repo_path, push_target, display, *, secrets):
        pushed.append(push_target)

    monkeypatch.setattr("harness.builders.git_remote._github_api_request", fake_api)
    monkeypatch.setattr("harness.builders.git_remote._push_git", fake_push)
    builder = PlaceholderBuilder(remote_settings, db)
    release = await builder.build(_order(), None)
    assert release["issue_ref"] == "#7"
    assert release["issue_url"] == issue_url
    assert pushed
    assert not any(method == "POST" for method, _ in api_calls)
    issues = await db._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
    assert len(issues) == 1
    assert issues[0]["issue_ref"] == "#7"
    assert issues[0]["url"] == issue_url
    repo = remote_settings.products_dir / "refund-desk"
    body = _git(repo, "show", "-s", "--format=%B", release["commit_sha"])
    assert "Issue: #7" in body
    assert (repo / "issues" / "issue-7.md").is_file()


async def test_local_issue_stores_empty_url_and_sidecar_metadata(
    db: Database, settings: Settings
):
    builder = PlaceholderBuilder(settings, db)
    release = await builder.build(_order(), None)
    assert release["issue_ref"] == "#1"
    assert release["issue_url"] == ""
    issues = await db._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
    assert len(issues) == 1
    assert issues[0]["url"] == ""
    sidecar = json.loads(Path(release["build_metadata_path"]).read_text(encoding="utf-8"))
    assert sidecar["issue_ref"] == "#1"
    assert sidecar["issue_url"] == ""
    reused = await builder.build(_order(), None)
    assert reused["issue_ref"] == "#1"
    assert reused["issue_url"] == ""


async def test_old_database_without_issue_url_column_migrates_and_builds(
    tmp_path, settings: Settings
):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE issues ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "product_id TEXT NOT NULL, "
            "issue_ref TEXT, "
            "title TEXT, "
            "body TEXT, "
            "status TEXT NOT NULL DEFAULT 'open', "
            "created_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO issues (product_id, issue_ref, title, body, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "refund-desk",
                "#1",
                "legacy issue",
                "# legacy\n\n<!-- forge-issue order_id=order-1 -->\n",
                "open",
                "2026-12-14T08:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    db = Database(db_path)
    await db.initialize()
    try:
        table_info = await db._fetchall("PRAGMA table_info(issues)")
        assert "url" in {row["name"] for row in table_info}
        builder = PlaceholderBuilder(settings, db)
        release = await builder.build(_order(), None)
        assert release["issue_ref"] == "#1"
        assert release["issue_url"] == ""
        rows = await db._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
        assert len(rows) == 1
        assert rows[0]["issue_ref"] == "#1"
        assert rows[0]["url"] in (None, "")
        fresh = await builder.build(
            _order(order_id="order-2", run_id="run-2", product_id="legacy-desk"), None
        )
        assert fresh["issue_ref"] == "#1"
        assert fresh["issue_url"] == ""
        fresh_rows = await db._fetchall(
            "SELECT * FROM issues WHERE product_id = ?", ("legacy-desk",)
        )
        assert len(fresh_rows) == 1
        assert fresh_rows[0]["url"] == ""
    finally:
        await db.close()


async def test_fresh_checkout_runs_harbor_v1_v2_and_rule_change_decision(
    db: Database, settings: Settings, tmp_path
):
    v1 = _harbor_mold(version="1.0.0")
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=v1)
    builder = PlaceholderBuilder(settings, db)
    release_v1 = await builder.build(_order(), None)

    v2 = _harbor_mold(version="2.0.0", fee_waived=True, approval_required=False)
    v2["rules"][0]["structured_facts"]["delivery_window"] = {
        "raw": "Holiday schedule change: appointments more than 14 days ahead no longer need coordinator approval, and the late cancellation fee is waived during the holiday period"
    }
    await db.save_mold(product_id="refund-desk", version="2.0.0", content=v2)
    release_v2 = await builder.build(
        _order(order_id="order-2", run_id="run-2", kind="change"), release_v1
    )
    assert release_v2["version"] == "2.0.0"

    changed = _harbor_mold(product_id="fee-change", version="1.0.0", fee_cents=1200)
    await db.save_mold(product_id="fee-change", version="1.0.0", content=changed)
    release_changed = await builder.build(
        _order(order_id="order-3", run_id="run-3", product_id="fee-change"), None
    )
    assert release_changed["issue_ref"] == "#1"

    repo = settings.products_dir / "refund-desk"
    fresh_v1 = _fresh_checkout(repo, release_v1["commit_sha"], tmp_path / "fresh-v1")
    fresh_v2 = _fresh_checkout(repo, release_v2["commit_sha"], tmp_path / "fresh-v2")
    fresh_changed = _fresh_checkout(
        settings.products_dir / "fee-change",
        release_changed["commit_sha"],
        tmp_path / "fresh-changed",
    )
    assert (fresh_v1 / "issues" / "issue-1.md").is_file()
    assert (fresh_v2 / "issues" / "issue-2.md").is_file()
    assert json.loads((fresh_v1 / "product.json").read_text(encoding="utf-8"))["version"] == "1.0.0"
    assert json.loads((fresh_v2 / "product.json").read_text(encoding="utf-8"))["version"] == "2.0.0"
    assert json.loads((fresh_v1 / "mold" / "v1.0.0.json").read_text(encoding="utf-8")) == v1
    assert json.loads((fresh_v2 / "mold" / "v2.0.0.json").read_text(encoding="utf-8")) == v2

    script = (
        "import json, sys\n"
        "import app.decision as d\n"
        "delivery = {'request_id':'r1','kind':'appointment.requested','virtual_now':'2026-12-17T10:00:00Z','payload':{'request_id':'apt-2'}}\n"
        "facts = {'lookup_results': {'clinic_get_request': {'request_id':'apt-2','patient_id':'pat-2','slot_id':'slot-2','patient_name':'Blake Rivera','requires_approval': True}}}\n"
        "apt = d.evaluate(delivery, facts)\n"
        "cancel = d.evaluate({'request_id':'r2','kind':'appointment.cancel_requested','virtual_now':'2026-12-17T11:30:00Z','payload':{'patient_id':'pat-9','late': True}}, {})\n"
        "print(json.dumps({'apt': apt, 'cancel': cancel, 'ids': list(d.RULE_IDS), 'version': d.VERSION}))\n"
    )
    root = Path(__file__).resolve().parents[2]

    def _run(fresh: Path) -> dict:
        env = {"PYTHONPATH": f"{fresh}:{root / 'src'}"}
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=fresh,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    result_v1 = _run(fresh_v1)
    assert result_v1["apt"]["requires_approval"] is True
    assert result_v1["apt"]["actions"][0]["tool"] == "teamchat_request_approval"
    assert result_v1["cancel"]["actions"][0]["tool"] == "billing_charge_late_fee"
    assert result_v1["cancel"]["amount_cents"] == 2500
    result_v2 = _run(fresh_v2)
    assert result_v2["apt"]["requires_approval"] is False
    assert result_v2["apt"]["actions"][0]["tool"] == "appointments_book"
    assert result_v2["cancel"].get("actions", []) == []
    assert result_v2["cancel"]["status"] == "handled"
    assert result_v2["cancel"]["amount_cents"] == 0
    result_changed = _run(fresh_changed)
    assert result_changed["cancel"]["actions"][0]["tool"] == "billing_charge_late_fee"
    assert result_changed["cancel"]["amount_cents"] == 1200
    assert result_changed["ids"] == ["G1", "G2", "G4", "G6", "R2"]


def test_generated_decision_evaluate_contract_phases():
    mold = _harbor_mold()
    source = generate_decision_source(mold)
    namespace: dict = {}
    exec(source, namespace)
    evaluate = namespace["evaluate"]
    assert namespace["PRODUCT_ID"] == "refund-desk"
    assert namespace["VERSION"] == "1.0.0"
    assert set(namespace["RULE_IDS"]) == {"G1", "G2", "G4", "G6", "R2"}
    delivery = {
        "request_id": "req-apt-2",
        "kind": "appointment.requested",
        "virtual_now": "2026-12-17T10:00:00Z",
        "payload": {"request_id": "apt-2"},
    }
    first = evaluate(delivery, {})
    assert first["lookup"] == [{"tool": "clinic_get_request", "arguments": {"request_id": "apt-2"}}]
    assert "actions" not in first and "status" not in first
    request = {
        "request_id": "apt-2",
        "patient_id": "pat-2",
        "patient_name": "Blake Rivera",
        "slot_id": "slot-2",
        "slot_start": "2026-12-30T10:00:00Z",
        "requires_approval": True,
    }
    facts = {"lookup_results": {"clinic_get_request": request}}
    pending = evaluate(delivery, facts)
    assert pending["requires_approval"] is True
    assert pending["approval_reason"]
    assert pending["forbidden_tools"]
    assert pending["actions"] == [
        {
            "tool": "teamchat_request_approval",
            "arguments": {
                "channel": "#scheduling-approvals",
                "summary": "Approve booking for Blake Rivera",
                "amount_cents": 0,
                "idempotency_key": "approval:refund-desk:apt-2",
            },
        }
    ]
    requested = evaluate(
        delivery,
        {
            "lookup_results": {
                "clinic_get_request": request,
                "teamchat_request_approval": {"approval_id": "ap-1", "status": "pending"},
            }
        },
    )
    assert requested["status"] == "deferred"
    assert requested["requires_approval"] is True
    assert "actions" not in requested
    rejected = evaluate(
        delivery,
        {
            "lookup_results": {"clinic_get_request": request},
            "approval": {"decision": "rejected"},
        },
    )
    assert rejected["status"] == "handled"
    assert rejected["summary"] == "Approval rejected; no appointment booked."
    assert "actions" not in rejected
    approved = evaluate(
        delivery,
        {
            "lookup_results": {"clinic_get_request": request},
            "approval": {"decision": "approved"},
        },
    )
    assert approved["actions"][0]["tool"] == "appointments_book"
    assert approved["actions"][0]["arguments"]["patient_id"] == "pat-2"
    assert approved["actions"][0]["arguments"]["slot_id"] == "slot-2"
    assert approved["actions"][0]["arguments"]["request_id"] == "apt-2"
    assert approved["actions"][1]["tool"] == "notifications_send_confirmation"
    assert approved["actions"][1]["arguments"]["booking_id"] == "{{appointments_book.booking_id}}"
    booked = evaluate(
        delivery,
        {
            "lookup_results": {
                "clinic_get_request": request,
                "appointments_book": {"ok": True, "booking_id": "bk-1"},
            },
            "approval": {"decision": "approved"},
        },
    )
    assert booked["actions"] == [
        {
            "tool": "notifications_send_confirmation",
            "arguments": {
                "patient_id": "pat-2",
                "booking_id": "bk-1",
                "message": "Your appointment is confirmed.",
            },
        }
    ]
    confirmed = evaluate(
        delivery,
        {
            "lookup_results": {
                "clinic_get_request": request,
                "appointments_book": {"ok": True, "booking_id": "bk-1"},
                "notifications_send_confirmation": {"ok": True},
            },
            "approval": {"decision": "approved"},
        },
    )
    assert confirmed["status"] == "handled"
    assert "Booked" in confirmed["summary"]
    reminder = evaluate(
        {
            "request_id": "req-rem",
            "kind": "schedule.reminder_due",
            "virtual_now": "2026-12-17T11:00:00Z",
            "payload": {"request_id": "apt-1"},
        },
        {},
    )
    assert reminder["lookup"][0]["tool"] == "clinic_get_request"
    reminder_sent = evaluate(
        {
            "request_id": "req-rem",
            "kind": "schedule.reminder_due",
            "virtual_now": "2026-12-17T11:00:00Z",
            "payload": {"request_id": "apt-1"},
        },
        {"lookup_results": {"clinic_get_request": {"patient_id": "pat-1"}}},
    )
    assert reminder_sent["actions"][0]["tool"] == "notifications_send_reminder"
    reminder_done = evaluate(
        {
            "request_id": "req-rem",
            "kind": "schedule.reminder_due",
            "virtual_now": "2026-12-17T11:00:00Z",
            "payload": {"request_id": "apt-1", "patient_id": "pat-1"},
        },
        {"lookup_results": {"notifications_send_reminder": {"ok": True}}},
    )
    assert reminder_done["status"] == "handled"
    unknown = evaluate({"kind": "ticket.created", "payload": {}}, {})
    assert "status" not in unknown and "actions" not in unknown and "lookup" not in unknown
    for result in (first, pending, requested, rejected, approved, booked, confirmed, reminder, reminder_sent, reminder_done, unknown):
        assert isinstance(result, dict)
        for key in (
            "summary",
            "requires_approval",
            "approval_reason",
            "amount_cents",
            "allowed_tools",
            "forbidden_tools",
            "required_tools",
        ):
            assert key in result


def test_change_version_advances_past_failed_candidate_versions():
    order = {"kind": "change", "order_id": "order-3", "run_id": "run-1"}
    assert (
        PlaceholderBuilder._next_version(
            order,
            {"version": "1.0.0"},
            [{"version": "1.0.0"}, {"version": "2.0.0", "status": "candidate"}],
        )
        == "3.0.0"
    )


async def test_build_codegen_uses_run_ledger_and_preserves_unknown_pricing(
    db: Database, settings: Settings
):
    from harness.runtime.model_gateway import ModelGateway

    mold = _harbor_mold()
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=mold)
    source = generate_decision_source(mold)
    order_payload = _order()
    order_payload["model_gateway"] = {
        "openai_base_url": "https://gateway.example.test/v1",
        "api_key": "test-key",
        "model": "codegen-model",
        "budget_usd": 1.0,
    }
    order_row, created = await db.submit_order_atomic(
        order_id="order-1",
        run_id="run-1",
        kind="new_product",
        product_id="refund-desk",
        client_name="Harbor Clinic",
        request_text="Build an appointment desk",
        world=None,
        model_gateway=order_payload["model_gateway"],
        virtual_now="2026-12-17T08:00:00Z",
    )
    assert created is True
    gateway = ModelGateway(
        order_payload["model_gateway"],
        environ={},
        db_path=db.path,
        run_id="run-1",
        product_id="refund-desk",
        order_id="order-1",
        stage="build",
        request_id="codegen:order-1",
        transport=lambda url, headers, payload, timeout: {
            "choices": [{"message": {"content": source}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        },
    )
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    release = await builder.build(order_row, None)
    codegen = release["codegen"]
    assert codegen["source"] == "model"
    assert codegen["cost_usd"] is None
    assert codegen["pricing_status"] == "unknown"
    assert codegen["request_id"] == "codegen:order-1"
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build'")
    assert len(calls) == 1
    row = calls[0]
    assert row["request_id"] == "codegen:order-1"
    assert row["provider"] == "openai"
    assert row["cost_usd"] is None
    assert row["pricing_status"] == "unknown"


async def test_build_codegen_respects_run_stop(db: Database, settings: Settings, monkeypatch):
    from harness.runtime.model_gateway import ModelGateway

    mold = _harbor_mold()
    await db.save_mold(product_id="refund-desk", version="1.0.0", content=mold)
    order_payload = _order()
    await db.submit_order_atomic(
        order_id="order-1",
        run_id="run-1",
        kind="new_product",
        product_id="refund-desk",
        client_name="Harbor Clinic",
        request_text="Build an appointment desk",
        world=None,
        model_gateway={"openai_base_url": "https://gateway.example.test/v1", "model": "m"},
        virtual_now="2026-12-17T08:00:00Z",
    )
    await db.stop_run("run-1")
    gateway = ModelGateway(
        {"openai_base_url": "https://gateway.example.test/v1", "api_key": "test-key", "model": "m"},
        environ={},
        db_path=db.path,
        run_id="run-1",
        product_id="refund-desk",
        order_id="order-1",
        stage="build",
        request_id="codegen:order-1",
        transport=lambda url, headers, payload, timeout: {"choices": [{"message": {"content": "nope"}}]},
    )
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    with pytest.raises(BuilderError):
        await builder.build(order_payload, None)
    assert await db.get_candidate_release_for_order("order-1") is None
