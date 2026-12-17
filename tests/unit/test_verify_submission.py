from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from harness.evidence.exporter import export_artifacts
from harness.storage.database import SCHEMA
from scripts import verify_submission as submission


def _run_git(args: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {completed.stderr.strip()}")
    return completed.stdout.strip()


def _make_bare_repo(
    tmp_path: Path,
    name: str,
    *,
    commit_date: str,
    author_name: str,
    author_email: str,
    commit_count: int = 2,
) -> tuple[Path, list[str]]:
    work = tmp_path / f"{name}-work"
    bare = tmp_path / f"{name}.git"
    work.mkdir(parents=True, exist_ok=True)
    _run_git(["init", "-q", "-b", "main"], cwd=work)
    _run_git(["config", "user.name", author_name], cwd=work)
    _run_git(["config", "user.email", author_email], cwd=work)
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = commit_date
    env["GIT_COMMITTER_DATE"] = commit_date
    env["GIT_AUTHOR_NAME"] = author_name
    env["GIT_AUTHOR_EMAIL"] = author_email
    env["GIT_COMMITTER_NAME"] = author_name
    env["GIT_COMMITTER_EMAIL"] = author_email
    shas: list[str] = []
    for index in range(commit_count):
        (work / "app.txt").write_text(f"revision {index + 1}\n", encoding="utf-8")
        _run_git(["add", "app.txt"], cwd=work, env=env)
        _run_git(
            ["commit", "-q", "-m", f"fixture commit {index + 1}"],
            cwd=work,
            env=env,
        )
        shas.append(_run_git(["rev-parse", "HEAD"], cwd=work))
    _run_git(["clone", "-q", "--bare", str(work), str(bare)], cwd=tmp_path)
    return bare, shas


def _seed_workspace(
    workdir: Path,
    *,
    product_id: str,
    repo_url: str,
    shas: list[str],
) -> None:
    workdir.mkdir(parents=True, exist_ok=True)
    conversation_path = workdir / "conversations" / "run-1" / "order-1.jsonl"
    conversation_path.parent.mkdir(parents=True, exist_ok=True)
    conversation_path.write_text(
        json.dumps(
            {
                "conversation_id": "1",
                "run_id": "run-1",
                "order_id": "order-1",
                "question": "Refund window?",
                "answer": "30 days",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    ts1 = "2026-12-18T07:01:00.000+00:00"
    ts2 = "2026-12-18T07:02:00.000+00:00"
    ts3 = "2026-12-18T07:03:00.000+00:00"
    ts4 = "2026-12-18T07:04:00.000+00:00"
    ts5 = "2026-12-18T07:05:00.000+00:00"
    conn = sqlite3.connect(workdir / "harness.db")
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("run-1", "closed", 10.0, ts1, ts5),
        )
        conn.execute(
            "INSERT INTO products (product_id, run_id, origin_order_id, client_name, active_release_id, active_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (product_id, "run-1", "order-1", "Fixture Client", 2, "2.0.0", ts1, ts5),
        )
        conn.executemany(
            "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, world_json, model_gateway_json, virtual_now, state, stage, note, release_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "order-1",
                    "run-1",
                    "new_product",
                    product_id,
                    "Fixture Client",
                    "Build a refund desk",
                    "{}",
                    "{}",
                    "2026-12-18T07:00:00Z",
                    "live",
                    "live",
                    "Version 1.0.0 is live",
                    json.dumps({"version": "1.0.0"}),
                    ts1,
                    ts2,
                ),
                (
                    "order-change",
                    "run-1",
                    "change",
                    product_id,
                    "Fixture Client",
                    "Change refund window",
                    "{}",
                    "{}",
                    "2026-12-18T07:02:00Z",
                    "live",
                    "live",
                    "Version 2.0.0 is live",
                    json.dumps({"version": "2.0.0"}),
                    ts2,
                    ts4,
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO molds (product_id, version, content_json, created_at) VALUES (?, ?, ?, ?)",
            [
                (
                    product_id,
                    "1.0.0",
                    json.dumps(
                        {
                            "version": "1.0.0",
                            "conversation_refs": ["1"],
                            "rules": [{"id": "R1"}],
                        }
                    ),
                    ts1,
                ),
                (
                    product_id,
                    "2.0.0",
                    json.dumps(
                        {
                            "version": "2.0.0",
                            "conversation_refs": ["1"],
                            "rules": [{"id": "R1"}, {"id": "R2"}],
                        }
                    ),
                    ts3,
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO releases (id, product_id, version, order_id, run_id, status, commit_sha, repo_url, notes, created_at, updated_at, switched_live_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    product_id,
                    "1.0.0",
                    "order-1",
                    "run-1",
                    "superseded",
                    shas[0],
                    repo_url,
                    "Release 1.0.0",
                    ts1,
                    ts3,
                    ts1,
                ),
                (
                    2,
                    product_id,
                    "2.0.0",
                    "order-change",
                    "run-1",
                    "active",
                    shas[1],
                    repo_url,
                    "Release 2.0.0",
                    ts3,
                    ts4,
                    ts3,
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO stage_runs (run_id, product_id, order_id, stage, harness, model, issue_id, input_tokens, output_tokens, cost_usd, duration_ms, outcome, commit_sha, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "run-1",
                    product_id,
                    "order-1",
                    "discover",
                    "forge",
                    "gpt-4o-mini",
                    None,
                    10,
                    5,
                    0.02,
                    100,
                    "succeeded",
                    None,
                    '{"step":"discover"}',
                    ts1,
                ),
                (
                    "run-1",
                    product_id,
                    "order-1",
                    "build",
                    "forge",
                    "claude-sonnet",
                    "Issue: 1",
                    20,
                    10,
                    None,
                    200,
                    "succeeded",
                    shas[0],
                    '{"version":"1.0.0"}',
                    ts2,
                ),
                (
                    "run-1",
                    product_id,
                    "order-change",
                    "discover",
                    "forge",
                    "gpt-4o-mini",
                    None,
                    15,
                    7,
                    0.03,
                    150,
                    "succeeded",
                    None,
                    '{"step":"change"}',
                    ts3,
                ),
                (
                    "run-1",
                    product_id,
                    "order-change",
                    "test",
                    "forge",
                    None,
                    None,
                    0,
                    0,
                    None,
                    80,
                    "failed",
                    shas[1],
                    '{"gate":"retry"}',
                    ts4,
                ),
                (
                    "run-1",
                    product_id,
                    "order-change",
                    "deploy",
                    "forge",
                    None,
                    None,
                    0,
                    0,
                    None,
                    120,
                    "succeeded",
                    shas[1],
                    '{"version":"2.0.0"}',
                    ts5,
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO model_calls (run_id, product_id, order_id, stage, request_id, model, provider, input_tokens, output_tokens, cost_usd, pricing_status, latency_ms, outcome, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "run-1",
                    product_id,
                    "order-1",
                    "discover",
                    "build-call-1",
                    "gpt-4o-mini",
                    "openai",
                    100,
                    50,
                    0.01,
                    "priced",
                    200,
                    "succeeded",
                    ts1,
                ),
                (
                    "run-1",
                    product_id,
                    "order-change",
                    "deliver",
                    "req-1",
                    "gpt-4o-mini",
                    "openai",
                    20,
                    10,
                    0.02,
                    "priced",
                    100,
                    "succeeded",
                    ts2,
                ),
                (
                    "run-1",
                    product_id,
                    "order-change",
                    "deliver",
                    "req-2",
                    "gpt-4o-mini",
                    "openai",
                    10,
                    5,
                    None,
                    "unknown",
                    150,
                    "succeeded",
                    ts3,
                ),
                (
                    "run-1",
                    product_id,
                    "order-change",
                    "deliver",
                    "req-3",
                    "gpt-4o-mini",
                    "openai",
                    5,
                    2,
                    0.0,
                    "priced",
                    80,
                    "succeeded",
                    ts4,
                ),
                (
                    "run-1",
                    product_id,
                    "order-change",
                    "build",
                    "failed-call",
                    "claude-sonnet",
                    "anthropic",
                    30,
                    15,
                    0.005,
                    "priced",
                    300,
                    "failed",
                    ts5,
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO deliveries (request_id, product_id, run_id, order_id, kind, virtual_now, payload_json, status, served_by_version, summary, response_json, received_at, completed_at, duration_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "req-1",
                    product_id,
                    "run-1",
                    "order-1",
                    "ticket.created",
                    "2026-12-18T08:00:00Z",
                    "{}",
                    "handled",
                    "1.0.0",
                    "ok",
                    '{"request_id":"req-1","status":"handled"}',
                    "2026-12-18T08:00:01.000+00:00",
                    "2026-12-18T08:00:01.100+00:00",
                    100,
                ),
                (
                    "req-2",
                    product_id,
                    "run-1",
                    "order-change",
                    "ticket.created",
                    "2026-12-18T08:00:02Z",
                    "{}",
                    "deferred",
                    "2.0.0",
                    "later",
                    '{"request_id":"req-2","status":"deferred"}',
                    "2026-12-18T08:00:02.000+00:00",
                    "2026-12-18T08:00:02.200+00:00",
                    200,
                ),
                (
                    "req-3",
                    product_id,
                    "run-1",
                    "order-change",
                    "ticket.created",
                    "2026-12-18T08:00:03Z",
                    "{}",
                    "handled",
                    "2.0.0",
                    "ok",
                    '{"request_id":"req-3","status":"handled"}',
                    "2026-12-18T08:00:03.000+00:00",
                    "2026-12-18T08:00:03.300+00:00",
                    300,
                ),
            ],
        )
        conn.execute(
            "INSERT INTO checks (product_id, version, run_id, order_id, rule_id, check_name, outcome, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                product_id,
                "1.0.0",
                "run-1",
                "order-1",
                "R1",
                "refund_window",
                "passed",
                '{"ok":true}',
                ts2,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _add_failed_attempt(workdir: Path, *, product_id: str, repo_url: str) -> None:
    ts_failed = "2026-12-18T07:01:30.000+00:00"
    conn = sqlite3.connect(workdir / "harness.db")
    try:
        conn.execute(
            "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, world_json, model_gateway_json, virtual_now, state, stage, note, release_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "order-change-failed",
                "run-1",
                "change",
                product_id,
                "Fixture Client",
                "Failed change attempt",
                "{}",
                "{}",
                "2026-12-18T07:01:00Z",
                "failed",
                "discover",
                "Failed candidate",
                json.dumps({"version": "1.1.0"}),
                ts_failed,
                ts_failed,
            ),
        )
        conn.execute(
            "INSERT INTO releases (id, product_id, version, order_id, run_id, status, commit_sha, repo_url, notes, created_at, updated_at, switched_live_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                3,
                product_id,
                "1.1.0",
                "order-change-failed",
                "run-1",
                "candidate",
                "e" * 40,
                repo_url,
                "Failed candidate release",
                ts_failed,
                ts_failed,
                None,
            ),
        )
        conn.execute(
            "INSERT INTO stage_runs (run_id, product_id, order_id, stage, harness, model, issue_id, input_tokens, output_tokens, cost_usd, duration_ms, outcome, commit_sha, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "run-1",
                product_id,
                "order-change-failed",
                "discover",
                "forge",
                "gpt-4o-mini",
                None,
                5,
                2,
                0.004,
                40,
                "succeeded",
                None,
                '{"attempt":"failed"}',
                ts_failed,
            ),
        )
        conn.execute(
            "INSERT INTO model_calls (run_id, product_id, order_id, stage, request_id, model, provider, input_tokens, output_tokens, cost_usd, pricing_status, latency_ms, outcome, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "run-1",
                product_id,
                "order-change-failed",
                "discover",
                "failed-attempt-call",
                "gpt-4o-mini",
                "openai",
                8,
                4,
                0.001,
                "priced",
                50,
                "succeeded",
                ts_failed,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _build_submission(
    tmp_path: Path,
    *,
    product_id: str = "halden-trail",
    commit_date: str = "2026-12-16T13:55:30Z",
    author_name: str = "Forge Harness",
    author_email: str = "forge@harness.local",
    with_failed_attempt: bool = False,
) -> dict:
    root = tmp_path / "submission"
    workdir = tmp_path / "workspace"
    bare, shas = _make_bare_repo(
        tmp_path,
        f"repo-{product_id}",
        commit_date=commit_date,
        author_name=author_name,
        author_email=author_email,
    )
    repo_url = bare.as_uri()
    _seed_workspace(workdir, product_id=product_id, repo_url=repo_url, shas=shas)
    if with_failed_attempt:
        _add_failed_attempt(workdir, product_id=product_id, repo_url=repo_url)
    asyncio.run(export_artifacts(workdir, root))
    (root / "README.md").write_text("Fixture submission\n", encoding="utf-8")
    (root / "DESIGN.md").write_text("Fixture design\n", encoding="utf-8")
    return {
        "root": root,
        "workdir": workdir,
        "bare": bare,
        "shas": shas,
        "repo_url": repo_url,
        "product_id": product_id,
    }


def _allow_reachability(monkeypatch) -> None:
    monkeypatch.setattr(
        submission,
        "_check_repo_reachable",
        lambda repo_url, timeout: (True, "HTTP 200"),
    )


def _checks_by_name(result: dict) -> dict[str, dict]:
    return {check["name"]: check for check in result["checks"]}


def test_verify_submission_valid_local_release_repo(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    _allow_reachability(monkeypatch)
    out_path = tmp_path / "verify-result.json"
    exit_code = submission.main(
        [
            "--repo-root",
            str(root),
            "--json-out",
            str(out_path),
            "--timeout",
            "15",
        ]
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 0
    assert result == json.loads(out_path.read_text(encoding="utf-8"))
    assert result["ok"] is True
    assert result["offline"] is False
    assert [check["name"] for check in result["checks"]] == [
        "required_files",
        "accounting_recompute",
        "claims_files",
        "secret_scan",
        "release_verification",
        "deliveries_integrity",
    ]
    checks = _checks_by_name(result)
    assert all(check["ok"] is True for check in checks.values())
    assert checks["accounting_recompute"]["data"]["mismatches"] == []
    accounting = json.loads((root / "accounting.json").read_text(encoding="utf-8"))
    assert accounting["changes"]["accepted_orders"] == ["order-change"]
    assert accounting["changes"]["accepted"]["count"] == 1
    assert accounting["changes"]["accepted"]["stage_runs"] == 3
    assert accounting["changes"]["accepted"]["failed_stage_runs"] == 1
    assert accounting["changes"]["accepted"]["stage_known_cost_usd"] == "0.030000"
    assert accounting["changes"]["accepted"]["model_calls"] == 4
    assert accounting["changes"]["accepted"]["failed_model_calls"] == 1
    assert accounting["changes"]["accepted"]["model_known_cost_usd"] == "0.025000"
    assert accounting["live"]["totals"]["unique_served_requests"] == 3
    assert accounting["live"]["totals"]["live_model_calls"] == 3
    assert accounting["live"]["totals"]["live_known_cost_usd"] == "0.020000"
    assert accounting["live"]["totals"]["live_unknown_cost_calls"] == 1
    assert accounting["live"]["totals"]["fully_allocated_model_calls"] == 5
    assert accounting["live"]["totals"]["fully_allocated_known_cost_usd"] == "0.035000"
    assert accounting["model_calls"]["count"] == 5
    assert accounting["model_calls"]["known_cost_usd"] == "0.035000"
    assert accounting["model_calls"]["unknown_cost_calls"] == 1
    release = checks["release_verification"]
    assert release["ok"] is True
    assert not release.get("skipped")
    rows = release["data"]["rows"]
    assert len(rows) == 2
    for row in rows:
        assert row["reachable"] is True
        assert row["commit_exists"] is True
        assert row["author_name"] == "Forge Harness"
        assert row["author_email"] == "forge@harness.local"
        assert row["author_date"] is not None
        assert "2026-12-16T13:55:30" in row["author_date"]
        assert row["committer_date"] is not None
        assert row["date_ok"] is True
        assert row["date_rule"] == "halden_exempt"
    assert "Forge Harness" in release["detail"]
    assert "forge@harness.local" in release["detail"]
    issues = release["data"]["issues"][fixture["repo_url"]]
    assert issues["available"] is False
    assert "not a GitHub repository URL" in issues["reason"]
    assert checks["deliveries_integrity"]["data"]["rows"] == 3
    assert checks["deliveries_integrity"]["data"]["duplicate_request_id_rows"] == 0
    assert "[PASS]" in captured.err
    assert "Overall: PASS" in captured.err


def test_verify_submission_detects_broken_accounting_json(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    accounting_path = root / "accounting.json"
    accounting = json.loads(accounting_path.read_text(encoding="utf-8"))
    accounting["changes"]["accepted"]["count"] = 99
    accounting["live"]["totals"]["unique_served_requests"] = 2
    accounting_path.write_text(
        json.dumps(accounting, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    exit_code = submission.main(["--repo-root", str(root), "--offline"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 1
    assert result["ok"] is False
    check = _checks_by_name(result)["accounting_recompute"]
    assert check["ok"] is False
    assert check["data"]["mismatch_count"] >= 2
    mismatches = "\n".join(check["data"]["mismatches"])
    assert "changes.accepted.count" in mismatches
    assert "live.totals.unique_served_requests" in mismatches
    assert "accounting mismatch" in check["detail"]


def test_verify_submission_recompute_catches_ledger_change(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    ledger_path = root / "ledger" / "model_calls.jsonl"
    records = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    records[0]["cost_usd"] = 0.5
    ledger_path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )
    exit_code = submission.main(["--repo-root", str(root), "--offline"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 1
    assert result["ok"] is False
    check = _checks_by_name(result)["accounting_recompute"]
    assert check["ok"] is False
    mismatches = "\n".join(check["data"]["mismatches"])
    assert "model_calls.known_cost_usd" in mismatches
    assert "live.totals.fully_allocated_known_cost_usd" in mismatches


def test_verify_submission_detects_missing_claim_file(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    (root / "checks" / "checks.jsonl").unlink()
    exit_code = submission.main(["--repo-root", str(root), "--offline"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 1
    assert result["ok"] is False
    check = _checks_by_name(result)["claims_files"]
    assert check["ok"] is False
    assert "checks/checks.jsonl" in check["data"]["missing"]
    assert "checks/checks.jsonl" in check["detail"]
    assert "missing claim backing file" in check["detail"]


def test_verify_submission_detects_missing_required_file(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    (root / "DESIGN.md").unlink()
    exit_code = submission.main(["--repo-root", str(root), "--offline"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 1
    assert result["ok"] is False
    check = _checks_by_name(result)["required_files"]
    assert check["ok"] is False
    assert "DESIGN.md" in check["data"]["missing"]
    assert "DESIGN.md" in check["detail"]
    assert check["data"]["optional_dirs"]["checks"] is True
    assert check["data"]["optional_dirs"]["molds"] is True


def test_verify_submission_detects_secret_leak_without_printing_secret(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    secrets = {
        "whsec": "whsec_dW5pdC10ZXN0LXNlY3JldC1sZWFrLXNob3VsZC1ub3QtcHJpbnQ=",
        "swanrun": "swanrun.unit123test456token",
        "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1bml0LXRlc3QifQ.c2lnbmF0dXJlMTIzNDU2",
        "api_key": "sk-proj-1234567890abcdefghijklmnop",
        "bearer": "Bearer abcdefghijklmnopqrstuvwxyz123456",
        "credential_assignment": "SIMHOURS_MODEL_API_KEY=unit-test-secret-value-123456",
    }
    results_path = root / "RESULTS.md"
    results_path.write_text(
        results_path.read_text(encoding="utf-8")
        + "\n"
        + "\n".join(f"Leak {name}: {value}" for name, value in secrets.items())
        + "\n",
        encoding="utf-8",
    )
    out_path = tmp_path / "secret-result.json"
    exit_code = submission.main(
        ["--repo-root", str(root), "--offline", "--json-out", str(out_path)]
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 1
    assert result["ok"] is False
    check = _checks_by_name(result)["secret_scan"]
    assert check["ok"] is False
    hits = check["data"]["hits"]
    assert {hit["pattern"] for hit in hits} >= {
        "whsec",
        "swanrun",
        "jwt",
        "api_key",
        "bearer",
        "credential_assignment",
    }
    assert all(hit["path"] == "RESULTS.md" for hit in hits)
    assert "secret-like hit" in check["detail"]
    assert "whsec" in check["detail"]
    output_text = (
        captured.out
        + captured.err
        + out_path.read_text(encoding="utf-8")
    )
    for value in secrets.values():
        assert value not in output_text
        if " " in value:
            assert value.split(" ", 1)[1] not in output_text


def test_verify_submission_secret_scan_ignores_fixture_placeholders(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    results_path = root / "RESULTS.md"
    results_path.write_text(
        results_path.read_text(encoding="utf-8")
        + "\nFixture values: whsec_example_placeholder_123456 swanrun.example_dummy\n",
        encoding="utf-8",
    )
    exit_code = submission.main(["--repo-root", str(root), "--offline"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 0
    assert result["ok"] is True
    check = _checks_by_name(result)["secret_scan"]
    assert check["ok"] is True
    assert check["data"]["hit_count"] == 0


def test_verify_submission_release_missing_commit_fails(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    _allow_reachability(monkeypatch)
    missing_sha = "f" * 40
    releases_path = root / "RELEASES.md"
    releases_path.write_text(
        releases_path.read_text(encoding="utf-8").replace(
            fixture["shas"][1],
            missing_sha,
        ),
        encoding="utf-8",
    )
    exit_code = submission.main(["--repo-root", str(root), "--timeout", "15"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 1
    assert result["ok"] is False
    check = _checks_by_name(result)["release_verification"]
    assert check["ok"] is False
    failed_rows = [
        row
        for row in check["data"]["rows"]
        if row["commit_sha"] == missing_sha
    ]
    assert len(failed_rows) == 1
    assert failed_rows[0]["commit_exists"] is False
    assert failed_rows[0]["commit_error"] is not None
    assert "git fetch failed" in failed_rows[0]["commit_error"]
    assert "not verified" in check["detail"]


@pytest.mark.parametrize(
    ("product_id", "commit_date", "expected_ok", "expected_rule"),
    [
        ("halden-trail", "2026-12-16T13:55:30Z", True, "halden_exempt"),
        ("acme-widgets", "2026-12-18T06:30:00Z", True, "after_friday_open"),
        ("acme-widgets", "2026-12-17T10:00:00Z", False, "before_friday_open"),
    ],
)
def test_verify_submission_release_commit_date_rules(
    tmp_path,
    monkeypatch,
    capsys,
    product_id,
    commit_date,
    expected_ok,
    expected_rule,
):
    fixture = _build_submission(
        tmp_path,
        product_id=product_id,
        commit_date=commit_date,
    )
    root = fixture["root"]
    _allow_reachability(monkeypatch)
    exit_code = submission.main(["--repo-root", str(root), "--timeout", "15"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    check = _checks_by_name(result)["release_verification"]
    assert check["data"]["rows"]
    for row in check["data"]["rows"]:
        assert row["commit_exists"] is True
        assert row["author_name"] == "Forge Harness"
        assert row["author_email"] == "forge@harness.local"
        assert row["author_date"] is not None
        assert commit_date[:19] in row["author_date"]
        assert row["date_ok"] is expected_ok
        assert row["date_rule"] == expected_rule
    if expected_ok:
        assert exit_code == 0
        assert result["ok"] is True
        assert check["ok"] is True
    else:
        assert exit_code == 1
        assert result["ok"] is False
        assert check["ok"] is False
        assert "2026-12-18T06:00:00Z" in check["detail"]
        assert any("before 2026-12-18T06:00:00Z" in item for item in check["data"]["failures"])


def test_verify_submission_offline_marks_release_network_skipped(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    releases_path = root / "RELEASES.md"
    releases_path.write_text(
        releases_path.read_text(encoding="utf-8").replace(
            fixture["repo_url"],
            "https://example.invalid/forge/product",
        ),
        encoding="utf-8",
    )

    def _fail_network(*args, **kwargs):
        raise AssertionError("network check must not run offline")

    monkeypatch.setattr(submission, "_check_repo_reachable", _fail_network)
    monkeypatch.setattr(submission, "_check_commit_exists", _fail_network)
    monkeypatch.setattr(submission, "_check_github_issues", _fail_network)
    out_path = tmp_path / "offline-result.json"
    exit_code = submission.main(
        [
            "--repo-root",
            str(root),
            "--skip-network",
            "--json-out",
            str(out_path),
        ]
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 0
    assert result["ok"] is True
    assert result["offline"] is True
    check = _checks_by_name(result)["release_verification"]
    assert check["ok"] is True
    assert check["skipped"] is True
    assert check["data"]["offline"] is True
    assert check["data"]["skipped"] is True
    assert "skipped: offline network checks skipped for 2 release row(s)" in check["detail"]
    assert "[SKIP] release_verification" in captured.err
    assert "Overall: PASS" in captured.err


def test_verify_submission_detects_delivery_missing_fields(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    path = root / "deliveries" / "all_deliveries.jsonl"
    records = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    records[0].pop("completed_at", None)
    records[0]["served_by_version"] = ""
    path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )
    exit_code = submission.main(["--repo-root", str(root), "--offline"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 1
    assert result["ok"] is False
    check = _checks_by_name(result)["deliveries_integrity"]
    assert check["ok"] is False
    assert len(check["data"]["missing_fields"]) == 1
    assert check["data"]["missing_fields"][0]["row"] == 1
    assert set(check["data"]["missing_fields"][0]["fields"]) == {
        "completed_at",
        "served_by_version",
    }
    assert "missing required fields" in check["detail"]
    assert "completed_at" in check["detail"]


def test_check_deliveries_integrity_reports_duplicates(tmp_path):
    fixture = _build_submission(tmp_path)
    root = fixture["root"]
    path = root / "deliveries" / "all_deliveries.jsonl"
    text = path.read_text(encoding="utf-8")
    first_line = next(line for line in text.splitlines() if line.strip())
    first_id = json.loads(first_line)["request_id"]
    path.write_text(text + first_line + "\n", encoding="utf-8")
    result = submission.check_deliveries_integrity(root)
    assert result["ok"] is True
    assert result["data"]["rows"] == 4
    assert result["data"]["duplicate_request_id_rows"] == 1
    assert result["data"]["duplicate_request_ids"] == {first_id: 2}
    assert "duplicate request_id rows: 1" in result["detail"]


def test_verify_submission_recompute_matches_failed_attempt_attribution(tmp_path, monkeypatch, capsys):
    fixture = _build_submission(tmp_path, with_failed_attempt=True)
    root = fixture["root"]
    exit_code = submission.main(["--repo-root", str(root), "--offline"])
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert exit_code == 0
    assert result["ok"] is True
    check = _checks_by_name(result)["accounting_recompute"]
    assert check["ok"] is True
    assert check["data"]["mismatches"] == []
    accounting = json.loads((root / "accounting.json").read_text(encoding="utf-8"))
    assert accounting["changes"]["accepted_orders"] == ["order-change"]
    assert accounting["changes"]["unaccepted_orders"] == ["order-change-failed"]
    accepted = next(
        row for row in accounting["changes"]["orders"] if row["order_id"] == "order-change"
    )
    assert accepted["accepted"] is True
    assert accepted["retry_attempt_order_ids"] == ["order-change-failed"]
    assert accepted["stage_runs"] == 4
    assert accepted["stage_known_cost_usd"] == "0.034000"
    assert accepted["model_calls"] == 5
    assert accepted["model_known_cost_usd"] == "0.026000"
    assert accounting["model_calls"]["count"] == 6
    assert accounting["model_calls"]["known_cost_usd"] == "0.036000"

