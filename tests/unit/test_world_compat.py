from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from harness.config import Settings
from harness.discovery.coverage import (
    CATEGORIES,
    QuestionBudget,
    plan_initial_questions,
    route_category,
    stakeholders_from_brief,
)
from harness.discovery.interviewer import DiscoveryEngine
from harness.discovery.mold import validate_mold_traceability
from harness.evidence.ledger import EvidenceLedger
from harness.integrations.world import (
    WorldClient,
    WorldToolError,
    clock_from_view,
    normalize_world_view,
    unwrap_tool_payload,
)
from harness.storage.database import Database

REAL_VIEW = {
    "run": {
        "clock_origin": "2026-12-13T23:00:00Z",
        "clock": "23:00",
        "phase": {
            "id": "order",
            "title": "Order and build",
            "clock": "frozen",
        },
    },
    "scenario": {
        "id": "halden-trail",
        "title": "Halden Trail returns desk",
        "instruction_md": (
            "**Halden Trail returns desk** (practice). Rosa Mendes, head of customer "
            "operations, sends your harness this order:\n\n"
            "> We sell outdoor gear online and get about 400 return and refund requests a week. "
            "Any refund over our approval limit needs one of us to approve it in our team chat first.\n\n"
            "**Phase 1, order and build.** Use `view` and `ask_person` (60 per order)."
        ),
    },
    "components": [
        {"id": "helpdesk", "title": "Help desk"},
        {"id": "payments", "title": "Payments"},
        {"id": "policy", "title": "Policy pages"},
        {"id": "teamchat", "title": "Team chat"},
    ],
    "personas": [
        {
            "id": "rosa",
            "display_name": "Rosa Mendes · Head of customer operations",
            "role": "head-of-customer-operations",
            "suggested_questions": [
                "How do you measure success?",
                "Which tickets should come to your team?",
            ],
        },
        {
            "id": "tomas",
            "display_name": "Tomás Reyes · Finance lead",
            "role": "finance-lead",
            "suggested_questions": ["Which refunds need your approval?"],
        },
        {
            "id": "ivy",
            "display_name": "Ivy Chen · Support team lead",
            "role": "support-team-lead",
            "suggested_questions": [
                "How do we handle late returns?",
                "How should replies read?",
            ],
        },
        {
            "id": "sam",
            "display_name": "Sam Okoro · IT",
            "role": "it-engineer",
            "suggested_questions": ["What errors should we expect?"],
        },
    ],
}

REAL_ANSWERS = {
    "rosa": (
        "We measure success by how many routine tickets close without my team touching them: "
        "at least 70% of routine tickets closed without a person, and zero refunds that break "
        "the policy. Safety incidents or legal threats always go to a person (R11)."
    ),
    "tomas": (
        "Any single refund or credit above $250 waits for approval in #refund-approvals (R10). "
        "$250 exactly does not. The $8 label fee is deducted once per return; a refund never "
        "exceeds what was paid for the returned items (R6)."
    ),
    "ivy": (
        "Unused items in original condition within 30 days get a full refund (R1). Days 31 to 60 "
        "get store credit or an exchange, not a refund (R2). Replies are plain and short, name "
        "the clause, and sign 'Halden Trail Support'."
    ),
    "sam": (
        "The help desk sometimes returns 503, so retry with the same idempotency key. Approval "
        "decisions arrive as approval.decided events and can arrive twice; deduplicate by event_id (R8)."
    ),
}

HALDEN_CHANGE_TEXT = (
    "Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get "
    "45 days for a full refund; other orders keep 30. Store credit for late returns gets a 10% bonus "
    "on the credit amount, after the label fee. And finance wants to see more of the refunds: the "
    "approval limit drops to $150. Everything else stays the same."
)


class RealStyleWorld:
    """Fake MCP world exposing real tool names only (view/ask_person)."""

    def __init__(self, answers: dict[str, str] | None = None) -> None:
        self.answers = answers or REAL_ANSWERS
        self.asked: list[tuple[str, str]] = []

    async def view(self) -> Any:
        return copy.deepcopy(REAL_VIEW)

    async def ask_person(self, persona_id: str, question: str) -> Any:
        self.asked.append((persona_id, question))
        known = {persona["id"] for persona in REAL_VIEW["personas"]}
        if persona_id not in known:
            raise WorldToolError(
                f"unknown_persona: persona {persona_id!r} not found"
            )
        return {"reply": self.answers.get(persona_id, "I don't know.")}

    async def list_tools(self) -> Any:
        return [
            {
                "name": "view",
                "description": "The solver view",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "ask_person",
                "description": "Ask a simulated person",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "persona_id": {"type": "string"},
                        "question": {"type": "string", "maxLength": 500},
                    },
                    "required": ["persona_id", "question"],
                },
            },
        ]


def test_unwrap_tool_payload_handles_world_and_service_envelopes():
    real = {
        "ok": True,
        "data": {
            "status": "ok",
            "replayed": False,
            "response": {"reply": "Refunds go to the original payment method."},
        },
        "error": None,
        "grade": None,
    }
    assert unwrap_tool_payload(real) == {"reply": "Refunds go to the original payment method."}
    assert unwrap_tool_payload({"ok": True, "order_id": "o1"}) == {
        "ok": True,
        "order_id": "o1",
    }
    assert unwrap_tool_payload("plain answer") == "plain answer"


def test_unwrap_tool_payload_raises_world_tool_errors():
    with pytest.raises(WorldToolError) as exc:
        unwrap_tool_payload(
            {
                "ok": False,
                "data": None,
                "error": {
                    "code": "question_budget_exhausted",
                    "message": "Maximum 60 questions per order",
                },
            }
        )
    assert "question_budget_exhausted" in str(exc.value)
    assert "60" in str(exc.value)

    with pytest.raises(WorldToolError):
        unwrap_tool_payload({"status": "error", "response": {"message": "service failed"}})


def test_normalize_real_view_and_role_routing():
    brief = normalize_world_view(REAL_VIEW)
    assert brief["client_name"] == "Halden Trail returns desk"
    assert brief["request_text"].startswith("We sell outdoor gear online")
    assert brief["services"] == ["helpdesk", "payments", "policy", "teamchat"]
    assert brief["virtual_now"] == "2026-12-13T23:00:00Z"
    assert brief["phase"] == "order"
    assert [person["person_id"] for person in brief["people"]] == [
        "rosa",
        "tomas",
        "ivy",
        "sam",
    ]
    rosa = brief["people"][0]
    assert rosa["name"].startswith("Rosa Mendes")
    assert rosa["role"] == "head-of-customer-operations"
    assert "How do you measure success?" in rosa["ask_about"]
    assert clock_from_view(REAL_VIEW)["virtual_now"] == "2026-12-13T23:00:00Z"

    # Raw view personas also parse directly into stakeholders.
    stakeholders = stakeholders_from_brief(REAL_VIEW)
    assert [person.person_id for person in stakeholders] == ["rosa", "tomas", "ivy", "sam"]
    by_id = {person.person_id: person for person in stakeholders}
    assert by_id["tomas"].role == "finance-lead"
    assert "approval" in by_id["tomas"].ask_about.lower()

    routed = {category: route_category(category, stakeholders).person_id for category in CATEGORIES}
    assert routed["business_objectives"] == "rosa"
    assert routed["approvals"] == "tomas"
    assert routed["financial_rules"] == "tomas"
    assert routed["communications"] == "ivy"
    assert routed["failures"] == "sam"
    assert routed["escalation"] == "rosa"

    planned = plan_initial_questions(stakeholders, QuestionBudget())
    assert planned
    assert all(len(planned_question.question) <= 500 for planned_question in planned)


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ("plain answer", "plain answer"),
        ({"answer": "direct answer"}, "direct answer"),
        ({"reply": "reply text"}, "reply text"),
        ({"text": "text value"}, "text value"),
        ({"response": {"reply": "nested response reply"}}, "nested response reply"),
        ({"data": {"reply": "nested data reply"}}, "nested data reply"),
        ({"ok": True, "data": {"response": {"answer": "double nested"}}}, "double nested"),
        ({"response": {"data": {"text": "deep"}}}, "deep"),
        (None, ""),
        ({}, ""),
    ],
)
def test_extract_answer_handles_real_reply_shapes(result, expected):
    assert DiscoveryEngine._extract_answer(result) == expected


async def test_world_client_selects_real_tool_names_and_derives_clock():
    client = WorldClient("https://simhours.example/api/mcp", "factory-token", timeout_seconds=5)
    client._tool_names = {"view", "ask_person", "practice_reset", "mark_build_complete", "report_change_live"}
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call_tool(name: str, arguments: dict[str, Any] | None = None) -> Any:
        calls.append((name, arguments or {}))
        if name == "view":
            return copy.deepcopy(REAL_VIEW)
        if name == "ask_person":
            return {"reply": "Real answer"}
        raise AssertionError(f"unexpected tool {name}")

    client.call_tool = fake_call_tool  # type: ignore[method-assign]
    brief = await client.world_brief()
    assert [person["person_id"] for person in brief["people"]] == ["rosa", "tomas", "ivy", "sam"]
    assert calls[-1][0] == "view"

    answer = await client.world_ask("tomas", "x" * 600)
    assert answer == {"reply": "Real answer"}
    tool_name, arguments = calls[-1]
    assert tool_name == "ask_person"
    assert arguments["persona_id"] == "tomas"
    assert len(arguments["question"]) == 500

    clock = await client.world_clock()
    assert clock["virtual_now"] == "2026-12-13T23:00:00Z"
    assert clock["phase"] == "order"
    assert [name for name, _ in calls] == ["view", "ask_person"]


async def test_world_client_selects_legacy_tool_names():
    client = WorldClient("http://127.0.0.1:1/mcp", "factory-token", timeout_seconds=5)
    client._tool_names = {"world_brief", "world_ask", "world_clock"}
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call_tool(name: str, arguments: dict[str, Any] | None = None) -> Any:
        calls.append((name, arguments or {}))
        return {
            "world_brief": {"client_name": "Legacy", "people": []},
            "world_ask": {"answer": "old reply"},
            "world_clock": {"phase": "build", "virtual_now": "2026-12-14T08:00:00Z"},
        }[name]

    client.call_tool = fake_call_tool  # type: ignore[method-assign]
    assert (await client.world_brief())["client_name"] == "Legacy"
    assert (await client.world_ask("ada", "question"))["answer"] == "old reply"
    assert (await client.world_clock())["phase"] == "build"
    assert [name for name, _ in calls] == ["world_brief", "world_ask", "world_clock"]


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


def _order(order_id: str = "order-real", kind: str = "new_product", **overrides: Any) -> dict[str, Any]:
    order: dict[str, Any] = {
        "order_id": order_id,
        "run_id": "run-real",
        "product_id": "halden-trail",
        "kind": kind,
        "client_name": "Halden Trail",
        "request_text": (
            "We sell outdoor gear online and get return requests. Refunds above our approval "
            "limit need a person; replies should be plain; errors should be retried."
        ),
        "world": {
            "mcp_url": "https://simhours.example/api/mcp",
            "factory_token": "factory-token-real",
            "app_token": "app-token-real",
        },
        "virtual_now": "2026-12-14T08:00:00Z",
    }
    order.update(overrides)
    return order


async def test_discovery_new_and_change_use_real_style_view_and_ask_person(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    fake = RealStyleWorld()
    engine = DiscoveryEngine(settings, db, evidence, client_factory=lambda _order: fake)

    details = await engine.discover(_order())
    assert details["mode"] == "discovery"
    assert details["warnings"] == []
    assert details["questions_asked"] == len(fake.asked)
    assert details["questions_asked"] > 0
    assert all(person_id in {"rosa", "tomas", "ivy", "sam"} for person_id, _ in fake.asked)
    assert all(len(question) <= 500 for _, question in fake.asked)
    assert details["conversation_ids"]

    row = await db.get_mold("halden-trail", "1.0.0")
    assert row is not None
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    assert [person["person_id"] for person in mold["stakeholders"]] == [
        "rosa",
        "tomas",
        "ivy",
        "sam",
    ]
    assert any(contract["name"] == "ask_person" for contract in mold["service_contracts"])
    ask_records = [
        record
        for record in _records(settings, "run-real", "order-real")
        if record["event"] == "world_ask"
    ]
    assert len(ask_records) == details["questions_asked"]
    assert all(record["answer"] for record in ask_records)
    events = [record["event"] for record in _records(settings, "run-real", "order-real")]
    assert events[:3] == ["world_brief", "world_clock", "world_tools"]
    clock_record = next(
        record
        for record in _records(settings, "run-real", "order-real")
        if record["event"] == "world_clock"
    )
    assert clock_record["data"]["virtual_now"] == "2026-12-13T23:00:00Z"

    def change_answer(persona_id: str, question: str) -> str:
        text = question.lower()
        if "exactly $150" in text or "approval limit" in text:
            return "No, exactly $150 does not require approval; only amounts above $150 require approval."
        if "bonus" in text and "cap" in text:
            return "The bonus is exempt from the cap."
        if "bonus" in text:
            return "The bonus applies to all late-return credits under the new policy."
        if "in-flight" in text or "pending" in text:
            return "Pending cases keep the previous policy; new cases use the new policy."
        return "I don't know."

    class ChangeRealStyleWorld(RealStyleWorld):
        async def ask_person(self, persona_id: str, question: str) -> Any:
            assert persona_id in {"rosa", "tomas", "ivy", "sam"}
            assert len(question) <= 500
            self.asked.append((persona_id, question))
            return {"data": {"reply": change_answer(persona_id, question)}}

    change_fake = ChangeRealStyleWorld()
    change_engine = DiscoveryEngine(
        settings, db, evidence, client_factory=lambda _order: change_fake
    )
    change_details = await change_engine.discover(
        _order(
            order_id="change-real",
            kind="change",
            request_text=HALDEN_CHANGE_TEXT,
            virtual_now="2026-12-14T20:00:00Z",
        )
    )
    assert change_details["mode"] == "change"
    assert change_details["warnings"] == []
    assert change_details["questions_asked"] == len(change_fake.asked)
    assert change_details["questions_asked"] > 0
    assert all(person_id in {"rosa", "tomas", "ivy", "sam"} for person_id, _ in change_fake.asked)
    assert all(len(question) <= 500 for _, question in change_fake.asked)
    change_row = await db.get_mold("halden-trail", "2.0.0")
    assert change_row is not None
    assert validate_mold_traceability(change_row["content"]) == []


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


class TargetedRealStyleWorld(RealStyleWorld):
    async def ask_person(self, persona_id: str, question: str) -> Any:
        assert persona_id in {"rosa", "tomas", "ivy", "sam"}
        assert len(question) <= 500
        self.asked.append((persona_id, question))
        return {
            "data": {
                "reply": HALDEN_TARGETED_ANSWERS.get(question, "I don't know.")
            }
        }


async def test_halden_real_view_targeted_discovery_scenario(
    settings: Settings, db: Database, evidence: EvidenceLedger
):
    fake = TargetedRealStyleWorld()
    engine = DiscoveryEngine(
        settings, db, evidence, client_factory=lambda _order: fake
    )

    details = await engine.discover(_order(order_id="order-halden-targeted"))

    assert details["mode"] == "discovery"
    assert details["warnings"] == []
    assert details["questions_asked"] == len(fake.asked) == 22
    assert 0 < details["questions_asked"] <= 24 <= 60

    stakeholders = stakeholders_from_brief(normalize_world_view(REAL_VIEW))
    planned = plan_initial_questions(stakeholders, QuestionBudget())
    assert len(planned) == 22
    assert fake.asked == [(q.person_id, q.question) for q in planned]

    # Every suggested question is asked verbatim first for its persona.
    for persona in REAL_VIEW["personas"]:
        suggested = persona["suggested_questions"]
        asked = [question for pid, question in fake.asked if pid == persona["id"]]
        assert asked[: len(suggested)] == suggested
        assert len(asked) == len(set(asked))

    # Single-topic ownership: R6/refund method -> Tomas, R12 -> Ivy,
    # channels/duplicates -> Sam, R11/success -> Rosa.
    by_topic = {q.topic: q for q in planned}
    assert len(by_topic) == len(planned)
    for topic, owner in {
        "success": "rosa",
        "r11": "rosa",
        "r10": "tomas",
        "r5": "tomas",
        "r6": "tomas",
        "refund_method": "tomas",
        "r1": "ivy",
        "r2": "ivy",
        "r3": "ivy",
        "r4": "ivy",
        "r7": "ivy",
        "r8": "ivy",
        "r9": "ivy",
        "r12": "ivy",
        "reply": "ivy",
        "r503": "sam",
        "approval_events": "sam",
        "duplicate_events": "sam",
        "test_mode_tools": "sam",
        "idempotency_retries": "sam",
        "systems_ownership": "sam",
        "scheduled_work": "sam",
    }.items():
        assert by_topic[topic].person_id == owner
        assert by_topic[topic].category is None
        assert by_topic[topic].stage == "role_specific"

    records = _records(settings, "run-real", "order-halden-targeted")
    ask_records = [record for record in records if record["event"] == "world_ask"]
    assert len(ask_records) == 22
    assert all(record["data"]["stage"] == "role_specific" for record in ask_records)
    assert all(record["data"]["plan"] == "targeted" for record in ask_records)
    assert all("followup_for" not in record["data"] for record in ask_records)
    assert not any("clarify" in record["question"].lower() for record in ask_records)

    row = await db.get_mold("halden-trail", "1.0.0")
    assert row is not None
    mold = row["content"]
    assert validate_mold_traceability(mold) == []
    by_id = {rule["id"]: rule for rule in mold["rules"]}
    assert {f"R{index}" for index in range(1, 13)} <= set(by_id)
    for rule_id, snippet in {
        "R1": "within 30 days",
        "R2": "day 31 to day 60",
        "R3": "1 year",
        "R4": "Final-sale items cannot be returned unless defective",
        "R5": "$8 label fee",
        "R6": "never exceeds",
        "R7": "15% deduction",
        "R8": "Gift recipients get store credit only",
        "R9": "order number or matching email",
        "R10": "#refund-approvals",
        "R11": "safety incidents",
        "R12": "allocated proportionally",
    }.items():
        assert snippet in by_id[rule_id]["statement"]
    all_statements = " ".join(rule["statement"] for rule in mold["rules"])
    assert "Ask me about" not in all_statements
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
    assert details["coverage"]["pending"] == 0
    assert details["coverage"]["partial"] == 0
    assert details["coverage"]["categories"]["scheduled_work"]["status"] == "defaulted"


def _records(settings: Settings, run_id: str, order_id: str) -> list[dict[str, Any]]:
    path = settings.conversations_dir / run_id / f"{order_id}.jsonl"
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
