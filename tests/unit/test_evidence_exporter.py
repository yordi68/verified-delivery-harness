from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from harness.evidence.exporter import (
    _live_accounting,
    _unique_served_deliveries,
    export_artifacts,
)
from harness.storage.database import SCHEMA
from scripts.export_artifacts import main as export_main


def _stage_rows():
    return [
        ("run-1", "halden-trail", "order-1", "discover", "forge", "gpt-4o-mini", None, 100, 50, 0.010, 1000, "succeeded", None, '{"step":"discover"}', "2026-12-14T08:06:00.000+00:00"),
        ("run-1", "halden-trail", "order-1", "build", "forge", "claude-sonnet", "Issue: #1", 200, 100, 0.020, 2000, "succeeded", "a" * 40, '{"version":"1.0.0"}', "2026-12-14T08:10:00.000+00:00"),
        ("run-1", "halden-trail", "order-1", "test", "forge", None, None, 0, 0, 0.0, 500, "succeeded", "a" * 40, '{"gate":"passed"}', "2026-12-14T08:12:00.000+00:00"),
        ("run-1", "halden-trail", "order-1", "deploy", "forge", None, None, 0, 0, 0.0, 300, "succeeded", "a" * 40, '{"version":"1.0.0"}', "2026-12-14T08:15:00.000+00:00"),
        ("run-1", "halden-trail", "order-change", "discover", "forge", "gpt-4o-mini", None, 120, 60, 0.012, 800, "succeeded", None, '{"change":true}', "2026-12-14T09:01:00.000+00:00"),
        ("run-1", "halden-trail", "order-change", "build", "forge", "claude-sonnet", "Issue: #2", 250, 150, 0.030, 2500, "succeeded", "b" * 40, '{"version":"2.0.0"}', "2026-12-14T09:03:00.000+00:00"),
        ("run-1", "halden-trail", "order-change", "deploy", "forge", None, None, 0, 0, 0.0, 350, "succeeded", "b" * 40, '{"version":"2.0.0"}', "2026-12-14T09:04:00.000+00:00"),
        ("run-2", "friday-client", "order-2", "discover", "forge", "gpt-4o-mini", None, 80, 40, 0.008, 700, "succeeded", None, '{"step":"discover"}', "2026-12-15T08:06:00.000+00:00"),
        ("run-2", "friday-client", "order-2", "build", "forge", "claude-sonnet", "Issue: #3", 180, 90, 0.018, 1800, "succeeded", "c" * 40, '{"version":"1.0.0"}', "2026-12-15T08:10:00.000+00:00"),
        ("run-2", "friday-client", "order-2", "test", "forge", None, None, 0, 0, 0.0, 150, "failed", "c" * 40, '{"gate":"retry"}', "2026-12-15T08:11:00.000+00:00"),
        ("run-2", "friday-client", "order-2", "test", "forge", None, None, 0, 0, 0.0, 450, "succeeded", "c" * 40, '{"gate":"passed"}', "2026-12-15T08:12:00.000+00:00"),
        ("run-2", "friday-client", "order-2", "deploy", "forge", None, None, 0, 0, 0.0, 320, "succeeded", "c" * 40, '{"version":"1.0.0"}', "2026-12-15T08:15:00.000+00:00"),
    ]


def _model_call_rows():
    return [
        ("run-1", "halden-trail", "order-1", "discover", "gpt-4o-mini", 100, 50, 0.010, 200, "succeeded", "2026-12-14T08:06:00.000+00:00"),
        ("run-1", "halden-trail", "order-1", "build", "claude-sonnet", 180, 90, 0.020, 400, "succeeded", "2026-12-14T08:10:00.000+00:00"),
        ("run-1", "halden-trail", "order-change", "discover", "gpt-4o-mini", 120, 60, 0.012, 220, "succeeded", "2026-12-14T09:01:00.000+00:00"),
        ("run-1", "halden-trail", "order-change", "build", "claude-sonnet", 250, 150, 0.030, 500, "succeeded", "2026-12-14T09:03:00.000+00:00"),
        ("run-2", "friday-client", "order-2", "discover", "gpt-4o-mini", 80, 40, 0.008, 180, "succeeded", "2026-12-15T08:06:00.000+00:00"),
        ("run-2", "friday-client", "order-2", "build", "claude-sonnet", 160, 80, 0.018, 350, "succeeded", "2026-12-15T08:10:00.000+00:00"),
    ]


def _delivery_rows():
    return [
        ("req-1", "halden-trail", "run-1", "order-1", "ticket.created", "2026-12-14T10:00:00Z", "{}", "handled", "1.0.0", "ok", '{"request_id":"req-1","status":"handled","served_by_version":"1.0.0","summary":"ok"}', "2026-12-14T10:00:01.000+00:00", "2026-12-14T10:00:01.100+00:00", 100),
        ("req-2", "halden-trail", "run-1", "order-1", "ticket.created", "2026-12-14T10:01:00Z", "{}", "handled", "1.0.0", "ok2", '{"request_id":"req-2","status":"handled","served_by_version":"1.0.0","summary":"ok2"}', "2026-12-14T10:01:01.000+00:00", "2026-12-14T10:01:01.200+00:00", 200),
        ("req-3", "halden-trail", "run-1", "order-change", "ticket.created", "2026-12-14T10:05:00Z", "{}", "handled", "2.0.0", "ok3", '{"request_id":"req-3","status":"handled","served_by_version":"2.0.0","summary":"ok3"}', "2026-12-14T10:05:01.000+00:00", "2026-12-14T10:05:01.150+00:00", 150),
        ("req-4", "halden-trail", "run-1", "order-change", "ticket.created", "2026-12-14T10:06:00Z", "{}", "deferred", "2.0.0", "later", '{"request_id":"req-4","status":"deferred","served_by_version":"2.0.0","summary":"later"}', "2026-12-14T10:06:01.000+00:00", "2026-12-14T10:06:01.300+00:00", 300),
        ("req-5", "friday-client", "run-2", "order-2", "appointment.requested", "2026-12-15T10:07:00Z", "{}", "rejected", None, "bad", '{"request_id":"req-5","status":"rejected","summary":"bad"}', "2026-12-15T10:07:01.000+00:00", "2026-12-15T10:07:01.050+00:00", 50),
    ]


def _seed_workspace(workdir: Path) -> None:
    workdir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(workdir / "harness.db")
    try:
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            [
                ("run-1", "closed", 10.0, "2026-12-14T08:00:00.000+00:00", "2026-12-14T12:00:00.000+00:00"),
                ("run-2", "closed", 5.0, "2026-12-15T08:00:00.000+00:00", "2026-12-15T12:00:00.000+00:00"),
            ],
        )
        conn.executemany(
            "INSERT INTO products (product_id, run_id, origin_order_id, client_name, active_release_id, active_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("halden-trail", "run-1", "order-1", "Halden Trail", 2, "2.0.0", "2026-12-14T08:05:00.000+00:00", "2026-12-14T09:04:00.000+00:00"),
                ("friday-client", "run-2", "order-2", "Friday Client", 3, "1.0.0", "2026-12-15T08:05:00.000+00:00", "2026-12-15T08:15:00.000+00:00"),
            ],
        )
        conn.executemany(
            "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, world_json, model_gateway_json, virtual_now, state, stage, note, release_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("order-1", "run-1", "new_product", "halden-trail", "Halden Trail", "Build a returns desk", "{}", "{}", "2026-12-14T08:00:00Z", "live", "live", "Version 1.0.0 is live", "{}", "2026-12-14T08:05:00.000+00:00", "2026-12-14T08:15:00.000+00:00"),
                ("order-change", "run-1", "change", "halden-trail", "Halden Trail", "Holiday returns policy", "{}", "{}", "2026-12-14T09:00:00Z", "live", "live", "Version 2.0.0 is live", "{}", "2026-12-14T09:00:00.000+00:00", "2026-12-14T09:04:00.000+00:00"),
                ("order-2", "run-2", "new_product", "friday-client", "Friday Client", "Build an appointment desk", "{}", "{}", "2026-12-15T08:00:00Z", "live", "live", "Version 1.0.0 is live", "{}", "2026-12-15T08:05:00.000+00:00", "2026-12-15T08:15:00.000+00:00"),
            ],
        )
        conn.executemany(
            "INSERT INTO molds (id, product_id, version, content_json, created_at) VALUES (?, ?, ?, ?, ?)",
            [
                (1, "halden-trail", "1.0.0", json.dumps({"version": "1.0.0", "conversation_refs": [1, 2], "rules": [{"id": "R1"}]}), "2026-12-14T08:04:00.000+00:00"),
                (2, "halden-trail", "2.0.0", json.dumps({"version": "2.0.0", "conversation_refs": [2, 3], "rules": [{"id": "R1"}, {"id": "R2"}]}), "2026-12-14T09:02:00.000+00:00"),
                (3, "friday-client", "1.0.0", json.dumps({"version": "1.0.0", "conversation_refs": [4], "rules": [{"id": "R3"}]}), "2026-12-15T08:04:00.000+00:00"),
            ],
        )
        conn.executemany(
            "INSERT INTO conversations (id, run_id, order_id, person_id, question, answer, virtual_now, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "run-1", "order-1", "person-1", "Refund window?", "30 days", "2026-12-14T08:01:00Z", "2026-12-14T08:01:00.000+00:00"),
                (2, "run-1", "order-1", "person-2", "Approval limit?", "$100", "2026-12-14T08:02:00Z", "2026-12-14T08:02:00.000+00:00"),
                (3, "run-1", "order-change", "person-2", "Holiday window?", "45 days", "2026-12-14T09:00:30Z", "2026-12-14T09:00:30.000+00:00"),
                (4, "run-2", "order-2", "person-3", "Appointment length?", "30 minutes", "2026-12-15T08:01:00Z", "2026-12-15T08:01:00.000+00:00"),
            ],
        )
        conn.executemany(
            "INSERT INTO stage_runs (run_id, product_id, order_id, stage, harness, model, issue_id, input_tokens, output_tokens, cost_usd, duration_ms, outcome, commit_sha, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            _stage_rows(),
        )
        conn.executemany(
            "INSERT INTO model_calls (run_id, product_id, order_id, stage, model, input_tokens, output_tokens, cost_usd, latency_ms, outcome, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            _model_call_rows(),
        )
        conn.executemany(
            "INSERT INTO releases (product_id, version, order_id, run_id, status, commit_sha, repo_url, notes, created_at, updated_at, switched_live_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("halden-trail", "1.0.0", "order-1", "run-1", "superseded", "a" * 40, "https://github.com/yordi68/halden-trail", "Release 1.0.0 from mold 1.0.0", "2026-12-14T08:16:00.000+00:00", "2026-12-14T09:04:00.000+00:00", "2026-12-14T08:15:00.000+00:00"),
                ("halden-trail", "2.0.0", "order-change", "run-1", "active", "b" * 40, "https://github.com/yordi68/halden-trail", "Release 2.0.0 holiday change", "2026-12-14T09:04:00.000+00:00", "2026-12-14T09:04:00.000+00:00", "2026-12-14T09:04:00.000+00:00"),
                ("friday-client", "1.0.0", "order-2", "run-2", "active", "c" * 40, "https://github.com/yordi68/friday-client", "Release 1.0.0 from mold 1.0.0", "2026-12-15T08:16:00.000+00:00", "2026-12-15T08:16:00.000+00:00", "2026-12-15T08:15:00.000+00:00"),
            ],
        )
        conn.executemany(
            "INSERT INTO deliveries (request_id, product_id, run_id, order_id, kind, virtual_now, payload_json, status, served_by_version, summary, response_json, received_at, completed_at, duration_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            _delivery_rows(),
        )
        conn.executemany(
            "INSERT INTO checks (product_id, version, run_id, order_id, rule_id, check_name, outcome, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("halden-trail", "1.0.0", "run-1", "order-1", "R1", "refund_window", "passed", '{"ok":true}', "2026-12-14T08:13:00.000+00:00"),
                ("halden-trail", "2.0.0", "run-1", "order-change", "R2", "approval_limit", "passed", '{"ok":true}', "2026-12-14T09:03:30.000+00:00"),
                ("friday-client", "1.0.0", "run-2", "order-2", "R3", "appointment_length", "passed", '{"ok":true}', "2026-12-15T08:13:00.000+00:00"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    raw_ledger = workdir / "ledger" / "run-1" / "stages.jsonl"
    raw_ledger.parent.mkdir(parents=True, exist_ok=True)
    raw_ledger.write_text('{"raw":"original-ledger-line"}\n', encoding="utf-8")

    raw_conversation = workdir / "conversations" / "run-1" / "order-1.jsonl"
    raw_conversation.parent.mkdir(parents=True, exist_ok=True)
    raw_records = [
        {"ts": "2026-12-14T08:01:00.000+00:00", "run_id": "run-1", "order_id": "order-1", "event": "question", "person_id": "person-1", "question": "Refund window?", "answer": None, "virtual_now": "2026-12-14T08:01:00Z", "data": {"field": "refund_window"}, "conversation_id": 1},
        {"ts": "2026-12-14T08:02:00.000+00:00", "run_id": "run-1", "order_id": "order-1", "event": "answer", "person_id": "person-2", "question": "Approval limit?", "answer": "$100", "virtual_now": "2026-12-14T08:02:00Z", "data": {"field": "approval_limit"}, "conversation_id": 2},
    ]
    raw_conversation.write_text(
        "\n".join(json.dumps(record) for record in raw_records) + "\n",
        encoding="utf-8",
    )

    raw_delivery = workdir / "deliveries" / "run-1" / "deliveries.jsonl"
    raw_delivery.parent.mkdir(parents=True, exist_ok=True)
    raw_delivery.write_text(
        json.dumps({"request_id": "req-raw", "product_id": "halden-trail", "run_id": "run-1", "status": "handled", "payload": {"x": 1}}) + "\n",
        encoding="utf-8",
    )

    reports = workdir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "contract-check-vps-test.json").write_text(
        json.dumps({"ok": True, "run_id": "run-1", "checks": [{"name": "deliver", "ok": True}]}) + "\n",
        encoding="utf-8",
    )
    (reports / "planted-bugs-test.json").write_text(
        json.dumps({"caught": 3, "planted": 3}) + "\n",
        encoding="utf-8",
    )

    routing = [
        {
            "at": "2026-12-14T09:00:00Z",
            "from_model": "gpt-4o-mini",
            "to_model": "claude-sonnet",
            "reason": "Change order needs stronger model",
            "effect": "Change stages cost 0.042 USD over 3 stage runs",
            "evidence": "ledger/stage_runs.jsonl",
        },
        {
            "at": "2026-12-15T08:00:00Z",
            "from_model": "claude-sonnet",
            "to_model": "gpt-4o-mini",
            "reason": "Routine discovery only",
            "effect": "Discovery latency lowered",
            "evidence": "ledger/model_calls.jsonl",
        },
    ]
    (workdir / "routing_changes.json").write_text(
        json.dumps(routing, indent=2) + "\n",
        encoding="utf-8",
    )


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _claim_backing_paths(claims_text: str) -> list[str]:
    paths: list[str] = []
    in_table = False
    for line in claims_text.splitlines():
        if line.startswith("| Claim | Backing files |"):
            in_table = True
            continue
        if in_table and line.startswith("| ---"):
            continue
        if in_table and line.startswith("|"):
            parts = line.split("|")
            if len(parts) >= 4:
                backing = parts[2]
                pieces = backing.split("`")
                for index in range(1, len(pieces), 2):
                    paths.append(pieces[index])
            continue
        if in_table and not line.startswith("|"):
            in_table = False
    return paths


async def test_export_artifacts_full_workspace_and_idempotent_rerun(tmp_path):
    workdir = tmp_path / "work"
    out_dir = tmp_path / "artifacts"
    _seed_workspace(workdir)
    known_gaps = ["Supplied gap: product repository visibility is checked manually before submission."]

    summary = await export_artifacts(workdir, out_dir, known_gaps=known_gaps)

    expected_dirs = [
        out_dir / "ledger",
        out_dir / "conversations",
        out_dir / "deliveries",
        out_dir / "checks",
        out_dir / "molds",
    ]
    for path in expected_dirs:
        assert path.is_dir()
    expected_files = [
        out_dir / "ledger" / "stage_runs.jsonl",
        out_dir / "ledger" / "model_calls.jsonl",
        out_dir / "ledger" / "orders.jsonl",
        out_dir / "ledger" / "releases.jsonl",
        out_dir / "ledger" / "products.jsonl",
        out_dir / "ledger" / "run-1" / "stages.jsonl",
        out_dir / "ledger" / "run-1" / "model_calls.jsonl",
        out_dir / "ledger" / "run-2" / "stages.jsonl",
        out_dir / "ledger" / "raw" / "run-1" / "stages.jsonl",
        out_dir / "conversations" / "run-1" / "order-1.jsonl",
        out_dir / "conversations" / "run-1" / "db_conversations.jsonl",
        out_dir / "conversations" / "run-2" / "db_conversations.jsonl",
        out_dir / "deliveries" / "all_deliveries.jsonl",
        out_dir / "deliveries" / "run-1" / "deliveries.jsonl",
        out_dir / "deliveries" / "run-2" / "deliveries.jsonl",
        out_dir / "deliveries" / "raw" / "run-1" / "deliveries.jsonl",
        out_dir / "checks" / "checks.jsonl",
        out_dir / "molds" / "molds.json",
        out_dir / "accounting.json",
        out_dir / "RELEASES.md",
        out_dir / "RESULTS.md",
        out_dir / "CLAIMS.md",
    ]
    for path in expected_files:
        assert path.is_file()
        if path.suffix != ".md":
            assert path.stat().st_size > 0

    counts = summary["counts"]
    assert summary["db_found"] is True
    assert counts == {
        "runs": 2,
        "products": 2,
        "orders": 3,
        "stage_runs": 12,
        "model_calls": 6,
        "deliveries": 5,
        "releases": 3,
        "molds": 3,
        "conversations_db": 4,
        "conversations_copied_files": 1,
        "conversations_copied_records": 2,
        "conversations_fallback_records": 2,
        "conversation_files": 3,
        "checks": 3,
    }

    stage_seed = _stage_rows()
    ledger_records = _read_jsonl(out_dir / "ledger" / "stage_runs.jsonl")
    assert len(ledger_records) == len(stage_seed) == 12
    assert list(ledger_records[0].keys()) == [
        "ts",
        "run_id",
        "product_id",
        "order_id",
        "stage",
        "harness",
        "model",
        "issue_id",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "duration_ms",
        "outcome",
        "commit_sha",
        "details",
    ]
    assert ledger_records[0]["details"] == {"step": "discover"}
    assert {record["product_id"] for record in ledger_records} == {"halden-trail", "friday-client"}
    assert {record["run_id"] for record in ledger_records} == {"run-1", "run-2"}
    assert [record["stage"] for record in ledger_records].count("build") == 3
    assert len(_read_jsonl(out_dir / "ledger" / "run-1" / "stages.jsonl")) == 7
    assert len(_read_jsonl(out_dir / "ledger" / "run-2" / "stages.jsonl")) == 5
    assert (out_dir / "ledger" / "raw" / "run-1" / "stages.jsonl").read_text(encoding="utf-8") == '{"raw":"original-ledger-line"}\n'
    model_ledger = _read_jsonl(out_dir / "ledger" / "model_calls.jsonl")
    assert len(model_ledger) == 6
    for record in model_ledger:
        assert "provider" in record and record["provider"] is None
        assert "request_id" in record and record["request_id"] is None
        assert "pricing_status" in record and record["pricing_status"] is None
    assert len(_read_jsonl(out_dir / "ledger" / "orders.jsonl")) == 3
    assert len(_read_jsonl(out_dir / "ledger" / "releases.jsonl")) == 3
    assert len(_read_jsonl(out_dir / "ledger" / "products.jsonl")) == 2
    order_ledger_record = _read_jsonl(out_dir / "ledger" / "orders.jsonl")[1]
    assert order_ledger_record["order_id"] == "order-change"
    assert order_ledger_record["kind"] == "change"
    assert "release_version" in order_ledger_record
    assert "request_text" not in order_ledger_record and "world" not in order_ledger_record

    assert (out_dir / "conversations" / "run-1" / "order-1.jsonl").read_bytes() == (
        workdir / "conversations" / "run-1" / "order-1.jsonl"
    ).read_bytes()
    fallback_run1 = _read_jsonl(out_dir / "conversations" / "run-1" / "db_conversations.jsonl")
    fallback_run2 = _read_jsonl(out_dir / "conversations" / "run-2" / "db_conversations.jsonl")
    assert [record["conversation_id"] for record in fallback_run1] == [3]
    assert fallback_run1[0]["question"] == "Holiday window?"
    assert fallback_run1[0]["answer"] == "45 days"
    assert [record["conversation_id"] for record in fallback_run2] == [4]
    assert fallback_run2[0]["source"] == "conversations"

    deliveries = _read_jsonl(out_dir / "deliveries" / "all_deliveries.jsonl")
    assert [record["request_id"] for record in deliveries] == ["req-1", "req-2", "req-3", "req-4", "req-5"]
    for record in deliveries:
        for field in ("request_id", "served_by_version", "status", "received_at", "completed_at", "duration_ms"):
            assert field in record
        assert "payload" not in record
    assert deliveries[0]["response"] == {
        "request_id": "req-1",
        "status": "handled",
        "served_by_version": "1.0.0",
        "summary": "ok",
    }
    assert len(_read_jsonl(out_dir / "deliveries" / "run-1" / "deliveries.jsonl")) == 4
    assert len(_read_jsonl(out_dir / "deliveries" / "run-2" / "deliveries.jsonl")) == 1
    assert (out_dir / "deliveries" / "raw" / "run-1" / "deliveries.jsonl").read_bytes() == (
        workdir / "deliveries" / "run-1" / "deliveries.jsonl"
    ).read_bytes()

    checks = _read_jsonl(out_dir / "checks" / "checks.jsonl")
    assert len(checks) == 3
    assert checks[0]["rule_id"] == "R1"
    assert checks[0]["details"] == {"ok": True}
    molds = json.loads((out_dir / "molds" / "molds.json").read_text(encoding="utf-8"))
    assert len(molds) == 3
    assert molds[1]["conversation_refs"] == [2, 3]
    assert molds[1]["content"]["rules"][1]["id"] == "R2"

    releases_md = (out_dir / "RELEASES.md").read_text(encoding="utf-8")
    for product_id in ("halden-trail", "friday-client"):
        assert product_id in releases_md
    for version in ("1.0.0", "2.0.0"):
        assert version in releases_md
    for sha in ("a" * 40, "b" * 40, "c" * 40):
        assert sha in releases_md
    for value in ("run-1", "run-2", "order-1", "order-change", "order-2", "new_product", "change", "superseded", "active", "discovery"):
        assert value in releases_md

    results_md = (out_dir / "RESULTS.md").read_text(encoding="utf-8")
    for heading in (
        "## Cost and time per stage",
        "## Cost and time per accepted change",
        "## Time per delivery",
        "## Live cost and time per unique served delivery",
        "## Model calls and cost",
        "## Routing changes",
    ):
        assert heading in results_md
    total_duration = sum(row[10] for row in stage_seed)
    total_input = sum(row[7] for row in stage_seed)
    total_output = sum(row[8] for row in stage_seed)
    total_stage_cost = sum((Decimal(str(row[9])) for row in stage_seed), Decimal("0"))
    assert f"| **Totals** | 12 | {total_duration} | {total_duration / 12:.1f} | {total_input} | {total_output} | {total_stage_cost:.6f} | 0 | failed=1; succeeded=11 |" in results_md
    assert "| build | 3 | 6300 | 2100.0 | 630 | 340 | 0.068000 | 0 | succeeded=3 |" in results_md
    assert "| test | 3 | 1100 | 366.7 | 0 | 0 | 0.000000 | 0 | failed=1; succeeded=2 |" in results_md
    change_line = next(line for line in results_md.splitlines() if line.startswith("| order-change |"))
    assert "| yes | 2.0.0:product_active_release_id; 2.0.0:product_active_version; 2.0.0:release_status_active; 2.0.0:switched_live_at |" in change_line
    assert "| 3 | 0 | 3650 | 370 | 210 | 0.042000 | 0 | 2 | 0 | 0.042000 | 0 | 2.0.0 | active | " + "b" * 40 in change_line
    assert "| **Accepted totals** (1 accepted changes) |" in results_md
    assert "| **All change attempts totals** (1 attempts) |" in results_md
    accepted_line = next(line for line in results_md.splitlines() if line.startswith("| **Accepted totals**"))
    assert "| 3 | 0 | 3650 | 370 | 210 | 0.042000 | 0 | 2 | 0 | 0.042000 | 0 |" in accepted_line
    assert "| handled | 3 | 150.0 | 200 |" in results_md
    assert "| deferred | 1 | 300.0 | 300 |" in results_md
    assert "| rejected | 1 | 50.0 | 50 |" in results_md
    assert "| 2.0.0 | 2 | 225.0 | 300 |" in results_md
    assert "| halden-trail | run-1 | 4 | 3 | 1 | 0 | 0 | 187.5 | 300 | 1.0.0, 2.0.0 |" in results_md
    assert "| friday-client | run-2 | 1 | 0 | 0 | 1 | 0 | 50.0 | 50 |  |" in results_md
    assert "| **Totals** | 5 | 160.0 | 300 |" in results_md
    live_line = next(line for line in results_md.splitlines() if line.startswith("| run-1 |"))
    assert "| halden-trail | 4 | 0 | 3 | 1 | 0 | 0 | 0.000000 | 0 | 0.000000 | 4 | 0.072000 | 0 | 0.018000 | 187.5 | 300 | 0.0 |" in live_line
    live_line_run2 = next(line for line in results_md.splitlines() if line.startswith("| run-2 |"))
    assert "| friday-client | 1 | 0 | 0 | 0 | 1 | 0 | 0.000000 | 0 | 0.000000 | 2 | 0.026000 | 0 | 0.026000 | 50.0 | 50 | 0.0 |" in live_line_run2
    live_section = results_md.split("## Live cost and time per unique served delivery")[1].split("## Model calls and cost")[0]
    live_totals = next(line for line in live_section.splitlines() if line.startswith("| **Totals** |"))
    assert "| 5 | 0 | 3 | 1 | 1 | 0 | 0.000000 | 0 | 0.000000 | 6 | 0.098000 | 0 | 0.019600 | 160.0 | 300 | 0.0 |" in live_totals
    model_totals = "| **Totals** | 6 | 890 | 470 | 0.098000 | 0 | 308.3 |"
    assert results_md.count(model_totals) == 4
    assert "| claude-sonnet | 3 | 590 | 320 | 0.068000 | 0 | 416.7 |" in results_md
    assert "| gpt-4o-mini | 3 | 300 | 150 | 0.030000 | 0 | 200.0 |" in results_md
    assert "| friday-client | 2 | 240 | 120 | 0.026000 | 0 | 265.0 |" in results_md
    assert "| (none) | 6 | 890 | 470 | 0.098000 | 0 | 308.3 |" in results_md
    assert "Total model calls: 6; input tokens: 890; output tokens: 470; known cost USD: 0.098000; unknown cost calls: 0; avg latency ms: 308.3." in results_md
    assert "Change order needs stronger model" in results_md
    assert "Change stages cost 0.042 USD over 3 stage runs" in results_md
    assert "Routine discovery only" in results_md
    assert "Discovery latency lowered" in results_md
    accounting = json.loads((out_dir / "accounting.json").read_text(encoding="utf-8"))
    assert accounting["schema"] == "forge-accounting-v1"
    assert accounting["changes"]["accepted_orders"] == ["order-change"]
    assert accounting["changes"]["accepted"]["stage_known_cost_usd"] == "0.042000"
    assert accounting["changes"]["accepted"]["model_known_cost_usd"] == "0.042000"
    assert accounting["live"]["by_run"]["run-1"]["unique_served_requests"] == 4
    assert accounting["live"]["by_run"]["run-1"]["fully_allocated_known_cost_per_unique_served_request_usd"] == "0.018000"
    assert accounting["live"]["totals"]["live_known_cost_per_unique_served_request_usd"] == "0.000000"
    assert accounting["live"]["totals"]["fully_allocated_known_cost_per_unique_served_request_usd"] == "0.019600"

    claims_md = (out_dir / "CLAIMS.md").read_text(encoding="utf-8")
    assert "## Known gaps" in claims_md
    assert "## Note to a client" in claims_md
    assert known_gaps[0] in claims_md
    assert "Review before submission" in claims_md
    assert "Release commit SHAs are recorded in RELEASES.md but were not verified" in claims_md
    assert "reports/contract-check-vps-test.json" in claims_md
    assert "reports/planted-bugs-test.json" in claims_md
    assert "checks/checks.jsonl" in claims_md
    assert "molds/molds.json" in claims_md
    assert "deliveries/all_deliveries.jsonl" in claims_md
    backing_paths = _claim_backing_paths(claims_md)
    assert backing_paths
    for path_text in backing_paths:
        assert any((base / path_text).exists() for base in (out_dir, workdir)), path_text

    first_snapshot = _snapshot(out_dir)
    second_summary = await export_artifacts(workdir, out_dir, known_gaps=known_gaps)
    second_snapshot = _snapshot(out_dir)
    assert second_snapshot == first_snapshot
    assert second_summary["counts"] == summary["counts"]
    assert second_summary["files"] == summary["files"]


async def test_export_empty_workspace_creates_zero_count_artifacts(tmp_path):
    workdir = tmp_path / "empty-work"
    out_dir = tmp_path / "empty-out"

    summary = await export_artifacts(workdir, out_dir)

    assert summary["db_found"] is False
    assert all(value == 0 for value in summary["counts"].values())
    assert (out_dir / "ledger" / "stage_runs.jsonl").read_text(encoding="utf-8") == ""
    assert (out_dir / "deliveries" / "all_deliveries.jsonl").read_text(encoding="utf-8") == ""
    assert (out_dir / "checks" / "checks.jsonl").read_text(encoding="utf-8") == ""
    assert json.loads((out_dir / "molds" / "molds.json").read_text(encoding="utf-8")) == []
    assert (out_dir / "conversations").is_dir()
    releases_md = (out_dir / "RELEASES.md").read_text(encoding="utf-8")
    results_md = (out_dir / "RESULTS.md").read_text(encoding="utf-8")
    claims_md = (out_dir / "CLAIMS.md").read_text(encoding="utf-8")
    assert "No releases recorded in harness.db." in releases_md
    assert "No routing changes recorded." in results_md
    assert "No stage runs recorded" in results_md
    assert "No deliveries recorded" in results_md
    assert "No model calls recorded" in results_md
    assert "harness.db was not found" in claims_md
    assert "No stage_runs rows were recorded in harness.db." in claims_md
    assert "No deliveries rows were recorded in harness.db." in claims_md
    assert "No checks rows were recorded in harness.db." in claims_md
    assert "No claims are made because no backing evidence was found." in claims_md
    assert "No routing_changes.json file was found" in claims_md


def test_export_cli_writes_filtered_artifacts_and_known_gaps(tmp_path, capsys):
    workdir = tmp_path / "work"
    out_dir = tmp_path / "cli-out"
    _seed_workspace(workdir)
    gaps_file = tmp_path / "gaps.txt"
    gaps_file.write_text("CLI gap one.\n- CLI gap two.\n\n", encoding="utf-8")

    exit_code = export_main(
        [
            "--workdir",
            str(workdir),
            "--out",
            str(out_dir),
            "--known-gaps-file",
            str(gaps_file),
            "--product",
            "halden-trail",
            "--run",
            "run-1",
        ]
    )

    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["filters"] == {"products": ["halden-trail"], "runs": ["run-1"]}
    assert summary["counts"]["stage_runs"] == 7
    assert summary["counts"]["deliveries"] == 4
    assert summary["counts"]["releases"] == 2
    assert summary["counts"]["molds"] == 2
    assert summary["counts"]["model_calls"] == 4
    assert summary["counts"]["checks"] == 2
    assert summary["counts"]["conversations_db"] == 3
    assert summary["counts"]["conversations_copied_files"] == 1
    assert summary["counts"]["conversations_fallback_records"] == 1
    assert "CLI gap one." in summary["known_gaps"]
    assert "CLI gap two." in summary["known_gaps"]

    ledger_records = _read_jsonl(out_dir / "ledger" / "stage_runs.jsonl")
    assert len(ledger_records) == 7
    assert all(record["product_id"] == "halden-trail" and record["run_id"] == "run-1" for record in ledger_records)
    deliveries = _read_jsonl(out_dir / "deliveries" / "all_deliveries.jsonl")
    assert [record["request_id"] for record in deliveries] == ["req-1", "req-2", "req-3", "req-4"]
    releases_md = (out_dir / "RELEASES.md").read_text(encoding="utf-8")
    assert "halden-trail" in releases_md
    assert "friday-client" not in releases_md
    claims_md = (out_dir / "CLAIMS.md").read_text(encoding="utf-8")
    assert "Export filters: products=halden-trail; runs=run-1." in claims_md
    assert "CLI gap one." in claims_md
    assert "CLI gap two." in claims_md
    assert "Export is filtered (products=halden-trail; runs=run-1)" in claims_md


async def test_export_discloses_missing_refs_placeholder_and_routing_gaps(tmp_path):
    workdir = tmp_path / "work"
    out_dir = tmp_path / "out"
    workdir.mkdir(parents=True)
    conn = sqlite3.connect(workdir / "harness.db")
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO molds (product_id, version, content_json, created_at) VALUES (?, ?, ?, ?)",
            ("demo", "1.0.0", json.dumps({"conversation_refs": [99], "placeholder": True}), "2026-12-14T08:00:00Z"),
        )
        conn.execute(
            "INSERT INTO releases (product_id, version, order_id, run_id, status, commit_sha, repo_url, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("demo", "1.0.0", "o1", "r1", "active", None, "file:///repo", "placeholder release", "2026-12-14T08:00:00Z", "2026-12-14T08:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()
    (workdir / "routing_changes.json").write_text(
        json.dumps([{"at": "2026-12-14T09:00:00Z", "from_model": "a", "to_model": "b", "reason": "", "effect": ""}]) + "\n",
        encoding="utf-8",
    )

    summary = await export_artifacts(workdir, out_dir)
    gaps_text = "\n".join(summary["known_gaps"])
    assert "Mold demo 1.0.0 is a legacy placeholder mold." in gaps_text
    assert "Mold demo 1.0.0 (missing refs: 99) cites conversation ids missing from exported logs." in gaps_text
    assert "Release demo 1.0.0 notes mention a placeholder." in gaps_text
    assert "Release demo 1.0.0 has no commit_sha recorded." in gaps_text
    assert "Routing change 2026-12-14T09:00:00Z has no reason recorded." in gaps_text
    assert "Routing change 2026-12-14T09:00:00Z has no effect recorded." in gaps_text
    claims_md = (out_dir / "CLAIMS.md").read_text(encoding="utf-8")
    assert "placeholder" in claims_md
    assert "Every mold conversation_ref resolves" not in claims_md
    assert "routing change(s) are listed" not in claims_md


def _seed_change_accounting_workspace(workdir: Path) -> None:
    workdir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(workdir / "harness.db")
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("run-1", "closed", 10.0, "2026-12-14T08:00:00Z", "2026-12-14T12:00:00Z"),
        )
        conn.execute(
            "INSERT INTO products (product_id, run_id, origin_order_id, client_name, active_release_id, active_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("demo", "run-1", "order-new", "Demo", 2, "2.0.0", "2026-12-14T08:00:00Z", "2026-12-14T09:04:00Z"),
        )
        conn.executemany(
            "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, world_json, model_gateway_json, virtual_now, state, stage, note, release_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("order-new", "run-1", "new_product", "demo", "Demo", "Build", '{"factory_token":"do-not-export"}', "{}", "2026-12-14T08:00:00Z", "live", "live", "live", '{"version":"1.0.0"}', "2026-12-14T08:00:00Z", "2026-12-14T08:15:00Z"),
                ("order-accepted", "run-1", "change", "demo", "Demo", "Change one", "{}", "{}", "2026-12-14T09:00:00Z", "live", "live", "live", '{"version":"2.0.0"}', "2026-12-14T09:00:00Z", "2026-12-14T09:04:00Z"),
                ("order-unaccepted", "run-1", "change", "demo", "Demo", "Change two", "{}", "{}", "2026-12-14T10:00:00Z", "failed", "failed", "gate failed", None, "2026-12-14T10:00:00Z", "2026-12-14T10:02:00Z"),
            ],
        )
        conn.executemany(
            "INSERT INTO releases (id, product_id, version, order_id, run_id, status, commit_sha, repo_url, notes, created_at, updated_at, switched_live_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "demo", "1.0.0", "order-new", "run-1", "superseded", "a" * 40, "https://github.com/example/demo", "Release 1.0.0", "2026-12-14T08:16:00Z", "2026-12-14T09:04:00Z", "2026-12-14T08:15:00Z"),
                (2, "demo", "2.0.0", "order-accepted", "run-1", "active", "b" * 40, "https://github.com/example/demo", "Release 2.0.0", "2026-12-14T09:04:00Z", "2026-12-14T09:04:00Z", "2026-12-14T09:04:00Z"),
                (3, "demo", "3.0.0", "order-unaccepted", "run-1", "candidate", "c" * 40, "https://github.com/example/demo", "Release 3.0.0 candidate", "2026-12-14T10:02:00Z", "2026-12-14T10:02:00Z", None),
            ],
        )
        conn.executemany(
            "INSERT INTO stage_runs (run_id, product_id, order_id, stage, harness, model, issue_id, input_tokens, output_tokens, cost_usd, duration_ms, outcome, commit_sha, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("run-1", "demo", "order-new", "discover", "forge", "m", None, 1, 1, 0.02, 100, "succeeded", None, "{}", "2026-12-14T08:01:00Z"),
                ("run-1", "demo", "order-accepted", "discover", "forge", "m", None, 10, 5, 0.01, 100, "succeeded", None, "{}", "2026-12-14T09:01:00Z"),
                ("run-1", "demo", "order-accepted", "build", "forge", "m", "Issue: #2", 20, 10, 0.02, 200, "succeeded", "b" * 40, "{}", "2026-12-14T09:02:00Z"),
                ("run-1", "demo", "order-accepted", "test", "forge", None, None, 0, 0, 0.03, 400, "failed", "b" * 40, '{"gate":"failed"}', "2026-12-14T09:03:00Z"),
                ("run-1", "demo", "order-accepted", "test", "forge", None, None, 0, 0, 0.0, 150, "succeeded", "b" * 40, '{"gate":"passed"}', "2026-12-14T09:03:30Z"),
                ("run-1", "demo", "order-accepted", "deploy", "forge", None, None, 0, 0, 0.0, 50, "succeeded", "b" * 40, "{}", "2026-12-14T09:04:00Z"),
                ("run-1", "demo", "order-unaccepted", "build", "forge", "m", "Issue: #3", 30, 15, 0.04, 700, "failed", "c" * 40, '{"gate":"failed"}', "2026-12-14T10:01:00Z"),
            ],
        )
        conn.executemany(
            "INSERT INTO model_calls (run_id, product_id, order_id, stage, model, input_tokens, output_tokens, cost_usd, latency_ms, outcome, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("run-1", "demo", "order-new", "build", "m", 5, 2, 0.01, 100, "succeeded", "2026-12-14T08:02:00Z"),
                ("run-1", "demo", "order-accepted", "discover", "m", 10, 5, 0.015, 100, "succeeded", "2026-12-14T09:01:00Z"),
                ("run-1", "demo", "order-accepted", "build", "m", 20, 10, 0.025, 300, "failed", "2026-12-14T09:02:00Z"),
                ("run-1", "demo", "order-unaccepted", "discover", "m", 10, 5, 0.01, 100, "succeeded", "2026-12-14T10:00:30Z"),
                ("run-1", "demo", "order-unaccepted", "build", "m", 30, 15, 0.05, 500, "failed", "2026-12-14T10:01:00Z"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


async def test_export_accounting_unaccepted_change_excluded_and_failed_attempts_included(tmp_path):
    workdir = tmp_path / "work"
    out_dir = tmp_path / "out"
    _seed_change_accounting_workspace(workdir)

    summary = await export_artifacts(workdir, out_dir)

    accounting = json.loads((out_dir / "accounting.json").read_text(encoding="utf-8"))
    changes = accounting["changes"]
    assert changes["accepted_orders"] == ["order-accepted"]
    assert changes["unaccepted_orders"] == ["order-unaccepted"]
    rows = {row["order_id"]: row for row in changes["orders"]}
    accepted = rows["order-accepted"]
    assert accepted["accepted"] is True
    assert "2.0.0:switched_live_at" in accepted["live_evidence"]
    assert accepted["stage_runs"] == 5
    assert accepted["failed_stage_runs"] == 1
    assert accepted["stage_duration_ms"] == 900
    assert accepted["stage_known_cost_usd"] == "0.060000"
    assert accepted["model_calls"] == 2
    assert accepted["failed_model_calls"] == 1
    assert accepted["model_known_cost_usd"] == "0.040000"
    unaccepted = rows["order-unaccepted"]
    assert unaccepted["accepted"] is False
    assert unaccepted["live_evidence"] == []
    assert unaccepted["release_statuses"] == ["candidate"]
    assert unaccepted["stage_runs"] == 1
    assert unaccepted["failed_stage_runs"] == 1
    assert unaccepted["stage_duration_ms"] == 700
    assert unaccepted["stage_known_cost_usd"] == "0.040000"
    assert unaccepted["model_calls"] == 2
    assert unaccepted["failed_model_calls"] == 1
    assert unaccepted["model_known_cost_usd"] == "0.060000"
    assert changes["accepted"]["count"] == 1
    assert changes["accepted"]["stage_known_cost_usd"] == "0.060000"
    assert changes["accepted"]["model_known_cost_usd"] == "0.040000"
    assert changes["unaccepted"]["count"] == 1
    assert changes["unaccepted"]["stage_known_cost_usd"] == "0.040000"
    assert changes["unaccepted"]["model_known_cost_usd"] == "0.060000"
    assert changes["all_attempts"]["count"] == 2
    assert changes["all_attempts"]["stage_runs"] == 6
    assert changes["all_attempts"]["failed_stage_runs"] == 2
    assert changes["all_attempts"]["stage_duration_ms"] == 1600
    assert changes["all_attempts"]["stage_known_cost_usd"] == "0.100000"
    assert changes["all_attempts"]["model_known_cost_usd"] == "0.100000"
    assert summary["accounting"]["changes"]["accepted_orders"] == ["order-accepted"]

    results_md = (out_dir / "RESULTS.md").read_text(encoding="utf-8")
    unaccepted_line = next(line for line in results_md.splitlines() if line.startswith("| order-unaccepted |"))
    assert "| no |  | 1 | 1 | 700 | 30 | 15 | 0.040000 | 0 | 2 | 1 | 0.060000 | 0 | 3.0.0 | candidate | " + "c" * 40 in unaccepted_line
    accepted_totals = next(line for line in results_md.splitlines() if line.startswith("| **Accepted totals**"))
    assert "| **Accepted totals** (1 accepted changes) |" in accepted_totals
    assert "| 5 | 1 | 900 | 30 | 15 | 0.060000 | 0 | 2 | 1 | 0.040000 | 0 |" in accepted_totals
    all_totals = next(line for line in results_md.splitlines() if line.startswith("| **All change attempts totals**"))
    assert "| **All change attempts totals** (2 attempts) |" in all_totals
    assert "| 6 | 2 | 1600 | 60 | 30 | 0.100000 | 0 | 4 | 2 | 0.100000 | 0 |" in all_totals

    orders_rows = _read_jsonl(out_dir / "ledger" / "orders.jsonl")
    releases_rows = _read_jsonl(out_dir / "ledger" / "releases.jsonl")
    products_rows = _read_jsonl(out_dir / "ledger" / "products.jsonl")
    stage_ledger = _read_jsonl(out_dir / "ledger" / "stage_runs.jsonl")
    model_ledger = _read_jsonl(out_dir / "ledger" / "model_calls.jsonl")
    assert "do-not-export" not in json.dumps(orders_rows)
    releases_by_order = {row["order_id"]: row for row in releases_rows}
    products_by_id = {row["product_id"]: row for row in products_rows}
    recomputed: dict[str, dict] = {}
    for order in orders_rows:
        if order["kind"] != "change":
            continue
        release = releases_by_order.get(order["order_id"])
        evidence = []
        if release is not None:
            if release.get("switched_live_at"):
                evidence.append("switched")
            if release.get("status") in {"active", "superseded"}:
                evidence.append("status")
            product = products_by_id.get(order["product_id"])
            if product and product.get("active_version") == release.get("version"):
                evidence.append("product")
            if order.get("state") == "live" and order.get("release_version") == release.get("version"):
                evidence.append("order")
        order_stages = [row for row in stage_ledger if row.get("order_id") == order["order_id"]]
        order_models = [row for row in model_ledger if row.get("order_id") == order["order_id"]]
        recomputed[order["order_id"]] = {
            "accepted": bool(evidence),
            "stage_runs": len(order_stages),
            "failed_stage_runs": sum(1 for row in order_stages if str(row.get("outcome") or "").startswith("failed")),
            "stage_duration_ms": sum(row.get("duration_ms") or 0 for row in order_stages),
            "stage_known_cost": f"{sum((Decimal(str(row['cost_usd'])) for row in order_stages if row.get('cost_usd') is not None), Decimal('0')):.6f}",
            "model_calls": len(order_models),
            "failed_model_calls": sum(1 for row in order_models if str(row.get("outcome") or "").startswith("failed")),
            "model_known_cost": f"{sum((Decimal(str(row['cost_usd'])) for row in order_models if row.get('cost_usd') is not None), Decimal('0')):.6f}",
        }
    for order_id, row in rows.items():
        assert recomputed[order_id]["accepted"] is row["accepted"]
        assert recomputed[order_id]["stage_runs"] == row["stage_runs"]
        assert recomputed[order_id]["failed_stage_runs"] == row["failed_stage_runs"]
        assert recomputed[order_id]["stage_duration_ms"] == row["stage_duration_ms"]
        assert recomputed[order_id]["stage_known_cost"] == row["stage_known_cost_usd"]
        assert recomputed[order_id]["model_calls"] == row["model_calls"]
        assert recomputed[order_id]["failed_model_calls"] == row["failed_model_calls"]
        assert recomputed[order_id]["model_known_cost"] == row["model_known_cost_usd"]


def _seed_live_accounting_workspace(workdir: Path) -> None:
    workdir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(workdir / "harness.db")
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("run-1", "closed", 5.0, "2026-12-17T08:00:00Z", "2026-12-17T12:00:00Z"),
        )
        conn.execute(
            "INSERT INTO products (product_id, run_id, origin_order_id, client_name, active_release_id, active_version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("harbor-clinic", "run-1", "order-1", "Harbor Clinic", 1, "1.0.0", "2026-12-17T08:00:00Z", "2026-12-17T08:15:00Z"),
        )
        conn.execute(
            "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, world_json, model_gateway_json, virtual_now, state, stage, note, release_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("order-1", "run-1", "new_product", "harbor-clinic", "Harbor Clinic", "Build", "{}", "{}", "2026-12-17T08:00:00Z", "live", "live", "live", '{"version":"1.0.0"}', "2026-12-17T08:00:00Z", "2026-12-17T08:15:00Z"),
        )
        conn.execute(
            "INSERT INTO releases (id, product_id, version, order_id, run_id, status, commit_sha, repo_url, notes, created_at, updated_at, switched_live_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1, "harbor-clinic", "1.0.0", "order-1", "run-1", "active", "d" * 40, "https://github.com/example/harbor-clinic", "Release 1.0.0", "2026-12-17T08:16:00Z", "2026-12-17T08:16:00Z", "2026-12-17T08:15:00Z"),
        )
        conn.executemany(
            "INSERT INTO deliveries (request_id, product_id, run_id, order_id, kind, virtual_now, payload_json, status, served_by_version, summary, response_json, received_at, completed_at, duration_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("req-1", "harbor-clinic", "run-1", "order-1", "appointment.requested", "2026-12-17T09:00:00Z", "{}", "handled", "1.0.0", "ok", "{}", "2026-12-17T09:00:00Z", "2026-12-17T09:00:00.100Z", 100),
                ("req-2", "harbor-clinic", "run-1", "order-1", "appointment.requested", "2026-12-17T09:01:00Z", "{}", "handled", "1.0.0", "ok", "{}", "2026-12-17T09:01:00Z", "2026-12-17T09:01:00.200Z", 200),
                ("req-3", "harbor-clinic", "run-1", "order-1", "appointment.requested", "2026-12-17T09:02:00Z", "{}", "deferred", "1.0.0", "wait", "{}", "2026-12-17T09:02:00Z", "2026-12-17T09:02:00.300Z", 300),
                ("req-incomplete", "harbor-clinic", "run-1", "order-1", "appointment.requested", "2026-12-17T09:03:00Z", "{}", None, None, None, None, "2026-12-17T09:03:00Z", None, None),
            ],
        )
        conn.executemany(
            "INSERT INTO model_calls (run_id, product_id, order_id, stage, model, input_tokens, output_tokens, cost_usd, latency_ms, outcome, created_at, provider, request_id, pricing_status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("run-1", "harbor-clinic", "order-1", "discover", "gpt-4o-mini", 100, 50, 0.10, 500, "succeeded", "2026-12-17T08:05:00Z", "openai", "build-call-1", "priced"),
                ("run-1", "harbor-clinic", "order-1", "deliver", "gpt-4o-mini", 20, 10, 0.02, 100, "succeeded", "2026-12-17T09:00:00Z", "openai", "req-1", "priced"),
                ("run-1", "harbor-clinic", "order-1", "deliver", "claude-sonnet", 10, 5, 0.01, 300, "succeeded", "2026-12-17T09:00:05Z", "anthropic", "req-1", "priced"),
                ("run-1", "harbor-clinic", "order-1", "deliver", "gpt-4o-mini", 0, 0, None, 50, "failed", "2026-12-17T09:01:00Z", "openai", "req-2", "unknown"),
                ("run-1", "harbor-clinic", "order-1", "deliver", "gpt-4o-mini", 15, 8, 0.0, 20, "succeeded", "2026-12-17T09:02:00Z", "openai", "req-3", "priced"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


async def test_export_live_cost_unknown_pricing_new_columns_and_recompute(tmp_path):
    workdir = tmp_path / "work"
    out_dir = tmp_path / "out"
    _seed_live_accounting_workspace(workdir)

    summary = await export_artifacts(workdir, out_dir)

    accounting = json.loads((out_dir / "accounting.json").read_text(encoding="utf-8"))
    live = accounting["live"]
    run = live["by_run"]["run-1"]
    assert run["unique_served_requests"] == 3
    assert run["duplicate_delivery_rows_ignored"] == 0
    assert run["handled"] == 2
    assert run["deferred"] == 1
    assert run["live_model_calls"] == 4
    assert run["live_known_cost_usd"] == "0.030000"
    assert run["live_unknown_cost_calls"] == 1
    assert run["live_known_cost_per_unique_served_request_usd"] == "0.010000"
    assert run["fully_allocated_model_calls"] == 5
    assert run["fully_allocated_known_cost_usd"] == "0.130000"
    assert run["fully_allocated_unknown_cost_calls"] == 1
    assert run["fully_allocated_known_cost_per_unique_served_request_usd"] == "0.043333"
    assert run["avg_delivery_latency_ms"] == "200.0"
    assert run["max_delivery_latency_ms"] == 300
    assert run["avg_live_model_latency_ms"] == "117.5"
    totals = live["totals"]
    assert totals["unique_served_requests"] == 3
    assert totals["live_known_cost_usd"] == "0.030000"
    assert totals["live_unknown_cost_calls"] == 1
    assert totals["live_known_cost_per_unique_served_request_usd"] == "0.010000"
    assert totals["fully_allocated_known_cost_usd"] == "0.130000"
    assert totals["fully_allocated_known_cost_per_unique_served_request_usd"] == "0.043333"

    model_ledger = _read_jsonl(out_dir / "ledger" / "model_calls.jsonl")
    records = {(row["request_id"], row["stage"], row["provider"]) for row in model_ledger}
    assert ("build-call-1", "discover", "openai") in records
    assert ("req-1", "deliver", "anthropic") in records
    unknown_record = next(row for row in model_ledger if row["request_id"] == "req-2")
    assert unknown_record["cost_usd"] is None
    assert unknown_record["pricing_status"] == "unknown"
    zero_record = next(row for row in model_ledger if row["request_id"] == "req-3")
    assert zero_record["cost_usd"] == 0.0
    assert zero_record["pricing_status"] == "priced"
    assert model_ledger[0]["provider"] == "openai"

    deliveries_ledger = _read_jsonl(out_dir / "deliveries" / "all_deliveries.jsonl")
    served_rows, duplicate_rows = _unique_served_deliveries(deliveries_ledger)
    assert len(served_rows) == 3
    assert duplicate_rows == 0
    live_calls = [row for row in model_ledger if row.get("stage") in {"deliver", "delivery", "live", "serve", "serving"}]
    known = sum((Decimal(str(row["cost_usd"])) for row in live_calls if row.get("cost_usd") is not None and str(row.get("pricing_status") or "").lower() != "unknown"), Decimal("0"))
    unknown_count = sum(1 for row in live_calls if row.get("cost_usd") is None or str(row.get("pricing_status") or "").lower() == "unknown")
    all_known = sum((Decimal(str(row["cost_usd"])) for row in model_ledger if row.get("cost_usd") is not None and str(row.get("pricing_status") or "").lower() != "unknown"), Decimal("0"))
    assert f"{known:.6f}" == totals["live_known_cost_usd"]
    assert unknown_count == totals["live_unknown_cost_calls"]
    assert f"{known / Decimal(len(served_rows)):.6f}" == totals["live_known_cost_per_unique_served_request_usd"]
    assert f"{all_known:.6f}" == totals["fully_allocated_known_cost_usd"]
    assert f"{all_known / Decimal(len(served_rows)):.6f}" == totals["fully_allocated_known_cost_per_unique_served_request_usd"]
    durations = [row["duration_ms"] for row in served_rows if row.get("duration_ms") is not None]
    assert f"{Decimal(sum(durations)) / Decimal(len(durations)):.1f}" == totals["avg_delivery_latency_ms"]
    assert max(durations) == totals["max_delivery_latency_ms"]
    assert summary["accounting"]["live"]["totals"]["live_known_cost_usd"] == "0.030000"

    duplicate_modelled = [
        {"request_id": "req-1", "status": "handled", "duration_ms": 100, "received_at": "2026-12-17T09:00:00Z"},
        {"request_id": "req-1", "status": "handled", "duration_ms": 999, "received_at": "2026-12-17T09:00:01Z"},
        {"request_id": "req-2", "status": "deferred", "duration_ms": 200, "received_at": "2026-12-17T09:01:00Z"},
        {"request_id": "req-3", "status": None, "duration_ms": 50, "received_at": "2026-12-17T09:02:00Z"},
    ]
    unique_served, duplicates = _unique_served_deliveries(duplicate_modelled)
    assert [row["request_id"] for row in unique_served] == ["req-1", "req-2"]
    assert duplicates == 1
    deduped_live = _live_accounting(
        duplicate_modelled,
        [
            {"run_id": "run-1", "product_id": "p", "stage": "deliver", "request_id": "req-1", "cost_usd": 0.03, "pricing_status": "priced", "latency_ms": 100},
            {"run_id": "run-1", "product_id": "p", "stage": "deliver", "request_id": "req-2", "cost_usd": 0.01, "pricing_status": "priced", "latency_ms": 50},
        ],
    )
    assert deduped_live["totals"]["unique_served_requests"] == 2
    assert deduped_live["totals"]["live_known_cost_usd"] == "0.040000"
    assert deduped_live["totals"]["live_known_cost_per_unique_served_request_usd"] == "0.020000"

    results_md = (out_dir / "RESULTS.md").read_text(encoding="utf-8")
    live_section = results_md.split("## Live cost and time per unique served delivery")[1].split("## Model calls and cost")[0]
    assert "| run-1 | harbor-clinic | 3 | 0 | 2 | 1 | 0 | 4 | 0.030000 | 1 | 0.010000 | 5 | 0.130000 | 1 | 0.043333 | 200.0 | 300 | 117.5 |" in live_section
    assert "Total model calls: 5; input tokens: 145; output tokens: 73; known cost USD: 0.130000; unknown cost calls: 1; avg latency ms: 194.0." in results_md
    claims_md = (out_dir / "CLAIMS.md").read_text(encoding="utf-8")
    assert "unknown-priced rows are counted separately and excluded from known cost totals" in claims_md
    assert "1 model_calls rows have unknown pricing" in claims_md
    assert "never as zero" in claims_md


async def test_export_discloses_behavioral_coverage_and_deterministic_scope(tmp_path):
    workdir = tmp_path / "work"
    out_dir = tmp_path / "out"
    workdir.mkdir(parents=True)
    conn = sqlite3.connect(workdir / "harness.db")
    try:
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO checks (product_id, version, run_id, order_id, rule_id, check_name, outcome, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("harbor-clinic", "1.0.0", "run-1", "order-1", None, "behavioral_checks", "passed", json.dumps({"candidate_sha": "e" * 40, "covered_rule_ids": ["G1", "G2"], "uncovered_rules": [{"rule_id": "R1", "reason": "business_objective_not_directly_observable"}, {"rule_id": "R3", "reason": "runtime_retry_and_transient_failure_behavior"}]}), "2026-12-17T08:20:00Z"),
                ("harbor-clinic", "1.0.0", "run-1", "order-1", "R1", "behavioral_rule_R1_uncovered", "skipped", json.dumps({"covered": False, "uncovered_reason": "business_objective_not_directly_observable"}), "2026-12-17T08:20:01Z"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    summary = await export_artifacts(workdir, out_dir)

    gaps_text = "\n".join(summary["known_gaps"])
    assert "Deterministic checks in checks/checks.jsonl cover mold/examiner contracts" in gaps_text
    assert "Behavioral checks do not cover rule(s):" in gaps_text
    assert "harbor-clinic 1.0.0 R1 (business_objective_not_directly_observable)" in gaps_text
    assert "harbor-clinic 1.0.0 R3 (runtime_retry_and_transient_failure_behavior)" in gaps_text
    claims_md = (out_dir / "CLAIMS.md").read_text(encoding="utf-8")
    assert "Deterministic checks cover 2 rule id(s) with behavioral probes and disclose 2 uncovered rule id(s)" in claims_md
    assert "do not prove live-world outcome equivalence" in claims_md


def test_live_accounting_includes_readiness_probe_cost():
    deliveries = [
        {
            "request_id": "req-1",
            "run_id": "run-1",
            "product_id": "p",
            "status": "handled",
            "duration_ms": 10,
        }
    ]
    calls = [
        {
            "run_id": "run-1",
            "product_id": "p",
            "stage": "deliver",
            "request_id": "req-1",
            "cost_usd": 0.01,
            "pricing_status": "explicit",
            "latency_ms": 5,
        },
        {
            "run_id": "run-1",
            "product_id": "p",
            "stage": "readiness",
            "request_id": "readiness-probe",
            "cost_usd": 0.005,
            "pricing_status": "explicit",
            "latency_ms": 2,
        },
    ]
    live = _live_accounting(deliveries, calls)
    assert live["totals"]["live_known_cost_usd"] == "0.015000"
    assert live["totals"]["live_model_calls"] == 2


async def test_export_redacts_secrets_from_raw_jsonl_copies(tmp_path):
    workdir = tmp_path / "work"
    out_dir = tmp_path / "out"
    raw_dir = workdir / "ledger" / "run-1"
    raw_dir.mkdir(parents=True)
    (raw_dir / "stages.jsonl").write_text(
        json.dumps({"stage": "build", "api_key": "sk-raw-secret-value-12345"}) + "\n",
        encoding="utf-8",
    )
    await export_artifacts(workdir, out_dir)
    raw_text = (out_dir / "ledger" / "raw" / "run-1" / "stages.jsonl").read_text(encoding="utf-8")
    assert "sk-raw-secret-value-12345" not in raw_text
