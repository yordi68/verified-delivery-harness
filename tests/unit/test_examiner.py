from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from harness.config import Settings
from harness.discovery.mold import build_initial_mold
from harness.discovery.requirements import extract_rule_candidates, merge_rule_lists
from harness.sim.generic_world import ANSWERS, PEOPLE
from harness.storage.database import Database
from harness.verification.examiner import (
    MONEY_MOVING_CATEGORIES,
    evaluate_checks,
    generate_checks,
    planted_bug_mutations,
    run_mutation_suite,
    write_check_specs,
)
from tests.unit.test_discovery_mold import make_halden_v1


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work"))
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dGVzdC1zZWNyZXQ=")
    loaded = Settings(_env_file=None)
    loaded.ensure_dirs()
    return loaded


def _harbor_rules():
    people = {person["person_id"]: person for person in PEOPLE}
    rule_lists = []
    conversation_ids = {"maya": 11, "devon": 12, "nina": 13, "omar": 14}
    for person_id, answer in ANSWERS.items():
        person = people[person_id]
        rule_lists.append(
            extract_rule_candidates(
                answer,
                conversation_id=conversation_ids[person_id],
                person_id=person_id,
                person_name=person["name"],
                role=person["role"],
                question="What are the rules?",
            )
        )
    return merge_rule_lists(rule_lists)


def _harbor_mold():
    rules = _harbor_rules()
    return build_initial_mold(
        order={
            "order_id": "order-harbor-1",
            "run_id": "run-harbor-1",
            "product_id": "harbor-clinic",
            "client_name": "Harbor Clinic",
            "request_text": "Build a clinic scheduling desk.",
        },
        version="1.0.0",
        brief={
            "client_name": "Harbor Clinic",
            "request_text": "Build a clinic scheduling desk.",
            "people": PEOPLE,
        },
        brief_conversation_id=10,
        tools=[],
        tools_conversation_id=None,
        answers=[],
        rules=rules,
        objectives=[],
        delivery_types=[],
        coverage={"categories": {}},
        defaults=[],
        warnings=[],
        now="2026-12-16T00:00:00Z",
    )


def test_generate_checks_covers_every_rule_with_unique_stable_names():
    mold = make_halden_v1()
    specs = generate_checks(mold, product_id=mold["product_id"], version="1.0.0")

    assert isinstance(specs, list)
    assert len(specs) == len(mold["rules"])
    assert {spec["rule_id"] for spec in specs} == {rule["id"] for rule in mold["rules"]}
    assert len({spec["check_name"] for spec in specs}) == len(specs)
    by_rule = {spec["rule_id"]: spec for spec in specs}
    for rule in mold["rules"]:
        spec = by_rule[rule["id"]]
        assert spec["check_name"] == f"examiner_rule_{rule['id']}_{rule['category']}"
        assert spec["category"] == rule["category"]
        assert spec["statement"] == rule["statement"]
        assert spec["kind"]
        assert spec["assertions"]
        assert spec["is_default"] == rule["is_default"]
        expected_runs = 2 if rule["category"] in MONEY_MOVING_CATEGORIES else 1
        assert spec["repeat_runs"] == expected_runs
    assert by_rule["R10"]["repeat_runs"] == 2
    assert by_rule["R5"]["repeat_runs"] == 2
    assert by_rule["R1"]["repeat_runs"] == 1
    metadata = specs.metadata
    assert metadata["product_id"] == mold["product_id"]
    assert metadata["version"] == "1.0.0"
    assert metadata["rule_count"] == len(mold["rules"])
    assert metadata["generated_at"]
    assert metadata["coverage"]["rule_ids"] == [rule["id"] for rule in mold["rules"]]
    assert metadata["coverage"]["missing_rule_ids"] == []


def test_generate_checks_rejects_duplicate_empty_and_malformed_rules():
    mold = make_halden_v1()
    duplicate = copy.deepcopy(mold)
    duplicate["rules"].append(copy.deepcopy(duplicate["rules"][0]))
    with pytest.raises(ValueError, match="duplicate rule id"):
        generate_checks(duplicate, product_id="p", version="1.0.0")

    empty_id = copy.deepcopy(mold)
    empty_id["rules"][0]["id"] = " "
    with pytest.raises(ValueError, match="non-empty id"):
        generate_checks(empty_id, product_id="p", version="1.0.0")

    missing_statement = copy.deepcopy(mold)
    missing_statement["rules"][0]["statement"] = ""
    with pytest.raises(ValueError, match="statement"):
        generate_checks(missing_statement, product_id="p", version="1.0.0")

    malformed = copy.deepcopy(mold)
    malformed["rules"][0] = "not-a-rule"
    with pytest.raises(ValueError, match="object"):
        generate_checks(malformed, product_id="p", version="1.0.0")


def test_write_check_specs_writes_metadata_outside_product_repo(settings, tmp_path):
    mold = make_halden_v1()
    specs = generate_checks(mold, product_id="halden-trail", version="1.0.0")

    path = write_check_specs(settings, "halden-trail", "1.0.0", specs)

    assert path == settings.data_dir / "examiner" / "halden-trail" / "v1.0.0.json"
    assert path.exists()
    assert settings.products_dir not in path.parents
    assert not (settings.products_dir / "halden-trail").exists()
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["product_id"] == "halden-trail"
    assert document["version"] == "1.0.0"
    assert document["rule_count"] == len(mold["rules"])
    assert document["generated_at"]
    assert document["rule_ids"] == [rule["id"] for rule in mold["rules"]]
    assert document["coverage"]["rule_ids"] == document["rule_ids"]
    assert document["coverage"]["covered_rule_ids"] == document["rule_ids"]
    assert document["coverage"]["missing_rule_ids"] == []
    assert [check["rule_id"] for check in document["checks"]] == document["rule_ids"]


def test_evaluate_checks_passes_valid_mold_and_runs_money_checks_twice():
    mold = make_halden_v1()
    specs = generate_checks(mold, product_id=mold["product_id"], version="1.0.0")

    summary = evaluate_checks(
        specs,
        saved_mold=mold,
        committed_mold=mold,
        known_conversation_ids=set(mold["conversation_refs"]),
    )

    assert summary["passed"] is True
    assert summary["rule_count"] == len(mold["rules"])
    assert summary["failed_rules"] == []
    assert summary["missing_rules"] == []
    checks = {check["rule_id"]: check for check in summary["checks"]}
    assert set(checks) == {rule["id"] for rule in mold["rules"]}
    for rule_id, check in checks.items():
        assert check["outcome"] == "passed"
        assert check["check_name"].startswith(f"examiner_rule_{rule_id}_")
        assert len(check["runs"]) == check["repeat_runs"]
        assert all(run["outcome"] == "passed" and run["failures"] == [] for run in check["runs"])
    assert checks["R10"]["repeat_runs"] == 2
    assert checks["R5"]["repeat_runs"] == 2
    assert [run["run"] for run in checks["R10"]["runs"]] == [1, 2]
    assert set(checks["R10"]["runs"][0]) >= {"run", "outcome", "failures"}


def test_evaluate_checks_fails_committed_statement_category_and_facts_tamper():
    mold = make_halden_v1()
    specs = generate_checks(mold, product_id=mold["product_id"], version="1.0.0")
    rule_id = mold["rules"][0]["id"]

    statement_tampered = copy.deepcopy(mold)
    statement_tampered["rules"][0]["statement"] = "Return window is now 90 days."
    summary = evaluate_checks(specs, saved_mold=mold, committed_mold=statement_tampered)
    assert summary["passed"] is False
    assert rule_id in summary["failed_rules"]
    check = next(item for item in summary["checks"] if item["rule_id"] == rule_id)
    assert check["outcome"] == "failed"
    assert any("statement differs between saved and committed" in failure for failure in check["details"]["failures"])

    category_tampered = copy.deepcopy(mold)
    category_tampered["rules"][0]["category"] = "financial_rules"
    summary = evaluate_checks(specs, saved_mold=mold, committed_mold=category_tampered)
    assert summary["passed"] is False
    check = next(item for item in summary["checks"] if item["rule_id"] == rule_id)
    assert any("category differs between saved and committed" in failure for failure in check["details"]["failures"])

    facts_tampered = copy.deepcopy(mold)
    facts_tampered["rules"][0]["structured_facts"]["days"] = 99
    summary = evaluate_checks(specs, saved_mold=mold, committed_mold=facts_tampered)
    assert summary["passed"] is False
    check = next(item for item in summary["checks"] if item["rule_id"] == rule_id)
    assert any("structured_facts" in failure for failure in check["details"]["failures"])


def test_evaluate_checks_fails_dropped_duplicate_source_rewrite_and_unknown_source():
    mold = make_halden_v1()
    specs = generate_checks(mold, product_id=mold["product_id"], version="1.0.0")
    rule_id = mold["rules"][0]["id"]

    dropped = copy.deepcopy(mold)
    dropped["rules"] = [rule for rule in dropped["rules"] if rule["id"] != rule_id]
    summary = evaluate_checks(specs, saved_mold=dropped, committed_mold=dropped)
    assert summary["passed"] is False
    assert rule_id in summary["missing_rules"]
    assert rule_id in summary["failed_rules"]
    missing_check = next(item for item in summary["checks"] if item["rule_id"] == rule_id)
    assert missing_check["outcome"] == "failed"
    assert any("missing from saved mold" in failure for failure in missing_check["details"]["failures"])

    duplicate = copy.deepcopy(mold)
    duplicate["rules"].append(copy.deepcopy(duplicate["rules"][0]))
    summary = evaluate_checks(specs, saved_mold=duplicate, committed_mold=duplicate)
    assert summary["passed"] is False
    dup_check = next(item for item in summary["checks"] if item["rule_id"] == rule_id)
    assert any("duplicate rule id" in failure for failure in dup_check["details"]["failures"])

    ungrounded = copy.deepcopy(mold)
    ungrounded["rules"][0]["source"] = {}
    summary = evaluate_checks(specs, saved_mold=ungrounded, committed_mold=ungrounded)
    assert summary["passed"] is False
    source_check = next(item for item in summary["checks"] if item["rule_id"] == rule_id)
    assert any("source" in failure for failure in source_check["details"]["failures"])

    summary = evaluate_checks(
        specs,
        saved_mold=mold,
        committed_mold=mold,
        known_conversation_ids={9999},
    )
    assert summary["passed"] is False
    assert any(
        "not known" in failure
        for check in summary["checks"]
        for failure in check["details"]["failures"]
    )

    rewritten = copy.deepcopy(mold)
    rewritten["rules"][0]["statement"] = "Return window is now 90 days."
    rewritten["rules"][0]["structured_facts"]["days"] = 90
    rewritten["rules"][0]["category"] = "financial_rules"
    summary = evaluate_checks(specs, saved_mold=rewritten, committed_mold=rewritten)
    assert summary["passed"] is False
    rewrite_check = next(item for item in summary["checks"] if item["rule_id"] == rule_id)
    failures = rewrite_check["details"]["failures"]
    assert any("statement does not match examiner spec" in failure for failure in failures)
    assert any("category" in failure for failure in failures)


def test_evaluate_checks_skips_legacy_placeholder_mold_with_no_rules():
    placeholder = {
        "product_id": "placeholder-product",
        "version": "1.0.0",
        "placeholder": True,
        "rules": [],
    }
    summary = evaluate_checks([], saved_mold=placeholder, committed_mold=placeholder)
    assert summary["passed"] is True
    assert summary["skipped"] is True
    assert summary["reason"] == "no_rules_legacy_placeholder"
    assert summary["rule_count"] == 0
    assert summary["checks"] == []
    assert summary["failed_rules"] == []
    assert summary["missing_rules"] == []


@pytest.mark.parametrize("factory", [make_halden_v1, _harbor_mold])
def test_run_mutation_suite_catches_all_planted_bugs(factory):
    mold = factory()
    snapshot = copy.deepcopy(mold)
    specs = generate_checks(mold, product_id=mold["product_id"], version=mold["version"])
    mutations = planted_bug_mutations(mold)

    assert mold == snapshot
    assert len(mutations) >= 8
    mutation_ids = {mutation["id"] for mutation in mutations}
    assert {
        "drop_rule",
        "change_threshold",
        "change_category",
        "remove_source",
        "tamper_committed",
        "duplicate_rule_id",
        "default_provenance",
        "flip_structured_fact",
    } <= mutation_ids
    for mutation in mutations:
        assert mutation["name"]
        assert mutation["rule_id"]
        assert mutation["rule_id"] in mutation["expected_detection"]
        assert mutation["saved_mold"] is not None
        assert mutation["committed_mold"] is not None

    report = run_mutation_suite(mold, specs=specs)
    assert report["all_caught"] is True
    assert report["total"] == len(mutations)
    assert report["caught"] == report["total"]
    assert report["missed"] == 0
    assert report["product_id"] == mold["product_id"]
    assert report["version"] == mold["version"]
    assert report["generated_at"]
    assert len(report["mutations"]) == report["total"]
    for mutation in report["mutations"]:
        assert mutation["caught"] is True
        assert mutation["detected_by"]
        assert set(mutation["expected_detection"]) & set(mutation["detected_by"])
        assert mutation["failed_checks"]
        assert mutation["failure_messages"]


def test_harbor_like_mold_has_eleven_rules_and_passes_examiner():
    mold = _harbor_mold()
    assert len(mold["rules"]) == 11
    specs = generate_checks(mold, product_id=mold["product_id"], version=mold["version"])
    summary = evaluate_checks(
        specs,
        saved_mold=mold,
        committed_mold=mold,
        known_conversation_ids=set(mold["conversation_refs"]),
    )
    assert summary["passed"] is True
    assert summary["rule_count"] == 11
    assert summary["failed_rules"] == []
    assert summary["missing_rules"] == []


async def test_cli_writes_report_from_mold_file_and_saved_db_mold(tmp_path):
    mold = make_halden_v1()
    mold_path = tmp_path / "mold.json"
    mold_path.write_text(json.dumps(mold), encoding="utf-8")
    report_path = tmp_path / "out" / "planted-bugs.json"
    script = Path(__file__).resolve().parents[2] / "scripts" / "examiner_mutation_check.py"

    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--mold",
            str(mold_path),
            "--out",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["all_caught"] is True
    assert report["product_id"] == mold["product_id"]
    assert report["version"] == mold["version"]
    assert report["total"] == report["caught"]
    assert len(report["mutations"]) == report["total"]
    assert all(mutation["caught"] for mutation in report["mutations"])

    db_path = tmp_path / "harness.db"
    database = Database(db_path)
    await database.initialize()
    try:
        await database.save_mold(
            product_id=mold["product_id"],
            version=mold["version"],
            content=mold,
        )
    finally:
        await database.close()
    db_report_path = tmp_path / "out" / "planted-bugs-db.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--db",
            str(db_path),
            "--product-id",
            mold["product_id"],
            "--version",
            mold["version"],
            "--out",
            str(db_report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    db_report = json.loads(db_report_path.read_text(encoding="utf-8"))
    assert db_report["all_caught"] is True
    assert db_report["caught"] == db_report["total"]
    assert db_report["mutations"]


async def test_cli_behavioral_fixture_includes_wrong_threshold_candidate_mutations(tmp_path):
    report_path = tmp_path / "out" / "planted-bugs-behavioral.json"
    script = Path(__file__).resolve().parents[2] / "scripts" / "examiner_mutation_check.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--behavioral-fixture",
            "harbor",
            "--out",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["all_caught"] is True
    assert report["mold_mutations"] == {
        "total": 8,
        "caught": 8,
        "missed": 0,
        "all_caught": True,
    }
    behavioral = report["behavioral_mutation"]
    assert behavioral["fixture"] == "harbor"
    assert behavioral["all_caught"] is True
    assert behavioral["total"] == 2
    assert behavioral["caught"] == 2
    assert behavioral["missed"] == 0
    assert behavioral["v1"]["gate_passed"] is True
    assert behavioral["v1"]["stays_live"] is True
    assert behavioral["v1"]["active_version_after"] == "1.0.0"
    assert behavioral["correct_candidate"]["gate_passed"] is True
    assert behavioral["correct_candidate"]["behavioral_outcome"] == "passed"
    assert behavioral["correct_candidate"]["failed_rule_ids"] == []
    assert "R1" in behavioral["correct_candidate"]["uncovered_rule_ids"]
    assert "R3" in behavioral["correct_candidate"]["uncovered_rule_ids"]
    assert {item["rule_id"] for item in behavioral["mutations"]} == {"G2", "G6"}
    for item in behavioral["mutations"]:
        assert item["blocked"] is True
        assert item["gate_passed"] is False
        assert item["failed_checks"] == ["behavioral_checks"]
        assert item["rule_id"] in item["failed_rule_ids"]
        assert item["mold_unchanged"] is True
        assert item["changed_files"] == ["app/decision.py"]
        assert item["v1_stays_live"] is True
        assert item["active_version_after"] == "1.0.0"
        assert item["candidate_status_after"] == "candidate"
        assert item["report_path"]
    assert report["total"] == 10
    assert report["caught"] == 10
    assert len(report["mutations"]) == 10
    behavioral_entries = [item for item in report["mutations"] if item.get("kind") == "behavioral_candidate_threshold"]
    assert len(behavioral_entries) == 2
    assert all(item["caught"] is True for item in behavioral_entries)
    assert report["specification"]["behavioral_fixture"] == "harbor"
    assert report["specification"]["mold_mutation_count"] == 8
    assert report["specification"]["behavioral_mutation_count"] == 2
