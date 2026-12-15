from __future__ import annotations

import json

import pytest

from harness.config import Settings
from harness.evidence.ledger import EvidenceLedger
from harness.storage.database import Database


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.initialize()
    yield database
    await database.close()


async def test_save_get_latest_and_list_molds(db: Database):
    first = await db.save_mold(
        product_id="refund-desk",
        version="1.0.0",
        content={"questions": [{"id": "q1", "text": "Refund window?"}], "answers": {"q1": "30 days"}},
    )
    second = await db.save_mold(
        product_id="refund-desk",
        version="2.0.0",
        content={"questions": [{"id": "q2", "text": "Approval limit?"}], "answers": {"q2": "$100"}},
    )
    other = await db.save_mold(
        product_id="other-product",
        version="1.0.0",
        content={"questions": [], "answers": {}},
    )

    assert isinstance(first["id"], int)
    assert first["product_id"] == "refund-desk"
    assert first["version"] == "1.0.0"
    assert first["content"] == {
        "questions": [{"id": "q1", "text": "Refund window?"}],
        "answers": {"q1": "30 days"},
    }
    assert isinstance(first["created_at"], str)
    assert "content_json" not in first
    assert first["id"] < second["id"] < other["id"]

    loaded = await db.get_mold("refund-desk", "1.0.0")
    assert loaded == first
    assert await db.get_mold("refund-desk", "9.9.9") is None

    latest = await db.get_latest_mold("refund-desk")
    assert latest is not None and latest["version"] == "2.0.0"
    assert await db.get_latest_mold("missing") is None

    all_molds = await db.list_molds()
    assert [mold["id"] for mold in all_molds] == [first["id"], second["id"], other["id"]]
    product_molds = await db.list_molds("refund-desk")
    assert [mold["version"] for mold in product_molds] == ["1.0.0", "2.0.0"]
    assert await db.list_molds("missing") == []


async def test_save_mold_upserts_idempotently_on_product_and_version(db: Database):
    initial = await db.save_mold(
        product_id="refund-desk",
        version="1.0.0",
        content={"answers": {"q1": "old"}},
    )
    updated = await db.save_mold(
        product_id="refund-desk",
        version="1.0.0",
        content={"answers": {"q1": "new"}, "resumed": True},
    )

    assert updated["id"] == initial["id"]
    assert updated["created_at"] == initial["created_at"]
    assert updated["content"] == {"answers": {"q1": "new"}, "resumed": True}
    assert len(await db.list_molds("refund-desk")) == 1
    assert (await db.get_mold("refund-desk", "1.0.0"))["content"] == updated["content"]


async def test_insert_conversation_returns_increasing_ids_and_list_filters(db: Database):
    first = await db.insert_conversation(
        run_id="run-1",
        order_id="order-a",
        person_id="person-1",
        question="Who approves refunds?",
        answer="The manager.",
        virtual_now="2026-12-14T08:00:00Z",
    )
    second = await db.insert_conversation(
        run_id="run-1",
        order_id="order-b",
        person_id="person-1",
        question="Refund window?",
        answer="30 days.",
        virtual_now="2026-12-14T08:05:00Z",
    )
    third = await db.insert_conversation(
        run_id="run-1",
        order_id="order-a",
        person_id="person-2",
        question="Escalation path?",
        answer="Email ops.",
        virtual_now="2026-12-14T08:10:00Z",
    )

    assert isinstance(first, int)
    assert first < second < third

    all_rows = await db.list_conversations()
    assert [row["id"] for row in all_rows] == [first, second, third]

    order_a = await db.list_conversations("order-a")
    assert [row["id"] for row in order_a] == [first, third]
    assert all(row["order_id"] == "order-a" for row in order_a)

    order_b = await db.list_conversations("order-b")
    assert [row["id"] for row in order_b] == [second]
    assert await db.list_conversations("missing") == []


async def test_record_conversation_event_matches_sqlite_and_jsonl(db: Database, tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path))
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dGVzdC1zZWNyZXQ=")
    settings = Settings(_env_file=None)
    ledger = EvidenceLedger(settings, db)

    first_id = await ledger.record_conversation_event(
        run_id="run-1",
        order_id="order-a",
        event="question",
        data={"field": "refund_window"},
        person_id="person-1",
        question="What is the refund window?",
        answer=None,
        virtual_now="2026-12-14T08:00:00Z",
    )
    second_id = await ledger.record_conversation_event(
        run_id="run-1",
        order_id="order-a",
        event="answer",
        data={"field": "refund_window"},
        person_id="person-1",
        question="What is the refund window?",
        answer="30 days",
        virtual_now="2026-12-14T08:01:00Z",
    )

    assert isinstance(first_id, int)
    assert isinstance(second_id, int)
    assert first_id < second_id

    rows = await db.list_conversations("order-a")
    assert [row["id"] for row in rows] == [first_id, second_id]

    jsonl_path = settings.conversations_dir / "run-1" / "order-a.jsonl"
    records = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2
    assert [record["conversation_id"] for record in records] == [first_id, second_id]
    assert [row["id"] for row in rows] == [record["conversation_id"] for record in records]
    assert records[0]["event"] == "question"
    assert records[1]["answer"] == "30 days"
