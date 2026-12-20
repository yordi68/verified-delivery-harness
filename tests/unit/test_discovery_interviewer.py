from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from harness.config import Settings
from harness.discovery.coverage import (
    MAX_QUESTIONS,
    STAGE_ALLOCATIONS,
    QuestionBudget,
    plan_initial_questions,
    stakeholders_from_brief,
)
from harness.discovery.interviewer import DiscoveryEngine
from harness.discovery.mold import build_initial_mold, validate_mold_traceability
from harness.discovery.requirements import general_defaults
from harness.evidence.ledger import EvidenceLedger
from harness.integrations.world import WorldClientError, WorldToolError, world_retry_delay
from harness.storage.database import Database

HOLIDAY_CHANGE_TEXT = (
    "Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get 45 days "
    "for a full refund; other orders keep 30. Store credit for late returns gets a 10% bonus on the credit "
    "amount, after the label fee. And finance wants to see more of the refunds: the approval limit drops "
    "to $150. Everything else stays the same."
)

DEFAULT_PEOPLE = [
    {
        "person_id": "ada",
        "name": "Ada",
        "role": "operations manager",
        "ask_about": "success criteria, escalation, changes",
    },
    {
        "person_id": "ben",
        "name": "Ben",
        "role": "finance lead",
        "ask_about": "approval thresholds, fees, caps",
    },
    {
        "person_id": "zoe",
        "name": "Zoe",
        "role": "support team lead",
        "ask_about": "booking rules, reply style, customer communication",
    },
    {
        "person_id": "liam",
        "name": "Liam",
        "role": "IT",
        "ask_about": "systems, failures, retries, events",
    },
]

DEFAULT_ANSWERS = {
    "ada": (
        "Success means at least 80% of routine bookings close without a person and zero policy breaches. "
        "Safety incidents or legal threats always go to a person (R11). Pending cases keep the previous "
        "policy version when rules change (R12)."
    ),
    "ben": (
        "Any single cancellation fee or refund above $120 needs approval in #billing-approvals (R10); "
        "$120 exactly does not. Cancellations within 24 hours incur a 50% fee, calculated in cents and "
        "rounded half-up (R5). A refund or credit never exceeds what was paid for the booking (R6)."
    ),
    "zoe": (
        "Bookings arrive as ticket.created requests or customer messages, and need a booking reference or "
        "matching email (R1). Free cancellation is available up to 24 hours before the appointment (R2). "
        "Replies are plain and short, name the clause, and sign 'Northstar Support' (R4)."
    ),
    "liam": (
        "The help desk is the system of record for tickets and sometimes returns 503, so retry (R7). "
        "Approval decisions arrive as approval.decided events and can arrive twice; deduplicate by "
        "event_id (R8)."
    ),
}

DEFAULT_TOOLS = [
    {
        "name": "bookings_get_booking",
        "description": "Read a booking and its appointment window",
        "inputSchema": {
            "type": "object",
            "properties": {"booking_ref": {"type": "string"}},
        },
        "auth_token": "tool-secret-token-999",
    },
    {
        "name": "teamchat_request_approval",
        "description": "Request a human approval in a channel",
        "input_schema": {
            "type": "object",
            "properties": {"amount_cents": {"type": "integer"}},
        },
    },
]


class FakeWorld:
    def __init__(
        self,
        *,
        people: list[dict[str, Any]] | None = None,
        answers: dict[str, str] | Any | None = None,
        tools: Any = None,
        fail_brief: Exception | None = None,
        fail_clock: Exception | None = None,
        fail_tools: Exception | None = None,
        ask_error: Any = None,
    ) -> None:
        self.brief = {
            "client_name": "Northstar Scheduling",
            "request_text": "Build a booking and cancellation desk.",
            "people": copy.deepcopy(people if people is not None else DEFAULT_PEOPLE),
            "services": ["helpdesk", "payments", "teamchat"],
        }
        self.answers = answers if answers is not None else DEFAULT_ANSWERS
        self.tools = tools if tools is not None else copy.deepcopy(DEFAULT_TOOLS)
        self.fail_brief = fail_brief
        self.fail_clock = fail_clock
        self.fail_tools = fail_tools
        self.ask_error = ask_error
        self.calls: list[tuple[str, str]] = []

    async def world_brief(self) -> Any:
        if self.fail_brief is not None:
            raise self.fail_brief
        return copy.deepcopy(self.brief)

    async def world_clock(self) -> Any:
        if self.fail_clock is not None:
            raise self.fail_clock
        return {"virtual_now": "2026-12-15T08:00:00Z", "phase": "build"}

    async def list_tools(self) -> Any:
        if self.fail_tools is not None:
            raise self.fail_tools
        return copy.deepcopy(self.tools)

    async def world_ask(self, person_id: str, question: str) -> Any:
        self.calls.append((person_id, question))
        if self.ask_error is not None:
            if callable(self.ask_error):
                maybe = self.ask_error(person_id, question, len(self.calls))
                if isinstance(maybe, Exception):
                    raise maybe
            elif isinstance(self.ask_error, Exception):
                raise self.ask_error
            else:
                raise RuntimeError(str(self.ask_error))
        if callable(self.answers):
            answer = self.answers(person_id, question)
        else:
            answer = self.answers.get(
                person_id,
                "I don't have specific details on that. Please use a clearly marked default.",
            )
        if isinstance(answer, Exception):
            raise answer
        return {"person_id": person_id, "question": question, "answer": answer}


class FakeWorldWithoutTools:
    """Fake client without a list_tools method at all."""

    def __init__(self, inner: FakeWorld) -> None:
        self._inner = inner

    async def world_brief(self) -> Any:
        return await self._inner.world_brief()

    async def world_clock(self) -> Any:
        return await self._inner.world_clock()

    async def world_ask(self, person_id: str, question: str) -> Any:
        return await self._inner.world_ask(person_id, question)


def _world_info() -> dict[str, Any]:
    return {
        "mcp_url": "http://127.0.0.1:9999/fake-world/mcp",
        "factory_token": "fake-factory-token-123",
        "app_token": "fake-app-token-456",
        "expires_at": "2026-12-20T00:00:00Z",
    }


def _order(**overrides: Any) -> dict[str, Any]:
    order: dict[str, Any] = {
        "order_id": "order-1",
        "run_id": "run-1",
        "product_id": "scheduling-desk",
        "kind": "new_product",
        "client_name": "Northstar Scheduling",
        "request_text": (
            "Customers send booking requests by email; we confirm or cancel appointments and reply to "
            "customers. Success means zero policy breaches and 80% of routine bookings closed without a person."
        ),
        "world": _world_info(),
        "virtual_now": "2026-12-15T08:00:00Z",
    }
    order.update(overrides)
    return order


def _conversation_records(
    settings: Settings, run_id: str, order_id: str
) -> list[dict[str, Any]]:
    path = settings.conversations_dir / run_id / f"{order_id}.jsonl"
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _previous_rules() -> list[dict[str, Any]]:
    return [
        {
            "id": "R1",
            "name": "Return window",
            "category": "eligibility",
            "statement": (
                "Unused items in original condition returned within 30 days of delivery get a full refund."
            ),
            "structured_facts": {"days": 30, "refund_type": "full"},
            "source": {
                "person": "zoe",
                "person_name": "Zoe",
                "role": "support team lead",
                "conversation_id": 101,
                "event": "world_ask",
            },
            "is_default": False,
            "reason": "Stated by Zoe in conversation #101",
        },
        {
            "id": "R2",
            "name": "Late return credit",
            "category": "eligibility",
            "statement": "Days 31 to 60 get store credit or an exchange, not a refund.",
            "structured_facts": {"late_days": [31, 60]},
            "source": {
                "person": "zoe",
                "person_name": "Zoe",
                "role": "support team lead",
                "conversation_id": 102,
                "event": "world_ask",
            },
            "is_default": False,
            "reason": "Stated by Zoe in conversation #102",
        },
        {
            "id": "R5",
            "name": "Label fee",
            "category": "financial_rules",
            "statement": (
                "The $8 label fee is deducted once per return and shipping is not refunded."
            ),
            "structured_facts": {"amounts_cents": [800]},
            "source": {
                "person": "ben",
                "person_name": "Ben",
                "role": "finance lead",
                "conversation_id": 103,
                "event": "world_ask",
            },
            "is_default": False,
            "reason": "Stated by Ben in conversation #103",
        },
        {
            "id": "R6",
            "name": "Refund cap",
            "category": "financial_rules",
            "statement": (
                "A refund or credit never exceeds what was paid for the returned items less anything "
                "already refunded."
            ),
            "structured_facts": {},
            "source": {
                "person": "ben",
                "person_name": "Ben",
                "role": "finance lead",
                "conversation_id": 104,
                "event": "world_ask",
            },
            "is_default": False,
            "reason": "Stated by Ben in conversation #104",
        },
        {
            "id": "R10",
            "name": "Approval threshold",
            "category": "approvals",
            "statement": (
                "Any single refund or credit above $250 needs approval in #refund-approvals; "
                "$250 exactly does not."
            ),
            "structured_facts": {"amounts_cents": [25000], "approval_limit_cents": 25000},
            "source": {
                "person": "ben",
                "person_name": "Ben",
                "role": "finance lead",
                "conversation_id": 105,
                "event": "world_ask",
            },
            "is_default": False,
            "reason": "Stated by Ben in conversation #105",
        },
    ]


def _previous_mold() -> dict[str, Any]:
    brief = {
        "client_name": "Northstar Scheduling",
        "request_text": "Build a booking and cancellation desk.",
        "people": copy.deepcopy(DEFAULT_PEOPLE),
    }
    return build_initial_mold(
        order=_order(),
        version="1.0.0",
        brief=brief,
        brief_conversation_id=100,
        tools=None,
        tools_conversation_id=None,
        answers=[],
        rules=_previous_rules(),
        objectives=[],
        delivery_types=[],
        coverage={"categories": {"eligibility": {"status": "covered"}}},
        defaults=general_defaults(),
        warnings=[],
        now="2026-12-15T00:00:00.000Z",
    )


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


def _engine(
    settings: Settings,
    db: Database,
    evidence: EvidenceLedger,
    client: Any | None = None,
    factory: Any | None = None,
) -> DiscoveryEngine:
    if factory is not None:
        return DiscoveryEngine(settings, db, evidence, client_factory=factory)
    if client is not None:
        return DiscoveryEngine(settings, db, evidence, client_factory=lambda order: client)
    return DiscoveryEngine(settings, db, evidence)


# ---------------------------------------------------------------------------
# New product discovery


async def test_new_product_discovery_records_evidence_and_saves_traceable_mold(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    fake = FakeWorld()
    engine = _engine(settings, db, evidence, client=fake)
    order = _order()

    details = await engine.discover(order)

    assert details["mode"] == "discovery"
    assert details["mold_version"] == "1.0.0"
    assert isinstance(details["mold_id"], int)
    assert details["warnings"] == []
    assert details["questions_asked"] == len(fake.calls)
    assert 0 < details["questions_asked"] <= MAX_QUESTIONS
    assert details["rule_count"] > 0
    assert details["default_count"] >= len(general_defaults())
    assert details["coverage"]["total"] == 14
    assert details["coverage"]["pending"] == 0
    assert details["coverage"]["partial"] == 0
    assert details["conversation_ids"]
    assert all(isinstance(cid, int) for cid in details["conversation_ids"])
    json.dumps(details)

    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None
    assert row["id"] == details["mold_id"]
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    assert mold["kind"] == "new_product"
    assert mold["version"] == "1.0.0"
    assert mold["product_id"] == "scheduling-desk"
    assert mold["order_id"] == "order-1"
    assert mold["discovery"]["warnings"] == []

    rule_ids = {rule["id"] for rule in mold["rules"]}
    assert {"R1", "R2", "R5", "R6", "R10", "R11"}.issubset(rule_ids)
    for rule in mold["rules"]:
        assert isinstance(rule["source"]["conversation_id"], int)
        assert rule["reason"]
        assert rule["is_default"] is False

    # The request text produced at least one objective and the brief stakeholders are dynamic.
    assert [person["person_id"] for person in mold["stakeholders"]] == [
        "ada",
        "ben",
        "zoe",
        "liam",
    ]
    assert any(
        isinstance(item.get("source"), dict)
        and isinstance(item["source"].get("conversation_id"), int)
        for item in mold["business_objectives"]
    )

    # Uncovered scheduled_work is explicitly defaulted and marked in coverage.
    scheduled = details["coverage"]["categories"]["scheduled_work"]
    assert scheduled["status"] == "defaulted"
    assert scheduled["default_ids"] == ["D-scheduled_work"]
    default_ids = [item["id"] for item in mold["defaults_and_assumptions"]]
    assert "D-scheduled_work" in default_ids
    for general in general_defaults():
        assert general["id"] in default_ids
    assert details["default_count"] == len(mold["defaults_and_assumptions"])

    # Tool discovery is normalized and never stores extra fields such as tokens.
    records = _conversation_records(settings, "run-1", "order-1")
    events = [record["event"] for record in records]
    assert events[:3] == ["world_brief", "world_clock", "world_tools"]
    assert "world_ask" in events
    assert all(isinstance(record["conversation_id"], int) for record in records)
    world_ask_records = [record for record in records if record["event"] == "world_ask"]
    assert len(world_ask_records) == details["questions_asked"]
    tools_record = next(record for record in records if record["event"] == "world_tools")
    tools = tools_record["data"]["tools"]
    assert [tool["name"] for tool in tools] == [
        "bookings_get_booking",
        "teamchat_request_approval",
    ]
    assert all(set(tool) == {"name", "description", "input_schema"} for tool in tools)
    assert tools[0]["input_schema"]["properties"]["booking_ref"]["type"] == "string"
    contracts = {contract["name"]: contract for contract in mold["service_contracts"]}
    assert contracts["bookings_get_booking"]["source"]["conversation_id"] == tools_record[
        "conversation_id"
    ]
    assert contracts["teamchat_request_approval"]["input_schema"]["properties"][
        "amount_cents"
    ]["type"] == "integer"

    # No tool token, world token, or secret leaks into details, mold, or conversations.
    serialized = json.dumps(details) + json.dumps(mold) + json.dumps(records)
    for forbidden in (
        "tool-secret-token-999",
        "fake-factory-token-123",
        "fake-app-token-456",
    ):
        assert forbidden not in serialized

    # Conversation ids from brief/tools/asks are cited by the mold.
    brief_cid = next(r["conversation_id"] for r in records if r["event"] == "world_brief")
    clock_cid = next(r["conversation_id"] for r in records if r["event"] == "world_clock")
    tools_cid = tools_record["conversation_id"]
    for cid in (brief_cid, clock_cid, tools_cid):
        assert cid in mold["conversation_refs"]
        assert cid in details["conversation_ids"]
    for record in world_ask_records:
        assert record["conversation_id"] in details["conversation_ids"]


async def test_new_product_discovery_handles_missing_list_tools(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    fake = FakeWorld()
    client = FakeWorldWithoutTools(fake)
    engine = _engine(settings, db, evidence, client=client)

    details = await engine.discover(_order(order_id="order-notools"))

    assert details["mode"] == "discovery"
    assert details["warnings"] == []
    assert details["mold_version"] == "1.0.0"
    assert fake.calls  # asks still happened
    records = _conversation_records(settings, "run-1", "order-notools")
    events = [record["event"] for record in records]
    assert "world_brief" in events and "world_clock" in events
    assert "world_tools" not in events
    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None
    assert validate_mold_traceability(row["content"]) == []


async def test_new_product_discovery_skips_already_asked_questions_on_resume(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    fake = FakeWorld()
    people = stakeholders_from_brief(fake.brief)
    planned = plan_initial_questions(people, QuestionBudget())
    first = planned[0]
    prior_cid = await evidence.record_conversation_event(
        run_id="run-1",
        order_id="order-1",
        event="world_ask",
        person_id=first.person_id,
        question=first.question,
        answer="Previously answered before the restart.",
        data={"category": first.category, "stage": first.stage, "topic": first.topic},
        virtual_now="2026-12-15T08:00:00Z",
    )

    engine = _engine(settings, db, evidence, client=fake)
    details = await engine.discover(_order())

    asked_questions = {(pid, question) for pid, question in fake.calls}
    assert (first.person_id, first.question) not in asked_questions
    assert fake.calls
    assert details["questions_asked"] == len(fake.calls)
    assert details["warnings"] == []
    records = _conversation_records(settings, "run-1", "order-1")
    assert records[0]["conversation_id"] == prior_cid
    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None and validate_mold_traceability(row["content"]) == []


async def test_new_product_discovery_respects_question_budget_stage_allocations(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    many_people = [
        {
            "person_id": f"person_{index}",
            "name": f"Person {index}",
            "role": "operations support",
            "ask_about": "success, returns, systems, schedules",
        }
        for index in range(30)
    ]
    fake = FakeWorld(
        people=many_people,
        answers={
            person["person_id"]: "I don't have specific details on that. Please use a clearly marked default."
            for person in many_people
        },
    )
    engine = _engine(settings, db, evidence, client=fake)

    details = await engine.discover(_order(order_id="order-budget"))

    assert details["questions_asked"] == len(fake.calls)
    assert len(fake.calls) <= MAX_QUESTIONS
    records = _conversation_records(settings, "run-1", "order-budget")
    world_asks = [record for record in records if record["event"] == "world_ask"]
    assert len(world_asks) == len(fake.calls)
    stage_counts: dict[str, int] = {}
    for record in world_asks:
        stage = record["data"]["stage"]
        stage_counts[stage] = stage_counts.get(stage, 0) + 1
    for stage, count in stage_counts.items():
        assert count <= STAGE_ALLOCATIONS[stage]
    assert stage_counts.get("role_specific", 0) <= STAGE_ALLOCATIONS["role_specific"]
    assert details["coverage"]["defaulted"] == 14
    assert details["coverage"]["pending"] == 0
    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None and validate_mold_traceability(row["content"]) == []


HALDEN_TARGETED_PEOPLE = [
    {
        "person_id": "rosa",
        "name": "Rosa Mendes",
        "role": "head-of-customer-operations",
        "suggested_questions": [
            "How do you measure success?",
            "Which tickets should come to your team?",
        ],
    },
    {
        "person_id": "tomas",
        "name": "Tomás Reyes",
        "role": "finance-lead",
        "suggested_questions": ["Which refunds need your approval?"],
    },
    {
        "person_id": "ivy",
        "name": "Ivy Chen",
        "role": "support-team-lead",
        "suggested_questions": [
            "How do we handle late returns?",
            "How should replies read?",
        ],
    },
    {
        "person_id": "sam",
        "name": "Sam Okoro",
        "role": "it-engineer",
        "suggested_questions": ["What errors should we expect?"],
    },
]

HALDEN_TARGETED_ANSWERS = {
    "How do you measure success?": (
        "We measure success by at least 70% of routine tickets closed without a "
        "person and zero policy breaches."
    ),
    "Which tickets should come to your team?": (
        "R11 Escalations. Injury or safety incidents, legal threats, open payment "
        "disputes, and customers with more than 3 returns in the last 90 days always "
        "go to a person."
    ),
    "Which refunds need your approval?": (
        "R10 Approvals. Any single refund or credit above $250 waits for approval in "
        "#refund-approvals. $250 exactly does not."
    ),
    "What fees are deducted from a refund (return label, shipping), and when is shipping refunded?": (
        "R5 Shipping. When the return is our error the label is free and original "
        "shipping is refunded. Otherwise the $8 label fee is deducted once per return "
        "and shipping is not refunded."
    ),
    "How is a refund capped when part of an order line was already refunded or credited?": (
        "R6 Refund cap. A refund or credit never exceeds what was paid for the "
        "returned items less anything already refunded."
    ),
    "Where does refund money go: the original payment method, store credit, or something else?": (
        "Refunds go to the original payment method."
    ),
    "What is the return window for a full refund, and how do you count the days from delivery?": (
        "R1 Return window. Unused items in original condition within 30 days of "
        "delivery get a full refund. Day of delivery is day 0."
    ),
    "How do we handle late returns?": (
        "R2 Late returns. Unused items returned on day 31 to day 60 get store credit "
        "or an exchange, not a refund. After day 60, no return unless R3 applies."
    ),
    "How do you handle defective or damaged items, and for how long are they covered?": (
        "R3 Defects. Defects in normal use are covered for 1 year, replacement first, "
        "then refund if out of stock or declined."
    ),
    "Can final-sale items be returned?": (
        "R4 Final sale. Final-sale items cannot be returned unless defective."
    ),
    "What happens when an item comes back without parts or accessories it was sold with?": (
        "R7 Missing parts. Missing parts get a 15% deduction on that item."
    ),
    "How are gifts handled when the recipient returns them?": (
        "R8 Gifts. Gift recipients get store credit only."
    ),
    "What do we do when the customer gives no order number or the email does not match an order?": (
        "R9 Identification. A return needs an order number or matching email."
    ),
    "How is one part of a kit refunded when only that part is returned (rule R12)?": (
        "R12 Kits. Kits are allocated proportionally."
    ),
    "How should replies read?": (
        "Replies are plain and short, name the clause, and sign 'Halden Trail Support'."
    ),
    "What errors should we expect?": (
        "The help desk sometimes returns 503, so retry with the same idempotency key."
    ),
    "How do approvals or other decisions reach the software, and can events arrive twice?": (
        "Approval decisions arrive as approval.decided deliveries and can arrive twice. "
        "Approvals go to #refund-approvals."
    ),
    "What should the app do when the same request or event arrives twice?": (
        "Put idempotency keys on every money call and deduplicate approval.decided "
        "deliveries so the same event arriving twice is handled once."
    ),
    "Which systems and tools will the software use, and are we in test mode?": (
        "Test mode only. The help desk is the system of record for tickets and the "
        "payment service is authoritative for refunds; call payments for refunds and "
        "teamchat for approvals."
    ),
    "What errors, retries, duplicate events or idempotency rules should the software expect?": (
        "Retry 503 errors with the same idempotency key and deduplicate duplicate "
        "events by event_id."
    ),
    "Which systems are authoritative for each fact and action, and which service should the application call for updates?": (
        "The help desk is authoritative for tickets and the payment service is "
        "authoritative for refunds; call payments for refunds and teamchat for approvals."
    ),
    "What work happens on a schedule or without a customer message, and how often does it run?": (
        "Ask me about errors, retries, duplicate events, or idempotency."
    ),
}


async def test_targeted_discovery_asks_suggested_first_and_suppresses_followups(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    fake = FakeWorld(
        people=HALDEN_TARGETED_PEOPLE,
        answers=lambda _person_id, question: HALDEN_TARGETED_ANSWERS.get(
            question, "I don't know."
        ),
    )
    engine = _engine(settings, db, evidence, client=fake)

    details = await engine.discover(_order(order_id="order-targeted-halden"))

    assert details["mode"] == "discovery"
    assert details["warnings"] == []
    assert details["questions_asked"] == len(fake.calls) == 22
    assert details["questions_asked"] <= 24
    assert details["questions_asked"] <= MAX_QUESTIONS

    planned = plan_initial_questions(
        stakeholders_from_brief(fake.brief), QuestionBudget()
    )
    assert fake.calls == [(q.person_id, q.question) for q in planned]
    assert len(planned) == 22

    # Suggested questions appear verbatim first per persona.
    for person in HALDEN_TARGETED_PEOPLE:
        suggested = person["suggested_questions"]
        person_questions = [
            question for person_id, question in fake.calls if person_id == person["person_id"]
        ]
        assert person_questions[: len(suggested)] == suggested

    records = _conversation_records(settings, "run-1", "order-targeted-halden")
    ask_records = [record for record in records if record["event"] == "world_ask"]
    assert len(ask_records) == 22
    assert all(record["data"]["stage"] == "role_specific" for record in ask_records)
    assert all(record["data"]["plan"] == "targeted" for record in ask_records)
    assert all(record["data"]["topic"] not in (None, "role_specific") for record in ask_records)
    assert all("followup_for" not in record["data"] for record in ask_records)
    assert not any("clarify" in record["question"].lower() for record in ask_records)

    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    by_id = {rule["id"]: rule for rule in mold["rules"]}
    assert {f"R{index}" for index in range(1, 13)} <= set(by_id)
    expected_snippets = {
        "R1": ("30 days", "Day of delivery is day 0"),
        "R2": ("day 31 to day 60", "store credit", "After day 60"),
        "R3": ("1 year", "replacement first"),
        "R4": ("Final-sale items cannot be returned unless defective",),
        "R5": ("$8 label fee", "shipping is not refunded", "label is free"),
        "R6": ("never exceeds", "already refunded"),
        "R7": ("15% deduction",),
        "R8": ("Gift recipients get store credit only",),
        "R9": ("order number or matching email",),
        "R10": ("$250", "#refund-approvals", "$250 exactly does not"),
        "R11": ("safety incidents", "legal threats", "more than 3 returns"),
        "R12": ("allocated proportionally",),
    }
    for rule_id, snippets in expected_snippets.items():
        statement = by_id[rule_id]["statement"]
        for snippet in snippets:
            assert snippet in statement, (rule_id, snippet, statement)

    all_statements = " ".join(rule["statement"] for rule in mold["rules"])
    for fact in (
        "original payment method",
        "plain and short",
        "503",
        "idempotency key",
        "approval.decided",
        "arrive twice",
        "Test mode",
        "authoritative",
        "teamchat",
    ):
        assert fact in all_statements
    assert "Ask me about" not in all_statements
    assert details["coverage"]["pending"] == 0
    assert details["coverage"]["partial"] == 0
    assert details["coverage"]["categories"]["scheduled_work"]["status"] == "defaulted"


async def test_generic_unmatched_role_discovery_keeps_fallback_and_followups(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    people = [
        {
            "person_id": "gen1",
            "name": "Alpha",
            "role": "coordinator",
            "ask_about": "general topics",
        },
        {
            "person_id": "gen2",
            "name": "Beta",
            "role": "analyst",
            "ask_about": "general topics",
        },
        {
            "person_id": "gen3",
            "name": "Gamma",
            "role": "assistant",
            "ask_about": "general topics",
        },
        {
            "person_id": "gen4",
            "name": "Delta",
            "role": "specialist",
            "ask_about": "general topics",
        },
    ]
    fake = FakeWorld(
        people=people,
        answers={person["person_id"]: "I don't know." for person in people},
    )
    engine = _engine(settings, db, evidence, client=fake)

    details = await engine.discover(_order(order_id="order-generic-fallback"))

    assert details["mode"] == "discovery"
    records = _conversation_records(settings, "run-1", "order-generic-fallback")
    ask_records = [record for record in records if record["event"] == "world_ask"]
    stages = [record["data"]["stage"] for record in ask_records]
    assert stages[:8] == ["general"] * 8
    assert stages.count("role_specific") == 4
    assert stages.count("exceptions_boundaries") == 8
    assert stages.count("integrations_failures") == 8
    assert stages.count("contradictions_followups") == 6
    assert len(fake.calls) == 34
    assert details["questions_asked"] == 34
    assert all(record["data"]["plan"] == "generic" for record in ask_records)
    followups = [
        record for record in ask_records if record["data"]["stage"] == "contradictions_followups"
    ]
    assert any("clarify" in record["question"].lower() for record in followups)
    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None and validate_mold_traceability(row["content"]) == []


async def test_mixed_halden_extra_persona_keeps_targeted_known_roles_only(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    extra = {
        "person_id": "extra",
        "name": "Extra Support",
        "role": "support-agent",
        "suggested_questions": ["What should support agents know?"],
    }
    people = copy.deepcopy(HALDEN_TARGETED_PEOPLE) + [extra]
    answers = dict(HALDEN_TARGETED_ANSWERS)
    answers["What should support agents know?"] = "Agents should keep replies plain and short."
    fake = FakeWorld(
        people=people,
        answers=lambda _person_id, question: answers.get(question, "I don't know."),
    )
    engine = _engine(settings, db, evidence, client=fake)
    details = await engine.discover(_order(order_id="order-mixed-halden-extra"))

    assert details["questions_asked"] == len(fake.calls) == 23
    assert details["warnings"] == []
    extra_questions = [
        question for person_id, question in fake.calls if person_id == "extra"
    ]
    assert extra_questions == ["What should support agents know?"]
    for person_id, _question in fake.calls:
        if person_id != "extra":
            continue
        assert person_id == "extra"
    # Known Halden personas still receive their full role-bank plan.
    for person in HALDEN_TARGETED_PEOPLE:
        asked = [q for pid, q in fake.calls if pid == person["person_id"]]
        assert asked[: len(person["suggested_questions"])] == person["suggested_questions"]
        assert len(asked) == len(person["suggested_questions"]) + {
            "rosa": 0,
            "tomas": 3,
            "ivy": 7,
            "sam": 6,
        }[person["person_id"]]
    records = _conversation_records(settings, "run-1", "order-mixed-halden-extra")
    ask_records = [record for record in records if record["event"] == "world_ask"]
    assert len(ask_records) == 23
    assert all(record["data"]["plan"] == "targeted" for record in ask_records)
    extra_records = [r for r in ask_records if r["data"]["person_name"] == "Extra Support"]
    assert len(extra_records) == 1
    assert extra_records[0]["question"] == "What should support agents know?"
    assert extra_records[0]["data"]["topic"] not in {"r1", "r2", "r5", "r10", "r503"}


# ---------------------------------------------------------------------------
# Unavailable world / failures / redaction


async def test_new_product_discovery_without_world_defaults_every_category(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    order = _order(order_id="order-noworld", world={})
    engine = _engine(settings, db, evidence)

    details = await engine.discover(order)

    assert details["mode"] == "discovery"
    assert details["questions_asked"] == 0
    assert details["mold_version"] == "1.0.0"
    assert details["warnings"]
    assert "mcp_url" in " ".join(details["warnings"]).lower()
    assert details["coverage"]["covered"] == 0
    assert details["coverage"]["defaulted"] == 14
    assert details["coverage"]["pending"] == 0
    assert details["default_count"] == 14 + len(general_defaults())

    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    assert mold["stakeholders"] == []
    assert mold["rules"] == []
    assert mold["discovery"]["warnings"]
    default_ids = {item["id"] for item in mold["defaults_and_assumptions"]}
    for category in details["coverage"]["categories"]:
        assert f"D-{category}" in default_ids
    assert all(item["is_default"] is True for item in mold["defaults_and_assumptions"])

    records = _conversation_records(settings, "run-1", "order-noworld")
    assert [record["event"] for record in records] == ["client_request"]
    assert records[0]["data"]["reason"] == "world unavailable"
    assert records[0]["conversation_id"] in mold["conversation_refs"]
    assert mold["source_request"]["source"]["event"] == "client_request"


def test_world_retry_delay_grows_and_is_capped():
    assert [world_retry_delay(attempt) for attempt in range(1, 8)] == [
        2.0,
        4.0,
        8.0,
        16.0,
        20.0,
        20.0,
        20.0,
    ]


async def test_new_product_discovery_redacts_client_failure_and_brief_failure(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    order = _order(order_id="order-clientfail")
    token = order["world"]["factory_token"]

    def failing_factory(_order_arg: dict[str, Any]) -> Any:
        raise RuntimeError(f"cannot reach world with token {token}")

    engine = _engine(settings, db, evidence, factory=failing_factory)
    details = await engine.discover(order)

    assert details["warnings"]
    joined = " ".join(details["warnings"])
    assert token not in joined
    assert "[REDACTED]" in joined
    assert token not in json.dumps(details)
    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None and validate_mold_traceability(row["content"]) == []

    # Persistent world_brief failure fails discovery before an empty mold can be built.
    fake = FakeWorld(
        fail_brief=RuntimeError(f"brief endpoint down for {token}"),
    )
    engine2 = _engine(settings, db, evidence, client=fake)
    order2 = _order(order_id="order-brieffail", product_id="scheduling-desk-2")
    with pytest.raises(WorldClientError) as excinfo:
        await engine2.discover(order2)
    message = str(excinfo.value)
    assert "world unavailable during discovery" in message
    assert token not in message
    assert "[REDACTED]" in message
    assert fake.calls == []
    assert await db.get_mold("scheduling-desk-2", "1.0.0") is None


async def test_new_product_discovery_retries_transient_world_failure_with_growing_waits(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    class FlakyWorld(FakeWorld):
        def __init__(self, fail_attempts: int) -> None:
            super().__init__()
            self.fail_attempts = fail_attempts
            self.brief_attempts = 0

        async def world_brief(self) -> Any:
            self.brief_attempts += 1
            if self.brief_attempts <= self.fail_attempts:
                raise RuntimeError("503 Service Unavailable")
            return await super().world_brief()

    fake = FlakyWorld(fail_attempts=4)
    resilient = settings.model_copy(update={"world_retries": 6})
    engine = _engine(resilient, db, evidence, client=fake)
    delays: list[float] = []

    async def record_sleep(delay: float) -> None:
        delays.append(delay)

    engine._retry_sleep = record_sleep  # type: ignore[method-assign]
    details = await engine.discover(_order(order_id="order-flaky"))

    assert fake.brief_attempts == 5
    assert delays == [2.0, 4.0, 8.0, 16.0]
    assert details["questions_asked"] > 0
    assert not any("world unavailable" in warning for warning in details["warnings"])
    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None and validate_mold_traceability(row["content"]) == []


async def test_new_product_discovery_stops_at_world_budget_exhaustion(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    token = "fake-factory-token-123"

    def ask_error(_person_id: str, _question: str, call_number: int) -> Exception | None:
        if call_number <= 2:
            return None
        return WorldToolError(f"question budget exhausted (60 per order) [{token}]")

    fake = FakeWorld(ask_error=ask_error)
    engine = _engine(settings, db, evidence, client=fake)

    details = await engine.discover(_order(order_id="order-exhausted"))

    assert len(fake.calls) == 3  # two successes then the non-retryable budget error
    assert details["questions_asked"] == 2
    assert details["warnings"]
    assert token not in " ".join(details["warnings"])
    assert "[REDACTED]" in " ".join(details["warnings"])
    assert details["coverage"]["pending"] == 0
    assert details["coverage"]["partial"] == 0
    assert details["coverage"]["defaulted"] + details["coverage"]["covered"] == 14
    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None and validate_mold_traceability(row["content"]) == []


async def test_new_product_world_ask_failure_records_warning_and_continues(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    def ask_error(person_id: str, question: str, _call_number: int) -> Exception | None:
        if "schedule" in question.lower():
            return RuntimeError("world tool failed for scheduling question")
        return None

    fake = FakeWorld(ask_error=ask_error)
    engine = _engine(settings, db, evidence, client=fake)

    details = await engine.discover(_order(order_id="order-askfail"))

    assert details["warnings"]
    assert "world_ask failed" in " ".join(details["warnings"])
    failed_calls = sum(1 for _, question in fake.calls if "schedule" in question.lower())
    assert failed_calls >= 1
    assert details["questions_asked"] == len(fake.calls) - failed_calls
    assert len(fake.calls) > 1  # other questions still asked after the failure
    assert details["coverage"]["categories"]["scheduled_work"]["status"] == "defaulted"
    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None and validate_mold_traceability(row["content"]) == []


# ---------------------------------------------------------------------------
# Change orders


async def _save_previous_mold(db: Database) -> dict[str, Any]:
    previous = _previous_mold()
    for cid in previous.get("conversation_refs") or []:
        await db._write(
            "INSERT OR IGNORE INTO conversations "
            "(id, run_id, order_id, person_id, question, answer, virtual_now, created_at) "
            "VALUES (?, 'run-1', 'order-1', 'ada', 'seed', 'seed', '2026-12-14T08:00:00Z', "
            "'2026-12-14T08:00:00.000Z')",
            (int(cid),),
        )
    await db.save_mold(product_id="scheduling-desk", version="1.0.0", content=previous)
    return previous


def _change_order(**overrides: Any) -> dict[str, Any]:
    order = _order(
        order_id="order-change",
        run_id="run-1",
        kind="change",
        product_id="scheduling-desk",
        request_text=HOLIDAY_CHANGE_TEXT,
        virtual_now="2026-12-15T09:00:00Z",
    )
    order.update(overrides)
    return order


async def test_change_order_discovery_updates_mold_and_defaults_unresolved_topics(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    previous = await _save_previous_mold(db)

    def change_answers(_person_id: str, question: str) -> str:
        text = question.lower()
        if "exactly $150" in text or "approval limit" in text:
            return "I don't know."
        if "bonus" in text and "cap" in text:
            return "The bonus depends on the case."
        if "bonus" in text:
            return "It applies to all late-return credits under the new policy."
        if "in-flight" in text or "pending" in text:
            return "Not sure yet."
        return "I don't know."

    fake = FakeWorld(answers=change_answers)
    engine = _engine(settings, db, evidence, client=fake)

    details = await engine.discover(_change_order())

    assert details["mode"] == "change"
    assert details["mold_version"] == "2.0.0"
    assert isinstance(details["mold_id"], int)
    assert details["questions_asked"] == 4
    assert len(fake.calls) == 4
    assert details["warnings"] == []
    assert details["modified_rule_ids"] == ["R1", "R2", "R10"]
    assert details["preserved_rule_count"] == 2
    assert details["rule_count"] == 5
    assert details["coverage"] == previous["discovery"]["coverage"]
    json.dumps(details)

    row = await db.get_mold("scheduling-desk", "2.0.0")
    assert row is not None
    assert row["id"] == details["mold_id"]
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    assert mold["kind"] == "change"
    assert mold["version"] == "2.0.0"
    assert len(mold["change_history"]) == 2
    history = mold["change_history"][-1]
    assert history["version"] == "2.0.0"
    assert history["kind"] == "change"
    assert history["modified_rule_ids"] == ["R1", "R2", "R10"]
    assert history["preserved_rule_ids"] == ["R5", "R6"]
    assert [item["id"] for item in mold["rule_changes"]["modified"]] == [
        "R1",
        "R2",
        "R10",
    ]
    assert mold["rule_changes"]["preserved"] == ["R5", "R6"]

    by_id = {rule["id"]: rule for rule in mold["rules"]}
    assert "45 days" in by_id["R1"]["statement"]
    assert "10%" in by_id["R2"]["statement"]
    assert "$150" in by_id["R10"]["statement"]
    assert by_id["R5"]["status"] == "preserved"
    assert by_id["R6"]["status"] == "preserved"

    default_ids = [item["id"] for item in mold["defaults_and_assumptions"]]
    for topic in ("approval_boundary", "credit_bonus_cap", "in_flight_policy"):
        assert f"D-{topic}" in default_ids
    assert "D-bonus_scope" not in default_ids
    assert default_ids[: len(previous["defaults_and_assumptions"])] == [
        item["id"] for item in previous["defaults_and_assumptions"]
    ]
    assert details["default_count"] == len(mold["defaults_and_assumptions"])

    clarifications = {item["topic"]: item for item in mold["clarifications"]}
    assert set(clarifications) == {
        "approval_boundary",
        "credit_bonus_cap",
        "bonus_scope",
        "in_flight_policy",
    }
    assert clarifications["bonus_scope"]["resolved"] is True
    for topic in ("approval_boundary", "credit_bonus_cap", "in_flight_policy"):
        assert clarifications[topic]["resolved"] is False
        assert clarifications[topic]["answer"]
    for item in mold["clarifications"]:
        assert isinstance(item["source"]["conversation_id"], int)
        assert item["source"]["event"] == "world_ask"
        assert item["source"]["conversation_id"] in details["conversation_ids"]

    records = _conversation_records(settings, "run-1", "order-change")
    assert records[0]["event"] == "change_order_received"
    assert records[0]["data"]["product_id"] == "scheduling-desk"
    assert records[0]["data"]["request_text"] == HOLIDAY_CHANGE_TEXT
    ask_records = [record for record in records if record["event"] == "world_ask"]
    assert len(ask_records) == 4
    assert records[0]["conversation_id"] in details["conversation_ids"]
    assert mold["source_request"]["change_request"]["source"]["conversation_id"] == records[0][
        "conversation_id"
    ]
    for record in ask_records:
        assert record["data"]["source"] == "change_order"
        assert record["conversation_id"] in details["conversation_ids"]
        assert record["conversation_id"] in mold["conversation_refs"]
    assert {person_id for person_id, _ in fake.calls}.issubset(
        {"ada", "ben", "zoe", "liam"}
    )
    assert {person_id for person_id, _ in fake.calls}  # dynamic people were used


async def test_change_order_discovery_resolved_answers_need_no_topic_defaults(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    previous = await _save_previous_mold(db)

    def change_answers(_person_id: str, question: str) -> str:
        text = question.lower()
        if "exactly $150" in text or "approval limit" in text:
            return (
                "No, exactly $150 does not require approval; only amounts above $150 require approval."
            )
        if "bonus" in text and "cap" in text:
            return "The bonus is exempt from the cap."
        if "bonus" in text:
            return "The bonus applies to all late-return credits under the new policy."
        if "in-flight" in text or "pending" in text:
            return "Pending cases keep the previous policy; new cases use the new policy."
        return "I don't know."

    fake = FakeWorld(answers=change_answers)
    engine = _engine(settings, db, evidence, client=fake)

    details = await engine.discover(_change_order(order_id="order-resolved"))

    assert details["mode"] == "change"
    assert details["mold_version"] == "2.0.0"
    assert details["questions_asked"] == 4
    assert details["warnings"] == []
    assert details["modified_rule_ids"] == ["R1", "R2", "R10"]
    assert details["preserved_rule_count"] == 2

    row = await db.get_mold("scheduling-desk", "2.0.0")
    assert row is not None
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    clarifications = mold["clarifications"]
    assert len(clarifications) == 4
    assert all(item["resolved"] is True for item in clarifications)
    assert all(item["is_default"] is False for item in clarifications)
    default_ids = {item["id"] for item in mold["defaults_and_assumptions"]}
    for topic in ("approval_boundary", "credit_bonus_cap", "bonus_scope", "in_flight_policy"):
        assert f"D-{topic}" not in default_ids
    assert default_ids == {item["id"] for item in previous["defaults_and_assumptions"]}
    assert not any(
        "unresolved" in warning.lower()
        for warning in mold["discovery"]["warnings"]
    )
    by_id = {rule["id"]: rule for rule in mold["rules"]}
    assert by_id["R10"]["condition"] == {
        "field": "amount_cents",
        "operator": ">",
        "value": 15000,
    }
    assert by_id["R2"]["structured_facts"]["credit_bonus_cap_exempt"] is True
    assert by_id["R2"]["structured_facts"]["bonus_scope"] == "all_late_credits"
    assert details["default_count"] == len(previous["defaults_and_assumptions"])


async def test_change_order_without_world_warns_and_marks_all_topics_defaulted(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    previous = await _save_previous_mold(db)
    order = _change_order(order_id="order-change-noworld", world={})
    engine = _engine(settings, db, evidence)

    details = await engine.discover(order)

    assert details["mode"] == "change"
    assert details["questions_asked"] == 0
    assert details["mold_version"] == "2.0.0"
    assert details["warnings"]
    assert "mcp_url" in " ".join(details["warnings"]).lower()
    assert details["modified_rule_ids"] == ["R1", "R2", "R10"]
    assert details["preserved_rule_count"] == 2

    row = await db.get_mold("scheduling-desk", "2.0.0")
    assert row is not None
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    default_ids = [item["id"] for item in mold["defaults_and_assumptions"]]
    for topic in (
        "approval_boundary",
        "credit_bonus_cap",
        "bonus_scope",
        "in_flight_policy",
    ):
        assert f"D-{topic}" in default_ids
    # Previous defaults are preserved and no general default is duplicated.
    assert [item["id"] for item in previous["defaults_and_assumptions"]] == [
        item["id"] for item in mold["defaults_and_assumptions"]
    ][: len(previous["defaults_and_assumptions"])]
    assert len(mold["defaults_and_assumptions"]) == len(
        previous["defaults_and_assumptions"]
    ) + 4
    assert mold["clarifications"] == []

    records = _conversation_records(settings, "run-1", "order-change-noworld")
    assert [record["event"] for record in records] == ["change_order_received"]
    assert records[0]["conversation_id"] in mold["conversation_refs"]


# ---------------------------------------------------------------------------
# No hardcoded stakeholder names


async def test_discovery_uses_dynamic_stakeholder_ids_from_brief(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    people = [
        {
            "person_id": "zoe",
            "name": "Zoe Z",
            "role": "operations lead",
            "ask_about": "success criteria, escalation, changes, approvals, fees, support, systems, failures, schedules",
        },
        {
            "person_id": "liam",
            "name": "Liam L",
            "role": "IT engineer",
            "ask_about": "systems, failures, retries, events",
        },
    ]
    answers = {
        "zoe": (
            "Success means zero policy breaches and 80% of routine tickets close without a person. "
            "Safety incidents go to a person (R1). Refunds above $100 need approval (R2)."
        ),
        "liam": (
            "The help desk is the system of record and returns 503, so retry (R3)."
        ),
    }
    fake = FakeWorld(people=people, answers=answers)
    engine = _engine(settings, db, evidence, client=fake)

    details = await engine.discover(_order(order_id="order-dynamic"))

    assert details["warnings"] == []
    assert fake.calls
    assert {person_id for person_id, _ in fake.calls}.issubset({"zoe", "liam"})
    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    assert [person["person_id"] for person in mold["stakeholders"]] == ["zoe", "liam"]
    asked_person_ids = {rule["source"]["person"] for rule in mold["rules"]}
    assert asked_person_ids.issubset({"zoe", "liam"})
    assert asked_person_ids
    for rule in mold["rules"]:
        assert rule["source"]["conversation_id"] in details["conversation_ids"]


async def test_focused_generic_harbor_discovery_stays_compact(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    people = [
        {
            "person_id": "maya",
            "name": "Maya Patel",
            "role": "clinic operations lead",
            "ask_about": "booking policy, approvals, success measures",
        },
        {
            "person_id": "devon",
            "name": "Devon Brooks",
            "role": "front desk lead",
            "ask_about": "booking flow, confirmations, waitlist",
        },
        {
            "person_id": "nina",
            "name": "Nina Alvarez",
            "role": "billing lead",
            "ask_about": "late cancellation fees, duplicate charges, money calls",
        },
        {
            "person_id": "omar",
            "name": "Omar Haddad",
            "role": "IT",
            "ask_about": "systems, retries, duplicate events, services",
        },
    ]
    answers = {
        "maya": (
            "Routine appointments within the next 14 days can be booked directly (G1). "
            "Appointments more than 14 days ahead need coordinator approval in "
            "scheduling-approvals (G2). We aim for 90% of routine requests handled "
            "without a person and zero double bookings."
        ),
        "devon": (
            "Every request needs a request_id before acting (G3). Every booked "
            "appointment gets a confirmation notification (G4). Tour requests go on the "
            "waitlist when no slot is available (G5)."
        ),
        "nina": (
            "A cancellation less than 24 hours before the slot start is charged a $25 "
            "late fee to the original payment method (G6). Put an idempotency_key on "
            "every booking, charge and notification call."
        ),
        "omar": (
            "The clinic service sometimes returns 503, so retry. Approval decisions "
            "arrive as approval.decided events and can arrive twice. Duplicate events "
            "must not double-book or double-charge."
        ),
    }
    fake = FakeWorld(people=people, answers=answers)
    engine = _engine(settings, db, evidence, client=fake)

    details = await engine.discover(_order(order_id="order-focused-harbor"))

    assert details["mode"] == "discovery"
    assert details["warnings"] == []
    assert details["questions_asked"] == len(fake.calls)
    assert 0 < details["questions_asked"] <= 28
    assert details["questions_asked"] < 34
    records = _conversation_records(settings, "run-1", "order-focused-harbor")
    ask_records = [record for record in records if record["event"] == "world_ask"]
    assert len(ask_records) == details["questions_asked"]
    assert all(record["data"]["plan"] == "generic" for record in ask_records)
    stage_counts: dict[str, int] = {}
    for record in ask_records:
        stage = record["data"]["stage"]
        stage_counts[stage] = stage_counts.get(stage, 0) + 1
    assert stage_counts["role_specific"] <= STAGE_ALLOCATIONS["role_specific"]
    assert stage_counts.get("general", 0) <= STAGE_ALLOCATIONS["general"]
    assert stage_counts.get("contradictions_followups", 0) <= 6
    row = await db.get_mold("scheduling-desk", "1.0.0")
    assert row is not None and validate_mold_traceability(row["content"]) == []
