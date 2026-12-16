from __future__ import annotations

import pytest

from harness.config import Settings
from harness.evidence.ledger import EvidenceLedger
from harness.runtime.traffic import TrafficRouter
from harness.service import HarnessService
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
    loaded = Settings(_env_file=None)
    loaded.ensure_dirs()
    return loaded


class _FakeOrchestrator:
    def __init__(self) -> None:
        self.notified = 0

    def notify(self) -> None:
        self.notified += 1


class _UnusedManager:
    pass


def _contains_none(value) -> bool:
    if value is None:
        return True
    if isinstance(value, dict):
        return any(_contains_none(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_none(item) for item in value)
    return False


def _service(db: Database, settings: Settings):
    orchestrator = _FakeOrchestrator()
    traffic = TrafficRouter(settings, db, _UnusedManager(), EvidenceLedger(settings, db))
    return HarnessService(settings, db, orchestrator, traffic), orchestrator, traffic


def _order_payload(**overrides):
    payload = {
        "order_id": "order-1",
        "run_id": "run-1",
        "kind": "new_product",
        "product_id": "contract-product",
        "client_name": "Halden Trail",
        "request_text": "Build a refund desk",
        "world": {
            "mcp_url": "http://127.0.0.1:9310/mcp",
            "factory_token": "factory-test-token",
            "app_token": "app-test-token",
            "expires_at": "2026-12-20T00:00:00Z",
        },
        "virtual_now": "2026-12-14T08:00:00Z",
    }
    payload.update(overrides)
    return payload


async def _create_live_product(db: Database) -> None:
    await db.create_product(
        product_id="live-product",
        run_id="run-1",
        origin_order_id="order-1",
        client_name="Halden Trail",
    )
    release = await db.create_candidate_release(
        product_id="live-product",
        version="1.0.0",
        order_id="order-1",
        run_id="run-1",
        commit_sha="a" * 40,
        repo_url="file:///repo",
        notes="v1",
    )
    await db.activate_release(product_id="live-product", release_id=release["id"], version="1.0.0")
    await db.update_release(release["id"], port=12345)


async def test_submit_order_first_and_duplicate_return_identical_response(db, settings):
    service, orchestrator, _ = _service(db, settings)
    payload = _order_payload()
    expected = {
        "accepted": True,
        "product_id": "contract-product",
        "message": "Order order-1 accepted for product contract-product",
    }

    first = await service.submit_order(payload)
    second = await service.submit_order(payload)
    assert first == expected
    assert second == first
    assert not _contains_none(first)
    assert orchestrator.notified == 1
    assert await db.count_orders() == 1

    # Same order_id in a new message still returns the exact same answer.
    third = await service.submit_order(
        {**payload, "request_text": "A changed retry body", "product_id": "different-product"}
    )
    assert third == first
    assert orchestrator.notified == 1
    assert await db.count_orders() == 1


async def test_order_status_queued_and_non_live_omit_release_and_nulls(db, settings):
    service, _, _ = _service(db, settings)
    await service.submit_order(_order_payload())

    queued = await service.order_status("order-1")
    assert queued == {"state": "queued", "stage": "queued", "note": "Order accepted"}
    assert "release" not in queued
    assert not _contains_none(queued)

    await db.update_order("order-1", state="building", stage="implementation")
    building = await service.order_status("order-1")
    assert building["state"] == "building"
    assert "release" not in building
    assert not _contains_none(building)


async def test_order_status_live_returns_version_string_and_keeps_internal_release_dict(db, settings):
    service, _, _ = _service(db, settings)
    await service.submit_order(_order_payload())
    release = {
        "product_id": "contract-product",
        "version": "1.0.0",
        "repo_url": "file:///repo",
        "commit_sha": "a" * 40,
    }
    await db.update_order(
        "order-1",
        state="live",
        stage="live",
        note="Version 1.0.0 is live",
        release=release,
    )

    status = await service.order_status("order-1")
    assert status == {
        "state": "live",
        "stage": "live",
        "note": "Version 1.0.0 is live",
        "release": "1.0.0",
    }
    assert isinstance(status["release"], str)
    assert not _contains_none(status)
    order = await db.get_order("order-1")
    assert order is not None and order["release"] == release


async def test_order_status_failed_omits_release_and_empty_optional_fields(db, settings):
    service, _, _ = _service(db, settings)
    await service.submit_order(_order_payload())
    await db.update_order("order-1", state="failed", stage="failed", note="world is unreachable")
    await db._write("UPDATE orders SET release_json = NULL, note = NULL WHERE order_id = ?", ("order-1",))

    status = await service.order_status("order-1")
    assert status == {"state": "failed", "stage": "failed"}
    assert "release" not in status
    assert "note" not in status
    assert not _contains_none(status)


async def test_order_status_omits_release_when_release_has_no_version(db, settings):
    service, _, _ = _service(db, settings)
    await service.submit_order(_order_payload())
    await db.update_order("order-1", state="live", stage="live", release={"product_id": "contract-product"})

    status = await service.order_status("order-1")
    assert "release" not in status
    assert not _contains_none(status)


async def test_deliver_rejected_omits_served_by_version_and_returns_exact_duplicate(db, settings):
    service, _, _ = _service(db, settings)
    args = {
        "product_id": "missing-product",
        "request_id": "req-rejected",
        "kind": "ticket.created",
        "virtual_now": "2026-12-14T09:00:00Z",
        "payload": {"message": "hello"},
    }

    first = await service.deliver(args)
    assert first["request_id"] == "req-rejected"
    assert first["status"] == "rejected"
    assert "served_by_version" not in first
    assert isinstance(first.get("summary"), str) and len(first["summary"]) <= 2000
    assert not _contains_none(first)
    assert set(first) == {"request_id", "status", "summary"}

    duplicate = await service.deliver({**args, "payload": {"message": "different"}})
    assert duplicate == first
    assert not _contains_none(duplicate)


async def test_deliver_no_active_release_rejected_without_served_by_version(db, settings):
    service, _, _ = _service(db, settings)
    await db.create_product(
        product_id="no-live-product",
        run_id="run-1",
        origin_order_id="order-1",
        client_name="Halden Trail",
    )
    response = await service.deliver(
        {
            "product_id": "no-live-product",
            "request_id": "req-no-live",
            "kind": "ticket.created",
            "virtual_now": "2026-12-14T09:00:00Z",
            "payload": {"message": "hello"},
        }
    )
    assert response["status"] == "rejected"
    assert "served_by_version" not in response
    assert "no live version" in response["summary"]
    assert not _contains_none(response)


async def test_deliver_truncates_summary_and_duplicate_request_id_returns_exact_response(
    db, settings, monkeypatch
):
    await _create_live_product(db)
    service, _, traffic = _service(db, settings)
    calls: list[dict] = []

    async def fake_forward(active, payload):
        calls.append(active)
        return {"status": "handled", "summary": "x" * 2500}

    monkeypatch.setattr(traffic, "_forward", fake_forward)
    args = {
        "product_id": "live-product",
        "request_id": "req-handled",
        "kind": "ticket.created",
        "virtual_now": "2026-12-14T09:00:00Z",
        "payload": {"message": "hello"},
    }

    first = await service.deliver(args)
    assert first == {
        "request_id": "req-handled",
        "status": "handled",
        "served_by_version": "1.0.0",
        "summary": "x" * 2000,
    }
    assert len(first["summary"]) == 2000
    assert not _contains_none(first)
    assert len(calls) == 1
    stored = await db.get_delivery("req-handled")
    assert stored is not None
    assert stored["response"] == first
    assert stored["summary"] == "x" * 2000

    duplicate = await service.deliver({**args, "payload": {"message": "changed"}})
    assert duplicate == first
    assert len(calls) == 1


async def test_deliver_forwarding_failure_rejected_without_served_by_version(db, settings, monkeypatch):
    await _create_live_product(db)
    service, _, traffic = _service(db, settings)

    async def failing_forward(active, payload):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(traffic, "_forward", failing_forward)
    response = await service.deliver(
        {
            "product_id": "live-product",
            "request_id": "req-forward-fail",
            "kind": "ticket.created",
            "virtual_now": "2026-12-14T09:00:00Z",
            "payload": {"message": "hello"},
        }
    )
    assert response["status"] == "rejected"
    assert "served_by_version" not in response
    assert "delivery failed" in response["summary"]
    assert not _contains_none(response)
