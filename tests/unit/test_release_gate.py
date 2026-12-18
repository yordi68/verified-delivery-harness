from __future__ import annotations

import copy
import json
import shutil
import sqlite3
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
from harness.verification.behavior import probe_remote_practice
from harness.verification.fixtures import (
    freight_decision_source,
    harbor_decision_source,
    harbor_mold,
    mutated_mold_threshold,
    rewrite_candidate_with_decision,
    write_candidate_repo,
)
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
        "product_id": "harbor-clinic",
        "kind": "new_product",
        "client_name": "Harbor Clinic",
        "request_text": "Build a clinic scheduling desk.",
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
                "name": "Scheduling window",
                "category": "inputs",
                "statement": "Routine appointments within the next 30 days can be booked directly.",
                "structured_facts": {"days": 30},
                "source": {"conversation_id": conversation_id, "event": "world_ask"},
                "reason": "Stated in a recorded conversation",
            },
            {
                "id": "R2",
                "name": "Approval threshold",
                "category": "approvals",
                "statement": "Appointments more than 30 days ahead require coordinator approval in #scheduling-approvals.",
                "structured_facts": {
                    "days": [30],
                    "keywords": ["approval", "approvals"],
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
        question="What is the scheduling rule?",
        answer="Routine appointments within the next 30 days can be booked directly.",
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
        "product_artifacts": "passed",
        "behavioral_checks": "passed",
        "examiner_checks": "passed",
        "version_semantics": "passed",
        "health": "passed",
    }
    artifacts_check = next(c for c in result["checks"] if c["name"] == "product_artifacts")
    assert artifacts_check["details"]["manifest"]["schema"] == "forge-product-v1"
    behavior_check = next(c for c in result["checks"] if c["name"] == "behavioral_checks")
    assert behavior_check["details"]["passed"] is True

    rows = await _checks_rows(db, order["order_id"])
    gate_rows = [row for row in rows if row["rule_id"] is None]
    rule_rows = [row for row in rows if row["rule_id"] is not None]
    assert [row["check_name"] for row in gate_rows] == [c["name"] for c in result["checks"]]
    examiner = next(c for c in result["checks"] if c["name"] == "examiner_checks")
    row_names = {row["check_name"] for row in rule_rows}
    assert {c["check_name"] for c in examiner["details"]["checks"]} <= row_names
    assert {row["rule_id"] for row in rule_rows} == {"R1", "R2"}
    assert any(name.startswith("behavioral_rule_R1") for name in row_names)
    assert any(name.startswith("behavioral_rule_R2") for name in row_names)
    assert all(row["outcome"] in {"passed", "skipped"} for row in rows)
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
    money_rows = [
        row
        for row in rows
        if row["rule_id"] == "R2" and str(row["check_name"]).startswith("examiner_rule_R2_")
    ]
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
        product_id="harbor-clinic",
        client_name="Harbor Clinic",
        request_text="Build a clinic scheduling desk.",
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
    product_id = "harbor-clinic"
    await db.create_product(
        product_id=product_id,
        run_id="run-1",
        origin_order_id="order-1",
        client_name="Harbor Clinic",
    )
    order_v1 = _order()
    release_v1 = await _build_candidate(db, settings, order_v1, save_mold=False)
    await db.activate_release(product_id=product_id, release_id=release_v1["id"], version="1.0.0")

    change_order, created = await db.submit_order_atomic(
        order_id="order-2",
        run_id="run-2",
        kind="change",
        product_id=product_id,
        client_name="Harbor Clinic",
        request_text="Extend the scheduling window",
        world=None,
        model_gateway=None,
        virtual_now="2026-12-14T12:00:00Z",
    )
    assert created is True
    order_v2 = _order(order_id="order-2", run_id="run-2", kind="change", request_text="Extend the scheduling window")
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
        product_id="harbor-clinic",
        client_name="Harbor Clinic",
        request_text="Build a clinic scheduling desk.",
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
    order = _order(order_id="order-fallback", run_id="run-fallback", product_id="harbor-clinic")
    await db.submit_order_atomic(
        order_id="order-fallback",
        run_id="run-fallback",
        kind="new_product",
        product_id="harbor-clinic",
        client_name="Harbor Clinic",
        request_text="Build a clinic scheduling desk.",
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


def _harbor_order(**overrides):
    order = {
        "order_id": "order-harbor-1",
        "run_id": "run-harbor-1",
        "product_id": "harbor-clinic",
        "kind": "new_product",
        "client_name": "Harbor Clinic",
        "request_text": "Build a clinic scheduling desk.",
    }
    order.update(overrides)
    return order


async def _seed_harbor_conversations(db: Database, order: dict) -> None:
    if await db.list_conversations():
        return
    for index in range(15):
        await db.insert_conversation(
            run_id=order["run_id"],
            order_id=order["order_id"],
            person_id=f"person-{index + 1}",
            question="What are the rules?",
            answer="Rules recorded.",
            virtual_now="2026-12-16T00:00:00Z",
        )


def _change_mold(version: str, order_id: str, base: dict | None = None) -> dict:
    mold = copy.deepcopy(base if base is not None else harbor_mold())
    mold["version"] = version
    mold["kind"] = "change"
    mold["order_id"] = order_id
    mold["change_history"] = [
        {
            "kind": "new_product",
            "version": "1.0.0",
            "order_id": "order-harbor-1",
            "source": {"conversation_id": 10, "event": "world_brief"},
        },
        {
            "kind": "change",
            "version": version,
            "order_id": order_id,
            "source": {"conversation_id": 15, "event": "change_order_received"},
        },
    ]
    refs = list(mold.get("conversation_refs") or [])
    if 15 not in refs:
        refs.append(15)
    mold["conversation_refs"] = refs
    return mold


async def _write_harbor_candidate(
    db: Database,
    settings: Settings,
    order: dict,
    *,
    version: str,
    mold: dict,
    decision_source: str | None = None,
    issue_number: int = 1,
) -> tuple[dict, Path, str]:
    await _seed_harbor_conversations(db, order)
    await db.save_mold(product_id=order["product_id"], version=version, content=mold)
    repo = settings.products_dir / order["product_id"]
    sha = write_candidate_repo(
        repo,
        order=order,
        product_id=order["product_id"],
        version=version,
        mold=mold,
        decision_source=decision_source if decision_source is not None else harbor_decision_source(mold),
        issue_number=issue_number,
    )
    release = await db.create_candidate_release(
        product_id=order["product_id"],
        version=version,
        order_id=order["order_id"],
        run_id=order["run_id"],
        commit_sha=sha,
        repo_url="https://github.com/yordi68/harbor-clinic",
        notes=f"Release {version} from mold {version}",
    )
    return release, repo, sha


async def _seed_freight_conversations(db: Database, order: dict) -> None:
    if await db.list_conversations():
        return
    for index in range(15):
        await db.insert_conversation(
            run_id=order["run_id"],
            order_id=order["order_id"],
            person_id=f"person-{index + 1}",
            question="What are the rules?",
            answer="Rules recorded.",
            virtual_now="2026-12-16T00:00:00Z",
        )


def _freight_release_mold(
    order: dict, version: str, threshold_dollars: float, *, kind: str = "new_product"
) -> dict:
    mold = build_initial_mold(
        order=order,
        version=version,
        brief={
            "client_name": "Freight Co",
            "request_text": "Build a freight dispatch desk.",
        },
        brief_conversation_id=10,
        tools=[
            {
                "name": "freight_dispatch",
                "description": "Dispatch a shipment.",
                "input_schema": {},
            }
        ],
        tools_conversation_id=12,
        answers=[],
        rules=[
            {
                "id": "R1",
                "name": "Approval threshold",
                "category": "approvals",
                "statement": f"Shipping charges above ${threshold_dollars:g} require manager approval.",
                "structured_facts": {
                    "amounts_cents": [int(round(threshold_dollars * 100))],
                },
                "source": {"conversation_id": 11, "event": "world_ask"},
                "reason": "Stated in a recorded conversation",
            },
            {
                "id": "R2",
                "name": "Dispatch exactly once",
                "category": "duplicate_events",
                "statement": "Dispatch a shipment exactly once after approval.",
                "structured_facts": {"keywords": ["approval"]},
                "source": {"conversation_id": 14, "event": "world_ask"},
                "reason": "Stated in a recorded conversation",
            },
        ],
        objectives=[],
        delivery_types=[],
        coverage={"categories": {}},
        defaults=[],
        warnings=[],
        now="2026-12-16T00:00:00Z",
    )
    if kind == "change":
        mold["kind"] = "change"
        mold["order_id"] = order["order_id"]
        mold["run_id"] = order["run_id"]
        mold["change_history"] = [
            {
                "version": "1.0.0",
                "kind": "new_product",
                "order_id": "order-freight-1",
                "run_id": "run-freight-1",
                "created_at": "2026-12-16T00:00:00Z",
                "summary": "Initial discovery for Freight Co",
                "modified_rule_ids": [],
                "source": {"event": "world_brief", "conversation_id": 10},
            },
            {
                "version": version,
                "kind": "change",
                "order_id": order["order_id"],
                "run_id": order["run_id"],
                "created_at": "2026-12-17T00:00:00Z",
                "summary": "Change approval threshold",
                "modified_rule_ids": ["R1"],
                "source": {"event": "change_order_received", "conversation_id": 15},
            },
        ]
    return mold


async def _write_freight_candidate(
    db: Database,
    settings: Settings,
    order: dict,
    *,
    version: str,
    mold: dict,
    decision_source: str,
    issue_number: int = 1,
) -> tuple[dict, Path, str]:
    await _seed_freight_conversations(db, order)
    await db.save_mold(product_id=order["product_id"], version=version, content=mold)
    repo = settings.products_dir / order["product_id"]
    sha = write_candidate_repo(
        repo,
        order=order,
        product_id=order["product_id"],
        version=version,
        mold=mold,
        decision_source=decision_source,
        issue_number=issue_number,
    )
    release = await db.create_candidate_release(
        product_id=order["product_id"],
        version=version,
        order_id=order["order_id"],
        run_id=order["run_id"],
        commit_sha=sha,
        repo_url="https://github.com/yordi68/freight.git",
        notes=f"Release {version} from mold {version}",
    )
    return release, repo, sha


async def test_gate_passes_harbor_product_artifacts_and_behavioral_checks(db, settings):
    order = _harbor_order()
    mold = harbor_mold()
    release, _repo, sha = await _write_harbor_candidate(
        db, settings, order, version="1.0.0", mold=mold
    )

    result = await evaluate_candidate(settings, db, order, release, health_ok=True)

    assert result["gate"] == "passed"
    outcomes = {check["name"]: check["outcome"] for check in result["checks"]}
    assert outcomes["product_artifacts"] == "passed"
    assert outcomes["behavioral_checks"] == "passed"
    artifacts = next(c for c in result["checks"] if c["name"] == "product_artifacts")
    assert artifacts["details"]["manifest"]["schema"] == "forge-product-v1"
    assert artifacts["details"]["issue_file"] == "issues/issue-1.md"
    assert artifacts["details"]["candidate_sha"] == sha
    behavior = next(c for c in result["checks"] if c["name"] == "behavioral_checks")
    details = behavior["details"]
    assert details["candidate_sha"] == sha
    assert details["passed"] is True
    assert details["covered_rule_ids"] == ["G1", "G2", "G3", "G4", "G5", "G6", "R2", "R4", "R5"]
    assert details["uncovered_rule_ids"] == ["R1", "R3"]
    assert {item["rule_id"]: item["reason"] for item in details["uncovered_rules"]} == {
        "R1": "business_objective_not_directly_observable",
        "R3": "runtime_retry_and_transient_failure_behavior",
    }
    assert details["trial_count"] >= 12
    assert details["decision_contract"]["outcome"] == "passed"
    assert details["practice"]["mode"] == "local_isolated"
    assert details["practice"]["live_token_used"] is False
    report_path = Path(details["report_path"])
    assert report_path.is_file()
    assert settings.products_dir not in report_path.parents
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["schema"] == "forge-gate-behavior-report-v1"
    assert report["candidate_sha"] == sha
    assert report["passed"] is True
    assert report["covered_rule_ids"] == details["covered_rule_ids"]
    assert report["uncovered_rule_ids"] == details["uncovered_rule_ids"]
    assert all("check_id" in check and check["candidate_sha"] == sha for check in report["rule_checks"])
    assert any(
        trial["outcome"] in {"passed", "failed", "skipped"}
        for check in report["rule_checks"]
        for trial in check.get("trials") or []
    )

    rows = await _checks_rows(db, order["order_id"])
    behavior_rows = [
        row for row in rows if str(row["check_name"]).startswith("behavioral_rule_")
    ]
    assert len(behavior_rows) == len(mold["rules"])
    by_rule = {row["rule_id"]: row for row in behavior_rows}
    assert by_rule["G1"]["outcome"] == "passed"
    assert by_rule["G2"]["outcome"] == "passed"
    assert by_rule["G6"]["outcome"] == "passed"
    assert by_rule["R2"]["outcome"] == "passed"
    assert by_rule["R5"]["outcome"] == "passed"
    assert by_rule["R1"]["outcome"] == "skipped"
    assert by_rule["R3"]["outcome"] == "skipped"
    g2_details = json.loads(by_rule["G2"]["details_json"])
    assert g2_details["candidate_sha"] == sha
    assert g2_details["rule_id"] == "G2"
    assert g2_details["check_id"].startswith("behavioral_rule_G2_")
    assert g2_details["probe_ids"]
    assert g2_details["trials"]
    r1_details = json.loads(by_rule["R1"]["details_json"])
    assert r1_details["covered"] is False
    assert r1_details["uncovered_reason"] == "business_objective_not_directly_observable"
    aggregate_row = next(row for row in rows if row["check_name"] == "behavioral_checks")
    aggregate_details = json.loads(aggregate_row["details_json"])
    assert aggregate_details["candidate_sha"] == sha
    assert aggregate_details["uncovered_rule_ids"] == ["R1", "R3"]
    assert aggregate_details["report_path"] == str(report_path)


async def test_gate_blocks_wrong_threshold_candidate_and_keeps_v1_live(db, settings, tmp_path, monkeypatch):
    order_v1 = _harbor_order()
    mold_v1 = harbor_mold()
    release_v1, _repo, _sha_v1 = await _write_harbor_candidate(
        db, settings, order_v1, version="1.0.0", mold=mold_v1, issue_number=1
    )
    first = await evaluate_candidate(settings, db, order_v1, release_v1, health_ok=True)
    assert first["gate"] == "passed"
    await db.activate_release(
        product_id=order_v1["product_id"], release_id=release_v1["id"], version="1.0.0"
    )

    order_v2 = _harbor_order(
        order_id="order-v2", run_id="run-v2", kind="change", request_text="Adjust scheduling rules"
    )
    mold_v2 = _change_mold("2.0.0", order_v2["order_id"])
    release_v2, repo, sha_v2 = await _write_harbor_candidate(
        db,
        settings,
        order_v2,
        version="2.0.0",
        mold=mold_v2,
        decision_source=harbor_decision_source(mold_v2),
        issue_number=2,
    )
    correct = await evaluate_candidate(settings, db, order_v2, release_v2, health_ok=True)
    assert correct["gate"] == "passed"
    correct_behavior = next(c for c in correct["checks"] if c["name"] == "behavioral_checks")
    assert correct_behavior["outcome"] == "passed"

    disposable_root = tmp_path / "disposable-work"
    disposable_root.mkdir()
    shutil.copytree(settings.products_dir, disposable_root / "products")
    source_conn = sqlite3.connect(db.path)
    target_conn = sqlite3.connect(disposable_root / "harness.db")
    try:
        source_conn.backup(target_conn)
    finally:
        source_conn.close()
        target_conn.close()
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(disposable_root))
    disposable_settings = Settings(_env_file=None)
    disposable_settings.ensure_dirs()
    disposable_db = Database(disposable_settings.db_path)
    await disposable_db.initialize()
    try:
        cold = await disposable_db.get_release(release_v2["id"])
        assert cold is not None
        assert cold["commit_sha"] == sha_v2
        wrong_source = harbor_decision_source(mold_v2).replace(
            "APPROVAL_DAYS = 14", "APPROVAL_DAYS = 30"
        )
        assert wrong_source != harbor_decision_source(mold_v2)
        disposable_repo = disposable_settings.products_dir / order_v2["product_id"]
        wrong_sha = rewrite_candidate_with_decision(
            disposable_repo,
            order=order_v2,
            version="2.0.0",
            decision_source=wrong_source,
            issue_number=2,
        )
        assert wrong_sha != sha_v2
        await disposable_db.update_release(release_v2["id"], commit_sha=wrong_sha)
        wrong_candidate = await disposable_db.get_release(release_v2["id"])
        assert wrong_candidate is not None

        with pytest.raises(ReleaseGateError) as excinfo:
            await evaluate_candidate(
                disposable_settings, disposable_db, order_v2, wrong_candidate, health_ok=True
            )
        error = excinfo.value
        assert error.result["gate"] == "failed"
        assert error.result["failed_checks"] == ["behavioral_checks"]
        behavior = next(c for c in error.checks if c["name"] == "behavioral_checks")
        assert behavior["outcome"] == "failed"
        assert "G2" in behavior["details"]["failed_rule_ids"]
        assert any("approval_over" in message for message in behavior["details"]["errors"])
        assert behavior["details"]["candidate_sha"] == wrong_sha
        wrong_report_path = Path(behavior["details"]["report_path"])
        assert wrong_report_path.is_file()
        wrong_report = json.loads(wrong_report_path.read_text(encoding="utf-8"))
        assert wrong_report["candidate_sha"] == wrong_sha
        assert wrong_report["passed"] is False
        assert wrong_report["failed_rule_ids"] == ["G2"]

        active = await disposable_db.get_active_release(order_v2["product_id"])
        assert active is not None
        assert active["id"] == release_v1["id"]
        assert active["version"] == "1.0.0"
        assert active["status"] == "active"
        v2_row = await disposable_db.get_release(release_v2["id"])
        assert v2_row is not None
        assert v2_row["status"] == "candidate"
        assert v2_row["switched_live_at"] is None
    finally:
        await disposable_db.close()

    still_active = await db.get_active_release(order_v2["product_id"])
    assert still_active is not None and still_active["version"] == "1.0.0"
    assert repo.exists()


async def test_gate_changed_rule_behavior_requires_matching_candidate_decision(db, settings):
    order_v1 = _harbor_order()
    mold_v1 = harbor_mold()
    release_v1, _repo, _sha = await _write_harbor_candidate(
        db, settings, order_v1, version="1.0.0", mold=mold_v1, issue_number=1
    )
    first = await evaluate_candidate(settings, db, order_v1, release_v1, health_ok=True)
    assert first["gate"] == "passed"
    await db.activate_release(
        product_id=order_v1["product_id"], release_id=release_v1["id"], version="1.0.0"
    )

    order_v2 = _harbor_order(
        order_id="order-v2", run_id="run-v2", kind="change", request_text="Move approval window to 15 days"
    )
    changed_mold = mutated_mold_threshold(
        _change_mold("2.0.0", order_v2["order_id"]), "approval_days"
    )
    correct_source = harbor_decision_source(changed_mold)
    assert "APPROVAL_DAYS = 15" in correct_source
    release_v2, repo, _sha_v2 = await _write_harbor_candidate(
        db,
        settings,
        order_v2,
        version="2.0.0",
        mold=changed_mold,
        decision_source=correct_source,
        issue_number=2,
    )
    correct = await evaluate_candidate(settings, db, order_v2, release_v2, health_ok=True)
    behavior = next(c for c in correct["checks"] if c["name"] == "behavioral_checks")
    assert behavior["outcome"] == "passed"
    assert any(
        "15-day boundary" in str(probe.get("observable") or "")
        for probe in behavior["details"]["probes"]
    )

    stale_source = correct_source.replace("APPROVAL_DAYS = 15", "APPROVAL_DAYS = 14")
    stale_sha = rewrite_candidate_with_decision(
        repo,
        order=order_v2,
        version="2.0.0",
        decision_source=stale_source,
        issue_number=2,
    )
    await db.update_release(release_v2["id"], commit_sha=stale_sha)
    stale_candidate = await db.get_release(release_v2["id"])
    assert stale_candidate is not None
    with pytest.raises(ReleaseGateError) as excinfo:
        await evaluate_candidate(settings, db, order_v2, stale_candidate, health_ok=True)
    failed_behavior = next(c for c in excinfo.value.checks if c["name"] == "behavioral_checks")
    assert failed_behavior["outcome"] == "failed"
    assert "G1" in failed_behavior["details"]["failed_rule_ids"]
    active = await db.get_active_release(order_v2["product_id"])
    assert active is not None and active["version"] == "1.0.0"


async def test_builder_and_probe_inputs_never_include_examiner_specs_from_copied_workspace(
    db, settings, tmp_path, monkeypatch
):
    sentinel = "EXPECTED-ANSWER-SENTINEL-XYZ"
    order = _harbor_order()
    mold = harbor_mold()
    release, _repo, sha = await _write_harbor_candidate(
        db, settings, order, version="1.0.0", mold=mold
    )
    spec_path = settings.examiner_dir / order["product_id"] / "v1.0.0.json"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(
        json.dumps(
            {
                "product_id": order["product_id"],
                "version": "1.0.0",
                "checks": [{"rule_id": "G2", "expected_answer": sentinel}],
            }
        ) + "\n",
        encoding="utf-8",
    )
    assert settings.products_dir not in spec_path.parents

    copied_work = tmp_path / "copied-work"
    copied_work.mkdir()
    shutil.copytree(settings.products_dir, copied_work / "products")
    shutil.copytree(settings.examiner_dir, copied_work / "examiner")
    source_conn = sqlite3.connect(db.path)
    target_conn = sqlite3.connect(copied_work / "harness.db")
    try:
        source_conn.backup(target_conn)
    finally:
        source_conn.close()
        target_conn.close()
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(copied_work))
    copied_settings = Settings(_env_file=None)
    copied_settings.ensure_dirs()
    copied_spec = copied_settings.examiner_dir / order["product_id"] / "v1.0.0.json"
    assert sentinel in copied_spec.read_text(encoding="utf-8")
    copied_db = Database(copied_settings.db_path)
    await copied_db.initialize()
    try:
        copied_release = await copied_db.get_release(release["id"])
        assert copied_release is not None
        result = await evaluate_candidate(
            copied_settings, copied_db, order, copied_release, health_ok=True
        )
        assert result["gate"] == "passed"
        behavior = next(c for c in result["checks"] if c["name"] == "behavioral_checks")
        assert sentinel not in json.dumps(result, ensure_ascii=False, default=str)
        report_text = Path(behavior["details"]["report_path"]).read_text(encoding="utf-8")
        assert sentinel not in report_text
        assert sentinel not in copied_spec.read_text(encoding="utf-8")
        assert copied_settings.products_dir not in copied_spec.parents
        copied_repo = copied_settings.products_dir / order["product_id"]
        assert not any(path.name.startswith("examiner") for path in copied_repo.rglob("*"))
        for path in copied_repo.rglob("*"):
            if path.is_file() and ".git" not in path.parts:
                assert sentinel not in path.read_text(encoding="utf-8", errors="ignore")
        assert sentinel not in _git(copied_repo, "show", sha)
        tree = _git(copied_repo, "ls-tree", "-r", "--name-only", sha).splitlines()
        assert not any("examiner" in item for item in tree)
        rows = await _checks_rows(copied_db, order["order_id"])
        assert sentinel not in json.dumps(rows, ensure_ascii=False, default=str)
    finally:
        await copied_db.close()

    public_contract = {
        "schema": "forge-product-v1",
        "product_id": order["product_id"],
        "version": "1.0.0",
        "entrypoint": "app.server",
        "decision_module": "app.decision",
        "mold": "mold/v1.0.0.json",
        "rules": [rule["id"] for rule in mold["rules"]],
        "issue_ref": "#1",
    }
    builder_inputs = {
        "mold": mold,
        "public_contracts": public_contract,
        "order": {
            "order_id": order["order_id"],
            "run_id": order["run_id"],
            "client_name": order["client_name"],
            "request_text": order["request_text"],
        },
    }
    assert sentinel not in json.dumps(builder_inputs, ensure_ascii=False)
    assert "expected_answer" not in json.dumps(builder_inputs, ensure_ascii=False)


async def test_gate_blocks_missing_product_manifest_and_rule_coverage_gap(db, settings):
    order = _harbor_order()
    mold = harbor_mold()
    release, repo, _sha = await _write_harbor_candidate(
        db, settings, order, version="1.0.0", mold=mold
    )
    (repo / "product.json").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", _commit_message(order, "1.0.0"))
    sha_missing = _git(repo, "rev-parse", "HEAD").strip()
    await db.update_release(release["id"], commit_sha=sha_missing)
    candidate = await db.get_release(release["id"])
    assert candidate is not None
    with pytest.raises(ReleaseGateError) as excinfo:
        await evaluate_candidate(settings, db, order, candidate, health_ok=True)
    error = excinfo.value
    assert "product_artifacts" in error.result["failed_checks"]
    artifacts = next(c for c in error.checks if c["name"] == "product_artifacts")
    assert artifacts["outcome"] == "failed"
    assert any("product.json" in message for message in artifacts["details"]["errors"])
    behavior = next(c for c in error.checks if c["name"] == "behavioral_checks")
    assert behavior["outcome"] == "skipped"
    assert behavior["details"]["reason"] == "skipped_product_artifacts_failed"

    order2 = _harbor_order(order_id="order-coverage", run_id="run-coverage")
    release2, repo2, _sha2 = await _write_harbor_candidate(
        db,
        settings,
        order2,
        version="1.0.0",
        mold=mold,
        issue_number=1,
    )
    source = harbor_decision_source(mold).replace(", 'R5'", "")
    sha3 = rewrite_candidate_with_decision(
        repo2,
        order=order2,
        version="1.0.0",
        decision_source=source,
        issue_number=1,
    )
    await db.update_release(release2["id"], commit_sha=sha3)
    candidate2 = await db.get_release(release2["id"])
    assert candidate2 is not None
    with pytest.raises(ReleaseGateError) as excinfo2:
        await evaluate_candidate(settings, db, order2, candidate2, health_ok=True)
    behavior2 = next(c for c in excinfo2.value.checks if c["name"] == "behavioral_checks")
    assert behavior2["outcome"] == "failed"
    assert behavior2["details"]["decision_contract"]["outcome"] == "failed"
    assert "R5" in behavior2["details"]["decision_contract"]["missing_rule_ids"]
    assert any("RULE_IDS" in message for message in behavior2["details"]["errors"])


async def test_remote_practice_probe_uses_factory_token_practice_reset_only(monkeypatch):
    calls = []

    class FakeWorldClient:
        def __init__(self, mcp_url, token, timeout_seconds=15.0):
            calls.append(("init", mcp_url, token, timeout_seconds))
            self.token = token
            self.reset_count = 0
            self.tool_calls = []
            self.effects = {}

        async def practice_reset(self):
            self.reset_count += 1
            calls.append(("practice_reset", self.token))
            return {"ok": True}

        async def call_tool(self, name, arguments=None):
            self.tool_calls.append(name)
            key = (name, (arguments or {}).get("idempotency_key"))
            if key not in self.effects:
                self.effects[key] = {"booking_id": f"bk-{len(self.effects) + 1}"}
            response = dict(self.effects[key])
            calls.append(("call_tool", self.token, name))
            return response

    import harness.integrations.world as world_module

    monkeypatch.setattr(world_module, "WorldClient", FakeWorldClient)
    order = {
        "order_id": "order-harbor-1",
        "run_id": "run-harbor-1",
        "world": {
            "mcp_url": "http://127.0.0.1:9999/mcp",
            "factory_token": "factory-secret-token",
            "app_token": "live-app-token-must-not-be-used",
        },
    }
    actions = [
        {
            "tool": "appointments_book",
            "arguments": {"patient_id": "pat-1", "slot_id": "slot-1", "idempotency_key": "k1"},
        },
        {
            "tool": "notifications_send_confirmation",
            "arguments": {"patient_id": "pat-1", "booking_id": "b1", "idempotency_key": "k2"},
        },
    ]
    result = await probe_remote_practice(
        order,
        product_id="harbor-clinic",
        version="1.0.0",
        candidate_sha="f" * 40,
        actions=actions,
    )
    assert result["used"] is True
    assert result["mode"] == "remote_factory_practice"
    assert result["role"] == "factory"
    assert result["live_token_used"] is False
    assert result["practice_reset_called"] is True
    assert result["practice_reset_after"] is True
    assert result["actions_executed"] == 4
    assert result["duplicate_check"]["passed"] is True
    assert result["errors"] == []
    tokens = [item[2] for item in calls if item[0] == "init"] + [
        item[1] for item in calls if item[0] in {"practice_reset", "call_tool"}
    ]
    assert tokens and all(token == "factory-secret-token" for token in tokens)
    assert all("live-app-token-must-not-be-used" not in str(item) for item in calls)
    assert sum(1 for item in calls if item[0] == "practice_reset") == 2

    local_only = await probe_remote_practice(
        {"order_id": "o", "run_id": "r"},
        product_id="p",
        version="1.0.0",
        candidate_sha="f" * 40,
        actions=actions,
    )
    assert local_only["used"] is False
    assert local_only["mode"] == "local_isolated"
    assert local_only["live_token_used"] is False


async def test_gate_behavioral_probe_uses_isolated_factory_practice_when_world_available(
    db, settings, monkeypatch
):
    calls = []

    class FakeWorldClient:
        def __init__(self, mcp_url, token, timeout_seconds=15.0):
            calls.append(("init", mcp_url, token))
            self.token = token
            self.effects = {}

        async def practice_reset(self):
            calls.append(("practice_reset", self.token))
            return {"ok": True}

        async def call_tool(self, name, arguments=None):
            calls.append(("call_tool", self.token, name))
            key = (name, (arguments or {}).get("idempotency_key"))
            if key not in self.effects:
                self.effects[key] = {
                    "booking_id": f"bk-{len(self.effects) + 1}",
                    "notification_id": f"nt-{len(self.effects) + 1}",
                }
            return dict(self.effects[key])

    import harness.integrations.world as world_module

    monkeypatch.setattr(world_module, "WorldClient", FakeWorldClient)
    order = _harbor_order()
    order["world"] = {
        "mcp_url": "http://127.0.0.1:9555/mcp",
        "factory_token": "factory-token-only",
        "app_token": "live-token-never-use",
    }
    mold = harbor_mold()
    release, _repo, sha = await _write_harbor_candidate(
        db, settings, order, version="1.0.0", mold=mold
    )

    result = await evaluate_candidate(settings, db, order, release, health_ok=True)

    assert result["gate"] == "passed"
    behavior = next(c for c in result["checks"] if c["name"] == "behavioral_checks")
    remote = behavior["details"]["practice"]["remote"]
    assert remote["used"] is True
    assert remote["mode"] == "remote_factory_practice"
    assert remote["role"] == "factory"
    assert remote["live_token_used"] is False
    assert remote["practice_reset_called"] is True
    assert remote["practice_reset_after"] is True
    assert remote["duplicate_check"]["passed"] is True
    assert remote["errors"] == []
    assert behavior["details"]["candidate_sha"] == sha
    tokens = [item[2] for item in calls if item[0] == "init"] + [
        item[1] for item in calls if item[0] in {"practice_reset", "call_tool"}
    ]
    assert tokens and all(token == "factory-token-only" for token in tokens)
    assert all("live-token-never-use" not in str(item) for item in calls)


async def test_gate_blocks_stale_freight_change_behavior_and_keeps_v1_live(db, settings):
    order_v1 = {
        "order_id": "order-freight-1",
        "run_id": "run-freight-1",
        "product_id": "freight",
        "kind": "new_product",
        "client_name": "Freight Co",
        "request_text": "Build a freight dispatch desk.",
    }
    order_v2 = {
        "order_id": "order-freight-2",
        "run_id": "run-freight-2",
        "product_id": "freight",
        "kind": "change",
        "client_name": "Freight Co",
        "request_text": "Raise the freight approval threshold.",
    }
    mold_v1 = _freight_release_mold(order_v1, "1.0.0", 50)
    release_v1, _repo, sha_v1 = await _write_freight_candidate(
        db,
        settings,
        order_v1,
        version="1.0.0",
        mold=mold_v1,
        decision_source=freight_decision_source(
            product_id="freight", version="1.0.0", threshold_cents=5000
        ),
        issue_number=1,
    )
    first = await evaluate_candidate(settings, db, order_v1, release_v1, health_ok=True)
    assert first["gate"] == "passed"
    assert first["passed"] is True
    await db.activate_release(
        product_id="freight", release_id=release_v1["id"], version="1.0.0"
    )

    mold_v2 = _freight_release_mold(order_v2, "2.0.0", 75, kind="change")
    stale_source = freight_decision_source(
        product_id="freight", version="2.0.0", threshold_cents=5000
    )
    release_v2, _repo2, sha_v2 = await _write_freight_candidate(
        db,
        settings,
        order_v2,
        version="2.0.0",
        mold=mold_v2,
        decision_source=stale_source,
        issue_number=2,
    )
    assert sha_v2 != sha_v1

    with pytest.raises(ReleaseGateError) as excinfo:
        await evaluate_candidate(settings, db, order_v2, release_v2, health_ok=True)
    error = excinfo.value
    assert error.result["gate"] == "failed"
    assert error.result["passed"] is False
    assert error.result["failed_checks"] == ["behavioral_checks"]
    behavior = next(c for c in error.checks if c["name"] == "behavioral_checks")
    assert behavior["outcome"] == "failed"
    details = behavior["details"]
    assert details["candidate_sha"] == sha_v2
    assert details["passed"] is False
    assert "R1" in details["failed_rule_ids"]
    assert details["untested_critical_rule_ids"] == []
    assert details["meaningful_coverage"] is True
    assert details["change_detected"] is True
    assert details["change_coverage"]["detected"] is True
    assert details["change_probe_ids"]
    assert any("approval_within" in message for message in details["errors"])
    report_path = Path(details["report_path"])
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["candidate_sha"] == sha_v2
    assert report["passed"] is False
    assert "R1" in report["failed_rule_ids"]
    assert report["change_detected"] is True

    active = await db.get_active_release("freight")
    assert active is not None
    assert active["id"] == release_v1["id"]
    assert active["version"] == "1.0.0"
    assert active["status"] == "active"
    v2_row = await db.get_release(release_v2["id"])
    assert v2_row is not None
    assert v2_row["status"] == "candidate"
    assert v2_row["switched_live_at"] is None

    rows = await _checks_rows(db, order_v2["order_id"])
    behavior_rows = [
        row
        for row in rows
        if row["check_name"] == "behavioral_checks" and row["outcome"] == "failed"
    ]
    assert len(behavior_rows) == 1
    row_details = json.loads(behavior_rows[0]["details_json"])
    assert row_details["candidate_sha"] == sha_v2
    assert row_details["report_path"] == str(report_path)
    assert row_details["failed_rule_ids"] == details["failed_rule_ids"]
    r1_rows = [
        row
        for row in rows
        if row["rule_id"] == "R1"
        and row["check_name"].startswith("behavioral_rule_R1_")
        and row["outcome"] == "failed"
    ]
    assert len(r1_rows) == 1
    assert json.loads(r1_rows[0]["details_json"])["candidate_sha"] == sha_v2


async def test_remote_practice_probe_selects_discovered_freight_mutating_tool(monkeypatch):
    calls = []

    class FakeWorldClient:
        def __init__(self, mcp_url, token, timeout_seconds=15.0):
            calls.append(("init", mcp_url, token))
            self.token = token
            self.effects = {}

        async def practice_reset(self):
            calls.append(("practice_reset", self.token))
            return {"ok": True}

        async def call_tool(self, name, arguments=None):
            calls.append(("call_tool", self.token, name))
            key = (name, (arguments or {}).get("idempotency_key"))
            if key not in self.effects:
                self.effects[key] = {"effect_id": len(self.effects) + 1, "tool": name}
            return dict(self.effects[key])

    import harness.integrations.world as world_module

    monkeypatch.setattr(world_module, "WorldClient", FakeWorldClient)
    order = {
        "order_id": "order-freight-1",
        "run_id": "run-freight-1",
        "world": {
            "mcp_url": "http://127.0.0.1:9998/mcp",
            "factory_token": "factory-freight-token",
            "app_token": "live-freight-token-must-not-be-used",
        },
    }
    actions = [
        {
            "tool": "freight_dispatch",
            "arguments": {
                "shipment_id": "shipment-1",
                "amount_cents": 5000,
                "idempotency_key": "dispatch:freight:r1",
            },
        },
        {
            "tool": "clinic_get_request",
            "arguments": {"request_id": "r1", "idempotency_key": "lookup:r1"},
        },
    ]
    result = await probe_remote_practice(
        order,
        product_id="freight",
        version="1.0.0",
        candidate_sha="a" * 40,
        actions=actions,
        mutating_tools=["freight_dispatch"],
    )
    assert result["used"] is True
    assert result["mode"] == "remote_factory_practice"
    assert result["role"] == "factory"
    assert result["live_token_used"] is False
    assert result["practice_reset_called"] is True
    assert result["practice_reset_after"] is True
    assert result["actions_executed"] == 2
    assert result["duplicate_check"]["passed"] is True
    assert result["errors"] == []
    tool_calls = [item for item in calls if item[0] == "call_tool"]
    assert len(tool_calls) == 2
    assert all(item[2] == "freight_dispatch" for item in tool_calls)
    tokens = [item[2] for item in calls if item[0] == "init"] + [
        item[1] for item in calls if item[0] in {"practice_reset", "call_tool"}
    ]
    assert tokens and all(token == "factory-freight-token" for token in tokens)
    assert all("live-freight-token-must-not-be-used" not in str(item) for item in calls)
