from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from harness.runtime.app_state import AppState
from harness.storage.database import SCHEMA


def _iso(offset_seconds: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat(
        timespec="milliseconds"
    )


def _init_db(tmp_path: Path) -> Path:
    path = tmp_path / "harness.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
    return path


def _exec(path: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _query(path: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _insert_mold(
    path: Path,
    *,
    product_id: str,
    version: str,
    content: dict,
    created_at: str | None = None,
) -> None:
    _exec(
        path,
        "INSERT INTO molds (product_id, version, content_json, created_at) VALUES (?, ?, ?, ?)",
        (product_id, version, json.dumps(content), created_at or _iso()),
    )


def _insert_order(
    path: Path,
    *,
    order_id: str,
    product_id: str,
    gateway,
    created_at: str | None = None,
) -> None:
    now = created_at or _iso()
    if isinstance(gateway, str) or gateway is None:
        gateway_json = gateway
    else:
        gateway_json = json.dumps(gateway)
    _exec(
        path,
        "INSERT INTO orders (order_id, run_id, kind, product_id, model_gateway_json, "
        "state, stage, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            order_id,
            "run-1",
            "new_product",
            product_id,
            gateway_json,
            "queued",
            "queued",
            now,
            now,
        ),
    )


def _insert_effect(
    path: Path,
    *,
    key: str,
    operation: str,
    status: str,
    updated_at: str,
    product_id: str = "prod-1",
    response=None,
    request=None,
) -> None:
    response_json = json.dumps(response) if response is not None else None
    request_json = json.dumps(request if request is not None else {})
    _exec(
        path,
        "INSERT INTO effects (idempotency_key, product_id, operation, request_json, "
        "status, response_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            key,
            product_id,
            operation,
            request_json,
            status,
            response_json,
            _iso(),
            updated_at,
        ),
    )


def _record_sample_call(state: AppState) -> None:
    state.record_model_call(
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="build",
        model="model-x",
        input_tokens=120,
        output_tokens=45,
        cost_usd=0.0123,
        latency_ms=850,
        outcome="ok",
    )


def test_get_mold_by_version_and_latest(tmp_path):
    path = _init_db(tmp_path)
    state = AppState(path)
    _insert_mold(path, product_id="prod-1", version="v1", content={"name": "first"})
    _insert_mold(path, product_id="prod-1", version="v2", content={"name": "second"})
    _insert_mold(path, product_id="prod-2", version="v9", content={"name": "other"})

    by_version = state.get_mold("prod-1", "v1")
    assert by_version is not None
    assert by_version["id"]
    assert by_version["product_id"] == "prod-1"
    assert by_version["version"] == "v1"
    assert by_version["content"] == {"name": "first"}
    assert by_version["created_at"]

    latest = state.get_mold("prod-1")
    assert latest is not None
    assert latest["version"] == "v2"
    assert latest["content"] == {"name": "second"}

    assert state.get_mold("prod-1", "missing") is None
    assert state.get_mold("missing") is None


def test_get_mold_unavailable_and_missing_table(tmp_path):
    missing_path = tmp_path / "absent.db"
    missing_state = AppState(missing_path)
    assert missing_state.get_mold("prod-1") is None
    assert missing_state.get_mold("prod-1", "v1") is None
    assert not missing_path.exists()

    empty_path = tmp_path / "empty.db"
    sqlite3.connect(empty_path).close()
    assert AppState(empty_path).get_mold("prod-1") is None


def test_get_model_gateway_picks_latest_non_empty_json(tmp_path):
    path = _init_db(tmp_path)
    state = AppState(path)
    _insert_order(
        path,
        order_id="o1",
        product_id="prod-1",
        gateway={"base_url": "http://one", "model": "m1"},
    )
    _insert_order(
        path,
        order_id="o2",
        product_id="prod-1",
        gateway={"base_url": "http://two", "model": "m2"},
    )
    _insert_order(path, order_id="o3", product_id="prod-1", gateway=None)
    _insert_order(path, order_id="o4", product_id="prod-1", gateway="")
    _insert_order(
        path,
        order_id="o5",
        product_id="prod-2",
        gateway={"base_url": "http://other"},
    )
    _insert_order(path, order_id="o6", product_id="prod-bad", gateway="not-json")

    assert state.get_model_gateway("prod-1") == {
        "base_url": "http://two",
        "model": "m2",
    }
    assert state.get_model_gateway("prod-bad") is None
    assert state.get_model_gateway("missing") is None

    missing_path = tmp_path / "absent.db"
    assert AppState(missing_path).get_model_gateway("prod-1") is None
    assert not missing_path.exists()


def test_record_model_call_inserts_expected_row(tmp_path):
    path = _init_db(tmp_path)
    state = AppState(path)
    _record_sample_call(state)

    rows = _query(path, "SELECT * FROM model_calls")
    assert len(rows) == 1
    row = dict(rows[0])
    assert row["run_id"] == "run-1"
    assert row["product_id"] == "prod-1"
    assert row["order_id"] == "order-1"
    assert row["stage"] == "build"
    assert row["model"] == "model-x"
    assert row["input_tokens"] == 120
    assert row["output_tokens"] == 45
    assert row["cost_usd"] == 0.0123
    assert row["latency_ms"] == 850
    assert row["outcome"] == "ok"
    assert row["created_at"]


def test_record_model_call_never_raises_when_unavailable_or_table_missing(tmp_path):
    missing_path = tmp_path / "absent.db"
    _record_sample_call(AppState(missing_path))
    assert not missing_path.exists()

    path = _init_db(tmp_path)
    state = AppState(path)
    _exec(path, "DROP TABLE model_calls")
    _record_sample_call(state)


def test_list_reconcilable_effects_filters_and_orders(tmp_path):
    path = _init_db(tmp_path)
    state = AppState(path)
    fresh = _iso(0)
    _insert_effect(
        path,
        key="retry-new",
        operation="charge",
        status="retry",
        updated_at=_iso(-900),
    )
    _insert_effect(
        path,
        key="retry-other-product",
        operation="charge",
        product_id="prod-2",
        status="retry",
        updated_at=_iso(-800),
    )
    _insert_effect(
        path,
        key="retry-other-op",
        operation="email",
        status="retry",
        updated_at=_iso(-850),
    )
    _insert_effect(
        path,
        key="processing-fresh",
        operation="charge",
        status="processing",
        updated_at=fresh,
        request={},
    )
    _insert_effect(
        path,
        key="processing-stale",
        operation="charge",
        status="processing",
        updated_at=_iso(-300),
        request={},
    )
    _insert_effect(
        path,
        key="done-pending",
        operation="charge",
        status="done",
        updated_at=_iso(-500),
        response={"state": "approval_pending"},
    )
    _insert_effect(
        path,
        key="done-awaiting",
        operation="charge",
        status="done",
        updated_at=_iso(-400),
        response={"state": "awaiting_approval"},
    )
    _insert_effect(
        path,
        key="done-ordinary",
        operation="charge",
        status="done",
        updated_at=_iso(-700),
        response={"state": "completed"},
    )

    rows = state.list_reconcilable_effects(operation="charge")
    assert [row["idempotency_key"] for row in rows] == [
        "retry-new",
        "retry-other-product",
        "done-pending",
        "done-awaiting",
        "processing-stale",
    ]

    product_rows = state.list_reconcilable_effects(operation="charge", product_id="prod-1")
    assert [row["idempotency_key"] for row in product_rows] == [
        "retry-new",
        "done-pending",
        "done-awaiting",
        "processing-stale",
    ]
    pending = next(row for row in product_rows if row["idempotency_key"] == "done-pending")
    assert pending["response"] == {"state": "approval_pending"}

    email_rows = state.list_reconcilable_effects(operation="email")
    assert [row["idempotency_key"] for row in email_rows] == ["retry-other-op"]

    limited = state.list_reconcilable_effects(operation="charge", limit=2)
    assert [row["idempotency_key"] for row in limited] == [
        "retry-new",
        "retry-other-product",
    ]


def test_list_reconcilable_effects_unavailable_and_missing_table(tmp_path):
    missing_path = tmp_path / "absent.db"
    assert AppState(missing_path).list_reconcilable_effects(operation="charge") == []
    assert not missing_path.exists()

    empty_path = tmp_path / "empty.db"
    sqlite3.connect(empty_path).close()
    assert AppState(empty_path).list_reconcilable_effects(operation="charge") == []


def test_list_reconcilable_effects_excludes_approval_pending_before_limit(tmp_path):
    path = _init_db(tmp_path)
    state = AppState(path)
    for index in range(6):
        _insert_effect(
            path,
            key=f"pending-{index}",
            operation="charge",
            status="done",
            updated_at=_iso(-1000 + index),
            response={"state": "approval_pending"},
        )
    _insert_effect(
        path,
        key="awaiting-old",
        operation="charge",
        status="done",
        updated_at=_iso(-2000),
        response={"state": "awaiting_approval"},
    )
    _insert_effect(
        path,
        key="retry-new",
        operation="charge",
        status="retry",
        updated_at=_iso(-1),
    )

    default_rows = state.list_reconcilable_effects(operation="charge", limit=5)
    assert [row["idempotency_key"] for row in default_rows] == [
        "awaiting-old",
        "pending-0",
        "pending-1",
        "pending-2",
        "pending-3",
    ]

    rows = state.list_reconcilable_effects(
        operation="charge",
        limit=5,
        include_approval_pending=False,
    )
    assert [row["idempotency_key"] for row in rows] == ["retry-new"]


def test_save_approval_pending_same_and_conflicting_ownership(tmp_path):
    path = _init_db(tmp_path)
    state = AppState(path)
    created = state.save_approval_pending(
        "ap-1",
        product_id="prod-1",
        order_id="order-1",
        delivery_id="del-1",
        run_id="run-1",
        request_data={"plan": {"id": 1}},
    )
    assert created is not None
    assert created["status"] == "pending"

    same = state.save_approval_pending(
        "ap-1",
        product_id="prod-1",
        order_id="order-1",
        delivery_id="del-1",
        run_id="run-1",
        request_data={"plan": {"id": 2}},
    )
    assert same is not None
    assert same["request"] == {"plan": {"id": 1}}

    assert (
        state.save_approval_pending(
            "ap-1",
            product_id="prod-1",
            order_id="order-1",
            delivery_id="del-2",
            run_id="run-1",
            request_data={"plan": {"id": 3}},
        )
        is None
    )
    assert (
        state.save_approval_pending(
            "ap-1",
            product_id="prod-2",
            order_id="order-1",
            delivery_id="del-1",
            run_id="run-1",
            request_data={"plan": {"id": 4}},
        )
        is None
    )
    assert (
        state.save_approval_pending(
            "ap-1",
            product_id="prod-1",
            order_id="order-1",
            delivery_id="del-1",
            run_id="run-2",
            request_data={"plan": {"id": 5}},
        )
        is None
    )
    stored = state.get_approval("ap-1")
    assert stored is not None
    assert stored["request"] == {"plan": {"id": 1}}

    state.save_approval_pending(
        "ap-2",
        product_id="prod-1",
        order_id="order-1",
        delivery_id=None,
        run_id="run-1",
        request_data={"plan": {"id": 6}},
    )
    adopted = state.save_approval_pending(
        "ap-2",
        product_id="prod-1",
        order_id="order-1",
        delivery_id="del-9",
        run_id="run-1",
        request_data={"plan": {"id": 7}},
    )
    assert adopted is not None
    assert adopted["request"] == {"plan": {"id": 6}}


def test_mark_approval_failed_state_and_reconcilable_exclusion(tmp_path):
    path = _init_db(tmp_path)
    state = AppState(path)
    state.save_approval_pending(
        "ap-fail",
        product_id="prod-1",
        order_id="order-1",
        delivery_id="del-1",
        run_id="run-1",
        request_data={"plan": {"id": 1}, "existing": True},
    )
    failed = state.mark_approval_failed("ap-fail", "rejected", {"code": "boom"})
    assert failed is not None
    assert failed["status"] == "rejected_failed"
    assert failed["decided_at"] is not None
    assert failed["request"]["plan"] == {"id": 1}
    assert failed["request"]["existing"] is True
    assert failed["request"]["last_error"] == {"code": "boom"}
    assert failed["request"]["failed_at"]

    assert (
        state.list_reconcilable_approvals(product_id="prod-1", stale_seconds=0.0) == []
    )
    assert state.mark_approval_failed("missing", "approved") is None
    missing_path = tmp_path / "absent.db"
    assert AppState(missing_path).mark_approval_failed("ap-fail", "approved") is None
    assert not missing_path.exists()


def test_get_model_gateway_skips_malformed_and_empty_latest_rows(tmp_path):
    path = _init_db(tmp_path)
    state = AppState(path)
    _insert_order(
        path,
        order_id="o1",
        product_id="prod-1",
        gateway={"base_url": "http://one", "model": "m1"},
    )
    _insert_order(path, order_id="o2", product_id="prod-1", gateway="not-json")
    _insert_order(path, order_id="o3", product_id="prod-1", gateway=None)
    _insert_order(path, order_id="o4", product_id="prod-1", gateway="")
    _insert_order(path, order_id="o5", product_id="prod-1", gateway="{}")
    _insert_order(path, order_id="o6", product_id="prod-1", gateway="[]")
    _insert_order(path, order_id="o7", product_id="prod-1", gateway="[1, 2]")

    assert state.get_model_gateway("prod-1") == {
        "base_url": "http://one",
        "model": "m1",
    }
    assert state.get_model_gateway("prod-missing") is None


def test_get_model_spend_sums_valid_and_ignores_bad_costs(tmp_path):
    path = _init_db(tmp_path)
    state = AppState(path)
    state.record_model_call(
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="build",
        model="model-x",
        input_tokens=10,
        output_tokens=5,
        cost_usd=0.25,
        latency_ms=100,
        outcome="ok",
    )
    state.record_model_call(
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="fix",
        model="model-x",
        input_tokens=10,
        output_tokens=5,
        cost_usd=0.5,
        latency_ms=100,
        outcome="ok",
    )
    state.record_model_call(
        run_id="run-1",
        product_id="prod-2",
        order_id="order-2",
        stage="build",
        model="model-x",
        input_tokens=10,
        output_tokens=5,
        cost_usd=9.0,
        latency_ms=100,
        outcome="ok",
    )
    for cost in (-1.0, float("inf"), "oops"):
        _exec(
            path,
            "INSERT INTO model_calls (product_id, stage, cost_usd, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("prod-1", "bad", cost, _iso()),
        )
    _exec(
        path,
        "INSERT INTO model_calls (product_id, stage, cost_usd, created_at) "
        "VALUES (?, ?, NULL, ?)",
        ("prod-1", "null", _iso()),
    )

    assert state.get_model_spend("prod-1") == 0.75
    assert state.get_model_spend("prod-2") == 9.0
    assert state.get_model_spend("missing") == 0.0

    missing_path = tmp_path / "absent.db"
    assert AppState(missing_path).get_model_spend("prod-1") == 0.0
    assert not missing_path.exists()

    _exec(path, "DROP TABLE model_calls")
    assert state.get_model_spend("prod-1") == 0.0


def test_claim_event_preserves_attempts(tmp_path):
    path = _init_db(tmp_path)
    state = AppState(path)
    outcome, row = state.claim_event(
        "evt-1",
        product_id="prod-1",
        order_id="order-1",
        event_type="approval.decided",
    )
    assert outcome == "claimed"
    assert row is not None
    _exec(
        path,
        "UPDATE events SET result_json = ? WHERE event_id = ?",
        (
            json.dumps(
                {
                    "state": "retry",
                    "attempts": 3,
                    "approval_id": "ap-1",
                    "result": {"attempts": 3},
                }
            ),
            "evt-1",
        ),
    )
    outcome, row = state.claim_event(
        "evt-1",
        product_id="prod-1",
        order_id="order-1",
        event_type="approval.decided",
    )
    assert outcome == "claimed"
    assert row is not None
    assert row["result"]["state"] == "processing"
    assert row["result"]["attempts"] == 3
    assert row["result"]["approval_id"] == "ap-1"

    _exec(
        path,
        "UPDATE events SET processed_at = ? WHERE event_id = ?",
        (_iso(-600), "evt-1"),
    )
    outcome, row = state.claim_event(
        "evt-1",
        product_id="prod-1",
        order_id="order-1",
        event_type="approval.decided",
    )
    assert outcome == "claimed"
    assert row is not None
    assert row["result"]["state"] == "processing"
    assert row["result"]["attempts"] == 3
