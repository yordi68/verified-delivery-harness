from __future__ import annotations

import copy
import json
import os
from typing import Any

import pytest

from harness.config import Settings
from harness.discovery.mold import validate_mold_traceability
from harness.discovery.interviewer import DiscoveryEngine
from harness.evidence.ledger import EvidenceLedger
from harness.storage.database import Database

SYNTHETIC_REHEARSAL = {
    "synthetic": True,
    "submission_evidence": False,
    "authored_by": "tests/simulation/test_discovery_v17_rehearsal.py",
}

SYNTHETIC_BRIEF = {
    "client_name": "Fixture Pantry",
    "request_text": (
        "Customers write to skip, pause, cancel, change delivery addresses, swap meals, "
        "and complain about missing or spoiled items. Build a box desk that handles these "
        "tickets in our systems and keeps kitchen and accounts informed."
    ),
    "people": [
        {"id": "customer-care-lead", "role": "customer-care-lead", "display_name": "Care Lead"},
        {"id": "kitchen-operations", "role": "kitchen-operations", "display_name": "Kitchen Operations"},
        {"id": "accounts", "role": "accounts", "display_name": "Accounts"},
        {"id": "office-accounts", "role": "account-manager", "display_name": "Office accounts"},
    ],
    "services": ["helpdesk", "kitchen", "orders", "payments", "policy", "teamchat"],
}

SYNTHETIC_TOOLS = [
    {"name": "helpdesk_get_ticket", "description": "One helpdesk ticket with status, reply count and merged ticket.", "inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}}}},
    {"name": "helpdesk_merge", "description": "Merge a duplicate ticket into another; the duplicate takes no more replies.", "inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}, "into_ticket_id": {"type": "string"}, "idempotency_key": {"type": "string"}}}},
    {"name": "helpdesk_reply", "description": "Send a reply on a ticket.", "inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}, "text": {"type": "string"}, "idempotency_key": {"type": "string"}}}},
    {"name": "helpdesk_set_status", "description": "Set a ticket's status: open, pending, solved or closed.", "inputSchema": {"type": "object", "properties": {"status": {"enum": ["open", "pending", "solved", "closed"]}}}},
    {"name": "kitchen_get_cutoffs", "description": "The packing cutoff of every delivery day and the kitchen timezone.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "kitchen_file_packing_report", "description": "File the weekly packing report for a week.", "inputSchema": {"type": "object", "properties": {"week": {"type": "string"}, "summary": {"type": "string"}}}},
    {"name": "orders_get", "description": "One order with delivered_at local date and time, timezone, final_sale and gift_card flags, address.", "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}}}},
    {"name": "orders_get_subscription", "description": "One subscription with status, delivery day, allergens and meals.", "inputSchema": {"type": "object", "properties": {"subscription_id": {"type": "string"}}}},
    {"name": "orders_update_address", "description": "Change the delivery address of an order.", "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}}}},
    {"name": "payments_get", "description": "Paid, refunded, credited and remaining amounts in minor units (cents).", "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}}}},
    {"name": "payments_refund", "description": "Refund to the card it was paid with in minor units.", "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}, "amount": {"type": "integer"}}}},
    {"name": "payments_issue_credit", "description": "Give store credit in minor units against an order (never cash; needs review).", "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}, "amount": {"type": "integer"}}}},
    {"name": "policy_list", "description": "Ids, titles and last-updated dates of public policy pages.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "policy_read", "description": "One public policy page; check dates with the people.", "inputSchema": {"type": "object", "properties": {"page_id": {"type": "string"}}}},
    {"name": "subscription_cancel", "description": "Cancel a subscription (needs review).", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "subscription_pause", "description": "Pause a subscription until a week.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "subscription_skip", "description": "Skip a subscription's box for one week.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "subscription_swap", "description": "Swap a meal in a subscription's next box.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "teamchat_request_approval", "description": "Ask an approver to approve an amount; decision arrives later.", "inputSchema": {"type": "object", "properties": {"amount": {"type": "integer"}}}},
]

SYNTHETIC_ANSWERS = {
    "duplicate": "Customers often complain twice about the same box. Merge the second ticket into the first and act once.",
    "ticket_status": "Set the ticket status to pending while waiting and solved after the reply; merged tickets stay closed to replies.",
    "replies": "Customer replies are plain and short, name the rule that applies, and sign 'Fixture Support'.",
    "escalation": "Repeated complaints, missing or spoiled box reports, safety issues, and office account exceptions require escalation to a person.",
    "skip_pause_cancel": "Skip and pause requests must be made before the packing cutoff; cancellation needs approval from a person.",
    "address_change": "A delivery address change is allowed before the packing cutoff; if the box is already packed the change must be escalated.",
    "cutoff": "The packing cutoff is 18:00 in the kitchen time zone on each delivery day; exactly at the 18:00 boundary is excluded and too late.",
    "swap": "A meal swap in an upcoming box is allowed until the packing cutoff, subject to available meals and allergen checks.",
    "allergens": "If a meal swap conflicts with a subscription allergen, reject the swap and escalate the allergen conflict to the kitchen.",
    "packing_report": "File the weekly kitchen packing report for each week every Friday with a summary; late reports escalate to a person.",
    "schedule": "The kitchen packs on Tuesday, Thursday and Saturday each week; missed scheduled runs escalate and duplicate runs are skipped.",
    "already_packed": "When a skip, pause, cancellation, meal swap, or address change arrives after the cutoff and the box is already packed, the kitchen leaves the box unchanged and escalates the request.",
    "missing_spoiled": "Missing items are refunded to the original payment method; spoiled items get store credit after evidence review.",
    "refund_credit": "Refunds go to the original payment method; store credit is recorded in payments and never refunded as cash.",
    "cents": "Refund, credit and order amounts are calculated in integer cents (minor units) and rounded half-up only when needed.",
    "caps": "Refunds and store credits are capped at the amount paid for the item and never exceed the remaining balance.",
    "approvals": "Any refund or credit above $50 needs approval from accounts; exactly $50 does not, and rejected approvals take no action.",
    "exceptions": "Office account exceptions for final-sale or gift-card boxes require office account confirmation and take precedence over ordinary rules.",
    "policy": "I don't know.",
}

SPECIFIC_MATCHERS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("duplicate", "box"), "duplicate"),
    (("duplicate", "ticket"), "duplicate"),
    (("ticket", "status"), "ticket_status"),
    (("ticket", "state"), "ticket_status"),
    (("customer care", "repl"), "replies"),
    (("replies", "say"), "replies"),
    (("complaints", "escalat"), "escalation"),
    (("escalation", "person"), "escalation"),
    (("skip", "pause"), "skip_pause_cancel"),
    (("cancel", "subscription"), "skip_pause_cancel"),
    (("change", "delivery address"), "address_change"),
    (("cutoff", "timezone"), "cutoff"),
    (("cutoff", "time zone"), "cutoff"),
    (("meal", "swap"), "swap"),
    (("allergen", "conflict"), "allergens"),
    (("packing report",), "packing_report"),
    (("delivery days", "schedule"), "schedule"),
    (("kitchen", "schedules"), "schedule"),
    (("already packed",), "already_packed"),
    (("missing items", "spoiled"), "missing_spoiled"),
    (("missing", "versus", "spoiled"), "missing_spoiled"),
    (("refund", "versus", "credit"), "refund_credit"),
    (("integer cents",), "cents"),
    (("caps", "refunds"), "caps"),
    (("need approval",), "approvals"),
    (("office account", "exception"), "exceptions"),
    (("policy page",), "policy"),
)

VAGUE_NONANSWERS = (
    "Ask me about the kitchen, cutoffs or what goes in a box.",
    "We want every customer sorted the same day. Ask me about anything specific.",
    "I run customer care; I set up our helpdesk and saved replies.",
    "I don't know.",
)


def synthetic_answer_for(question: str, index: int) -> str:
    lower = question.lower()
    for keywords, key in SPECIFIC_MATCHERS:
        if all(keyword in lower for keyword in keywords):
            return SYNTHETIC_ANSWERS[key]
    return VAGUE_NONANSWERS[index % len(VAGUE_NONANSWERS)]


class SyntheticWorld:
    def __init__(self) -> None:
        assert SYNTHETIC_REHEARSAL["synthetic"] is True
        assert SYNTHETIC_REHEARSAL["submission_evidence"] is False
        self.brief = copy.deepcopy(SYNTHETIC_BRIEF)
        self.tools = copy.deepcopy(SYNTHETIC_TOOLS)
        self.calls: list[tuple[str, str]] = []
        self.tool_calls: list[tuple[str, dict[str, Any]]] = []
        self.nonanswer_count = 0

    async def world_brief(self) -> Any:
        return copy.deepcopy(self.brief)

    async def world_clock(self) -> Any:
        return {"virtual_now": "2026-12-18T08:00:00Z", "phase": "build"}

    async def list_tools(self) -> Any:
        return copy.deepcopy(self.tools)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        arguments = arguments or {}
        self.tool_calls.append((name, arguments))
        if name == "policy_list":
            return [{"id": "box-policy", "title": "Box returns policy", "updated_at": "2025-02-01"}]
        if name == "policy_read":
            return {
                "page_id": arguments.get("page_id"),
                "title": "Box returns policy",
                "last_updated": "2025-02-01",
                "content": "Old public policy content must be confirmed with people.",
            }
        raise AssertionError(f"unexpected tool {name}")

    async def world_ask(self, person_id: str, question: str) -> Any:
        self.calls.append((person_id, question))
        index = len(self.calls) - 1
        answer = synthetic_answer_for(question, index)
        if answer in VAGUE_NONANSWERS:
            self.nonanswer_count += 1
        return {"answer": answer}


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
    monkeypatch.setenv("WORLD_RETRIES", "1")
    loaded = Settings(_env_file=None)
    loaded.ensure_dirs()
    return loaded


@pytest.fixture
def evidence(settings: Settings, db: Database):
    return EvidenceLedger(settings, db)


async def test_synthetic_pantry_discovery_rehearsal_answers_specific_questions_only(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    fake = SyntheticWorld()
    engine = DiscoveryEngine(settings, db, evidence, client_factory=lambda order: fake)
    order = {
        "order_id": "synthetic-rehearsal-order",
        "run_id": "synthetic-rehearsal-run",
        "product_id": "fixture-pantry-desk",
        "kind": "new_product",
        "client_name": "Fixture Pantry",
        "request_text": SYNTHETIC_BRIEF["request_text"],
        "world": {
            "mcp_url": "http://127.0.0.1:9999/synthetic-world/mcp",
            "factory_token": "synthetic-factory-token",
            "app_token": "synthetic-app-token",
        },
        "virtual_now": "2026-12-18T08:00:00Z",
    }

    details = await engine.discover(order)

    assert details["warnings"] == []
    assert details["questions_asked"] == len(fake.calls)
    assert 0 < details["questions_asked"] <= 60
    assert fake.nonanswer_count > 0
    assert ("policy_list", {}) in fake.tool_calls
    assert ("policy_read", {"page_id": "box-policy"}) in fake.tool_calls
    assert details["policy_pages"][0]["stale"] is True
    asked_by_person: dict[str, str] = {}
    for person_id, question in fake.calls:
        asked_by_person[person_id] = (asked_by_person.get(person_id, "") + " " + question.lower()).strip()
    assert "duplicate" in asked_by_person["customer-care-lead"]
    assert "ticket status" in asked_by_person["customer-care-lead"]
    assert "replies" in asked_by_person["customer-care-lead"]
    assert "escalation" in asked_by_person["customer-care-lead"]
    assert "skip" in asked_by_person["customer-care-lead"]
    assert "address" in asked_by_person["customer-care-lead"]
    assert "cutoff" in asked_by_person["kitchen-operations"]
    assert "timezone" in asked_by_person["kitchen-operations"]
    assert "boundary" in asked_by_person["kitchen-operations"]
    assert "allergen" in asked_by_person["kitchen-operations"]
    assert "packing report" in asked_by_person["kitchen-operations"]
    assert "schedule" in asked_by_person["kitchen-operations"]
    assert "already packed" in asked_by_person["kitchen-operations"]
    assert "missing" in asked_by_person["accounts"]
    assert "spoiled" in asked_by_person["accounts"]
    assert "refund" in asked_by_person["accounts"]
    assert "credit" in asked_by_person["accounts"]
    assert "cents" in asked_by_person["accounts"]
    assert "caps" in asked_by_person["accounts"]
    assert "approval" in asked_by_person["accounts"]
    assert "exception" in asked_by_person["office-accounts"]
    assert "policy page" in " ".join(question.lower() for _, question in fake.calls)

    row = await db.get_mold("fixture-pantry-desk", "1.0.0")
    assert row is not None
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    statements = " ".join(rule["statement"] for rule in mold["rules"])
    assert "Merge the second ticket into the first and act once." in statements
    assert "18:00" in statements
    assert "allergen" in statements.lower()
    assert "packing report" in statements.lower()
    assert "spoiled" in statements.lower()
    assert "integer cents" in statements.lower()
    assert "capped" in statements.lower()
    assert "need approval" in statements.lower() or "needs approval" in statements.lower()
    assert "office account exceptions" in statements.lower()
    assert "already packed" in statements.lower()
    assert "Ask me about" not in statements
    assert "We want every customer sorted" not in statements
    assert "I run customer care" not in statements
    assert "Old public policy content" not in statements
    assert all(
        isinstance(rule["source"].get("conversation_id"), int) and rule["reason"]
        for rule in mold["rules"]
    )
    coverage = details["coverage"]["categories"]
    assert coverage["duplicate_events"]["status"] == "covered"
    assert coverage["boundaries"]["status"] == "covered"
    assert coverage["scheduled_work"]["status"] == "covered"
    assert coverage["exceptions"]["status"] == "covered"
    assert any(entry["status"] == "defaulted" for entry in coverage.values())
    assert any(
        item["decision"] == "rule_extraction_skipped"
        and "unresolved" in item["basis"]
        for item in mold["discovery"]["decision_basis"]
    )
    assert SYNTHETIC_REHEARSAL["synthetic"] is True
    assert SYNTHETIC_REHEARSAL["submission_evidence"] is False
