from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.builders.placeholder import PlaceholderBuilder
from harness.builders.product_codegen import generate_decision_source
from harness.config import Settings
from harness.discovery.mold import build_initial_mold
from harness.evidence.ledger import EvidenceLedger
from harness.orchestration.orchestrator import Orchestrator
from harness.storage.database import Database
from harness.verification.release_gate import ReleaseGateError, evaluate_candidate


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


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _commit_message(order: dict, version: str, *, omit: tuple[str, ...] = ()) -> str:
    lines = ["feat: release metadata", ""]
    trailers = {
        "Issue": "Issue: #1",
        "Run": f"Run: {order['run_id']}",
        "Order": f"Order: {order['order_id']}",
        "Stage": "Stage: build",
        "Mold": f"Mold: {version}",
    }
    for key, line in trailers.items():
        if key not in omit:
            lines.append(line)
    return "\n".join(lines) + "\n"


def _valid_mold(order: dict, version: str, conversation_id: int) -> dict:
    return build_initial_mold(
        order=order,
        version=version,
        brief={
            "client_name": order.get("client_name"),
            "request_text": order.get("request_text"),
        },
        brief_conversation_id=conversation_id,
        tools=[],
        tools_conversation_id=None,
        answers=[],
        rules=[
            {
                "id": "R1",
                "name": "Refund window",
                "category": "inputs",
                "statement": "Returns within 30 days are eligible for a refund.",
                "structured_facts": {"days": 30},
                "source": {"conversation_id": conversation_id, "event": "world_ask"},
                "reason": "Stated in a recorded conversation",
            },
            {
                "id": "R2",
                "name": "Approval threshold",
                "category": "approvals",
                "statement": "Refunds above $250 require manager approval.",
                "structured_facts": {
                    "amounts_cents": [25000],
                    "approval_limit_cents": 25000,
                    "inclusive": False,
                },
                "source": {"conversation_id": conversation_id, "event": "world_ask"},
                "reason": "Stated in a recorded conversation",
            },
        ],
        objectives=[],
        delivery_types=[],
        defaults=[],
        coverage={"categories": {}},
        warnings=[],
        now="2026-12-14T08:00:00+00:00",
    )


async def _seed_valid_mold(db: Database, order: dict, version: str) -> dict:
    cid = await db.insert_conversation(
        run_id=order["run_id"],
        order_id=order["order_id"],
        person_id="client-1",
        question="What is the refund window?",
        answer="Returns within 30 days are eligible for a refund.",
        virtual_now="2026-12-14T08:00:00Z",
    )
    mold = _valid_mold(order, version, cid)
    await db.save_mold(product_id=order["product_id"], version=version, content=mold)
    return mold


async def _build_candidate(
    db: Database,
    settings: Settings,
    order: dict,
    *,
    version: str = "1.0.0",
    save_mold: bool = True,
    active_release: dict | None = None,
) -> dict:
    if save_mold:
        await _seed_valid_mold(db, order, version)
    builder = PlaceholderBuilder(settings, db)
    return await builder.build(order, active_release)


async def _rewrite_commit(
    db: Database,
    settings: Settings,
    order: dict,
    release: dict,
    message: str,
    *,
    allow_empty: bool = False,
) -> dict:
    repo = settings.products_dir / order["product_id"]
    _git(repo, "add", "-A")
    args = ["commit", "-q", "-m", message]
    if allow_empty:
        args.insert(1, "--allow-empty")
    _git(repo, *args)
    sha = _git(repo, "rev-parse", "HEAD").strip()
    await db.update_release(release["id"], commit_sha=sha)
    updated = await db.get_release(release["id"])
    assert updated is not None
    return updated


async def _write_and_commit_mold(
    db: Database,
    settings: Settings,
    order: dict,
    release: dict,
    mold: dict,
) -> dict:
    await db.save_mold(product_id=order["product_id"], version=release["version"], content=mold)
    repo = settings.products_dir / order["product_id"]
    mold_path = repo / "mold" / f"v{release['version']}.json"
    mold_path.write_text(json.dumps(mold, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    message = (
        f"feat: release {release['version']} from mold {release['version']}\n\n"
        f"Issue: #1\nRun: {order['run_id']}\nOrder: {order['order_id']}\n"
        f"Stage: build\nMold: {release['version']}\n"
    )
    return await _rewrite_commit(db, settings, order, release, message)


async def _checks_rows(db: Database, order_id: str) -> list[dict]:
    rows = await db._fetchall(
        "SELECT * FROM checks WHERE order_id = ? ORDER BY id", (order_id,)
    )
    return [dict(row) for row in rows]


async def _fail_gate(
    db: Database,
    settings: Settings,
    order: dict,
    candidate: dict,
    *,
    health_ok: bool | None = True,
) -> ReleaseGateError:
    with pytest.raises(ReleaseGateError) as excinfo:
        await evaluate_candidate(settings, db, order, candidate, health_ok=health_ok)
    error = excinfo.value
    assert isinstance(error, RuntimeError)
    assert error.result["gate"] == "failed"
    assert error.result["passed"] is False
    assert error.result["failed_checks"]
    return error


async def test_gate_passes_normal_discovery_build_and_persists_checks(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order)

    result = await evaluate_candidate(settings, db, order, release, health_ok=True)

    assert result["gate"] == "passed"
    assert result["passed"] is True
    assert result["failed_checks"] == []
    outcomes = {check["name"]: check["outcome"] for check in result["checks"]}
    assert outcomes == {
        "release_shape": "passed",
        "repo_traceability": "passed",
        "mold_artifact": "passed",
        "commit_trailers": "passed",
        "mold_traceability": "passed",
        "examiner_checks": "passed",
        "version_semantics": "passed",
        "health": "passed",
    }

    rows = await _checks_rows(db, order["order_id"])
    gate_rows = [row for row in rows if row["rule_id"] is None]
    rule_rows = [row for row in rows if row["rule_id"] is not None]
    assert [row["check_name"] for row in gate_rows] == [c["name"] for c in result["checks"]]
    examiner = next(c for c in result["checks"] if c["name"] == "examiner_checks")
    assert [row["check_name"] for row in rule_rows] == [
        c["check_name"] for c in examiner["details"]["checks"]
    ]
    assert [row["rule_id"] for row in rule_rows] == ["R1", "R2"]
    assert all(row["outcome"] == "passed" for row in rows)
    assert all(row["product_id"] == order["product_id"] for row in rows)
    assert all(row["version"] == "1.0.0" for row in rows)
    assert all(row["run_id"] == order["run_id"] for row in rows)


async def test_gate_writes_examiner_specs_outside_product_repo_and_records_money_runs(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order)

    result = await evaluate_candidate(settings, db, order, release, health_ok=True)

    examiner = next(c for c in result["checks"] if c["name"] == "examiner_checks")
    details = examiner["details"]
    assert details["passed"] is True
    assert details["rule_count"] == 2
    spec_path = Path(details["spec_path"])
    assert spec_path == settings.examiner_dir / order["product_id"] / "v1.0.0.json"
    assert spec_path.exists()
    assert settings.products_dir not in spec_path.parents
    repo = settings.products_dir / order["product_id"]
    assert not any(path.name.startswith("examiner") for path in repo.rglob("*"))
    spec_doc = json.loads(spec_path.read_text(encoding="utf-8"))
    assert spec_doc["product_id"] == order["product_id"]
    assert spec_doc["version"] == "1.0.0"
    assert spec_doc["rule_count"] == 2
    assert spec_doc["generated_at"]
    assert spec_doc["coverage"]["rule_ids"] == ["R1", "R2"]
    assert spec_doc["coverage"]["missing_rule_ids"] == []
    checks = {check["rule_id"]: check for check in details["checks"]}
    assert checks["R2"]["repeat_runs"] == 2
    assert len(checks["R2"]["runs"]) == 2
    assert all(run["outcome"] == "passed" for run in checks["R2"]["runs"])
    assert checks["R1"]["repeat_runs"] == 1
    rows = await _checks_rows(db, order["order_id"])
    money_rows = [row for row in rows if row["rule_id"] == "R2"]
    assert len(money_rows) == 1
    money_details = json.loads(money_rows[0]["details_json"])
    assert money_details["repeat_runs"] == 2
    assert len(money_details["runs"]) == 2


async def test_gate_fails_when_examiner_structured_facts_check_fails(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order)
    saved = await db.get_mold(order["product_id"], "1.0.0")
    assert saved is not None
    mold = saved["content"]
    r1 = next(rule for rule in mold["rules"] if rule["id"] == "R1")
    r1["structured_facts"]["days"] = 60
    candidate = await _write_and_commit_mold(db, settings, order, release, mold)

    error = await _fail_gate(db, settings, order, candidate)
    artifact = next(c for c in error.checks if c["name"] == "mold_artifact")
    assert artifact["outcome"] == "passed"
    trace = next(c for c in error.checks if c["name"] == "mold_traceability")
    assert trace["outcome"] == "passed"
    examiner = next(c for c in error.checks if c["name"] == "examiner_checks")
    assert examiner["outcome"] == "failed"
    assert examiner["details"]["failed_rules"] == ["R1"]
    assert any("structured_facts.days" in message for message in examiner["details"]["errors"])
    rows = await _checks_rows(db, order["order_id"])
    failed_rule_rows = [
        row for row in rows if row["rule_id"] == "R1" and row["outcome"] == "failed"
    ]
    assert len(failed_rule_rows) == 1
    assert failed_rule_rows[0]["check_name"].startswith("examiner_rule_R1_")
    assert any(row["check_name"] == "examiner_checks" and row["outcome"] == "failed" for row in rows)


async def test_gate_passes_change_order_major_version_bump(db, settings):
    order_v1 = _order()
    release_v1 = await _build_candidate(db, settings, order_v1)
    await db.activate_release(
        product_id=order_v1["product_id"], release_id=release_v1["id"], version="1.0.0"
    )

    order_v2 = _order(order_id="order-2", run_id="run-2", kind="change")
    release_v2 = await _build_candidate(
        db,
        settings,
        order_v2,
        version="2.0.0",
        active_release=release_v1,
    )
    assert release_v2["version"] == "2.0.0"

    result = await evaluate_candidate(settings, db, order_v2, release_v2, health_ok=True)
    assert result["gate"] == "passed"
    outcomes = {check["name"]: check["outcome"] for check in result["checks"]}
    assert outcomes["version_semantics"] == "passed"
    version_check = next(c for c in result["checks"] if c["name"] == "version_semantics")
    assert version_check["details"]["previous_versions"] == ["1.0.0"]


async def test_change_order_without_previous_release_allows_version(db, settings):
    order = _order(order_id="order-change-no-prev", run_id="run-change-no-prev", kind="change")
    release = await _build_candidate(db, settings, order, version="1.0.0")
    result = await evaluate_candidate(settings, db, order, release, health_ok=True)
    assert result["gate"] == "passed"
    version_check = next(c for c in result["checks"] if c["name"] == "version_semantics")
    assert version_check["details"]["reason"] == "no_previous_release"


@pytest.mark.parametrize(
    "repo_url",
    [None, "", "http://github.com/example/repo", "file:///tmp/repo", "https://bad url"],
)
async def test_gate_fails_missing_or_invalid_repo_url(db, settings, repo_url):
    order = _order()
    release = await _build_candidate(db, settings, order)
    await db.update_release(release["id"], repo_url=repo_url)
    candidate = await db.get_release(release["id"])
    assert candidate is not None

    error = await _fail_gate(db, settings, order, candidate)
    shape = next(c for c in error.checks if c["name"] == "release_shape")
    assert shape["outcome"] == "failed"
    assert any("repo_url" in message for message in shape["details"]["errors"])

    rows = await _checks_rows(db, order["order_id"])
    assert any(row["check_name"] == "release_shape" and row["outcome"] == "failed" for row in rows)


async def test_gate_fails_mismatched_commit(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order)
    await db.update_release(release["id"], commit_sha="b" * 40)
    candidate = await db.get_release(release["id"])
    assert candidate is not None

    error = await _fail_gate(db, settings, order, candidate)
    repo_check = next(c for c in error.checks if c["name"] == "repo_traceability")
    assert repo_check["outcome"] == "failed"
    assert any("HEAD" in message for message in repo_check["details"]["errors"])


@pytest.mark.parametrize("tamper", ["tampered", "missing"])
async def test_gate_fails_tampered_or_missing_committed_mold(db, settings, tamper):
    order = _order()
    release = await _build_candidate(db, settings, order)
    repo = settings.products_dir / order["product_id"]
    mold_path = repo / "mold" / "v1.0.0.json"
    if tamper == "missing":
        mold_path.unlink()
    else:
        data = json.loads(mold_path.read_text(encoding="utf-8"))
        data["tampered"] = True
        data["rules"][0]["statement"] = "Tampered committed statement."
        mold_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    candidate = await _rewrite_commit(
        db,
        settings,
        order,
        release,
        _commit_message(order, "1.0.0"),
    )

    error = await _fail_gate(db, settings, order, candidate)
    artifact = next(c for c in error.checks if c["name"] == "mold_artifact")
    assert artifact["outcome"] == "failed"
    expected = "does not match" if tamper == "tampered" else "missing from commit"
    assert any(expected in message for message in artifact["details"]["errors"])
    repo_check = next(c for c in error.checks if c["name"] == "repo_traceability")
    assert repo_check["outcome"] == "passed"
    examiner = next(c for c in error.checks if c["name"] == "examiner_checks")
    if tamper == "tampered":
        assert examiner["outcome"] == "failed"
        assert "R1" in examiner["details"]["failed_rules"]


async def test_gate_fails_missing_mold_in_database(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order)
    repo = settings.products_dir / order["product_id"]
    mold_path = repo / "mold" / "v1.0.0.json"
    data = json.loads(mold_path.read_text(encoding="utf-8"))
    data["rules"][0]["statement"] = "Changed after discovery"
    mold_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    await db._write("DELETE FROM molds WHERE product_id = ? AND version = ?", (order["product_id"], "1.0.0"))
    candidate = await _rewrite_commit(
        db,
        settings,
        order,
        release,
        _commit_message(order, "1.0.0"),
    )

    error = await _fail_gate(db, settings, order, candidate)
    artifact = next(c for c in error.checks if c["name"] == "mold_artifact")
    assert artifact["outcome"] == "failed"
    assert any("no saved mold" in message for message in artifact["details"]["errors"])


async def test_gate_fails_duplicate_rule_ids_and_invalid_traceability(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order)
    saved = await db.get_mold(order["product_id"], "1.0.0")
    assert saved is not None
    mold = saved["content"]
    mold["rules"].append(dict(mold["rules"][0]))
    candidate = await _write_and_commit_mold(db, settings, order, release, mold)

    error = await _fail_gate(db, settings, order, candidate)
    artifact = next(c for c in error.checks if c["name"] == "mold_artifact")
    assert artifact["outcome"] == "passed"
    trace = next(c for c in error.checks if c["name"] == "mold_traceability")
    assert trace["outcome"] == "failed"
    assert any("duplicate rule id R1" in problem for problem in trace["details"]["problems"])


async def test_gate_fails_structural_mold_traceability(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order)
    saved = await db.get_mold(order["product_id"], "1.0.0")
    assert saved is not None
    mold = saved["content"]
    mold["rules"][0].pop("reason", None)
    candidate = await _write_and_commit_mold(db, settings, order, release, mold)

    error = await _fail_gate(db, settings, order, candidate)
    trace = next(c for c in error.checks if c["name"] == "mold_traceability")
    assert trace["outcome"] == "failed"
    assert any("missing a reason" in problem for problem in trace["details"]["problems"])


async def test_gate_fails_missing_commit_trailer(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order)
    candidate = await _rewrite_commit(
        db,
        settings,
        order,
        release,
        _commit_message(order, "1.0.0", omit=("Mold",)),
        allow_empty=True,
    )

    error = await _fail_gate(db, settings, order, candidate)
    trailer = next(c for c in error.checks if c["name"] == "commit_trailers")
    assert trailer["outcome"] == "failed"
    assert "Mold: 1.0.0" in trailer["details"]["missing"]
    artifact = next(c for c in error.checks if c["name"] == "mold_artifact")
    assert artifact["outcome"] == "passed"


async def test_gate_fails_wrong_new_product_and_change_versions(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order)
    wrong_new = {**release, "version": "2.0.0"}
    error = await _fail_gate(db, settings, order, wrong_new)
    version_check = next(c for c in error.checks if c["name"] == "version_semantics")
    assert version_check["outcome"] == "failed"
    assert any("must be 1.0.0" in message for message in version_check["details"]["errors"])

    await db.activate_release(
        product_id=order["product_id"], release_id=release["id"], version="1.0.0"
    )
    change_order = _order(order_id="order-2", run_id="run-2", kind="change")
    change_release = await _build_candidate(
        db,
        settings,
        change_order,
        version="2.0.0",
        active_release=release,
    )
    wrong_change = {**change_release, "version": "1.0.0"}
    error_change = await _fail_gate(db, settings, change_order, wrong_change)
    version_check = next(c for c in error_change.checks if c["name"] == "version_semantics")
    assert version_check["outcome"] == "failed"
    assert any("differ" in message for message in version_check["details"]["errors"])
    assert any("greater" in message for message in version_check["details"]["errors"])
    assert any("major version bump" in message for message in version_check["details"]["errors"])


async def test_gate_skips_traceability_for_legacy_placeholder_fallback(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order, save_mold=False)

    result = await evaluate_candidate(settings, db, order, release, health_ok=True)
    assert result["gate"] == "passed"
    outcomes = {check["name"]: check["outcome"] for check in result["checks"]}
    assert outcomes["mold_traceability"] == "skipped"
    assert outcomes["mold_artifact"] == "passed"
    assert outcomes["examiner_checks"] == "passed"
    trace = next(c for c in result["checks"] if c["name"] == "mold_traceability")
    assert trace["details"]["reason"] == "skipped_legacy_placeholder"
    examiner = next(c for c in result["checks"] if c["name"] == "examiner_checks")
    assert examiner["details"]["skipped"] is True
    assert examiner["details"]["skipped_legacy_placeholder"] is True
    assert examiner["details"]["reason"] == "no_rules_legacy_placeholder"

    rows = await _checks_rows(db, order["order_id"])
    skipped = [row for row in rows if row["check_name"] == "mold_traceability"]
    assert len(skipped) == 1 and skipped[0]["outcome"] == "skipped"
    assert json.loads(skipped[0]["details_json"])["reason"] == "skipped_legacy_placeholder"


async def test_gate_fails_failed_health_check_and_keeps_health_note(db, settings):
    order = _order()
    release = await _build_candidate(db, settings, order)

    with pytest.raises(ReleaseGateError) as excinfo:
        await evaluate_candidate(settings, db, order, release, health_ok=False)
    error = excinfo.value
    assert str(error) == "candidate 1.0.0 failed health check"
    health = next(c for c in error.checks if c["name"] == "health")
    assert health["outcome"] == "failed"
    rows = await _checks_rows(db, order["order_id"])
    assert any(row["check_name"] == "health" and row["outcome"] == "failed" for row in rows)


class _FakeManager:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.started: list[int] = []
        self.health_calls = 0
        self.activated: list[int] = []

    async def start_candidate(self, release: dict) -> dict:
        self.started.append(release["id"])
        return release

    async def check_health(self, release: dict) -> bool:
        self.health_calls += 1
        return True

    async def activate(self, release: dict) -> dict:
        self.activated.append(release["id"])
        await self.db.activate_release(
            product_id=release["product_id"],
            release_id=release["id"],
            version=release["version"],
        )
        refreshed = await self.db.get_release(release["id"])
        assert refreshed is not None
        return refreshed

    def release_to_public_dict(self, release: dict) -> dict:
        return {"product_id": release["product_id"], "version": release["version"]}


async def test_orchestrator_test_stage_records_gate_checks(db, settings):
    order_row, created = await db.submit_order_atomic(
        order_id="order-1",
        run_id="run-1",
        kind="new_product",
        product_id="refund-desk",
        client_name="Halden Trail",
        request_text="Build a refund desk",
        world=None,
        model_gateway=None,
        virtual_now="2026-12-14T08:00:00Z",
    )
    assert created is True
    order = _order()
    await _seed_valid_mold(db, order, "1.0.0")
    builder = PlaceholderBuilder(settings, db)
    await builder.build(order, None)
    await db.update_order("order-1", state="testing", stage="verification")
    order = await db.get_order("order-1")
    assert order is not None
    manager = _FakeManager(db)
    orchestrator = Orchestrator(settings, db, manager, EvidenceLedger(settings, db))

    await orchestrator.process_order(order)

    final = await db.get_order("order-1")
    assert final is not None and final["state"] == "live"
    assert manager.activated
    stages = await db.list_stage_runs("run-1")
    test_entry = next(entry for entry in stages if entry["stage"] == "test")
    assert test_entry["outcome"] == "succeeded"
    details = json.loads(test_entry["details_json"])
    assert details["gate"] == "passed"
    assert details["health"] is True
    assert details["check_outcomes"]["health"] == "passed"
    assert details["check_outcomes"]["mold_traceability"] == "passed"
    assert details["check_outcomes"]["examiner_checks"] == "passed"
    assert {check["name"] for check in details["checks"]} >= {
        "release_shape",
        "repo_traceability",
        "mold_artifact",
        "commit_trailers",
        "mold_traceability",
        "examiner_checks",
        "version_semantics",
        "health",
    }


async def test_orchestrator_gate_failure_keeps_active_release_and_records_ledger(db, settings):
    product_id = "refund-desk"
    await db.create_product(
        product_id=product_id,
        run_id="run-1",
        origin_order_id="order-1",
        client_name="Halden Trail",
    )
    order_v1 = _order()
    release_v1 = await _build_candidate(db, settings, order_v1, save_mold=False)
    await db.activate_release(product_id=product_id, release_id=release_v1["id"], version="1.0.0")

    change_order, created = await db.submit_order_atomic(
        order_id="order-2",
        run_id="run-2",
        kind="change",
        product_id=product_id,
        client_name="Halden Trail",
        request_text="Extend the refund window",
        world=None,
        model_gateway=None,
        virtual_now="2026-12-14T12:00:00Z",
    )
    assert created is True
    order_v2 = _order(order_id="order-2", run_id="run-2", kind="change", request_text="Extend the refund window")
    release_v2 = await _build_candidate(
        db,
        settings,
        order_v2,
        save_mold=False,
        active_release=release_v1,
    )
    assert release_v2["version"] == "2.0.0"
    await db.update_release(release_v2["id"], repo_url="http://insecure.example/repo")
    await db.update_order("order-2", state="testing", stage="verification")
    stored = await db.get_order("order-2")
    assert stored is not None
    manager = _FakeManager(db)
    orchestrator = Orchestrator(settings, db, manager, EvidenceLedger(settings, db))

    await orchestrator.process_order(stored)

    assert manager.health_calls == 1
    assert manager.activated == []
    final = await db.get_order("order-2")
    assert final is not None
    assert final["state"] == "failed"
    assert final["stage"] == "failed"
    assert "release gate failed" in (final["note"] or "")
    assert "repo_url" in (final["note"] or "")

    active = await db.get_active_release(product_id)
    assert active is not None
    assert active["id"] == release_v1["id"]
    assert active["version"] == "1.0.0"
    candidate = await db.get_release(release_v2["id"])
    assert candidate is not None and candidate["status"] == "candidate"

    stages = await db.list_stage_runs("run-2")
    test_entry = next(entry for entry in stages if entry["stage"] == "test")
    assert test_entry["outcome"] == "failed"
    details = json.loads(test_entry["details_json"])
    assert details["gate"] == "failed"
    assert details["check_outcomes"]["release_shape"] == "failed"
    assert details["check_outcomes"]["health"] == "passed"
    failed_check = next(
        check for check in details["checks"] if check["name"] == "release_shape"
    )
    assert failed_check["outcome"] == "failed"

    rows = await _checks_rows(db, "order-2")
    assert len(rows) == len(details["checks"])
    assert any(row["check_name"] == "release_shape" and row["outcome"] == "failed" for row in rows)
    assert any(row["check_name"] == "mold_traceability" and row["outcome"] == "skipped" for row in rows)


class _StaticCodegenGateway:
    model = "fake-model"
    provider = "fake"
    configured = True

    def __init__(self, source: str) -> None:
        self.source = source
        self.calls = 0

    def complete(self, messages, **kwargs):
        self.calls += 1
        return SimpleNamespace(
            text=self.source,
            model="fake-model",
            provider="fake",
            input_tokens=12,
            output_tokens=7,
            cost_usd=0.003,
        )


async def test_orchestrator_build_stage_ledger_records_codegen_issue_and_artifacts(
    db: Database, settings: Settings
):
    order = _order()
    order_row, created = await db.submit_order_atomic(
        order_id="order-1",
        run_id="run-1",
        kind="new_product",
        product_id="refund-desk",
        client_name="Halden Trail",
        request_text="Build a refund desk",
        world=None,
        model_gateway=None,
        virtual_now="2026-12-14T08:00:00Z",
    )
    assert created is True
    mold = await _seed_valid_mold(db, order, "1.0.0")
    source = generate_decision_source(mold)
    gateway = _StaticCodegenGateway(source)
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    await db.update_order("order-1", state="building", stage="implementation")
    stored = await db.get_order("order-1")
    assert stored is not None
    manager = _FakeManager(db)
    orchestrator = Orchestrator(settings, db, manager, EvidenceLedger(settings, db), builder=builder)
    await orchestrator.process_order(stored)
    final = await db.get_order("order-1")
    assert final is not None and final["state"] == "live"
    assert gateway.calls == 1
    stages = await db.list_stage_runs("run-1")
    build_entry = next(entry for entry in stages if entry["stage"] == "build")
    candidate = await db.get_candidate_release_for_order("order-1")
    assert candidate is not None
    assert build_entry["issue_id"] == "#1"
    assert build_entry["model"] == "fake-model"
    assert build_entry["input_tokens"] == 12
    assert build_entry["output_tokens"] == 7
    assert abs(float(build_entry["cost_usd"]) - 0.003) < 1e-9
    assert build_entry["duration_ms"] >= 0
    assert build_entry["outcome"] == "succeeded"
    assert build_entry["commit_sha"] == candidate["commit_sha"]
    details = json.loads(build_entry["details_json"])
    assert details["issue_id"] == "#1"
    assert details["issue_file"] == "issues/issue-1.md"
    assert details["codegen"]["source"] == "model"
    assert details["codegen"]["model"] == "fake-model"
    assert details["codegen"]["input_tokens"] == 12
    assert details["codegen"]["output_tokens"] == 7
    assert details["codegen_source"] == "model"
    assert details["manifest"]["schema"] == "forge-product-v1"
    assert details["manifest"]["decision_module"] == "app.decision"
    assert details["manifest"]["issue_ref"] == "#1"
    assert details["entrypoint"] == "app.server"
    assert details["decision_module"] == "app.decision"
    assert len(details["decision_hash"]) == 64
    assert details["decision_hash"] == details["codegen"]["decision_sha256"]
    assert details["remote_verified"] is False
    assert details["placeholder"] is False
    assert details["commit_sha"] == candidate["commit_sha"]
    assert details["version"] == "1.0.0"
    assert details["repo_url"] == candidate["repo_url"]
    model_calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build'")
    assert len(model_calls) == 1
    assert model_calls[0]["model"] == "fake-model"
    assert model_calls[0]["input_tokens"] == 12
    assert model_calls[0]["output_tokens"] == 7
    assert abs(float(model_calls[0]["cost_usd"]) - 0.003) < 1e-9


async def test_orchestrator_build_stage_ledger_records_template_fallback_source(
    db: Database, settings: Settings
):
    order = _order(order_id="order-fallback", run_id="run-fallback", product_id="fallback-desk")
    await db.submit_order_atomic(
        order_id="order-fallback",
        run_id="run-fallback",
        kind="new_product",
        product_id="fallback-desk",
        client_name="Harbor Clinic",
        request_text="Build a desk",
        world=None,
        model_gateway=None,
        virtual_now="2026-12-14T08:00:00Z",
    )
    await _seed_valid_mold(db, order, "1.0.0")
    builder = PlaceholderBuilder(settings, db)
    await db.update_order("order-fallback", state="building", stage="implementation")
    stored = await db.get_order("order-fallback")
    assert stored is not None
    manager = _FakeManager(db)
    orchestrator = Orchestrator(settings, db, manager, EvidenceLedger(settings, db), builder=builder)
    await orchestrator.process_order(stored)
    stages = await db.list_stage_runs("run-fallback")
    build_entry = next(entry for entry in stages if entry["stage"] == "build")
    assert build_entry["issue_id"] == "#1"
    assert build_entry["model"] == "deterministic-template"
    assert build_entry["input_tokens"] == 0
    assert build_entry["output_tokens"] == 0
    assert build_entry["cost_usd"] == 0.0
    assert build_entry["outcome"] == "succeeded"
    details = json.loads(build_entry["details_json"])
    assert details["codegen"]["source"] == "deterministic_template"
    assert details["codegen"]["outcome"] == "fallback_no_gateway"
    assert details["codegen_source"] == "deterministic_template"
    assert details["entrypoint"] == "app.server"
    assert len(details["decision_hash"]) == 64
