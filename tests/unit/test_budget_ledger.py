from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from harness.config import Settings
from harness.evidence.ledger import EvidenceLedger
from harness.orchestration.orchestrator import Orchestrator
from harness.runtime.app_state import AppState
from harness.runtime.generic_handler import GenericRuntime
from harness.runtime.model_gateway import (
    GatewayError,
    ModelGateway,
    clear_readiness_cache,
)
from harness.storage.database import (
    Database,
    SCHEMA,
    main as database_cli_main,
    stop_run_sync,
)
from tests.helpers import SRC_DIR
from tests.unit.test_runtime_decision_guardrails import (
    delivery,
    make_db,
    make_world,
)


def make_ledger_db(
    root: Path,
    *,
    budget_usd: float | None = 1.0,
    status: str = "open",
    run_id: str = "run-1",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "ledger.db"
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (run_id, status, budget_usd, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return path


async def test_old_model_calls_database_migrates_and_records_fields(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'open',
                budget_usd REAL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE model_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT,
                product_id TEXT,
                order_id TEXT,
                stage TEXT,
                model TEXT,
                input_tokens INTEGER,
                output_tokens INTEGER,
                cost_usd REAL,
                latency_ms INTEGER,
                outcome TEXT,
                created_at TEXT NOT NULL
            );
            """
        )
        conn.commit()
    finally:
        conn.close()
    state = AppState(path)
    state.record_model_call(
        run_id="run-old",
        product_id="prod-old",
        order_id="order-old",
        stage="deliver",
        request_id="req-old",
        model="model-old",
        provider="openai",
        input_tokens=10,
        output_tokens=5,
        cost_usd=0.01,
        pricing_status="explicit",
        latency_ms=12,
        outcome="succeeded",
    )
    rows = state.list_model_calls("run-old")
    assert len(rows) == 1
    assert rows[0]["request_id"] == "req-old"
    assert rows[0]["provider"] == "openai"
    assert rows[0]["pricing_status"] == "explicit"
    assert rows[0]["cost_usd"] == pytest.approx(0.01)
    assert rows[0]["attempt_id"] is None
    assert rows[0]["finish_reason"] is None
    assert rows[0]["stop_reason"] is None
    assert rows[0]["requested_max_tokens"] is None
    db = Database(path)
    await db.initialize()
    try:
        migrated = await db.list_model_calls("run-old")
        assert migrated[0]["request_id"] == "req-old"
        assert migrated[0]["provider"] == "openai"
        assert migrated[0]["pricing_status"] == "explicit"
        assert migrated[0]["attempt_id"] is None
        assert migrated[0]["finish_reason"] is None
        assert migrated[0]["stop_reason"] is None
        assert migrated[0]["requested_max_tokens"] is None
    finally:
        await db.close()


async def test_run_budget_persisted_from_order_and_env(tmp_path, monkeypatch):
    db = Database(tmp_path / "harness.db")
    await db.initialize()
    try:
        await db.submit_order_atomic(
            order_id="order-budget",
            run_id="run-order",
            kind="new_product",
            product_id="prod-1",
            client_name="Harbor Clinic",
            request_text="Handle requests",
            world=None,
            model_gateway={"openai_base_url": "https://gw.test", "budget_usd": 1.25},
            virtual_now="2026-12-17T08:00:00Z",
        )
        run = await db.get_run("run-order")
        assert run is not None
        assert run["budget_usd"] == pytest.approx(1.25)

        monkeypatch.setenv("SIMHOURS_BUDGET_USD", "2.5")
        await db.submit_order_atomic(
            order_id="order-env",
            run_id="run-env",
            kind="new_product",
            product_id="prod-2",
            client_name="Harbor Clinic",
            request_text="Handle requests",
            world=None,
            model_gateway=None,
            virtual_now="2026-12-17T08:00:00Z",
        )
        env_run = await db.get_run("run-env")
        assert env_run is not None
        assert env_run["budget_usd"] == pytest.approx(2.5)

        await db.ensure_run("run-null")
        await db.ensure_run("run-null", 0.75)
        filled = await db.get_run("run-null")
        assert filled is not None
        assert filled["budget_usd"] == pytest.approx(0.75)

        await db.stop_run("run-order")
        stopped = await db.get_run("run-order")
        assert stopped is not None
        assert stopped["status"] == "stopped"
        calls = await db.list_model_calls()
        assert calls == []
    finally:
        await db.close()


def test_sqlite_budget_reservation_cross_process_no_overspend(tmp_path):
    db_path = make_ledger_db(tmp_path, budget_usd=1.0)
    script = """
import json
import sys
import time
sys.path.insert(0, sys.argv[1])
from harness.runtime.model_gateway import GatewayError, ModelGateway

def transport(url, headers, payload, timeout):
    time.sleep(1.0)
    return {
        "choices": [{"message": {"content": "ok"}}],
        "cost_usd": 0.6,
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }

gateway = ModelGateway(
    {"openai_base_url": "https://gw.test", "api_key": "test-key", "model": "model-x"},
    environ={},
    db_path=sys.argv[2],
    run_id="run-1",
    product_id="prod-1",
    order_id="order-1",
    stage="deliver",
    request_id="req-" + sys.argv[3],
    max_call_cost_usd=0.6,
    transport=transport,
)
try:
    result = gateway.complete([{"role": "user", "content": "hello"}])
    print(json.dumps({"ok": True, "cost": result.cost_usd}))
except GatewayError as exc:
    print(json.dumps({"ok": False, "code": exc.code}))
"""
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(SRC_DIR), str(db_path), tag],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for tag in ("a", "b")
    ]
    outputs = []
    for proc in processes:
        stdout, stderr = proc.communicate(timeout=20)
        assert proc.returncode == 0, stderr
        outputs.append(json.loads(stdout.strip().splitlines()[-1]))
    succeeded = [item for item in outputs if item.get("ok")]
    failed = [item for item in outputs if not item.get("ok")]
    assert len(succeeded) == 1
    assert len(failed) == 1
    assert failed[0]["code"] == "budget_exhausted"
    assert succeeded[0]["cost"] == pytest.approx(0.6)
    state = AppState(db_path)
    rows = state.list_model_calls("run-1")
    assert len(rows) == 1
    assert rows[0]["cost_usd"] == pytest.approx(0.6)
    assert rows[0]["pricing_status"] == "explicit"
    assert rows[0]["request_id"] in {"req-a", "req-b"}
    summary = state.get_run_budget_summary("run-1")
    assert summary["spent_usd"] == pytest.approx(0.6)
    assert summary["reserved_usd"] == pytest.approx(0.0)
    assert summary["remaining_usd"] == pytest.approx(0.4)
    conn = sqlite3.connect(db_path)
    try:
        reservation = conn.execute(
            "SELECT status, actual_usd FROM model_budget_reservations"
        ).fetchone()
    finally:
        conn.close()
    assert reservation[0] == "reconciled"
    assert reservation[1] == pytest.approx(0.6)


def test_concurrent_threads_near_cap_no_overspend(tmp_path, monkeypatch):
    monkeypatch.delenv("SIMHOURS_MODEL_CALL_MAX_USD", raising=False)
    db_path = make_ledger_db(tmp_path, budget_usd=1.0)
    barrier = threading.Barrier(3)
    results: list[dict[str, Any]] = []
    lock = threading.Lock()
    transport_calls: list[str] = []

    def worker(index: int) -> None:
        def transport(url, headers, payload, timeout):
            transport_calls.append(str(index))
            time.sleep(0.4)
            return {
                "choices": [{"message": {"content": "ok"}}],
                "cost_usd": 0.4,
            }

        gateway = ModelGateway(
            {"openai_base_url": "https://gw.test", "api_key": "test-key"},
            environ={},
            db_path=db_path,
            run_id="run-1",
            product_id="prod-1",
            order_id="order-1",
            stage="deliver",
            request_id=f"req-{index}",
            max_call_cost_usd=0.4,
            transport=transport,
        )
        barrier.wait(timeout=5.0)
        try:
            result = gateway.complete([{"role": "user", "content": "x"}])
            outcome = {"ok": True, "cost": result.cost_usd}
        except GatewayError as exc:
            outcome = {"ok": False, "code": exc.code}
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
    assert len(results) == 3
    succeeded = [item for item in results if item.get("ok")]
    failed = [item for item in results if not item.get("ok")]
    assert len(succeeded) == 2
    assert len(failed) == 1
    assert failed[0]["code"] == "budget_exhausted"
    assert len(transport_calls) == 2
    state = AppState(db_path)
    rows = state.list_model_calls("run-1")
    assert len(rows) == 2
    total_cost = sum(float(row["cost_usd"]) for row in rows)
    assert total_cost <= 1.0 + 1e-9
    assert total_cost == pytest.approx(0.8)
    summary = state.get_run_budget_summary("run-1")
    assert summary["spent_usd"] == pytest.approx(0.8)
    assert summary["remaining_usd"] == pytest.approx(0.2)


def test_run_stop_blocks_model_spending_delivery_and_writes(tmp_path, monkeypatch):
    monkeypatch.delenv("SIMHOURS_BUDGET_USD", raising=False)
    db = make_db(tmp_path / "db")
    state = AppState(db)
    assert state.stop_run("run-1") is True
    assert state.is_run_stopped("run-1") is True
    runs = state.get_run("run-1")
    assert runs is not None and runs["status"] == "stopped"

    transport_calls: list[str] = []

    def transport(url, headers, payload, timeout):
        transport_calls.append(url)
        return {"choices": [{"message": {"content": "ok"}}], "cost_usd": 0.01}

    gateway = ModelGateway(
        {"openai_base_url": "https://gw.test", "api_key": "test-key", "budget_usd": 2.0},
        environ={},
        db_path=db,
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="deliver",
        request_id="req-stopped",
        transport=transport,
    )
    with pytest.raises(GatewayError) as excinfo:
        gateway.complete([{"role": "user", "content": "x"}])
    assert excinfo.value.code == "run_stopped"
    assert transport_calls == []
    assert state.list_model_calls("run-1") == []

    world = make_world()
    gateway_for_runtime = ModelGateway(
        {"openai_base_url": "https://gw.test", "api_key": "test-key", "budget_usd": 2.0},
        environ={},
        db_path=db,
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="deliver",
        transport=transport,
    )
    runtime = GenericRuntime(
        product_id="prod-1",
        version="1.0.0",
        run_id="run-1",
        order_id="order-1",
        db_path=db,
        world_tools_factory=__import__(
            "tests.unit.test_generic_handler", fromlist=["make_factory"]
        ).make_factory(world),
        gateway=gateway_for_runtime,
        enable_background_retry=False,
    )
    result = runtime.handle_delivery(delivery("req-stopped-delivery"))
    assert result["status"] == "deferred"
    assert "run is stopped" in result["summary"].lower()
    assert world.calls == []
    assert world.list_tools_calls == 0
    assert transport_calls == []
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        for table in ("effects", "approvals", "events", "model_calls"):
            rows = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchall()
            assert rows[0]["n"] == 0
    finally:
        conn.close()

    assert stop_run_sync(db, "run-1", status="stopped") is True
    assert database_cli_main(["--db-path", str(db), "resume-run", "--run-id", "run-1"]) == 0
    resumed = state.get_run("run-1")
    assert resumed is not None and resumed["status"] == "open"
    assert database_cli_main(["stop-run", "--db-path", str(db), "--run-id", "run-1"]) == 0
    stopped = state.get_run("run-1")
    assert stopped is not None and stopped["status"] == "stopped"


def test_unknown_pricing_null_cost_and_model_call_fields(tmp_path, monkeypatch):
    monkeypatch.delenv("SIMHOURS_MODEL_CALL_MAX_USD", raising=False)
    clear_readiness_cache()
    db_path = make_ledger_db(tmp_path, budget_usd=2.0)

    def unknown_transport(url, headers, payload, timeout):
        return {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }

    unknown_gateway = ModelGateway(
        {"openai_base_url": "https://gw.test", "api_key": "test-key", "model": "gpt-test"},
        environ={},
        db_path=db_path,
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="deliver",
        request_id="req-live-1",
        transport=unknown_transport,
    )
    unknown_result = unknown_gateway.complete([{"role": "user", "content": "live delivery"}])
    assert unknown_result.cost_usd is None
    assert unknown_result.pricing_status == "unknown"
    state = AppState(db_path)
    rows = state.list_model_calls("run-1")
    assert len(rows) == 1
    row = rows[0]
    assert row["run_id"] == "run-1"
    assert row["product_id"] == "prod-1"
    assert row["order_id"] == "order-1"
    assert row["stage"] == "deliver"
    assert row["request_id"] == "req-live-1"
    assert row["model"] == "gpt-test"
    assert row["provider"] == "openai"
    assert row["input_tokens"] == 100
    assert row["output_tokens"] == 50
    assert row["cost_usd"] is None
    assert row["pricing_status"] == "unknown"
    assert row["latency_ms"] >= 0
    assert row["outcome"] == "succeeded"
    assert row["created_at"]
    summary = state.get_run_budget_summary("run-1")
    assert summary["spent_usd"] == 0.0
    assert summary["reserved_usd"] == pytest.approx(0.05)
    assert summary["remaining_usd"] == pytest.approx(1.95)
    conn = sqlite3.connect(db_path)
    try:
        reservation = conn.execute(
            "SELECT status, actual_usd, reserved_usd FROM model_budget_reservations"
        ).fetchone()
    finally:
        conn.close()
    assert reservation[0] == "unknown"
    assert reservation[1] is None
    assert reservation[2] == pytest.approx(0.05)

    def estimated_transport(url, headers, payload, timeout):
        return {
            "choices": [{"message": {"content": "built"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
        }

    build_gateway = ModelGateway(
        {
            "openai_base_url": "https://gw.test",
            "api_key": "test-key",
            "model": "gpt-build",
            "input_usd_per_mtok": 1.0,
            "output_usd_per_mtok": 2.0,
        },
        environ={},
        db_path=db_path,
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="build",
        request_id="build-1",
        transport=estimated_transport,
    )
    build_result = build_gateway.complete([{"role": "user", "content": "generate code"}])
    assert build_result.cost_usd == pytest.approx(0.002)
    assert build_result.pricing_status == "estimated"
    rows = state.list_model_calls("run-1")
    build_row = rows[-1]
    assert build_row["stage"] == "build"
    assert build_row["request_id"] == "build-1"
    assert build_row["provider"] == "openai"
    assert build_row["cost_usd"] == pytest.approx(0.002)
    assert build_row["pricing_status"] == "estimated"
    assert build_row["outcome"] == "succeeded"

    def failing_transport(url, headers, payload, timeout):
        raise TimeoutError("timed out")

    failing_gateway = ModelGateway(
        {
            "openai_base_url": "https://gw.test",
            "api_key": "test-key",
            "model": "gpt-fail",
            "max_call_cost_usd": 0.01,
        },
        environ={},
        db_path=db_path,
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="deliver",
        request_id="req-fail-1",
        transport=failing_transport,
    )
    with pytest.raises(GatewayError) as failed_exc:
        failing_gateway.complete([{"role": "user", "content": "x"}])
    assert failed_exc.value.code == "timeout"
    fail_row = state.list_model_calls("run-1")[-1]
    assert fail_row["request_id"] == "req-fail-1"
    assert fail_row["outcome"] == "failed"
    assert fail_row["cost_usd"] == 0.0
    assert fail_row["pricing_status"] == "not_billed"
    assert fail_row["provider"] == "openai"
    assert fail_row["input_tokens"] == 0
    assert fail_row["output_tokens"] == 0
    assert fail_row["stage"] == "deliver"


def test_generic_runtime_records_live_request_id_and_stage(tmp_path, monkeypatch):
    monkeypatch.delenv("SIMHOURS_MODEL_CALL_MAX_USD", raising=False)
    clear_readiness_cache()
    db = make_db(tmp_path / "db")
    world = make_world()
    transport_messages: list[str] = []

    def transport(url, headers, payload, timeout):
        messages = payload.get("messages") or []
        last_user = ""
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                last_user = str(message.get("content") or "")
                break
        transport_messages.append(last_user)
        if "readiness probe" in last_user.lower():
            return {
                "choices": [{"message": {"content": "FORGE_READY"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                "cost_usd": 0.0004,
            }
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "finish",
                                "status": "handled",
                                "summary": "Live delivery done.",
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            "cost_usd": 0.0004,
        }

    def gateway_factory(config):
        return ModelGateway(
            config,
            environ={},
            model="gpt-live",
            db_path=db,
            run_id="run-1",
            product_id="prod-1",
            order_id="order-1",
            stage="deliver",
            transport=transport,
        )

    from tests.unit.test_generic_handler import make_factory

    runtime = GenericRuntime(
        product_id="prod-1",
        version="1.0.0",
        run_id="run-1",
        order_id="order-1",
        db_path=db,
        world_tools_factory=make_factory(world),
        gateway_factory=gateway_factory,
        enable_background_retry=False,
    )
    result = runtime.handle_delivery(
        delivery("req-live-42", payload={"order_id": "order-1", "amount_cents": 2500})
    )
    assert result == {"status": "handled", "summary": "Live delivery done."}
    rows = AppState(db).list_model_calls("run-1")
    by_stage = {row["stage"]: row for row in rows}
    assert set(by_stage) >= {"readiness", "deliver"}
    deliver_row = by_stage["deliver"]
    assert deliver_row["request_id"] == "req-live-42"
    assert deliver_row["product_id"] == "prod-1"
    assert deliver_row["order_id"] == "order-1"
    assert deliver_row["provider"] == "openai"
    assert deliver_row["model"] == "gpt-live"
    assert deliver_row["input_tokens"] == 120
    assert deliver_row["output_tokens"] == 30
    assert deliver_row["cost_usd"] == pytest.approx(0.0004)
    assert deliver_row["pricing_status"] == "explicit"
    assert deliver_row["outcome"] == "succeeded"
    assert deliver_row["latency_ms"] >= 0
    assert by_stage["readiness"]["request_id"] == "readiness-probe"
    assert len(rows) == 2
    clear_readiness_cache()


def test_stage_and_delivery_calls_share_run_budget(tmp_path):
    db_path = make_ledger_db(tmp_path, budget_usd=1.0)
    calls: list[str] = []

    def transport(url, headers, payload, timeout):
        calls.append(url)
        cost = 0.4 if len(calls) == 1 else 0.7
        return {"choices": [{"message": {"content": "ok"}}], "cost_usd": cost}

    gateway = ModelGateway(
        {
            "openai_base_url": "https://gw.test",
            "api_key": "test-key",
            "model": "model-budget",
        },
        environ={},
        db_path=db_path,
        run_context={
            "run_id": "run-1",
            "product_id": "prod-1",
            "order_id": "order-1",
            "stage": "build",
            "request_id": "build-1",
        },
        max_call_cost_usd=0.7,
        transport=transport,
    )
    first = gateway.complete([{"role": "user", "content": "build"}])
    assert first.cost_usd == pytest.approx(0.4)
    with pytest.raises(GatewayError) as excinfo:
        gateway.complete([{"role": "user", "content": "deliver"}], stage="deliver", request_id="req-1")
    assert excinfo.value.code == "budget_exhausted"
    assert len(calls) == 1
    state = AppState(db_path)
    rows = state.list_model_calls("run-1")
    assert len(rows) == 1
    assert rows[0]["stage"] == "build"
    assert rows[0]["request_id"] == "build-1"
    assert state.get_run_budget_summary("run-1")["spent_usd"] == pytest.approx(0.4)


class _StoppedRunBuilder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def build(self, order, active):
        self.calls.append("build")
        raise AssertionError("builder must not run for a stopped run")


class _StoppedRunDiscovery:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def discover(self, order):
        self.calls.append("discover")
        raise AssertionError("discovery must not run for a stopped run")


class _StoppedRunManager:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def start_candidate(self, release):
        self.calls.append("start_candidate")
        raise AssertionError("deployment manager must not run for a stopped run")

    async def check_health(self, release):
        self.calls.append("check_health")
        raise AssertionError("deployment manager must not run for a stopped run")

    async def activate(self, release):
        self.calls.append("activate")
        raise AssertionError("deployment manager must not run for a stopped run")

    def release_to_public_dict(self, release):
        self.calls.append("release_to_public_dict")
        raise AssertionError("deployment manager must not run for a stopped run")


@pytest.mark.parametrize(
    "state", ["queued", "discovering", "building", "testing", "deploying"]
)
async def test_orchestrator_refuses_stage_work_when_run_already_stopped(
    tmp_path, monkeypatch, state
):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work"))
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dGVzdC1zZWNyZXQ=")
    for name in ("SIMHOURS_GIT_REMOTE", "SIMHOURS_GIT_TOKEN", "SIMHOURS_GIT_AUTO_CREATE"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    settings.ensure_dirs()
    db = Database(tmp_path / "orchestrator.db")
    await db.initialize()
    try:
        order_row, created = await db.submit_order_atomic(
            order_id="order-1",
            run_id="run-1",
            kind="new_product",
            product_id="refund-desk",
            client_name="Halden Trail",
            request_text="Build a refund desk",
            world={
                "mcp_url": "https://world.example.test/mcp",
                "factory_token": "f",
                "app_token": "a",
            },
            model_gateway=None,
            virtual_now="2026-12-14T08:00:00Z",
        )
        assert created is True
        assert order_row["state"] == "queued"
        await db.update_order("order-1", state=state, stage=state)
        await db.stop_run("run-1")
        stored = await db.get_order("order-1")
        assert stored is not None
        builder = _StoppedRunBuilder()
        discovery = _StoppedRunDiscovery()
        manager = _StoppedRunManager()
        world_calls: list[str] = []

        def fail_world(*args, **kwargs):
            world_calls.append("world")
            raise AssertionError("world must not be called for a stopped run")

        monkeypatch.setattr(
            "harness.orchestration.orchestrator.world_client_from_order", fail_world
        )
        orchestrator = Orchestrator(
            settings,
            db,
            manager,
            EvidenceLedger(settings, db),
            builder=builder,
            discovery=discovery,
        )
        await orchestrator.process_order(stored)
        final = await db.get_order("order-1")
        assert final is not None
        assert final["state"] == "failed"
        assert final["stage"] == "failed"
        assert final["note"] == "Run is stopped; no further stage work or actions were taken."
        assert await db.list_stage_runs("run-1") == []
        effects = await db._fetchone("SELECT COUNT(*) AS n FROM effects")
        assert effects is not None and effects["n"] == 0
        checks = await db._fetchone("SELECT COUNT(*) AS n FROM checks")
        assert checks is not None and checks["n"] == 0
        model_calls = await db._fetchone("SELECT COUNT(*) AS n FROM model_calls")
        assert model_calls is not None and model_calls["n"] == 0
        assert builder.calls == []
        assert discovery.calls == []
        assert manager.calls == []
        assert world_calls == []
        run = await db.get_run("run-1")
        assert run is not None and run["status"] == "stopped"
    finally:
        await db.close()


def test_model_gateway_readiness_probe_respects_budget_and_stop(tmp_path, monkeypatch):
    monkeypatch.delenv("SIMHOURS_MODEL_CALL_MAX_USD", raising=False)
    clear_readiness_cache()
    db_path = make_ledger_db(tmp_path / "small", budget_usd=0.01)
    calls: list[str] = []

    def transport(url, headers, payload, timeout):
        calls.append(url)
        return {"choices": [{"message": {"content": "FORGE_READY"}}], "cost_usd": 0.001}

    gateway = ModelGateway(
        {"openai_base_url": "https://gw.test", "api_key": "test-key", "model": "probe-small"},
        environ={},
        db_path=db_path,
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="readiness",
        request_id="readiness-probe",
        transport=transport,
    )
    blocked = gateway.probe_readiness()
    assert blocked["ready"] is False
    assert blocked["code"] == "budget_exhausted"
    assert calls == []
    assert AppState(db_path).list_model_calls("run-1") == []

    db_stopped = make_ledger_db(tmp_path / "stopped", budget_usd=2.0)
    AppState(db_stopped).stop_run("run-1")
    stopped_gateway = ModelGateway(
        {"openai_base_url": "https://gw.test", "api_key": "test-key", "model": "probe-stopped"},
        environ={},
        db_path=db_stopped,
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="readiness",
        request_id="readiness-probe",
        transport=transport,
    )
    stopped = stopped_gateway.probe_readiness()
    assert stopped["ready"] is False
    assert stopped["code"] == "run_stopped"
    assert calls == []

    db_ok = make_ledger_db(tmp_path / "ok", budget_usd=2.0)
    ok_gateway = ModelGateway(
        {"openai_base_url": "https://gw.test", "api_key": "test-key", "model": "probe-ok"},
        environ={},
        db_path=db_ok,
        run_id="run-1",
        product_id="prod-1",
        order_id="order-1",
        stage="readiness",
        request_id="readiness-probe",
        transport=transport,
    )
    ready = ok_gateway.probe_readiness()
    assert ready["ready"] is True
    assert ready["marker"] is True
    assert len(calls) == 1
    rows = AppState(db_ok).list_model_calls("run-1")
    assert len(rows) == 1
    assert rows[0]["stage"] == "readiness"
    assert rows[0]["request_id"] == "readiness-probe"
    assert rows[0]["outcome"] == "succeeded"
    clear_readiness_cache()
