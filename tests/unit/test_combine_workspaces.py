from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from harness.evidence.exporter import export_artifacts
from harness.storage.database import SCHEMA
from scripts.combine_workspaces import CombineError, combine_workspaces, main


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _new_db(workdir: Path) -> sqlite3.Connection:
    workdir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(workdir / "harness.db")
    conn.executescript(SCHEMA)
    return conn


def _insert_rows(conn: sqlite3.Connection, table: str, rows: list[dict]) -> None:
    for row in rows:
        columns = list(row.keys())
        placeholders = ", ".join("?" for _ in columns)
        conn.execute(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",
            [row[column] for column in columns],
        )


def _common_rows() -> dict[str, list[dict]]:
    return {
        "runs": [
            {
                "run_id": "run-1",
                "status": "closed",
                "budget_usd": 10.0,
                "created_at": "2026-12-14T08:00:00.000+00:00",
                "updated_at": "2026-12-14T12:00:00.000+00:00",
            }
        ],
        "products": [
            {
                "product_id": "prod-common",
                "run_id": "run-1",
                "origin_order_id": "order-1",
                "client_name": "Common",
                "active_release_id": 1,
                "active_version": "1.0.0",
                "created_at": "2026-12-14T08:05:00.000+00:00",
                "updated_at": "2026-12-14T08:15:00.000+00:00",
            }
        ],
        "orders": [
            {
                "order_id": "order-1",
                "run_id": "run-1",
                "kind": "new_product",
                "product_id": "prod-common",
                "client_name": "Common",
                "request_text": "Build common",
                "world_json": "{}",
                "model_gateway_json": "{}",
                "virtual_now": "2026-12-14T08:00:00Z",
                "state": "live",
                "stage": "live",
                "note": "Version 1.0.0 is live",
                "release_json": '{"version":"1.0.0"}',
                "created_at": "2026-12-14T08:05:00.000+00:00",
                "updated_at": "2026-12-14T08:15:00.000+00:00",
            }
        ],
        "releases": [
            {
                "id": 1,
                "product_id": "prod-common",
                "version": "1.0.0",
                "order_id": "order-1",
                "run_id": "run-1",
                "status": "active",
                "commit_sha": "a" * 40,
                "repo_url": "https://github.com/example/prod-common",
                "notes": "Release 1.0.0",
                "created_at": "2026-12-14T08:16:00.000+00:00",
                "updated_at": "2026-12-14T08:16:00.000+00:00",
                "switched_live_at": "2026-12-14T08:15:00.000+00:00",
            }
        ],
        "molds": [
            {
                "id": 1,
                "product_id": "prod-common",
                "version": "1.0.0",
                "content_json": json.dumps(
                    {"version": "1.0.0", "conversation_refs": [1]},
                    separators=(",", ":"),
                ),
                "created_at": "2026-12-14T08:04:00.000+00:00",
            }
        ],
        "conversations": [
            {
                "id": 1,
                "run_id": "run-1",
                "order_id": "order-1",
                "person_id": "person-1",
                "question": "Refund window?",
                "answer": "30 days",
                "virtual_now": "2026-12-14T08:01:00Z",
                "created_at": "2026-12-14T08:01:00.000+00:00",
            }
        ],
        "stage_runs": [
            {
                "id": 1,
                "run_id": "run-1",
                "product_id": "prod-common",
                "order_id": "order-1",
                "stage": "discover",
                "harness": "forge",
                "model": "gpt-4o-mini",
                "issue_id": None,
                "input_tokens": 100,
                "output_tokens": 50,
                "cost_usd": 0.01,
                "duration_ms": 100,
                "outcome": "succeeded",
                "commit_sha": None,
                "details_json": '{"step":"discover"}',
                "created_at": "2026-12-14T08:06:00.000+00:00",
            },
            {
                "id": 2,
                "run_id": "run-1",
                "product_id": "prod-common",
                "order_id": "order-1",
                "stage": "build",
                "harness": "forge",
                "model": "claude-sonnet",
                "issue_id": "Issue: 1",
                "input_tokens": 200,
                "output_tokens": 100,
                "cost_usd": 0.02,
                "duration_ms": 200,
                "outcome": "succeeded",
                "commit_sha": "a" * 40,
                "details_json": '{"version":"1.0.0"}',
                "created_at": "2026-12-14T08:10:00.000+00:00",
            },
        ],
        "deliveries": [
            {
                "request_id": "req-1",
                "product_id": "prod-common",
                "run_id": "run-1",
                "order_id": "order-1",
                "kind": "appointment.requested",
                "virtual_now": "2026-12-14T09:00:00Z",
                "payload_json": "{}",
                "status": "handled",
                "served_by_version": "1.0.0",
                "summary": "ok",
                "response_json": '{"status":"handled"}',
                "received_at": "2026-12-14T09:00:00.000+00:00",
                "completed_at": "2026-12-14T09:00:00.100+00:00",
                "duration_ms": 100,
            }
        ],
        "checks": [
            {
                "id": 1,
                "product_id": "prod-common",
                "version": "1.0.0",
                "run_id": "run-1",
                "order_id": "order-1",
                "rule_id": "R1",
                "check_name": "refund_window",
                "outcome": "passed",
                "details_json": '{"ok":true}',
                "created_at": "2026-12-14T08:13:00.000+00:00",
            }
        ],
        "model_calls": [
            {
                "id": 1,
                "run_id": "run-1",
                "product_id": "prod-common",
                "order_id": "order-1",
                "stage": "discover",
                "request_id": "call-1",
                "model": "gpt-4o-mini",
                "provider": "openai",
                "input_tokens": 100,
                "output_tokens": 50,
                "cost_usd": 0.01,
                "pricing_status": "priced",
                "latency_ms": 100,
                "outcome": "succeeded",
                "created_at": "2026-12-14T08:06:00.000+00:00",
            }
        ],
        "issues": [
            {
                "id": 1,
                "product_id": "prod-common",
                "issue_ref": "github:1",
                "title": "Issue 1",
                "body": "Build common",
                "status": "open",
                "created_at": "2026-12-14T08:07:00.000+00:00",
            }
        ],
        "effects": [
            {
                "idempotency_key": "eff-1",
                "product_id": "prod-common",
                "run_id": "run-1",
                "order_id": "order-1",
                "delivery_id": "req-1",
                "operation": "create",
                "request_json": "{}",
                "status": "applied",
                "response_json": "{}",
                "created_at": "2026-12-14T09:00:01.000+00:00",
                "updated_at": "2026-12-14T09:00:01.000+00:00",
            }
        ],
        "approvals": [
            {
                "approval_id": "approval-1",
                "product_id": "prod-common",
                "order_id": "order-1",
                "delivery_id": "req-1",
                "run_id": "run-1",
                "status": "approved",
                "request_json": "{}",
                "decided_at": "2026-12-14T09:00:02.000+00:00",
                "created_at": "2026-12-14T09:00:00.000+00:00",
            }
        ],
        "events": [
            {
                "event_id": "evt-1",
                "product_id": "prod-common",
                "order_id": "order-1",
                "delivery_id": "req-1",
                "event_type": "order.created",
                "processed_at": "2026-12-14T09:00:00.000+00:00",
                "result_json": "{}",
            }
        ],
        "webhook_replays": [
            {"webhook_id": "wh-1", "seen_at": "2026-12-14T09:00:00.000+00:00"}
        ],
        "model_budget_reservations": [
            {
                "reservation_id": "res-1",
                "run_id": "run-1",
                "product_id": "prod-common",
                "order_id": "order-1",
                "stage": "discover",
                "request_id": "call-1",
                "reserved_usd": 0.02,
                "actual_usd": 0.01,
                "status": "settled",
                "created_at": "2026-12-14T08:05:59.000+00:00",
                "updated_at": "2026-12-14T08:06:01.000+00:00",
            }
        ],
    }


def _seed_pair(root_a: Path, root_b: Path) -> None:
    common = _common_rows()
    conn_a = _new_db(root_a)
    try:
        for table, rows in common.items():
            _insert_rows(conn_a, table, rows)
        _insert_rows(
            conn_a,
            "runs",
            [
                {
                    "run_id": "run-a",
                    "status": "closed",
                    "budget_usd": 5.0,
                    "created_at": "2026-12-15T08:00:00.000+00:00",
                    "updated_at": "2026-12-15T12:00:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_a,
            "products",
            [
                {
                    "product_id": "prod-a",
                    "run_id": "run-a",
                    "origin_order_id": "order-a",
                    "client_name": "Alpha",
                    "active_release_id": 2,
                    "active_version": "1.0.0",
                    "created_at": "2026-12-15T08:05:00.000+00:00",
                    "updated_at": "2026-12-15T08:15:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_a,
            "orders",
            [
                {
                    "order_id": "order-a",
                    "run_id": "run-a",
                    "kind": "new_product",
                    "product_id": "prod-a",
                    "client_name": "Alpha",
                    "request_text": "Build alpha",
                    "world_json": "{}",
                    "model_gateway_json": "{}",
                    "virtual_now": "2026-12-15T08:00:00Z",
                    "state": "live",
                    "stage": "live",
                    "note": "Version 1.0.0 is live",
                    "release_json": '{"version":"1.0.0"}',
                    "created_at": "2026-12-15T08:05:00.000+00:00",
                    "updated_at": "2026-12-15T08:15:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_a,
            "releases",
            [
                {
                    "id": 2,
                    "product_id": "prod-a",
                    "version": "1.0.0",
                    "order_id": "order-a",
                    "run_id": "run-a",
                    "status": "active",
                    "commit_sha": "b" * 40,
                    "repo_url": "https://github.com/example/prod-a",
                    "notes": "Release 1.0.0",
                    "created_at": "2026-12-15T08:16:00.000+00:00",
                    "updated_at": "2026-12-15T08:16:00.000+00:00",
                    "switched_live_at": "2026-12-15T08:15:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_a,
            "molds",
            [
                {
                    "id": 2,
                    "product_id": "prod-a",
                    "version": "1.0.0",
                    "content_json": json.dumps(
                        {"version": "1.0.0", "conversation_refs": [2]},
                        separators=(",", ":"),
                    ),
                    "created_at": "2026-12-15T08:04:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_a,
            "conversations",
            [
                {
                    "id": 2,
                    "run_id": "run-a",
                    "order_id": "order-a",
                    "person_id": "person-2",
                    "question": "Holiday window?",
                    "answer": "45 days",
                    "virtual_now": "2026-12-15T08:01:00Z",
                    "created_at": "2026-12-15T08:01:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_a,
            "stage_runs",
            [
                {
                    "id": 3,
                    "run_id": "run-a",
                    "product_id": "prod-a",
                    "order_id": "order-a",
                    "stage": "discover",
                    "harness": "forge",
                    "model": "gpt-4o-mini",
                    "issue_id": None,
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "cost_usd": 0.03,
                    "duration_ms": 300,
                    "outcome": "succeeded",
                    "commit_sha": None,
                    "details_json": '{"step":"discover"}',
                    "created_at": "2026-12-15T08:06:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_a,
            "deliveries",
            [
                {
                    "request_id": "req-a",
                    "product_id": "prod-a",
                    "run_id": "run-a",
                    "order_id": "order-a",
                    "kind": "appointment.requested",
                    "virtual_now": "2026-12-15T09:00:00Z",
                    "payload_json": "{}",
                    "status": "handled",
                    "served_by_version": "1.0.0",
                    "summary": "ok",
                    "response_json": '{"status":"handled"}',
                    "received_at": "2026-12-15T09:00:00.000+00:00",
                    "completed_at": "2026-12-15T09:00:00.150+00:00",
                    "duration_ms": 150,
                }
            ],
        )
        _insert_rows(
            conn_a,
            "checks",
            [
                {
                    "id": 2,
                    "product_id": "prod-a",
                    "version": "1.0.0",
                    "run_id": "run-a",
                    "order_id": "order-a",
                    "rule_id": "R2",
                    "check_name": "approval_limit",
                    "outcome": "passed",
                    "details_json": '{"ok":true}',
                    "created_at": "2026-12-15T08:13:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_a,
            "model_calls",
            [
                {
                    "id": 2,
                    "run_id": "run-a",
                    "product_id": "prod-a",
                    "order_id": "order-a",
                    "stage": "discover",
                    "request_id": "call-a",
                    "model": "gpt-4o-mini",
                    "provider": "openai",
                    "input_tokens": 110,
                    "output_tokens": 55,
                    "cost_usd": 0.02,
                    "pricing_status": "priced",
                    "latency_ms": 110,
                    "outcome": "succeeded",
                    "created_at": "2026-12-15T08:06:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_a,
            "issues",
            [
                {
                    "id": 2,
                    "product_id": "prod-a",
                    "issue_ref": "github:2",
                    "title": "Issue 2",
                    "body": "Build alpha",
                    "status": "open",
                    "created_at": "2026-12-15T08:07:00.000+00:00",
                }
            ],
        )
        conn_a.commit()
    finally:
        conn_a.close()

    conn_b = _new_db(root_b)
    try:
        for table, rows in common.items():
            _insert_rows(conn_b, table, rows)
        _insert_rows(
            conn_b,
            "runs",
            [
                {
                    "run_id": "run-b",
                    "status": "closed",
                    "budget_usd": 7.0,
                    "created_at": "2026-12-16T08:00:00.000+00:00",
                    "updated_at": "2026-12-16T12:00:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "products",
            [
                {
                    "product_id": "prod-b",
                    "run_id": "run-b",
                    "origin_order_id": "order-b",
                    "client_name": "Bravo",
                    "active_release_id": 2,
                    "active_version": "1.0.0",
                    "created_at": "2026-12-16T08:05:00.000+00:00",
                    "updated_at": "2026-12-16T08:15:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "orders",
            [
                {
                    "order_id": "order-b",
                    "run_id": "run-b",
                    "kind": "new_product",
                    "product_id": "prod-b",
                    "client_name": "Bravo",
                    "request_text": "Build bravo",
                    "world_json": "{}",
                    "model_gateway_json": "{}",
                    "virtual_now": "2026-12-16T08:00:00Z",
                    "state": "live",
                    "stage": "live",
                    "note": "Version 1.0.0 is live",
                    "release_json": '{"version":"1.0.0"}',
                    "created_at": "2026-12-16T08:05:00.000+00:00",
                    "updated_at": "2026-12-16T08:15:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "releases",
            [
                {
                    "id": 2,
                    "product_id": "prod-b",
                    "version": "1.0.0",
                    "order_id": "order-b",
                    "run_id": "run-b",
                    "status": "active",
                    "commit_sha": "c" * 40,
                    "repo_url": "https://github.com/example/prod-b",
                    "notes": "Release 1.0.0",
                    "created_at": "2026-12-16T08:16:00.000+00:00",
                    "updated_at": "2026-12-16T08:16:00.000+00:00",
                    "switched_live_at": "2026-12-16T08:15:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "molds",
            [
                {
                    "id": 2,
                    "product_id": "prod-b",
                    "version": "1.0.0",
                    "content_json": json.dumps(
                        {"version": "1.0.0", "conversation_refs": [2]},
                        separators=(",", ":"),
                    ),
                    "created_at": "2026-12-16T08:04:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "conversations",
            [
                {
                    "id": 2,
                    "run_id": "run-b",
                    "order_id": "order-b",
                    "person_id": "person-3",
                    "question": "Appointment length?",
                    "answer": "30 minutes",
                    "virtual_now": "2026-12-16T08:01:00Z",
                    "created_at": "2026-12-16T08:01:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "stage_runs",
            [
                {
                    "id": 3,
                    "run_id": "run-b",
                    "product_id": "prod-b",
                    "order_id": "order-b",
                    "stage": "discover",
                    "harness": "forge",
                    "model": "gpt-4o-mini",
                    "issue_id": None,
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "cost_usd": 0.04,
                    "duration_ms": 400,
                    "outcome": "succeeded",
                    "commit_sha": None,
                    "details_json": '{"step":"discover"}',
                    "created_at": "2026-12-16T08:06:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "deliveries",
            [
                {
                    "request_id": "req-b",
                    "product_id": "prod-b",
                    "run_id": "run-b",
                    "order_id": "order-b",
                    "kind": "appointment.requested",
                    "virtual_now": "2026-12-16T09:00:00Z",
                    "payload_json": "{}",
                    "status": "handled",
                    "served_by_version": "1.0.0",
                    "summary": "ok",
                    "response_json": '{"status":"handled"}',
                    "received_at": "2026-12-16T09:00:00.000+00:00",
                    "completed_at": "2026-12-16T09:00:00.200+00:00",
                    "duration_ms": 200,
                }
            ],
        )
        _insert_rows(
            conn_b,
            "checks",
            [
                {
                    "id": 2,
                    "product_id": "prod-b",
                    "version": "1.0.0",
                    "run_id": "run-b",
                    "order_id": "order-b",
                    "rule_id": "R3",
                    "check_name": "appointment_length",
                    "outcome": "passed",
                    "details_json": '{"ok":true}',
                    "created_at": "2026-12-16T08:13:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "model_calls",
            [
                {
                    "id": 2,
                    "run_id": "run-b",
                    "product_id": "prod-b",
                    "order_id": "order-b",
                    "stage": "discover",
                    "request_id": "call-b",
                    "model": "claude-sonnet",
                    "provider": "anthropic",
                    "input_tokens": 120,
                    "output_tokens": 60,
                    "cost_usd": 0.03,
                    "pricing_status": "priced",
                    "latency_ms": 120,
                    "outcome": "succeeded",
                    "created_at": "2026-12-16T08:06:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "issues",
            [
                {
                    "id": 2,
                    "product_id": "prod-b",
                    "issue_ref": "github:3",
                    "title": "Issue 3",
                    "body": "Build bravo",
                    "status": "open",
                    "created_at": "2026-12-16T08:07:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "effects",
            [
                {
                    "idempotency_key": "eff-b",
                    "product_id": "prod-b",
                    "run_id": "run-b",
                    "order_id": "order-b",
                    "delivery_id": "req-b",
                    "operation": "create",
                    "request_json": "{}",
                    "status": "applied",
                    "response_json": "{}",
                    "created_at": "2026-12-16T09:00:01.000+00:00",
                    "updated_at": "2026-12-16T09:00:01.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "approvals",
            [
                {
                    "approval_id": "approval-b",
                    "product_id": "prod-b",
                    "order_id": "order-b",
                    "delivery_id": "req-b",
                    "run_id": "run-b",
                    "status": "approved",
                    "request_json": "{}",
                    "decided_at": "2026-12-16T09:00:02.000+00:00",
                    "created_at": "2026-12-16T09:00:00.000+00:00",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "events",
            [
                {
                    "event_id": "evt-b",
                    "product_id": "prod-b",
                    "order_id": "order-b",
                    "delivery_id": "req-b",
                    "event_type": "order.created",
                    "processed_at": "2026-12-16T09:00:00.000+00:00",
                    "result_json": "{}",
                }
            ],
        )
        _insert_rows(
            conn_b,
            "webhook_replays",
            [{"webhook_id": "wh-b", "seen_at": "2026-12-16T09:00:00.000+00:00"}],
        )
        _insert_rows(
            conn_b,
            "model_budget_reservations",
            [
                {
                    "reservation_id": "res-b",
                    "run_id": "run-b",
                    "product_id": "prod-b",
                    "order_id": "order-b",
                    "stage": "discover",
                    "request_id": "call-b",
                    "reserved_usd": 0.04,
                    "actual_usd": 0.03,
                    "status": "settled",
                    "created_at": "2026-12-16T08:05:59.000+00:00",
                    "updated_at": "2026-12-16T08:06:01.000+00:00",
                }
            ],
        )
        conn_b.commit()
    finally:
        conn_b.close()


def test_combine_dedupes_rows_and_remaps_integer_ids(tmp_path):
    root_a = tmp_path / "copy-a"
    root_b = tmp_path / "copy-b"
    out = tmp_path / "combined"
    _seed_pair(root_a, root_b)
    before_a = _snapshot_tree(root_a)
    before_b = _snapshot_tree(root_b)

    summary = combine_workspaces([root_a, root_b], out)

    assert summary["validation"] == {
        "integrity_check": "ok",
        "table_counts_match": True,
        "sources_untouched": True,
    }
    expected_counts = {
        "runs": 3,
        "products": 3,
        "orders": 3,
        "molds": 3,
        "conversations": 3,
        "stage_runs": 4,
        "issues": 3,
        "releases": 3,
        "deliveries": 3,
        "effects": 2,
        "approvals": 2,
        "events": 2,
        "checks": 3,
        "model_calls": 3,
        "webhook_replays": 2,
        "model_budget_reservations": 2,
    }
    assert summary["counts"] == expected_counts
    assert summary["tables"]["runs"]["duplicates_dropped"] == 1
    assert summary["tables"]["stage_runs"]["duplicates_dropped"] == 2
    assert summary["tables"]["deliveries"]["duplicates_dropped"] == 1
    assert summary["tables"]["model_calls"]["duplicates_dropped"] == 1
    assert summary["remapped_ids"]["molds"] == 1
    assert summary["remapped_ids"]["conversations"] == 1
    assert summary["remapped_ids"]["stage_runs"] == 1
    assert summary["remapped_ids"]["issues"] == 1
    assert summary["remapped_ids"]["releases"] == 1
    assert summary["remapped_ids"]["checks"] == 1
    assert summary["remapped_ids"]["model_calls"] == 1

    conn = sqlite3.connect(out / "harness.db")
    conn.row_factory = sqlite3.Row
    try:
        integrity = [row[0] for row in conn.execute("PRAGMA integrity_check").fetchall()]
        assert integrity == ["ok"]
        releases = {
            (row["product_id"], row["version"]): row["id"]
            for row in conn.execute("SELECT * FROM releases")
        }
        assert releases == {
            ("prod-common", "1.0.0"): 1,
            ("prod-a", "1.0.0"): 2,
            ("prod-b", "1.0.0"): 3,
        }
        products = {row["product_id"]: row for row in conn.execute("SELECT * FROM products")}
        assert products["prod-common"]["active_release_id"] == 1
        assert products["prod-a"]["active_release_id"] == 2
        assert products["prod-b"]["active_release_id"] == 3
        molds = {
            row["product_id"]: (row["id"], json.loads(row["content_json"]))
            for row in conn.execute("SELECT * FROM molds")
        }
        assert molds["prod-common"] == (1, {"version": "1.0.0", "conversation_refs": [1]})
        assert molds["prod-a"] == (2, {"version": "1.0.0", "conversation_refs": [2]})
        assert molds["prod-b"] == (3, {"version": "1.0.0", "conversation_refs": [3]})
        conversations = {
            row["run_id"]: row["id"] for row in conn.execute("SELECT * FROM conversations")
        }
        assert conversations == {"run-1": 1, "run-a": 2, "run-b": 3}
        stages = {
            (row["run_id"], row["stage"]): row["id"]
            for row in conn.execute("SELECT * FROM stage_runs")
        }
        assert stages[("run-1", "discover")] == 1
        assert stages[("run-1", "build")] == 2
        assert stages[("run-a", "discover")] == 3
        assert stages[("run-b", "discover")] == 4
        checks = {
            row["product_id"]: row["id"] for row in conn.execute("SELECT * FROM checks")
        }
        assert checks == {"prod-common": 1, "prod-a": 2, "prod-b": 3}
        calls = {
            row["product_id"]: row["id"] for row in conn.execute("SELECT * FROM model_calls")
        }
        assert calls == {"prod-common": 1, "prod-a": 2, "prod-b": 3}
        issues = {
            row["product_id"]: row["id"] for row in conn.execute("SELECT * FROM issues")
        }
        assert issues == {"prod-common": 1, "prod-a": 2, "prod-b": 3}
        deliveries = {
            row["request_id"] for row in conn.execute("SELECT * FROM deliveries")
        }
        assert deliveries == {"req-1", "req-a", "req-b"}
    finally:
        conn.close()
    assert _snapshot_tree(root_a) == before_a
    assert _snapshot_tree(root_b) == before_b


def test_combine_conflicting_same_key_rows_raise(tmp_path):
    root_a = tmp_path / "conflict-a"
    root_b = tmp_path / "conflict-b"
    for root, status, budget in ((root_a, "closed", 10.0), (root_b, "open", 20.0)):
        conn = _new_db(root)
        try:
            _insert_rows(
                conn,
                "runs",
                [
                    {
                        "run_id": "run-conflict",
                        "status": status,
                        "budget_usd": budget,
                        "created_at": "2026-12-14T08:00:00.000+00:00",
                        "updated_at": "2026-12-14T08:00:00.000+00:00",
                    }
                ],
            )
            conn.commit()
        finally:
            conn.close()
    out = tmp_path / "conflict-out"
    with pytest.raises(CombineError) as excinfo:
        combine_workspaces([root_a, root_b], out)
    message = str(excinfo.value)
    assert "runs" in message
    assert "run-conflict" in message
    assert not out.exists()

    delivery_a = tmp_path / "delivery-a"
    delivery_b = tmp_path / "delivery-b"
    for root, summary_text in ((delivery_a, "ok"), (delivery_b, "changed")):
        conn = _new_db(root)
        try:
            _insert_rows(
                conn,
                "deliveries",
                [
                    {
                        "request_id": "req-conflict",
                        "product_id": "prod-1",
                        "run_id": "run-1",
                        "order_id": "order-1",
                        "kind": "appointment.requested",
                        "virtual_now": "2026-12-14T09:00:00Z",
                        "payload_json": "{}",
                        "status": "handled",
                        "served_by_version": "1.0.0",
                        "summary": summary_text,
                        "response_json": "{}",
                        "received_at": "2026-12-14T09:00:00.000+00:00",
                        "completed_at": "2026-12-14T09:00:00.100+00:00",
                        "duration_ms": 100,
                    }
                ],
            )
            conn.commit()
        finally:
            conn.close()
    with pytest.raises(CombineError) as delivery_exc:
        combine_workspaces([delivery_a, delivery_b], tmp_path / "delivery-out")
    delivery_message = str(delivery_exc.value)
    assert "deliveries" in delivery_message
    assert "req-conflict" in delivery_message


def test_combined_export_uses_once_only_rows(tmp_path):
    root_a = tmp_path / "export-a"
    root_b = tmp_path / "export-b"
    combined = tmp_path / "export-combined"
    artifacts = tmp_path / "export-artifacts"
    _seed_pair(root_a, root_b)
    report = {"ok": True, "run_id": "run-1", "checks": [{"name": "deliver", "ok": True}]}
    for root in (root_a, root_b):
        (root / "reports").mkdir(parents=True, exist_ok=True)
        (root / "reports" / "contract-check-vps-combine.json").write_text(
            json.dumps(report) + "\n",
            encoding="utf-8",
        )
        (root / "routing_changes.json").write_text(
            json.dumps(
                [
                    {
                        "at": "2026-12-15T08:00:00Z",
                        "from_model": "gpt-4o-mini",
                        "to_model": "claude-sonnet",
                        "reason": "Combine check",
                        "effect": "Model routing verified",
                        "evidence": "ledger/stage_runs.jsonl",
                    }
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    summary = combine_workspaces([root_a, root_b], combined)
    export_summary = asyncio.run(export_artifacts(combined, artifacts))

    assert summary["counts"]["stage_runs"] == 4
    assert summary["counts"]["model_calls"] == 3
    assert summary["counts"]["deliveries"] == 3
    assert export_summary["counts"]["stage_runs"] == 4
    assert export_summary["counts"]["model_calls"] == 3
    assert export_summary["counts"]["deliveries"] == 3
    assert export_summary["counts"]["runs"] == 3
    assert export_summary["counts"]["molds"] == 3
    assert export_summary["counts"]["checks"] == 3
    accounting = json.loads((artifacts / "accounting.json").read_text(encoding="utf-8"))
    assert accounting["stage"]["totals"]["count"] == 4
    assert accounting["stage"]["totals"]["duration_ms"] == 1000
    assert accounting["stage"]["totals"]["known_cost_usd"] == "0.100000"
    assert accounting["stage"]["totals"]["input_tokens"] == 500
    assert accounting["stage"]["totals"]["output_tokens"] == 250
    assert accounting["model_calls"]["count"] == 3
    assert accounting["model_calls"]["known_cost_usd"] == "0.060000"
    assert accounting["model_calls"]["input_tokens"] == 330
    assert accounting["model_calls"]["output_tokens"] == 165
    assert accounting["live"]["totals"]["unique_served_requests"] == 3
    assert accounting["live"]["totals"]["fully_allocated_model_calls"] == 3
    assert accounting["live"]["totals"]["fully_allocated_known_cost_usd"] == "0.060000"
    assert (
        accounting["live"]["totals"]["fully_allocated_known_cost_per_unique_served_request_usd"]
        == "0.020000"
    )
    assert accounting["live"]["totals"]["live_known_cost_usd"] == "0.000000"
    assert accounting["live"]["totals"]["delivery_duration_ms_total"] == 450
    assert accounting["live"]["totals"]["avg_delivery_latency_ms"] == "150.0"
    deliveries = [
        json.loads(line)
        for line in (artifacts / "deliveries" / "all_deliveries.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert sorted(row["request_id"] for row in deliveries) == ["req-1", "req-a", "req-b"]
    stage_ledger = [
        json.loads(line)
        for line in (artifacts / "ledger" / "stage_runs.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert len(stage_ledger) == 4
    assert sum(row["cost_usd"] for row in stage_ledger) == pytest.approx(0.10)


def test_combine_merges_evidence_jsonl_reports_and_routing(tmp_path):
    root_a = tmp_path / "evidence-a"
    root_b = tmp_path / "evidence-b"
    out = tmp_path / "evidence-combined"
    for root in (root_a, root_b):
        conn = _new_db(root)
        conn.close()
    conversation_a = root_a / "conversations" / "run-1" / "order-1.jsonl"
    conversation_b = root_b / "conversations" / "run-1" / "order-1.jsonl"
    conversation_a.parent.mkdir(parents=True)
    conversation_b.parent.mkdir(parents=True)
    conversation_a.write_text(
        '{"event":"question","text":"a"}\n{"text":"b","event":"answer"}\n',
        encoding="utf-8",
    )
    conversation_b.write_text(
        '{"event":"answer","text":"b"}\n{"event":"question","text":"c"}\n',
        encoding="utf-8",
    )
    stages_a = root_a / "ledger" / "run-1" / "stages.jsonl"
    stages_b = root_b / "ledger" / "run-1" / "stages.jsonl"
    stages_a.parent.mkdir(parents=True)
    stages_b.parent.mkdir(parents=True)
    stages_a.write_text(
        '{"stage":"discover","run_id":"run-1"}\n',
        encoding="utf-8",
    )
    stages_b.write_text(
        '{"run_id":"run-1","stage":"discover"}\n{"stage":"build","run_id":"run-1"}\n',
        encoding="utf-8",
    )
    deliveries_a = root_a / "deliveries" / "run-1" / "deliveries.jsonl"
    deliveries_b = root_b / "deliveries" / "run-1" / "deliveries.jsonl"
    deliveries_a.parent.mkdir(parents=True)
    deliveries_b.parent.mkdir(parents=True)
    deliveries_a.write_text(
        '{"request_id":"req-1","status":"handled"}\n',
        encoding="utf-8",
    )
    deliveries_b.write_text(
        '{"status":"handled","request_id":"req-1"}\n{"request_id":"req-2","status":"deferred"}\n',
        encoding="utf-8",
    )
    note_a = root_a / "ledger" / "run-1" / "manifest.txt"
    note_b = root_b / "ledger" / "run-1" / "manifest.txt"
    note_a.write_text("same bytes\n", encoding="utf-8")
    note_b.write_text("same bytes\n", encoding="utf-8")
    (root_a / "reports" / "gate").mkdir(parents=True)
    (root_b / "reports" / "gate").mkdir(parents=True)
    (root_a / "reports" / "planted-bugs-a.json").write_text(
        '{"caught":1}\n',
        encoding="utf-8",
    )
    (root_b / "reports" / "gate" / "run-b.json").write_text(
        '{"ok":true}\n',
        encoding="utf-8",
    )
    routing = json.dumps(
        [
            {
                "at": "2026-12-15T08:00:00Z",
                "from_model": "a",
                "to_model": "b",
                "reason": "swap",
                "effect": "routed",
                "evidence": "ledger/run-1/stages.jsonl",
            }
        ]
    )
    (root_a / "routing_changes.json").write_text(routing + "\n", encoding="utf-8")
    (root_b / "routing_changes.json").write_text(
        json.dumps(json.loads(routing), indent=2) + "\n",
        encoding="utf-8",
    )

    summary = combine_workspaces([root_a, root_b], out)

    assert summary["raw_jsonl"]["conversations/run-1/order-1.jsonl"] == {
        "copies": 2,
        "source_records": 4,
        "records": 3,
        "duplicates_dropped": 1,
    }
    assert summary["raw_jsonl"]["ledger/run-1/stages.jsonl"] == {
        "copies": 2,
        "source_records": 3,
        "records": 2,
        "duplicates_dropped": 1,
    }
    assert summary["raw_jsonl"]["deliveries/run-1/deliveries.jsonl"] == {
        "copies": 2,
        "source_records": 3,
        "records": 2,
        "duplicates_dropped": 1,
    }
    assert summary["raw_jsonl_duplicates_dropped"] == 3
    assert (
        (out / "conversations" / "run-1" / "order-1.jsonl").read_text(encoding="utf-8")
        == '{"event":"question","text":"a"}\n'
        '{"text":"b","event":"answer"}\n'
        '{"event":"question","text":"c"}\n'
    )
    assert (
        (out / "ledger" / "run-1" / "stages.jsonl").read_text(encoding="utf-8")
        == '{"stage":"discover","run_id":"run-1"}\n'
        '{"stage":"build","run_id":"run-1"}\n'
    )
    assert (
        (out / "deliveries" / "run-1" / "deliveries.jsonl").read_text(encoding="utf-8")
        == '{"request_id":"req-1","status":"handled"}\n'
        '{"request_id":"req-2","status":"deferred"}\n'
    )
    assert (out / "ledger" / "run-1" / "manifest.txt").read_text(encoding="utf-8") == "same bytes\n"
    assert (out / "reports" / "planted-bugs-a.json").is_file()
    assert (out / "reports" / "gate" / "run-b.json").is_file()
    assert (out / "routing_changes.json").read_bytes() == (
        root_a / "routing_changes.json"
    ).read_bytes()

    conflict_a = tmp_path / "conflict-text-a"
    conflict_b = tmp_path / "conflict-text-b"
    for root, text in ((conflict_a, "alpha\n"), (conflict_b, "beta\n")):
        root.mkdir(parents=True)
        target = root / "ledger" / "run-1" / "note.txt"
        target.parent.mkdir(parents=True)
        target.write_text(text, encoding="utf-8")
    with pytest.raises(CombineError) as text_exc:
        combine_workspaces([conflict_a, conflict_b], tmp_path / "conflict-text-out")
    assert "ledger/run-1/note.txt" in str(text_exc.value)

    route_a = tmp_path / "route-a"
    route_b = tmp_path / "route-b"
    route_a.mkdir()
    route_b.mkdir()
    (route_a / "routing_changes.json").write_text('[{"reason":"a"}]\n', encoding="utf-8")
    (route_b / "routing_changes.json").write_text('[{"reason":"b"}]\n', encoding="utf-8")
    with pytest.raises(CombineError) as route_exc:
        combine_workspaces([route_a, route_b], tmp_path / "route-out")
    assert "routing_changes.json" in str(route_exc.value)


def test_combine_migrates_older_schema_and_handles_wal(tmp_path):
    old = tmp_path / "old-layout"
    new = tmp_path / "new-layout"
    out = tmp_path / "migrated"
    old.mkdir()
    conn_old = sqlite3.connect(old / "harness.db")
    try:
        conn_old.executescript(
            "CREATE TABLE runs (run_id TEXT PRIMARY KEY, status TEXT NOT NULL, budget_usd REAL, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
            "CREATE TABLE model_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, "
            "product_id TEXT, order_id TEXT, stage TEXT, model TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER, cost_usd REAL, latency_ms INTEGER, outcome TEXT, "
            "created_at TEXT NOT NULL);"
        )
        conn_old.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?)",
            ("run-old", "closed", 1.0, "2026-12-14T08:00:00Z", "2026-12-14T08:00:00Z"),
        )
        conn_old.execute(
            "INSERT INTO model_calls (run_id, product_id, order_id, stage, model, input_tokens, "
            "output_tokens, cost_usd, latency_ms, outcome, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "run-old",
                "prod-old",
                "order-old",
                "discover",
                "m",
                10,
                5,
                0.01,
                100,
                "succeeded",
                "2026-12-14T08:00:00Z",
            ),
        )
        conn_old.commit()
    finally:
        conn_old.close()

    conn_new = _new_db(new)
    try:
        _insert_rows(
            conn_new,
            "runs",
            [
                {
                    "run_id": "run-new",
                    "status": "closed",
                    "budget_usd": 2.0,
                    "created_at": "2026-12-15T08:00:00Z",
                    "updated_at": "2026-12-15T08:00:00Z",
                }
            ],
        )
        _insert_rows(
            conn_new,
            "model_calls",
            [
                {
                    "id": 1,
                    "run_id": "run-new",
                    "product_id": "prod-new",
                    "order_id": "order-new",
                    "stage": "discover",
                    "request_id": "req-new",
                    "model": "m",
                    "provider": "openai",
                    "input_tokens": 20,
                    "output_tokens": 10,
                    "cost_usd": 0.02,
                    "pricing_status": "priced",
                    "latency_ms": 200,
                    "outcome": "succeeded",
                    "created_at": "2026-12-15T08:00:00Z",
                }
            ],
        )
        conn_new.commit()
    finally:
        conn_new.close()

    summary = combine_workspaces([old, new], out)
    assert summary["counts"]["runs"] == 2
    assert summary["counts"]["model_calls"] == 2
    assert summary["counts"]["checks"] == 0
    conn = sqlite3.connect(out / "harness.db")
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {"runs", "model_calls", "checks", "molds", "releases", "deliveries"} <= tables
        columns = {row[1] for row in conn.execute("PRAGMA table_info(model_calls)")}
        assert {"request_id", "provider", "pricing_status"} <= columns
        call_rows = {
            (row[0], row[1], row[2])
            for row in conn.execute(
                "SELECT run_id, request_id, provider FROM model_calls ORDER BY id"
            )
        }
        assert ("run-old", None, None) in call_rows
        assert ("run-new", "req-new", "openai") in call_rows
    finally:
        conn.close()

    wal_work = tmp_path / "wal-source"
    wal_work.mkdir()
    wal_conn = sqlite3.connect(wal_work / "harness.db")
    try:
        wal_conn.execute("PRAGMA journal_mode=WAL")
        wal_conn.execute("PRAGMA wal_autocheckpoint=0")
        wal_conn.executescript(SCHEMA)
        _insert_rows(
            wal_conn,
            "runs",
            [
                {
                    "run_id": "run-wal",
                    "status": "open",
                    "budget_usd": 1.0,
                    "created_at": "2026-12-17T08:00:00Z",
                    "updated_at": "2026-12-17T08:00:00Z",
                }
            ],
        )
        wal_conn.commit()
        assert (wal_work / "harness.db-wal").exists()
        wal_out = tmp_path / "wal-out"
        wal_summary = combine_workspaces([wal_work], wal_out)
        assert wal_summary["counts"]["runs"] == 1
        wal_check = sqlite3.connect(wal_out / "harness.db")
        try:
            assert wal_check.execute("SELECT run_id FROM runs").fetchall() == [("run-wal",)]
        finally:
            wal_check.close()
    finally:
        wal_conn.close()


def test_combine_cli_refuses_nonempty_output_without_overwrite(tmp_path, capsys):
    source = tmp_path / "cli-source"
    conn = _new_db(source)
    try:
        _insert_rows(
            conn,
            "runs",
            [
                {
                    "run_id": "run-cli",
                    "status": "closed",
                    "budget_usd": 1.0,
                    "created_at": "2026-12-17T08:00:00Z",
                    "updated_at": "2026-12-17T08:00:00Z",
                }
            ],
        )
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "cli-out"
    out.mkdir()
    sentinel = out / "old.txt"
    sentinel.write_text("keep\n", encoding="utf-8")

    exit_code = main(["--workdir", str(source), "--out", str(out)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "not empty" in captured.err
    assert sentinel.read_text(encoding="utf-8") == "keep\n"

    exit_code = main(["--source", str(source), "--out", str(out), "--overwrite"])
    captured = capsys.readouterr()
    assert exit_code == 0
    summary = json.loads(captured.out)
    assert summary["counts"]["runs"] == 1
    assert not sentinel.exists()
    assert (out / "harness.db").is_file()


def test_combine_handles_legacy_schema_without_new_reservation_table(tmp_path):
    sources = []
    for name in ("old-a", "old-b"):
        workdir = tmp_path / name
        conn = _new_db(workdir)
        try:
            conn.execute("DROP TABLE model_budget_reservations")
            _insert_rows(
                conn,
                "runs",
                [
                    {
                        "run_id": "run-1",
                        "status": "open",
                        "budget_usd": None,
                        "created_at": "2026-12-14T08:00:00.000+00:00",
                        "updated_at": "2026-12-14T08:00:00.000+00:00",
                    }
                ],
            )
            conn.commit()
        finally:
            conn.close()
        sources.append(workdir)
    out = tmp_path / "combined"
    solver = combine_workspaces(sources, out)
    assert solver["validation"]["integrity_check"] == "ok"
    assert solver["validation"]["table_counts_match"] is True
    assert solver["counts"]["runs"] == 1
    assert solver["counts"]["model_budget_reservations"] == 0
