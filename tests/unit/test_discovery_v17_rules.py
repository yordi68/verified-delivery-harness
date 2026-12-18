from __future__ import annotations

import copy
import json
import logging
from typing import Any

import pytest

from harness.config import Settings
from harness.discovery.coverage import (
    CoverageMatrix,
    QuestionBudget,
    classify_answer,
    is_refusal,
    non_substantive_reason,
    plan_domain_followup_questions,
    plan_initial_questions,
    route_category,
    stakeholder_capabilities,
    stakeholders_from_brief,
)
from harness.discovery.interviewer import DiscoveryEngine
from harness.discovery.mold import validate_mold_traceability
from harness.discovery.requirements import extract_rule_candidates, merge_rule_lists
from harness.evidence.ledger import EvidenceLedger
from harness.storage.database import Database

ROLE_INTROS = (
    "I run customer care; I set up our helpdesk and saved replies. "
    "I look after the helpdesk; how we talk to customers.",
    "Kitchen operations; I plan packing for every delivery day. "
    "I look after packing and cutoffs; meal swaps and allergens.",
    "Account manager for small-office customers. I look after office customers and their orders.",
    "Accounts; refunds, credits and store credit.",
)

DEFLECTIONS = (
    "Ask me about the kitchen, cutoffs or what goes in a box.",
    "At 09:00: Sunday evenings bring the most tickets, mostly about Monday deliveries and subscriptions.",
)

GENERIC_REPLIES = (
    "We want every customer sorted the same day. Ask me about anything specific.",
    "We always aim to do our best for customers.",
)


def _rules(text: str, *, conversation_id: int = 61, person_id: str = "care", person_name: str = "Care Lead", role: str = "customer care lead", question: str = "How do duplicate boxes work?") -> list[dict[str, Any]]:
    return extract_rule_candidates(
        text,
        conversation_id=conversation_id,
        person_id=person_id,
        person_name=person_name,
        role=role,
        question=question,
    )


@pytest.mark.parametrize(
    "answer",
    ROLE_INTROS + DEFLECTIONS + GENERIC_REPLIES,
)
def test_role_introductions_deflections_and_generic_replies_are_unresolved(answer):
    assert is_refusal(answer) is True
    assert non_substantive_reason(answer) in {
        "role_introduction",
        "deflection",
        "generic_reply",
        "refusal",
    }
    for category in ("communications", "boundaries", "duplicate_events", "financial_rules", "inputs"):
        assert classify_answer(category, answer) == "unanswered"
    assert _rules(answer) == []


def test_conversation_61_multi_sentence_retains_operative_instruction():
    answer = (
        "Customers often complain twice about the same box. "
        "Merge the second ticket into the first and act once."
    )
    rules = _rules(answer, conversation_id=61, person_id="care", person_name="Care Lead", role="customer-care-lead", question="What should happen when a duplicate arrives?")
    statements = [rule["statement"] for rule in rules]
    assert "Customers often complain twice about the same box." in statements
    assert "Merge the second ticket into the first and act once." in statements
    operative = next(rule for rule in rules if "Merge the second ticket" in rule["statement"])
    assert operative["id"] is None
    assert operative["source"]["conversation_id"] == 61
    assert operative["source"]["person"] == "care"
    assert operative["source"]["person_name"] == "Care Lead"
    assert operative["source"]["role"] == "customer-care-lead"
    assert operative["source"]["event"] == "world_ask"
    assert "Care Lead" in operative["reason"]
    assert "conversation #61" in operative["reason"]
    assert "What should happen when a duplicate arrives?" in operative["reason"]
    merged = merge_rule_lists([rules])
    merged_operative = next(rule for rule in merged if "Merge the second ticket" in rule["statement"])
    assert merged_operative["id"].startswith("R")
    assert merged_operative["source"]["conversation_id"] == 61
    assert "conversation #61" in merged_operative["reason"]


def test_multi_sentence_answers_skip_chatter_role_intro_and_deflection():
    answer = (
        "Hello there! I run customer care. Refunds above $50 need approval (R10). "
        "Ask me about returns. Replies are plain and short. Thanks so much!"
    )
    rules = _rules(answer, conversation_id=77, person_id="care", person_name="Care Lead", role="customer care lead", question="What should replies and refunds do?")
    statements = [rule["statement"] for rule in rules]
    assert any("Refunds above $50 need approval (R10)." == statement for statement in statements)
    assert any("Replies are plain and short." == statement for statement in statements)
    assert all("Hello there" not in statement for statement in statements)
    assert all("I run customer care" not in statement for statement in statements)
    assert all("Ask me about" not in statement for statement in statements)
    assert all("Thanks" not in statement for statement in statements)
    assert all(rule["source"]["conversation_id"] == 77 for rule in rules)
    assert all("conversation #77" in rule["reason"] for rule in rules)


def _pantry_stakeholders():
    brief = {
        "client_name": "Fixture Pantry",
        "request_text": (
            "Customers write to skip, pause, cancel, change addresses, swap meals, "
            "and complain about missing or spoiled items. Keep kitchen and accounts right."
        ),
        "people": [
            {"id": "customer-care-lead", "role": "customer-care-lead", "display_name": "Care"},
            {"id": "kitchen-operations", "role": "kitchen-operations", "display_name": "Kitchen"},
            {"id": "accounts", "role": "accounts", "display_name": "Accounts"},
            {"id": "office-accounts", "role": "account-manager", "display_name": "Office accounts"},
        ],
    }
    return brief, stakeholders_from_brief(brief)


def _fake_tools() -> list[dict[str, Any]]:
    return [
        {"name": "helpdesk_merge", "description": "Merge a duplicate ticket into another", "inputSchema": {"type": "object", "properties": {"ticket_id": {"type": "string"}, "into_ticket_id": {"type": "string"}, "idempotency_key": {"type": "string"}}}},
        {"name": "helpdesk_set_status", "description": "Set a ticket's status", "inputSchema": {"type": "object", "properties": {"status": {"enum": ["open", "pending", "solved", "closed"]}}}},
        {"name": "kitchen_get_cutoffs", "description": "Packing cutoff and timezone of each delivery day", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "kitchen_file_packing_report", "description": "File the weekly packing report", "inputSchema": {"type": "object", "properties": {"week": {"type": "string"}}}},
        {"name": "subscription_skip", "description": "Skip a subscription box for one week", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "subscription_pause", "description": "Pause a subscription until a week", "inputSchema": {"type": "object", "properties": {"until_week": {"type": "string"}}}},
        {"name": "subscription_cancel", "description": "Cancel a subscription", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "subscription_swap", "description": "Swap a meal in a subscription box", "inputSchema": {"type": "object", "properties": {"meal": {"type": "string"}}}},
        {"name": "orders_get_subscription", "description": "Subscription delivery day, allergens and meals", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "orders_update_address", "description": "Change delivery address", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "payments_refund", "description": "Refund to the card in minor units", "inputSchema": {"type": "object", "properties": {"amount": {"type": "integer"}}}},
        {"name": "payments_issue_credit", "description": "Give store credit in minor units", "inputSchema": {"type": "object", "properties": {"amount": {"type": "integer"}}}},
        {"name": "teamchat_request_approval", "description": "Ask an approver for an amount", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "policy_list", "description": "The ids, titles and last-updated dates of public policy pages", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "policy_read", "description": "One public policy page", "inputSchema": {"type": "object", "properties": {"page_id": {"type": "string"}}}},
    ]


def test_pantry_roles_route_and_plan_specific_topics_within_budget():
    brief, stakeholders = _pantry_stakeholders()
    caps = {person.person_id: stakeholder_capabilities(person) for person in stakeholders}
    assert caps["customer-care-lead"] == ("customer_care",)
    assert caps["kitchen-operations"] == ("kitchen_ops",)
    assert caps["accounts"] == ("accounts",)
    assert caps["office-accounts"] == ("office_accounts",)
    assert route_category("exceptions", stakeholders).person_id == "office-accounts"
    assert route_category("financial_rules", stakeholders).person_id == "accounts"
    assert route_category("approvals", stakeholders).person_id == "accounts"
    assert route_category("duplicate_events", stakeholders).person_id == "customer-care-lead"
    assert route_category("scheduled_work", stakeholders).person_id == "kitchen-operations"
    assert route_category("boundaries", stakeholders).person_id == "kitchen-operations"

    budget = QuestionBudget()
    policy_pages = [
        {
            "page_id": "returns",
            "title": "Returns and boxes policy",
            "last_updated": "2025-01-02",
            "stale": True,
        }
    ]
    planned = plan_initial_questions(
        stakeholders,
        budget,
        request_text=brief["request_text"],
        tools=_fake_tools(),
        policy_pages=policy_pages,
        virtual_now="2026-12-18T08:00:00Z",
    )
    assert budget.used == 0
    assert len(planned) <= 60
    assert sum(1 for item in planned if item.stage == "role_specific") <= 24
    assert len({(item.person_id, item.question) for item in planned}) == len(planned)
    assert all(len(item.question) <= 500 and item.basis for item in planned)
    by_person: dict[str, list[str]] = {}
    for item in planned:
        by_person.setdefault(item.person_id, []).append(item.question.lower())
    care_text = " ".join(by_person["customer-care-lead"])
    assert all(term in care_text for term in ("duplicate", "box", "ticket", "status", "repl", "escalat", "skip", "pause", "cancellation", "address"))
    kitchen_text = " ".join(by_person["kitchen-operations"])
    assert all(term in kitchen_text for term in ("cutoff", "timezone", "time zone", "boundary", "meal", "swap", "allergen", "packing report", "schedule", "already packed"))
    accounts_text = " ".join(by_person["accounts"])
    assert all(term in accounts_text for term in ("missing", "spoiled", "refund", "credit", "cents", "caps", "approval"))
    office_text = " ".join(by_person["office-accounts"])
    assert "exception" in office_text
    policy_items = [item for item in planned if item.topic and item.topic.startswith("policy_")]
    assert len(policy_items) == 1
    policy_question = policy_items[0].question.lower()
    assert "2025-01-02" in policy_question
    assert "out of date" in policy_question
    assert "still current" in policy_question
    assert "exceptions" in policy_question
    assert "2026-12-18" in policy_question
    assert "last_updated:2025-01-02" in (policy_items[0].basis or "")
    assert "stale:true" in (policy_items[0].basis or "")

    followups = plan_domain_followup_questions(
        ["boundaries", "financial_rules", "exceptions"],
        stakeholders,
        QuestionBudget(),
        request_text=brief["request_text"],
        tools=_fake_tools(),
    )
    assert [item.person_id for item in followups] == ["kitchen-operations", "accounts", "office-accounts"]
    assert all("clarify" in item.question.lower() for item in followups)
    assert all(item.basis and "missing_decision:" in item.basis for item in followups)
    assert "cutoff" in followups[0].question.lower()
    assert "missing" in followups[1].question.lower()
    assert "exception" in followups[2].question.lower()


class PolicyFakeWorld:
    def __init__(self, *, factory_token: str | None = "factory-token", policy_pages: list[dict[str, Any]] | None = None) -> None:
        self.brief = _pantry_stakeholders()[0]
        self.tools = _fake_tools()
        self.factory_token = factory_token
        self.policy_pages = policy_pages or [
            {"id": "returns", "title": "Returns and boxes policy", "updated_at": "2025-01-02"},
        ]
        self.calls: list[tuple[str, str]] = []
        self.tool_calls: list[tuple[str, dict[str, Any]]] = []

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
            return copy.deepcopy(self.policy_pages)
        if name == "policy_read":
            page_id = arguments.get("page_id")
            page = next((item for item in self.policy_pages if str(item.get("id")) == str(page_id)), {})
            return {
                "page_id": page_id,
                "title": page.get("title"),
                "last_updated": page.get("updated_at"),
                "content": "POLICY_PAGE_UNIQUE_CONTENT must not become a rule without people confirmation.",
            }
        raise AssertionError(f"unexpected tool {name}")

    async def world_ask(self, person_id: str, question: str) -> Any:
        self.calls.append((person_id, question))
        lower = question.lower()
        if "policy page" in lower:
            return {"answer": "I don't know."}
        if "duplicate" in lower and ("box" in lower or "ticket" in lower):
            return {"answer": "When customers complain twice about the same box, Merge the second ticket into the first and act once."}
        if "packing report" in lower:
            return {"answer": "File the weekly packing report each Friday for the current week."}
        return {"answer": "I don't know."}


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


def _order(order_id: str, factory_token: str | None = "factory-token") -> dict[str, Any]:
    world: dict[str, Any] = {
        "mcp_url": "http://127.0.0.1:9999/fake-world/mcp",
        "app_token": "fake-app-token",
    }
    if factory_token is not None:
        world["factory_token"] = factory_token
    return {
        "order_id": order_id,
        "run_id": "run-v17",
        "product_id": "fixture-pantry-desk",
        "kind": "new_product",
        "client_name": "Fixture Pantry",
        "request_text": _pantry_stakeholders()[0]["request_text"],
        "world": world,
        "virtual_now": "2026-12-18T08:00:00Z",
    }


def _records(settings: Settings, run_id: str, order_id: str) -> list[dict[str, Any]]:
    path = settings.conversations_dir / run_id / f"{order_id}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


async def test_discovery_reads_authorized_policy_pages_confirms_with_people_and_logs_basis(settings: Settings, db: Database, evidence: EvidenceLedger, caplog):
    fake = PolicyFakeWorld()
    engine = DiscoveryEngine(settings, db, evidence, client_factory=lambda order: fake)
    caplog.set_level(logging.INFO, logger="harness.discovery")

    details = await engine.discover(_order("order-policy-v17"))

    assert ("policy_list", {}) in fake.tool_calls
    assert ("policy_read", {"page_id": "returns"}) in fake.tool_calls
    assert details["warnings"] == []
    assert details["policy_pages"] == [
        {
            "page_id": "returns",
            "title": "Returns and boxes policy",
            "last_updated": "2025-01-02",
            "stale": True,
            "read": True,
        }
    ]
    assert details["questions_asked"] == len(fake.calls)
    assert details["questions_asked"] <= 60
    policy_questions = [question for _, question in fake.calls if "policy page" in question.lower()]
    assert len(policy_questions) == 1
    assert "2025-01-02" in policy_questions[0]
    assert "still current" in policy_questions[0].lower()
    assert "exceptions" in policy_questions[0].lower()

    row = await db.get_mold("fixture-pantry-desk", "1.0.0")
    assert row is not None
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    statements = " ".join(rule["statement"] for rule in mold["rules"])
    assert "Merge the second ticket into the first and act once." in statements
    assert "POLICY_PAGE_UNIQUE_CONTENT" not in statements
    assert mold["discovery"]["policy_pages"][0]["page_id"] == "returns"
    assert mold["discovery"]["policy_pages"][0]["needs_confirmation"] is True
    basis_decisions = {item["decision"] for item in mold["discovery"]["decision_basis"]}
    assert {"policy_page_checked", "category_answer", "rules_retained", "default_applied"} <= basis_decisions
    assert all(item["basis"] for item in mold["discovery"]["decision_basis"])
    assert any(
        getattr(record, "basis", None) and "policy page" in str(record.basis).lower()
        for record in caplog.records
    )
    assert any(
        getattr(record, "basis", None) and "conversation #" in str(record.basis)
        for record in caplog.records
    )
    records = _records(settings, "run-v17", "order-policy-v17")
    events = [record["event"] for record in records]
    assert events[:4] == ["world_brief", "world_clock", "world_tools", "world_policy_list"]
    assert "world_policy_read" in events
    policy_record = next(record for record in records if record["event"] == "world_policy_read")
    assert policy_record["conversation_id"] in mold["conversation_refs"]
    assert policy_record["data"]["page_id"] == "returns"


async def test_discovery_skips_policy_tools_without_factory_access(settings: Settings, db: Database, evidence: EvidenceLedger):
    fake = PolicyFakeWorld(factory_token=None)
    engine = DiscoveryEngine(settings, db, evidence, client_factory=lambda order: fake)
    details = await engine.discover(_order("order-no-factory-policy", factory_token=None))
    assert not any(name in {"policy_list", "policy_read"} for name, _ in fake.tool_calls)
    assert details["policy_pages"] == []
    records = _records(settings, "run-v17", "order-no-factory-policy")
    assert not any(record["event"] in {"world_policy_list", "world_policy_read"} for record in records)


def test_coverage_matrix_does_not_record_role_intro_deflection_or_repeated_generic_as_evidence():
    matrix = CoverageMatrix()
    for index, answer in enumerate(
        (
            ROLE_INTROS[0],
            DEFLECTIONS[0],
            GENERIC_REPLIES[0],
            GENERIC_REPLIES[0],
        ),
        start=1,
    ):
        status = matrix.record_answer(
            "duplicate_events",
            person_id="care",
            question=f"Question {index}?",
            answer=answer,
            conversation_id=index,
            stage="role_specific",
        )
        assert status == "unanswered"
    entry = matrix.entries["duplicate_events"]
    assert entry.status == "pending"
    assert entry.evidence == []
    assert [question["status"] for question in entry.questions] == ["unanswered"] * 4
    assert matrix.summary()["categories"]["duplicate_events"]["status"] == "pending"


def test_scenario_instruction_supplies_explicit_delivery_kinds():
    from harness.discovery.requirements import extract_delivery_types
    from harness.integrations.world import normalize_world_view

    view = {
        "client_name": "Fixture Pantry",
        "scenario": {
            "title": "Fixture Pantry",
            "instruction_md": (
                "Tickets arrive at deliver as ticket.created (payload ticket_id, order_id) and a "
                "schedule.packing_report job is due Monday 09:00."
            ),
        },
        "personas": [{"persona_id": "care", "display_name": "Care", "role": "customer-care-lead"}],
    }
    brief = normalize_world_view(view)
    assert "ticket.created" in brief["instruction_md"]
    kinds = extract_delivery_types(
        [
            (
                brief["instruction_md"],
                {"conversation_id": 1, "event": "world_brief"},
                "Scenario instruction recorded in conversation #1",
            )
        ]
    )
    found = {item["kind"] for item in kinds}
    assert {"ticket.created", "schedule.packing_report"} <= found
