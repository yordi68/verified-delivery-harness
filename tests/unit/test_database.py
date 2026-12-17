from __future__ import annotations

import asyncio
import sqlite3

import pytest

from harness.storage.database import Database


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.initialize()
    yield database
    await database.close()


async def _submit(db: Database, **overrides):
    payload = {
        "order_id": "order-1",
        "run_id": "run-1",
        "kind": "new_product",
        "product_id": None,
        "client_name": "Halden Trail",
        "request_text": "Build a refund desk",
        "world": {"mcp_url": "http://world/mcp", "factory_token": "f", "app_token": "a"},
        "model_gateway": None,
        "virtual_now": "2026-12-14T08:00:00Z",
    }
    payload.update(overrides)
    return await db.submit_order_atomic(**payload)


async def test_sqlite_uses_wal_mode(db: Database):
    row = await db._fetchone("PRAGMA journal_mode")
    assert row[0].lower() == "wal"


async def test_old_issues_table_migrates_url_column(tmp_path):
    path = tmp_path / "old-issues.db"
    conn = sqlite3.connect(path)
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
            ("refund-desk", "#1", "Legacy", "body", "open", "2026-12-14T08:00:00+00:00"),
        )
        conn.commit()
    finally:
        conn.close()
    legacy = Database(path)
    await legacy.initialize()
    try:
        columns = {
            str(row["name"])
            for row in await legacy._fetchall("PRAGMA table_info(issues)")
        }
        assert "url" in columns
        rows = await legacy._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
        assert len(rows) == 1
        assert rows[0]["issue_ref"] == "#1"
        assert rows[0]["url"] is None
        await legacy._write(
            "UPDATE issues SET url = ? WHERE id = ?",
            ("https://github.com/yordi68/refund-desk/issues/1", rows[0]["id"]),
        )
        updated = await legacy._fetchall("SELECT * FROM issues WHERE product_id = ?", ("refund-desk",))
        assert updated[0]["url"] == "https://github.com/yordi68/refund-desk/issues/1"
    finally:
        await legacy.close()


async def test_submit_new_product_and_duplicate_order_is_one_order(db: Database):
    order, created = await _submit(db)
    assert created is True
    assert order["product_id"] == "halden-trail"
    assert order["state"] == "queued"
    assert order["world"]["factory_token"] == "f"

    duplicate, created_again = await _submit(db)
    assert created_again is False
    assert duplicate["order_id"] == order["order_id"]
    assert duplicate["product_id"] == "halden-trail"
    assert await db.count_orders() == 1


async def test_explicit_product_id_is_respected_and_collision_suffixed(db: Database):
    order, _ = await _submit(db, order_id="order-a", product_id="refund-desk")
    assert order["product_id"] == "refund-desk"

    second, _ = await _submit(db, order_id="order-b", product_id="refund-desk")
    assert second["product_id"] != "refund-desk"
    assert second["product_id"].startswith("refund-desk-")


async def test_change_order_uses_existing_product_and_requires_product_id(db: Database):
    await _submit(db)
    change, created = await _submit(
        db,
        order_id="order-change",
        kind="change",
        product_id="halden-trail",
        request_text="Holiday policy",
    )
    assert created is True
    assert change["product_id"] == "halden-trail"

    with pytest.raises(ValueError):
        await _submit(db, order_id="order-bad-change", kind="change", product_id="no-such-product")


async def test_reserve_and_complete_delivery_dedup(db: Database):
    reserved, existing = await db.reserve_delivery(
        request_id="req-1",
        product_id="p",
        run_id="r",
        order_id="o",
        kind="ticket.created",
        virtual_now="2026-12-14T09:00:00Z",
        payload={"message": "hi"},
    )
    assert reserved is True and existing is not None and existing["completed_at"] is None

    # Duplicate while in progress is not reserved again.
    reserved2, existing2 = await db.reserve_delivery(
        request_id="req-1", product_id="p", run_id="r", order_id="o", kind=None, virtual_now=None, payload={}
    )
    assert reserved2 is False
    assert existing2["payload"] == {"message": "hi"}

    response = {"request_id": "req-1", "status": "handled", "served_by_version": "1.0.0", "summary": "ok"}
    await db.complete_delivery(
        request_id="req-1",
        status="handled",
        served_by_version="1.0.0",
        summary="ok",
        response=response,
        duration_ms=12,
    )
    duplicate = await db.get_delivery("req-1")
    assert duplicate is not None and duplicate["response"] == response
    # A duplicate after completion still returns the original stored result.
    reserved3, existing3 = await db.reserve_delivery(
        request_id="req-1", product_id="p", run_id="r", order_id="o", kind=None, virtual_now=None, payload={"x": 1}
    )
    assert reserved3 is False
    assert existing3["response"] == response
    assert existing3["payload"] == {"message": "hi"}


async def test_activate_release_switches_atomically(db: Database):
    await _submit(db)
    r1 = await db.create_candidate_release(
        product_id="halden-trail", version="1.0.0", order_id="order-1", run_id="run-1",
        commit_sha="a" * 40, repo_url="file:///repo", notes="v1",
    )
    r2 = await db.create_candidate_release(
        product_id="halden-trail", version="2.0.0", order_id="order-2", run_id="run-1",
        commit_sha="b" * 40, repo_url="file:///repo", notes="v2",
    )
    assert r1["status"] == "candidate" and r2["status"] == "candidate"

    await db.activate_release(product_id="halden-trail", release_id=r1["id"], version="1.0.0")
    product = await db.get_product("halden-trail")
    assert product["active_version"] == "1.0.0"
    assert product["active_release_id"] == r1["id"]
    assert (await db.get_active_release("halden-trail"))["id"] == r1["id"]

    await db.activate_release(product_id="halden-trail", release_id=r2["id"], version="2.0.0")
    product = await db.get_product("halden-trail")
    assert product["active_version"] == "2.0.0"
    releases = {r["version"]: r for r in await db.list_releases("halden-trail")}
    assert releases["1.0.0"]["status"] == "superseded"
    assert releases["2.0.0"]["status"] == "active"
    assert releases["2.0.0"]["switched_live_at"] is not None


async def test_create_candidate_release_is_idempotent_per_version(db: Database):
    await _submit(db)
    first = await db.create_candidate_release(
        product_id="halden-trail", version="1.0.0", order_id="order-1", run_id="run-1",
        commit_sha="a" * 40, repo_url="file:///repo", notes="v1",
    )
    second = await db.create_candidate_release(
        product_id="halden-trail", version="1.0.0", order_id="order-1", run_id="run-1",
        commit_sha="a" * 40, repo_url="file:///repo", notes="v1",
    )
    assert first["id"] == second["id"]
    assert len(await db.list_releases("halden-trail")) == 1


async def test_claim_webhook_id_first_true_duplicate_false_and_persists(tmp_path):
    path = tmp_path / "webhooks.db"
    first = Database(path)
    await first.initialize()
    try:
        assert await first.claim_webhook_id("msg-1") is True
        assert await first.claim_webhook_id("msg-1") is False
        assert await first.claim_webhook_id("msg-2") is True
        race = await asyncio.gather(*(first.claim_webhook_id("msg-race") for _ in range(10)))
        assert race.count(True) == 1
        assert race.count(False) == 9
    finally:
        await first.close()

    second = Database(path)
    await second.initialize()
    try:
        assert await second.claim_webhook_id("msg-1") is False
        assert await second.claim_webhook_id("msg-2") is False
        assert await second.claim_webhook_id("msg-3") is True
    finally:
        await second.close()


async def test_state_survives_close_and_reopen(tmp_path):
    path = tmp_path / "persist.db"
    first = Database(path)
    await first.initialize()
    await _submit(first)
    await first.close()

    second = Database(path)
    await second.initialize()
    try:
        order = await second.get_order("order-1")
        assert order is not None and order["state"] == "queued"
        product = await second.get_product("halden-trail")
        assert product is not None and product["origin_order_id"] == "order-1"
    finally:
        await second.close()
