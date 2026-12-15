from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from harness.discovery.coverage import stakeholders_from_brief
from harness.discovery.mold import (
    REQUIRED_MOLD_FIELDS,
    _extract_boundary_inclusive,
    _extract_cap_exempt,
    build_change_mold,
    build_initial_mold,
    compute_next_version,
    diff_molds,
    validate_mold_traceability,
    write_mold_file,
)
from harness.discovery.requirements import (
    extract_rule_candidates,
    merge_rule_lists,
    plan_change_questions,
    resolve_followup,
)
from harness.sim.contract_check import HALDEN_CHANGE_TEXT as SIM_HALDEN_CHANGE_TEXT
from harness.sim.world_server import ANSWERS, PEOPLE

ORDER_ID = "order-001"
RUN_ID = "run-001"
PRODUCT_ID = "halden-trail"
NOW = "2026-12-15T00:00:00.000Z"

HOLIDAY_CHANGE_TEXT = (
    "Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get 45 days "
    "for a full refund; other orders keep 30. Store credit for late returns gets a 10% bonus on the credit "
    "amount, after the label fee. And finance wants to see more of the refunds: the approval limit drops "
    "to $150. Everything else stays the same."
)


def make_order(**overrides):
    order = {
        "order_id": ORDER_ID,
        "run_id": RUN_ID,
        "product_id": PRODUCT_ID,
        "client_name": "Halden Trail",
        "request_text": (
            "We want software that reads each return request, checks the order, applies our returns policy, "
            "refunds or offers credit or an exchange, asks the customer when something is missing, and "
            "passes the odd ones to my team."
        ),
        "virtual_now": "2026-12-15T00:00:00Z",
    }
    order.update(overrides)
    return order


def make_brief():
    return {
        "client_name": "Halden Trail",
        "request_text": "Build a returns and refund desk",
        "people": [
            {
                "person_id": "rosa",
                "name": "Rosa Mendes",
                "role": "head of customer operations",
                "ask_about": "success and escalations",
            },
            {
                "person_id": "tomas",
                "name": "Tomas Reyes",
                "role": "finance lead",
                "ask_about": "approvals, limits, fees",
            },
            {
                "person_id": "ivy",
                "name": "Ivy Chen",
                "role": "support team lead",
                "ask_about": "returns policy",
            },
        ],
        "services": [
            "helpdesk_get_ticket",
            "payments_get_order",
            "teamchat_request_approval",
        ],
    }


def make_tools():
    return [
        {
            "name": "payments_get_order",
            "description": "Read an order and its lines",
            "inputSchema": {"type": "object", "properties": {"email": {"type": "string"}}},
        },
        {
            "name": "teamchat_request_approval",
            "description": "Request a human approval",
            "input_schema": {"type": "object", "properties": {"amount_cents": {"type": "integer"}}},
        },
    ]


def make_halden_rules():
    return [
        {
            "id": "R1",
            "name": "Return window",
            "category": "eligibility",
            "statement": (
                "Unused items in original condition returned within 30 days of delivery get a full refund "
                "to the original payment method."
            ),
            "structured_facts": {"days": 30, "refund_type": "full"},
            "source": {
                "person": "ivy",
                "person_name": "Ivy Chen",
                "role": "support team lead",
                "conversation_id": 101,
                "event": "world_ask",
            },
            "is_default": False,
            "reason": "Ivy stated the 30-day return window in conversation 101",
        },
        {
            "id": "R2",
            "name": "Late returns",
            "category": "eligibility",
            "statement": (
                "Unused items returned on day 31 to day 60 get store credit or an exchange, not a refund. "
                "After day 60, no return unless R3 applies."
            ),
            "structured_facts": {"late_days": [31, 60]},
            "source": {
                "person": "ivy",
                "person_name": "Ivy Chen",
                "role": "support team lead",
                "conversation_id": 101,
                "event": "world_ask",
            },
            "is_default": False,
            "reason": "Ivy stated the late-return credit option",
        },
        {
            "id": "R5",
            "name": "Shipping",
            "category": "financial_rules",
            "statement": (
                "When the return is Halden Trail's error (wrong item, damaged on arrival, defective), the "
                "label is free and the original shipping fee is refunded. Otherwise the shipping fee is not "
                "refunded and an $8 label fee is deducted once per return."
            ),
            "structured_facts": {"label_fee_cents": 800, "shipping_refunded_on_error": True},
            "source": {
                "person": "tomas",
                "person_name": "Tomas Reyes",
                "role": "finance lead",
                "conversation_id": 102,
                "event": "world_ask",
            },
            "is_default": False,
            "reason": "Tomas stated the label fee and shipping rule",
        },
        {
            "id": "R6",
            "name": "Cap",
            "category": "financial_rules",
            "statement": (
                "A refund or credit never exceeds what was paid for the returned items, less anything already "
                "refunded on them."
            ),
            "structured_facts": {"cap_basis": "amount_paid_minus_refunded"},
            "source": {
                "person": "tomas",
                "person_name": "Tomas Reyes",
                "role": "finance lead",
                "conversation_id": 102,
                "event": "world_ask",
            },
            "is_default": False,
            "reason": "Tomas stated the refund cap",
        },
        {
            "id": "R10",
            "name": "Approval threshold",
            "category": "approvals",
            "statement": (
                "Any single refund or credit above $250 waits for approval in #refund-approvals. "
                "$250 exactly does not."
            ),
            "structured_facts": {
                "amounts_cents": [25000],
                "approval_limit_cents": 25000,
                "channel": "#refund-approvals",
                "inclusive": False,
            },
            "source": {
                "person": "tomas",
                "person_name": "Tomas Reyes",
                "role": "finance lead",
                "conversation_id": 102,
                "event": "world_ask",
            },
            "is_default": False,
            "reason": "Tomas stated the approval threshold and channel",
        },
    ]


def make_halden_v1(rules=None, defaults=None, warnings=None):
    return build_initial_mold(
        order=make_order(),
        version="1.0.0",
        brief=make_brief(),
        brief_conversation_id=100,
        tools=make_tools(),
        tools_conversation_id=103,
        answers=[
            {
                "person_id": "rosa",
                "person_name": "Rosa Mendes",
                "role": "head of customer operations",
                "category": "objectives",
                "stage": "general",
                "question": "How do you measure success?",
                "answer": "At least 70% of routine tickets close without a person and zero policy breaches.",
                "conversation_id": 104,
            },
            {
                "person_id": "sam",
                "person_name": "Sam Okoro",
                "role": "IT",
                "category": "integrations",
                "stage": "role_specific",
                "question": "How do approvals arrive?",
                "answer": "Approval decisions arrive as approval.decided deliveries and can arrive twice.",
                "conversation_id": 105,
            },
        ],
        rules=rules if rules is not None else make_halden_rules(),
        objectives=[
            {
                "id": "OBJ-1",
                "statement": "At least 70% of routine tickets close without a person, with zero policy breaches.",
                "source": {"person": "rosa", "conversation_id": 104},
                "reason": "Rosa stated the success criteria in conversation 104",
                "is_default": False,
            }
        ],
        delivery_types=[
            {
                "kind": "ticket.created",
                "description": "A customer return or refund request",
                "source": {"person": "rosa", "conversation_id": 104},
                "reason": "Rosa described the incoming ticket deliveries",
                "is_default": False,
            }
        ],
        coverage={"categories": {"objectives": {"covered": True}, "approvals": {"covered": True}}},
        defaults=defaults or [],
        warnings=warnings or [],
        now=NOW,
    )


def make_extracted_halden_rules():
    people = {person["person_id"]: person for person in PEOPLE}
    conversation_ids = {
        "rosa": 104,
        "tomas": 102,
        "ivy": 101,
        "sam": 105,
    }
    rule_lists = []
    for person_id, answer_text in ANSWERS.items():
        person = people[person_id]
        rule_lists.append(
            extract_rule_candidates(
                answer_text,
                conversation_id=conversation_ids[person_id],
                person_id=person_id,
                person_name=person["name"],
                role=person["role"],
                question="What are the rules?",
            )
        )
    return merge_rule_lists(rule_lists)


def make_extracted_halden_v1():
    return build_initial_mold(
        order=make_order(),
        version="1.0.0",
        brief=make_brief(),
        brief_conversation_id=100,
        tools=make_tools(),
        tools_conversation_id=103,
        answers=[],
        rules=make_extracted_halden_rules(),
        objectives=[],
        delivery_types=[],
        coverage={"categories": {"eligibility": {"covered": True}}},
        defaults=[],
        warnings=[],
        now=NOW,
    )


def make_planned_followups(previous, answers, *, start_cid):
    stakeholders = stakeholders_from_brief(make_brief())
    metas = plan_change_questions(SIM_HALDEN_CHANGE_TEXT, previous, stakeholders)
    followups = []
    for index, meta in enumerate(metas):
        topic = meta["topic"]
        answer = answers.get(topic)
        if answer is None:
            continue
        resolution = resolve_followup(meta, answer)
        followups.append(
            {
                **copy.deepcopy(meta),
                "answer": answer,
                "conversation_id": start_cid + index,
                "resolved": bool(resolution),
                "resolution": resolution,
            }
        )
    return followups


# ---------------------------------------------------------------------------
# Version computation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "previous_mold", "active_version", "expected"),
    [
        ("new_product", {"version": "4.0.0"}, "4.0.0", "1.0.0"),
        ("new_product", None, None, "1.0.0"),
        ("change", {"version": "1.0.0"}, "1.0.0", "2.0.0"),
        ("change", {"version": "2.0.0"}, "1.0.0", "3.0.0"),
        ("change", {"version": "1.2.3"}, None, "2.0.0"),
        ("change", None, "4.0.0", "5.0.0"),
        ("change", {}, "2.0.0", "3.0.0"),
        ("change", None, None, "1.0.0"),
        ("change", {"version": "not-a-version"}, None, "2.0.0"),
        ("change", {"version": "bogus"}, "1.0.0", "2.0.0"),
    ],
)
def test_compute_next_version(kind, previous_mold, active_version, expected):
    assert compute_next_version(kind, previous_mold, active_version) == expected


# ---------------------------------------------------------------------------
# Initial mold
# ---------------------------------------------------------------------------


def test_initial_mold_has_required_fields_and_passes_traceability():
    mold = make_halden_v1(
        defaults=[
            {
                "id": "D-rounding",
                "key": "rounding",
                "category": "financial_rules",
                "decision": "Round refund calculations to the nearest cent",
                "rationale": "Money amounts are stored in cents",
                "risk": "The client may use a different rounding convention",
                "source": {"type": "default"},
                "is_default": True,
            }
        ],
        warnings=["partial kit rounding was not confirmed in discovery"],
    )

    for field in REQUIRED_MOLD_FIELDS:
        assert field in mold, f"missing {field}"
    assert mold["kind"] == "new_product"
    assert mold["mold_schema_version"] == "1"
    assert mold["status"] == "active"
    assert mold["version"] == "1.0.0"
    assert mold["product_id"] == PRODUCT_ID
    assert mold["order_id"] == ORDER_ID
    assert mold["client_name"] == "Halden Trail"
    assert mold["created_at"] == NOW == mold["updated_at"]
    assert validate_mold_traceability(mold) == []

    # JSON round trip works and conversation_refs is sorted and includes all cited ids.
    serialized = json.dumps(mold)
    assert json.loads(serialized) == mold
    assert mold["conversation_refs"] == sorted(set(mold["conversation_refs"]))
    for cid in (100, 101, 102, 103, 104, 105):
        assert cid in mold["conversation_refs"]


def test_initial_mold_preserves_sources_and_marks_unattributed_rules_default():
    rules = make_halden_rules() + [
        {
            "id": "R-orphan",
            "name": "Unattributed mystery rule",
            "category": "eligibility",
            "statement": "Mystery returns are always allowed.",
            "structured_facts": {},
            "source": {"person": "someone", "event": "world_ask"},
            "is_default": False,
            "reason": "Someone mentioned it",
        }
    ]
    mold = make_halden_v1(rules=rules)

    by_id = {rule["id"]: rule for rule in mold["rules"]}
    # Source-linked rules retain their recorded conversation ids.
    for rid in ("R1", "R2", "R5", "R6", "R10"):
        assert by_id[rid]["is_default"] is False
        assert by_id[rid]["source"]["conversation_id"] in (101, 102)
        assert by_id[rid]["reason"]
        assert by_id[rid]["status"] == "active"
        assert by_id[rid]["id"] == rid

    r10 = by_id["R10"]
    assert r10["condition"] == {"field": "amount_cents", "operator": ">", "value": 25000}
    assert r10["action"] == "request_approval"
    assert r10["structured_facts"]["channel"] == "#refund-approvals"
    assert r10["structured_facts"]["amounts_cents"] == [25000]

    # A rule without a conversation citation becomes an explicit default.
    orphan = by_id["R-orphan"]
    assert orphan["is_default"] is True
    assert orphan["source"] == {"type": "default"}
    assert orphan["reason"] == "Unattributed rule from discovery"
    assert orphan["rationale"]
    assert orphan["risk"]
    assert orphan["unattributed_source"] == {"person": "someone", "event": "world_ask"}
    assert validate_mold_traceability(mold) == []


def test_initial_mold_sections_and_defaults():
    precedence_answer = {
        "person_id": "rosa",
        "person_name": "Rosa Mendes",
        "role": "head of customer operations",
        "category": "precedence",
        "stage": "exceptions",
        "question": "Which rule takes precedence when a safety incident is also a final-sale return?",
        "answer": "Safety escalation always takes precedence; hand the ticket to a person first.",
        "conversation_id": 106,
    }
    mold = build_initial_mold(
        order=make_order(),
        version="1.0.0",
        brief=make_brief(),
        brief_conversation_id=100,
        tools=make_tools(),
        tools_conversation_id=103,
        answers=[
            precedence_answer,
            {
                "person_id": "sam",
                "person_name": "Sam Okoro",
                "role": "IT",
                "category": "failures",
                "stage": "role_specific",
                "question": "What happens when the help desk returns 503?",
                "answer": "Retry transient errors with the same idempotency key; approval events can arrive twice.",
                "conversation_id": 107,
            },
        ],
        rules=make_halden_rules(),
        objectives=[
            {
                "id": "OBJ-1",
                "statement": "At least 70% of routine tickets close without a person and zero policy breaches.",
                "source": {"person": "rosa", "conversation_id": 104},
                "reason": "Rosa stated the success criteria",
                "is_default": False,
            }
        ],
        delivery_types=[
            {
                "kind": "ticket.created",
                "description": "Customer ticket",
                "source": {"person": "rosa", "conversation_id": 104},
                "reason": "Rosa described tickets",
                "is_default": False,
            }
        ],
        coverage={"categories": {"approvals": {"covered": True}}},
        defaults=[
            {
                # Only rationale is supplied: reason should be derived from it,
                # and risk/id should be normalized.
                "key": "unknown_channel",
                "category": "approvals",
                "decision": "Defer to a person if approval channel is unavailable",
                "rationale": "Approval channel outage behaviour was unanswered",
                "risk": "Defers more work to people during an outage",
                "source": {"type": "default"},
                "is_default": True,
            }
        ],
        warnings=["approval rejection message unknown"],
        now=NOW,
    )

    assert validate_mold_traceability(mold) == []

    # Stakeholders and service contracts carry their recorded sources.
    assert [p["person_id"] for p in mold["stakeholders"]] == ["rosa", "tomas", "ivy"]
    assert all(p["source"] == {"conversation_id": 100, "event": "world_brief"} for p in mold["stakeholders"])
    assert all("conversation_id" in p["source"] for p in mold["stakeholders"])
    contracts = {c["name"]: c for c in mold["service_contracts"]}
    assert contracts["helpdesk_get_ticket"]["source"] == {"conversation_id": 100, "event": "world_brief"}
    assert contracts["payments_get_order"]["input_schema"]["type"] == "object"
    assert contracts["teamchat_request_approval"]["input_schema"]["properties"]["amount_cents"]["type"] == "integer"
    assert contracts["payments_get_order"]["source"] == {"conversation_id": 103, "event": "world_tools"}

    assert mold["input_schema"]["delivery_types"] == ["ticket.created"]
    assert mold["output_schema"] == {
        "statuses": ["handled", "deferred", "rejected"],
        "fields": ["status", "summary", "data"],
        "source": {"type": "harness_contract"},
    }

    # Precedence: escalation before ordinary rules, plus explicit defaults.
    # Final-sale precedence is only emitted when the rules actually mention it.
    precedence = mold["rule_precedence"]
    assert any(p["is_default"] is False and p["source"]["conversation_id"] == 106 for p in precedence)
    assert any(
        p["is_default"] is True
        and p["source"] == {"type": "default"}
        and "safety" in p["statement"].lower()
        and "escalation" in p["statement"].lower()
        and p["rationale"]
        and p["risk"]
        for p in precedence
    )
    assert not any("final-sale" in p["statement"].lower() for p in precedence)

    # Approval workflows inherit rule 10's channel and limit.
    approvals = mold["approval_workflows"]
    assert len(approvals) == 1
    assert approvals[0]["rule_id"] == "R10"
    assert approvals[0]["is_default"] is False
    assert approvals[0]["channel"] == "#refund-approvals"
    assert approvals[0]["limit_cents"] == 25000
    assert approvals[0]["structured_facts"]["amounts_cents"] == [25000]

    # Financial calculations include rules about fees, caps, refunds and percentages.
    financial_rule_ids = {entry["rule_id"] for entry in mold["financial_calculations"]}
    assert {"R1", "R2", "R5", "R6", "R10"}.issubset(financial_rule_ids)
    assert all(entry["is_default"] is False for entry in mold["financial_calculations"])
    assert all(entry["structured_facts"] is not None for entry in mold["financial_calculations"])

    # Error handling includes the recorded failure answer with its conversation id.
    failures = [e for e in mold["error_handling_rules"] if not e["is_default"]]
    assert len(failures) == 1
    assert failures[0]["source"]["conversation_id"] == 107
    assert "idempotency" in failures[0]["statement"]

    # Defaults normalize reason from rationale and appear as marked uncertainties.
    default = mold["defaults_and_assumptions"][0]
    assert default["id"] == "D-unknown_channel"
    assert default["is_default"] is True
    assert default["reason"] == "Approval channel outage behaviour was unanswered"
    assert default["rationale"] and default["risk"]
    assert mold["outstanding_uncertainties"][0]["id"] == "D-unknown_channel"
    assert mold["outstanding_uncertainties"][0]["is_default"] is True
    assert mold["outstanding_uncertainties"][0]["risk"]
    assert mold["outstanding_uncertainties"][0]["source"] == {"type": "default"}

    metrics = mold["success_metrics"]
    assert len(metrics) == 1
    assert metrics[0]["is_default"] is False
    assert metrics[0]["source"]["conversation_id"] == 104

    assert mold["discovery"]["questions_asked"] == 2
    assert mold["discovery"]["rules_count"] == 5
    assert mold["discovery"]["defaults_count"] == 1
    assert mold["discovery"]["warnings"] == ["approval rejection message unknown"]
    assert mold["discovery"]["model"] is None
    assert mold["discovery"]["tokens"] is None
    assert mold["discovery"]["cost_usd"] is None
    assert mold["discovery"]["coverage"] == {"categories": {"approvals": {"covered": True}}}

    # Change history cites the brief conversation.
    history = mold["change_history"]
    assert len(history) == 1
    assert history[0]["version"] == "1.0.0"
    assert history[0]["kind"] == "new_product"
    assert history[0]["modified_rule_ids"] == []
    assert history[0]["source"] == {"event": "world_brief", "conversation_id": 100}


def test_initial_mold_empty_inputs_use_explicit_marked_defaults():
    mold = build_initial_mold(
        order=make_order(),
        version="1.0.0",
        brief=None,
        brief_conversation_id=None,
        tools=None,
        tools_conversation_id=None,
        answers=[],
        rules=[],
        objectives=[],
        delivery_types=[],
        coverage={},
        defaults=[],
        warnings=None,
        now=NOW,
    )

    assert validate_mold_traceability(mold) == []
    assert mold["source_request"]["source"] == {"conversation_id": None, "event": "client_request"}
    assert mold["stakeholders"] == []
    assert mold["service_contracts"] == []
    assert mold["conversation_refs"] == []

    objective = mold["business_objectives"][0]
    assert objective["id"] == "OBJ-default"
    assert objective["statement"] == "Deliver the behaviour described in the client request with zero policy breaches"
    assert objective["source"] == {"type": "default"}
    assert objective["is_default"] is True
    assert objective["reason"] == "No business objective answer was recorded"

    delivery = mold["delivery_types"][0]
    assert delivery["kind"] == "customer_request"
    assert delivery["is_default"] is True
    assert delivery["source"] == {"type": "default"}
    assert delivery["rationale"] and delivery["risk"]

    metric = mold["success_metrics"][0]
    assert metric["is_default"] is True
    assert metric["source"] == {"type": "default"}
    assert metric["rationale"] and metric["risk"]

    approval = mold["approval_workflows"][0]
    assert approval["id"] == "D-approvals-default"
    assert approval["is_default"] is True
    assert approval["rationale"] and approval["risk"]

    financial = mold["financial_calculations"][0]
    assert financial["id"] == "D-financial-default"
    assert financial["is_default"] is True
    assert financial["rationale"] and financial["risk"]

    errors = mold["error_handling_rules"][0]
    assert errors["id"] == "D-error-handling-default"
    assert errors["is_default"] is True
    assert "idempotency key" in errors["statement"].lower()
    assert errors["rationale"] and errors["risk"]

    assert len(mold["rule_precedence"]) >= 2
    assert all(item["is_default"] is True for item in mold["rule_precedence"])
    assert all(item["source"] == {"type": "default"} for item in mold["rule_precedence"])
    assert all(item["rationale"] and item["risk"] for item in mold["rule_precedence"])
    assert mold["change_history"][0]["source"]["event"] == "client_request"


# ---------------------------------------------------------------------------
# Halden-like change order
# ---------------------------------------------------------------------------


def test_change_mold_holiday_updates_only_affected_rules_and_records_traceability(tmp_path: Path):
    previous = make_halden_v1(
        defaults=[
            {
                "id": "D-base",
                "key": "base_default",
                "category": "general",
                "decision": "Existing default from v1",
                "rationale": "Recorded before the change",
                "risk": "Still unconfirmed",
                "source": {"type": "default"},
                "is_default": True,
            }
        ]
    )
    previous_snapshot = copy.deepcopy(previous)

    followups = [
        {
            "person_id": "tomas",
            "person_name": "Tomas Reyes",
            "role": "finance lead",
            "category": "boundaries",
            "stage": "followup",
            "question": "Does $150 exactly require approval?",
            "answer": "Yes, $150 exactly requires approval too.",
            "conversation_id": 301,
            "topic": "approval_boundary",
            "resolved": True,
            "resolution": {"boundary_inclusive": True},
        },
        {
            "person_id": "tomas",
            "person_name": "Tomas Reyes",
            "role": "finance lead",
            "category": "financial_rules",
            "stage": "followup",
            "question": "Is the promotional credit bonus exempt from the original cap?",
            "answer": "Yes, the promotional bonus is exempt from the original cap.",
            "conversation_id": 302,
            "topic": "credit_bonus_cap",
            "resolved": True,
            "resolution": {"exempt": True},
        },
        {
            "person_id": "ivy",
            "person_name": "Ivy Chen",
            "role": "support team lead",
            "category": "financial_rules",
            "stage": "followup",
            "question": "What does the 10% bonus apply to?",
            "answer": "Only late-return store credit, after the label fee.",
            "conversation_id": 303,
            "topic": "bonus_scope",
            "resolved": True,
            "resolution": {"scope": "late_return_store_credit_after_label_fee"},
        },
        {
            "person_id": "tomas",
            "person_name": "Tomas Reyes",
            "role": "finance lead",
            "category": "integrations",
            "stage": "followup",
            "question": "Which policy applies to approvals already pending when the change goes live?",
            "answer": "Existing pending approvals keep the policy they were requested under.",
            "conversation_id": 304,
            "topic": "in_flight_policy",
            "resolved": True,
            "resolution": {"in_flight_policy": "pending_approvals_keep_original_policy"},
        },
    ]
    unresolved = [
        {
            "topic": "holiday_window_boundary",
            "category": "boundaries",
            "person_id": "ivy",
            "question": "Are November 15 and December 31 both included in the holiday window?",
            "conversation_id": 305,
        }
    ]
    new_defaults = [
        {
            "id": "D-holiday-window-boundary",
            "key": "holiday_window_boundary",
            "category": "boundaries",
            "decision": "Include both November 15 and December 31 in the 45-day holiday window",
            "rationale": "The follow-up question about the holiday window boundary was unanswered",
            "risk": "Orders on the boundary dates could get the wrong return window if dates are exclusive",
            "source": {"type": "default"},
            "is_default": True,
        }
    ]
    change_order = make_order(order_id="order-002", request_text=HOLIDAY_CHANGE_TEXT)

    changed = build_change_mold(
        order=change_order,
        previous_mold=previous,
        version=compute_next_version("change", previous),
        change_conversation_id=401,
        change_text=HOLIDAY_CHANGE_TEXT,
        followup_answers=followups,
        unresolved_topics=unresolved,
        defaults=new_defaults,
        now="2026-12-15T01:00:00.000Z",
    )

    # Input previous mold is never mutated.
    assert previous == previous_snapshot

    assert changed["version"] == "2.0.0"
    assert changed["kind"] == "change"
    assert changed["order_id"] == "order-002"
    assert changed["product_id"] == PRODUCT_ID
    assert changed["created_at"] == NOW
    assert changed["updated_at"] == "2026-12-15T01:00:00.000Z"
    assert validate_mold_traceability(changed) == []

    by_id = {rule["id"]: rule for rule in changed["rules"]}
    statuses = {rule["id"]: rule["status"] for rule in changed["rules"]}
    assert statuses == {
        "R1": "modified",
        "R2": "modified",
        "R5": "preserved",
        "R6": "preserved",
        "R10": "modified",
    }

    original_by_id = {rule["id"]: rule for rule in previous["rules"]}

    # R1: holiday return window 30 -> 45 days, with date range and standard 30-day note.
    r1 = by_id["R1"]
    assert r1["previous_statement"] == original_by_id["R1"]["statement"]
    assert "45 days" in r1["statement"]
    assert "30 days" in r1["statement"]
    assert "November 15" in r1["statement"]
    assert "December 31" in r1["statement"]
    assert r1["structured_facts"]["days"] == 45
    assert r1["structured_facts"]["holiday_days"] == 45
    assert r1["structured_facts"]["standard_days"] == 30
    assert r1["structured_facts"]["delivery_window"] == {"start": "11-15", "end": "12-31"}
    assert r1["condition"] == {"field": "days_since_delivery", "operator": "<=", "value": 45}
    assert r1["source"]["conversation_id"] == 101
    assert r1["source"]["change"]["conversation_id"] == 401
    assert r1["source"]["change"]["order_id"] == "order-002"
    assert r1["source"]["change"]["event"] == "change_order_received"
    assert r1["modified_by_order"] == "order-002"
    assert "order-002" in r1["reason"]

    # R2: 10% credit bonus for late returns, plus resolved cap and scope clarifications.
    r2 = by_id["R2"]
    assert r2["previous_statement"] == original_by_id["R2"]["statement"]
    assert "10%" in r2["statement"]
    assert r2["structured_facts"]["credit_bonus_percent"] == 10
    assert 10 in r2["structured_facts"]["percentages"]
    assert r2["structured_facts"]["credit_bonus_cap_exempt"] is True
    assert r2["structured_facts"]["bonus_cap_exempt"] is True
    assert r2["structured_facts"]["bonus_scope"] == "late_return_store_credit_after_label_fee"
    assert "exempt" in r2["statement"].lower()
    assert r2["source"]["conversation_id"] == 101
    assert r2["source"]["change"]["conversation_id"] == 401
    assert r2["modified_by_order"] == "order-002"

    # R10: approval limit $250 -> $150, inclusive boundary from the resolved follow-up.
    r10 = by_id["R10"]
    assert r10["previous_statement"] == original_by_id["R10"]["statement"]
    assert "$150" in r10["statement"]
    assert r10["structured_facts"]["approval_limit_cents"] == 15000
    assert r10["structured_facts"]["amounts_cents"] == [15000]
    assert r10["structured_facts"]["previous_approval_limit_cents"] == 25000
    assert r10["structured_facts"]["channel"] == "#refund-approvals"
    assert r10["structured_facts"]["boundary_inclusive"] is True
    assert r10["structured_facts"]["in_flight_policy"] == "pending_approvals_keep_original_policy"
    assert r10["condition"] == {"field": "amount_cents", "operator": ">=", "value": 15000}
    assert r10["source"]["conversation_id"] == 102
    assert r10["source"]["change"]["conversation_id"] == 401
    assert r10["source"]["change"]["order_id"] == "order-002"
    assert r10["modified_by_order"] == "order-002"

    # R5 and R6 are byte-for-byte unchanged apart from their status marker.
    for rid in ("R5", "R6"):
        preserved_rule = copy.deepcopy(by_id[rid])
        assert preserved_rule.pop("status") == "preserved"
        original_rule = copy.deepcopy(original_by_id[rid])
        original_rule.pop("status")
        assert preserved_rule == original_rule

    # Rule views are refreshed from the updated rules.
    approval_entry = next(item for item in changed["approval_workflows"] if item.get("rule_id") == "R10")
    assert "$150" in approval_entry["statement"]
    assert approval_entry["limit_cents"] == 15000
    financial_r10 = next(item for item in changed["financial_calculations"] if item.get("rule_id") == "R10")
    assert "$150" in financial_r10["statement"]

    # Change history, source request and diff.
    source_request = changed["source_request"]
    assert source_request["text"] == previous["source_request"]["text"]
    assert source_request["source"] == {"conversation_id": 100, "event": "world_brief"}
    assert source_request["change_request"] == {
        "text": HOLIDAY_CHANGE_TEXT,
        "order_id": "order-002",
        "source": {"conversation_id": 401, "event": "change_order_received"},
    }
    history = changed["change_history"]
    assert len(history) == 2
    assert history[0]["version"] == "1.0.0"
    entry = history[-1]
    assert entry["version"] == "2.0.0"
    assert entry["kind"] == "change"
    assert entry["order_id"] == "order-002"
    assert entry["run_id"] == RUN_ID
    assert entry["created_at"] == "2026-12-15T01:00:00.000Z"
    assert "holiday returns policy" in entry["summary"]
    assert len(entry["summary"]) <= 200
    assert entry["modified_rule_ids"] == ["R1", "R2", "R10"]
    assert entry["added_rule_ids"] == []
    assert entry["preserved_rule_ids"] == ["R5", "R6"]
    assert entry["source"]["conversation_id"] == 401
    assert entry["source"]["event"] == "change_order_received"
    assert entry["source"]["followup_conversation_ids"] == [301, 302, 303, 304]

    rule_changes = changed["rule_changes"]
    assert rule_changes == changed["rule_changes"] == diff_molds(previous, changed)
    assert rule_changes["previous_version"] == "1.0.0"
    assert rule_changes["version"] == "2.0.0"
    assert [item["id"] for item in rule_changes["modified"]] == ["R1", "R2", "R10"]
    assert all(item["previous_statement"] != item["statement"] for item in rule_changes["modified"])
    assert rule_changes["added"] == []
    assert rule_changes["removed"] == []
    assert rule_changes["preserved"] == ["R5", "R6"]

    # Clarifications record the actual follow-up Q/A and source conversations.
    clarifications = changed["clarifications"]
    assert len(clarifications) == 4
    assert [c["topic"] for c in clarifications] == [
        "approval_boundary",
        "credit_bonus_cap",
        "bonus_scope",
        "in_flight_policy",
    ]
    for clarification in clarifications:
        assert clarification["resolved"] is True
        assert clarification["is_default"] is False
        assert clarification["source"]["event"] == "world_ask"
        assert clarification["source"]["conversation_id"] == clarification["conversation_id"]
        assert clarification["question"] and clarification["answer"]
        assert clarification["reason"]
        assert clarification["decision"] is not None
        assert clarification["details"] is not None
    assert clarifications[0]["decision"] is True
    assert clarifications[0]["resolution"] == {"boundary_inclusive": True}
    assert clarifications[1]["decision"] is True
    assert clarifications[2]["decision"] == "late_return_store_credit_after_label_fee"
    assert clarifications[3]["decision"] == "pending_approvals_keep_original_policy"
    assert changed["in_flight_policy"] == "pending_approvals_keep_original_policy"

    # Defaults are appended, deduped, marked, and turned into outstanding uncertainties.
    defaults = changed["defaults_and_assumptions"]
    assert [d["id"] for d in defaults] == ["D-base", "D-holiday-window-boundary"]
    assert all(d["is_default"] is True for d in defaults)
    assert all(d["rationale"] and d["risk"] and d["reason"] for d in defaults)
    uncertainties = {item["id"]: item for item in changed["outstanding_uncertainties"]}
    assert "D-base" in uncertainties
    assert "D-holiday-window-boundary" in uncertainties
    holiday_uncertainty = uncertainties["D-holiday-window-boundary"]
    assert holiday_uncertainty["is_default"] is True
    assert holiday_uncertainty["topic"] == "holiday_window_boundary"
    assert holiday_uncertainty["question"] == unresolved[0]["question"]
    assert holiday_uncertainty["decision"] == new_defaults[0]["decision"]
    assert holiday_uncertainty["risk"] == new_defaults[0]["risk"]
    assert holiday_uncertainty["source"]["type"] == "default"
    assert holiday_uncertainty["source"]["conversation_id"] == 305

    # Discovery merge: previous coverage retained, follow-ups and warnings recorded.
    discovery = changed["discovery"]
    assert discovery["coverage"] == previous["discovery"]["coverage"]
    assert discovery["questions_asked"] == previous["discovery"]["questions_asked"]
    assert discovery["followup_questions"] == 4
    assert discovery["followup_conversations"] == [301, 302, 303, 304]
    assert len(discovery["followups"]) == 4
    assert discovery["followups"][0]["topic"] == "approval_boundary"
    assert any("unresolved" in warning.lower() for warning in discovery["warnings"])
    assert discovery["model"] is None
    assert discovery["tokens"] is None
    assert discovery["cost_usd"] is None
    assert discovery["rules_count"] == 5
    assert discovery["defaults_count"] == 2

    # Conversation refs include brief, rules, change and all follow-up/unresolved conversations.
    assert changed["conversation_refs"] == sorted(set(changed["conversation_refs"]))
    for cid in (100, 101, 102, 103, 104, 105, 301, 302, 303, 304, 305, 401):
        assert cid in changed["conversation_refs"]

    # JSON serialization and file writing.
    assert json.loads(json.dumps(changed)) == changed
    path = write_mold_file(tmp_path, changed)
    assert path == tmp_path / "mold" / "v2.0.0.json"
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert json.loads(text) == changed
    # sorted keys: the first top-level key is approval_workflows.
    assert text.splitlines()[1].strip().startswith('"approval_workflows"')


def test_change_mold_without_followups_keeps_default_boundary_and_adds_bonus_rule_when_missing():
    previous = make_halden_v1(rules=[rule for rule in make_halden_rules() if rule["id"] != "R2"])
    # Add a late-return rule absent from the base fixture; here R1/R5/R6/R10 only.
    # Without a late-return rule the 10% credit bonus must become a new added rule.
    changed = build_change_mold(
        order=make_order(order_id="order-003", request_text=HOLIDAY_CHANGE_TEXT),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=410,
        change_text=HOLIDAY_CHANGE_TEXT,
        followup_answers=[],
        unresolved_topics=[],
        defaults=[],
        now="2026-12-15T02:00:00.000Z",
    )

    assert validate_mold_traceability(changed) == []
    by_id = {rule["id"]: rule for rule in changed["rules"]}
    assert "R2" not in by_id
    assert by_id["R10"]["condition"] == {"field": "amount_cents", "operator": ">", "value": 15000}
    assert "see also default assumptions for boundary if unconfirmed" in by_id["R10"]["statement"].lower()

    bonus = by_id["R11"]
    assert bonus["name"] == "Change credit bonus"
    assert bonus["category"] == "financial_rules"
    assert bonus["status"] == "added"
    assert bonus["is_default"] is False
    assert bonus["source"]["conversation_id"] == 410
    assert bonus["source"]["event"] == "change_order_received"
    assert bonus["source"]["person"] == "change_order"
    assert "order-003" in bonus["reason"]
    assert bonus["structured_facts"]["credit_bonus_percent"] == 10
    assert bonus["structured_facts"]["percentages"] == [10]

    assert changed["rule_changes"]["added"] == [{"id": "R11", "statement": bonus["statement"]}]
    assert [item["id"] for item in changed["rule_changes"]["modified"]] == ["R1", "R10"]
    assert changed["rule_changes"]["preserved"] == ["R5", "R6"]
    assert changed["change_history"][-1]["added_rule_ids"] == ["R11"]
    assert changed["change_history"][-1]["modified_rule_ids"] == ["R1", "R10"]
    assert changed["change_history"][-1]["preserved_rule_ids"] == ["R5", "R6"]
    assert any(item.get("rule_id") == "R11" for item in changed["financial_calculations"])
    assert changed["clarifications"] == []


def test_change_mold_previous_none_builds_minimal_traceable_fallback():
    defaults = [
        {
            "id": "D-approval-boundary",
            "key": "approval_boundary",
            "category": "boundaries",
            "decision": "Amounts strictly above the approval limit require approval",
            "rationale": "No answer was recorded about the boundary",
            "risk": "Amounts exactly at the limit could be handled incorrectly",
            "source": {"type": "default"},
            "is_default": True,
        }
    ]
    unresolved = [
        {
            "topic": "approval_boundary",
            "category": "boundaries",
            "question": "Does an amount exactly equal to the limit require approval?",
            "conversation_id": 502,
        }
    ]
    changed = build_change_mold(
        order=make_order(order_id="order-004", product_id="new-product", client_name="Unknown Client"),
        previous_mold=None,
        version="2.0.0",
        change_conversation_id=501,
        change_text=HOLIDAY_CHANGE_TEXT,
        followup_answers=[],
        unresolved_topics=unresolved,
        defaults=defaults,
        now="2026-12-15T03:00:00.000Z",
    )

    for field in REQUIRED_MOLD_FIELDS:
        assert field in changed
    assert changed["kind"] == "change"
    assert changed["version"] == "2.0.0"
    assert changed["product_id"] == "new-product"
    assert changed["order_id"] == "order-004"
    assert changed["run_id"] == RUN_ID
    assert changed["client_name"] == "Unknown Client"
    assert changed["created_at"] == changed["updated_at"] == "2026-12-15T03:00:00.000Z"
    assert validate_mold_traceability(changed) == []

    # The parsed approval limit, holiday window and credit bonus are all added
    # when no previous rules exist, each citing the change conversation.
    assert len(changed["rules"]) == 3
    added_ids = sorted(rule["id"] for rule in changed["rules"])
    assert added_ids == ["R1", "R2", "R3"]
    for added_rule in changed["rules"]:
        assert added_rule["status"] == "added"
        assert added_rule["is_default"] is False
        assert added_rule["source"]["conversation_id"] == 501
        assert added_rule["source"]["event"] == "change_order_received"
        assert added_rule["source"]["person"] == "change_order"
        assert "order-004" in added_rule["reason"]
    approval_rule = next(rule for rule in changed["rules"] if rule["category"] == "approvals")
    window_rule = next(
        rule for rule in changed["rules"] if rule["structured_facts"].get("days") == 45
    )
    bonus_rule = next(
        rule
        for rule in changed["rules"]
        if rule["structured_facts"].get("credit_bonus_percent") == 10
    )
    assert "$150" in approval_rule["statement"]
    assert approval_rule["structured_facts"]["approval_limit_cents"] == 15000
    assert "45 days" in window_rule["statement"]
    assert window_rule["structured_facts"]["standard_days"] == 30
    assert "10%" in bonus_rule["statement"]
    assert bonus_rule["name"] == "Change credit bonus"
    assert bonus_rule["structured_facts"]["percentages"] == [10]

    assert len(changed["defaults_and_assumptions"]) == 1
    default = changed["defaults_and_assumptions"][0]
    assert default["is_default"] is True
    assert default["rationale"] and default["risk"] and default["reason"]

    warnings = changed["discovery"]["warnings"]
    assert any("previous mold unavailable" in warning.lower() for warning in warnings)

    uncertainties = {item["id"]: item for item in changed["outstanding_uncertainties"]}
    assert "U-previous-mold-unavailable" in uncertainties
    assert "previous mold" in uncertainties["U-previous-mold-unavailable"]["decision"].lower()
    assert uncertainties["U-previous-mold-unavailable"]["is_default"] is True
    assert uncertainties["U-previous-mold-unavailable"]["source"] == {"type": "default"}
    assert "D-approval-boundary" in uncertainties
    assert uncertainties["D-approval-boundary"]["is_default"] is True
    assert uncertainties["D-approval-boundary"]["risk"] == defaults[0]["risk"]
    assert uncertainties["D-approval-boundary"]["source"]["type"] == "default"

    assert changed["source_request"]["change_request"]["text"] == HOLIDAY_CHANGE_TEXT
    assert changed["source_request"]["change_request"]["source"] == {
        "conversation_id": 501,
        "event": "change_order_received",
    }
    assert len(changed["change_history"]) == 1
    history = changed["change_history"][0]
    assert history["kind"] == "change"
    assert history["version"] == "2.0.0"
    assert history["modified_rule_ids"] == []
    assert history["added_rule_ids"] == ["R1", "R2", "R3"]
    assert history["preserved_rule_ids"] == []
    assert changed["rule_changes"]["previous_version"] is None
    assert changed["rule_changes"]["version"] == "2.0.0"
    assert [item["id"] for item in changed["rule_changes"]["added"]] == ["R1", "R2", "R3"]
    assert changed["clarifications"] == []
    assert changed["discovery"]["followups"] == []
    assert 501 in changed["conversation_refs"]
    assert 502 in changed["conversation_refs"]
    assert json.loads(json.dumps(changed)) == changed


def test_change_mold_handles_resolved_followups_of_every_supported_topic():
    previous = make_halden_v1()
    followups = [
        {
            "person_id": "tomas",
            "person_name": "Tomas Reyes",
            "category": "boundaries",
            "question": "Does exactly $150 require approval?",
            "answer": "No, $150 exactly does not require approval.",
            "conversation_id": 601,
            "topic": "approval_boundary",
            "resolved": True,
            "resolution": {"boundary_inclusive": False},
        },
        {
            "person_id": "tomas",
            "person_name": "Tomas Reyes",
            "category": "financial_rules",
            "question": "Does the cap still apply to the bonus?",
            "answer": "Yes, the bonus stays subject to the cap.",
            "conversation_id": 602,
            "topic": "credit_bonus_cap",
            "resolved": True,
            # No structured resolution: the boolean is inferred from the answer.
            "resolution": None,
        },
    ]
    changed = build_change_mold(
        order=make_order(order_id="order-005", request_text=HOLIDAY_CHANGE_TEXT),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=610,
        change_text=HOLIDAY_CHANGE_TEXT,
        followup_answers=followups,
        unresolved_topics=[],
        defaults=[],
    )
    assert validate_mold_traceability(changed) == []
    by_id = {rule["id"]: rule for rule in changed["rules"]}
    assert by_id["R10"]["structured_facts"]["boundary_inclusive"] is False
    assert by_id["R10"]["condition"] == {"field": "amount_cents", "operator": ">", "value": 15000}
    assert by_id["R2"]["structured_facts"]["credit_bonus_cap_exempt"] is False
    assert changed["clarifications"][0]["decision"] is False
    assert changed["clarifications"][1]["decision"] == "Yes, the bonus stays subject to the cap."
    assert changed["clarifications"][1]["resolved"] is True


def test_change_mold_unresolved_followup_answer_is_added_to_uncertainties_and_notes_rules():
    previous = make_halden_v1()
    followups = [
        {
            "person_id": "tomas",
            "person_name": "Tomas Reyes",
            "category": "boundaries",
            "question": "Does exactly $150 require approval?",
            "answer": "I need to check with finance.",
            "conversation_id": 620,
            "topic": "approval_boundary",
            "resolved": False,
            "resolution": None,
        }
    ]
    defaults = [
        {
            "id": "D-boundary",
            "key": "approval_boundary",
            "category": "boundaries",
            "decision": "Amounts strictly above $150 require approval; $150 exactly does not",
            "rationale": "Boundary question was unanswered",
            "risk": "Boundary may be off by one cent",
            "source": {"type": "default"},
            "is_default": True,
        }
    ]
    changed = build_change_mold(
        order=make_order(order_id="order-006", request_text=HOLIDAY_CHANGE_TEXT),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=630,
        change_text=HOLIDAY_CHANGE_TEXT,
        followup_answers=followups,
        unresolved_topics=[],
        defaults=defaults,
    )
    assert validate_mold_traceability(changed) == []
    by_id = {rule["id"]: rule for rule in changed["rules"]}
    pending = by_id["R10"]["structured_facts"]["unresolved_topics"]
    assert len(pending) == 1
    assert pending[0]["topic"] == "approval_boundary"
    assert pending[0]["is_default"] is True
    assert pending[0]["decision"] == defaults[0]["decision"]
    uncertainty = next(item for item in changed["outstanding_uncertainties"] if item["id"] == "D-boundary")
    assert uncertainty["is_default"] is True
    assert uncertainty["unresolved"] is True
    assert uncertainty["answer"] == "I need to check with finance."
    assert uncertainty["source"]["conversation_id"] == 620
    assert any("unresolved" in warning.lower() for warning in changed["discovery"]["warnings"])
    assert changed["discovery"]["followup_conversations"] == [620]


def test_real_extracted_rules_holiday_change_modifies_only_r1_r2_r10():
    previous = make_extracted_halden_v1()
    previous_rules = {rule["id"]: copy.deepcopy(rule) for rule in previous["rules"]}
    assert {"R1", "R2", "R5", "R6", "R10"}.issubset(previous_rules)

    changed = build_change_mold(
        order=make_order(order_id="order-real-holiday", request_text=SIM_HALDEN_CHANGE_TEXT),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=1101,
        change_text=SIM_HALDEN_CHANGE_TEXT,
        followup_answers=[],
        unresolved_topics=[],
        defaults=[],
        now="2026-12-15T04:00:00.000Z",
    )
    assert validate_mold_traceability(changed) == []

    rule_changes = changed["rule_changes"]
    assert {item["id"] for item in rule_changes["modified"]} == {"R1", "R2", "R10"}
    assert rule_changes["added"] == []
    preserved = set(rule_changes["preserved"])
    assert {"R5", "R6"}.issubset(preserved)

    current_rules = {rule["id"]: rule for rule in changed["rules"]}
    for rid in ("R5", "R6"):
        assert current_rules[rid]["status"] == "preserved"
        assert current_rules[rid]["statement"] == previous_rules[rid]["statement"]
        assert current_rules[rid]["source"] == previous_rules[rid]["source"]
        assert current_rules[rid]["structured_facts"] == previous_rules[rid]["structured_facts"]
        preserved_copy = copy.deepcopy(current_rules[rid])
        previous_copy = copy.deepcopy(previous_rules[rid])
        preserved_copy.pop("status", None)
        previous_copy.pop("status", None)
        assert preserved_copy == previous_copy


def test_real_extracted_rules_approval_change_only_modifies_threshold_rule():
    previous = make_extracted_halden_v1()
    changed = build_change_mold(
        order=make_order(order_id="order-real-approval", request_text="The approval limit drops to $150."),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=1102,
        change_text="The approval limit drops to $150. Everything else stays the same.",
        followup_answers=[],
        unresolved_topics=[],
        defaults=[],
        now="2026-12-15T04:10:00.000Z",
    )
    assert validate_mold_traceability(changed) == []
    assert [item["id"] for item in changed["rule_changes"]["modified"]] == ["R10"]
    assert changed["rule_changes"]["added"] == []
    by_id = {rule["id"]: rule for rule in changed["rules"]}
    assert by_id["R10"]["structured_facts"]["approval_limit_cents"] == 15000
    assert by_id["R10"]["structured_facts"]["amounts_cents"] == [15000]
    assert by_id["R10"]["condition"] == {"field": "amount_cents", "operator": ">", "value": 15000}

    previous_by_id = {rule["id"]: rule for rule in previous["rules"]}
    channel_rule = next(
        rule
        for rule in previous["rules"]
        if "#refund-approvals" in rule["statement"]
        and "above" not in rule["statement"].lower()
        and rule["id"] != "R10"
    )
    duplicate_rule = next(
        rule
        for rule in previous["rules"]
        if "twice" in rule["statement"].lower() or "approval.decided" in rule["statement"].lower()
    )
    for rule in (channel_rule, duplicate_rule, previous_by_id["R5"], previous_by_id["R6"]):
        current = by_id[rule["id"]]
        assert current["status"] == "preserved"
        assert current["statement"] == rule["statement"]
        assert current["source"] == rule["source"]
        assert current["structured_facts"] == rule["structured_facts"]


def test_planned_followups_positive_and_negative_resolutions_update_rules():
    previous = make_halden_v1()
    positive_answers = {
        "approval_boundary": "At exactly $150, approval is required.",
        "credit_bonus_cap": "The bonus is exempt from the cap.",
        "bonus_scope": "It applies to all late-return credits under the new policy.",
        "in_flight_policy": "Pending cases keep the previous policy; new cases use the new policy.",
    }
    positive_followups = make_planned_followups(previous, positive_answers, start_cid=1201)
    assert {item["topic"] for item in positive_followups} >= {
        "approval_boundary",
        "credit_bonus_cap",
        "bonus_scope",
        "in_flight_policy",
    }
    positive = build_change_mold(
        order=make_order(order_id="order-followups-pos", request_text=SIM_HALDEN_CHANGE_TEXT),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=1200,
        change_text=SIM_HALDEN_CHANGE_TEXT,
        followup_answers=positive_followups,
        unresolved_topics=[],
        defaults=[],
        now="2026-12-15T04:20:00.000Z",
    )
    assert validate_mold_traceability(positive) == []
    assert all(item["resolved"] is True and item["is_default"] is False for item in positive["clarifications"])
    positive_by_id = {rule["id"]: rule for rule in positive["rules"]}
    r10 = positive_by_id["R10"]
    assert r10["condition"] == {"field": "amount_cents", "operator": ">=", "value": 15000}
    assert r10["structured_facts"]["boundary_inclusive"] is True
    assert r10["structured_facts"]["in_flight_policy"] == "retain_previous_policy"
    r2 = positive_by_id["R2"]
    assert r2["structured_facts"]["credit_bonus_cap_exempt"] is True
    assert r2["structured_facts"]["bonus_scope"] == "all_late_credits"
    assert positive["in_flight_policy"] == "retain_previous_policy"
    forbidden_fact_keys = {
        "resolved",
        "decision",
        "details",
        "resolution",
        "treatment",
        "scope",
        "boundary",
        "exact_limit_requires_approval",
        "topic",
        "conversation_id",
    }
    for rule in positive["rules"]:
        assert not (set(rule["structured_facts"]) & forbidden_fact_keys)
        assert ".." not in rule["statement"]
        assert ".." not in rule["reason"]

    negative_answers = {
        "approval_boundary": "Approval applies only above $150.",
        "credit_bonus_cap": "The bonus counts toward the cap.",
        "bonus_scope": "Only holiday deliveries get the bonus.",
        "in_flight_policy": "Pending and in-flight cases should use the new policy.",
    }
    negative_followups = make_planned_followups(previous, negative_answers, start_cid=1251)
    negative = build_change_mold(
        order=make_order(order_id="order-followups-neg", request_text=SIM_HALDEN_CHANGE_TEXT),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=1250,
        change_text=SIM_HALDEN_CHANGE_TEXT,
        followup_answers=negative_followups,
        unresolved_topics=[],
        defaults=[],
        now="2026-12-15T04:30:00.000Z",
    )
    assert validate_mold_traceability(negative) == []
    assert all(item["resolved"] is True and item["is_default"] is False for item in negative["clarifications"])
    negative_by_id = {rule["id"]: rule for rule in negative["rules"]}
    neg_r10 = negative_by_id["R10"]
    assert neg_r10["condition"] == {"field": "amount_cents", "operator": ">", "value": 15000}
    assert neg_r10["structured_facts"]["boundary_inclusive"] is False
    assert neg_r10["structured_facts"]["in_flight_policy"] == "apply_new_policy"
    neg_r2 = negative_by_id["R2"]
    assert neg_r2["structured_facts"]["credit_bonus_cap_exempt"] is False
    assert neg_r2["structured_facts"]["bonus_scope"] == "changed_window_only"
    assert negative["in_flight_policy"] == "apply_new_policy"
    for rule in negative["rules"]:
        assert not (set(rule["structured_facts"]) & forbidden_fact_keys)
        assert ".." not in rule["statement"]


def test_followup_helpers_use_payload_and_answer_never_question_text():
    assert (
        _extract_boundary_inclusive(
            {},
            "At exactly $150, approval is required.",
            "Is an amount exactly $150 exempt from approval?",
        )
        is True
    )
    assert (
        _extract_boundary_inclusive(
            {},
            "Approval applies only above $150.",
            "Does exactly $150 require approval?",
        )
        is False
    )
    assert (
        _extract_boundary_inclusive(
            {"exact_limit_requires_approval": True, "boundary": "inclusive"},
            "No, it is exempt.",
            "Does exactly $150 require approval?",
        )
        is True
    )
    assert (
        _extract_boundary_inclusive(
            {"details": {"exact_limit_requires_approval": False, "boundary": "exclusive"}},
            "Yes, approval is required at exactly the limit.",
            "Does exactly $150 require approval?",
        )
        is False
    )
    assert (
        _extract_cap_exempt(
            {},
            "The bonus counts toward the cap.",
            "Is the bonus exempt from the cap?",
        )
        is False
    )
    assert (
        _extract_cap_exempt(
            {},
            "The bonus is exempt from the cap.",
            "Does the bonus count toward the cap?",
        )
        is True
    )
    assert (
        _extract_cap_exempt(
            {"treatment": "counts_toward_cap"},
            "The bonus is exempt.",
            "Is the bonus exempt?",
        )
        is False
    )
    assert (
        _extract_cap_exempt(
            {"credit_bonus_cap_exempt": True},
            "The bonus counts toward the cap.",
            "Does the bonus count toward the cap?",
        )
        is True
    )


def test_friday_appointment_change_parses_hours_fee_and_approval_limit():
    rules = [
        {
            "id": "R1",
            "name": "Cancellation window",
            "category": "eligibility",
            "statement": "Cancellations must be made at least 24 hours before the appointment.",
            "structured_facts": {"hours": [24]},
            "source": {"person": "ada", "conversation_id": 201},
            "is_default": False,
            "reason": "Ada stated the cancellation window",
        },
        {
            "id": "R2",
            "name": "Late reschedule fee",
            "category": "financial_rules",
            "statement": "Late reschedules incur a flat fee of $25.",
            "structured_facts": {"fee_cents": 2500},
            "source": {"person": "ada", "conversation_id": 201},
            "is_default": False,
            "reason": "Ada stated the reschedule fee",
        },
        {
            "id": "R3",
            "name": "Manager approval limit",
            "category": "approvals",
            "statement": "Refunds above $250 require manager approval.",
            "structured_facts": {
                "approval_limit_cents": 25000,
                "amounts_cents": [25000],
                "inclusive": False,
            },
            "source": {"person": "ben", "conversation_id": 202},
            "is_default": False,
            "reason": "Ben stated the approval limit",
        },
        {
            "id": "R4",
            "name": "Booking confirmation",
            "category": "communications",
            "statement": "Replies are plain and short and confirm the booking.",
            "structured_facts": {},
            "source": {"person": "ada", "conversation_id": 201},
            "is_default": False,
            "reason": "Ada stated the reply style",
        },
    ]
    previous = build_initial_mold(
        order=make_order(order_id="order-friday-1", product_id="friday-scheduling", client_name="Friday"),
        version="1.0.0",
        brief={"client_name": "Friday", "people": []},
        brief_conversation_id=200,
        tools=None,
        tools_conversation_id=None,
        answers=[],
        rules=rules,
        objectives=[],
        delivery_types=[],
        coverage={},
        defaults=[],
        warnings=[],
        now=NOW,
    )
    assert validate_mold_traceability(previous) == []
    previous_by_id = {rule["id"]: rule for rule in previous["rules"]}
    assert previous_by_id["R1"]["condition"]["value"] == 24

    change_text = (
        "Cancellation window changes from 24 hours to 48 hours. "
        "Late reschedule fee reduced by 5%. "
        "Manager approval limit drops to $100."
    )
    changed = build_change_mold(
        order=make_order(order_id="order-friday-2", product_id="friday-scheduling", client_name="Friday", request_text=change_text),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=203,
        change_text=change_text,
        followup_answers=[],
        unresolved_topics=[],
        defaults=[],
        now="2026-12-15T05:00:00.000Z",
    )
    assert validate_mold_traceability(changed) == []
    by_id = {rule["id"]: rule for rule in changed["rules"]}
    assert by_id["R1"]["status"] == "modified"
    assert by_id["R2"]["status"] == "modified"
    assert by_id["R3"]["status"] == "modified"
    assert by_id["R4"]["status"] == "preserved"
    assert changed["rule_changes"]["added"] == []
    assert changed["rule_changes"]["preserved"] == ["R4"]
    preserved_copy = copy.deepcopy(by_id["R4"])
    original_copy = copy.deepcopy(previous_by_id["R4"])
    preserved_copy.pop("status")
    original_copy.pop("status")
    assert preserved_copy == original_copy

    r1 = by_id["R1"]
    assert "48 hours" in r1["statement"]
    assert r1["structured_facts"]["hours"] == 48
    assert r1["structured_facts"]["window_hours"] == 48
    assert r1["structured_facts"]["window_value"] == 48
    assert r1["structured_facts"]["window_unit"] == "hours"
    assert r1["structured_facts"]["previous_hours"] == 24
    assert r1["condition"] == {"field": "window_hours", "operator": "<=", "value": 48}

    r2 = by_id["R2"]
    assert "5%" in r2["statement"]
    assert 5 in r2["structured_facts"]["percentages"]
    assert r2["structured_facts"]["fee_percent"] == 5
    assert r2["structured_facts"]["change_direction"] == "decrease"
    assert r2["structured_facts"]["fee_cents"] == 2500

    r3 = by_id["R3"]
    assert "$100" in r3["statement"]
    assert r3["structured_facts"]["approval_limit_cents"] == 10000
    assert r3["structured_facts"]["amounts_cents"] == [10000]
    assert r3["structured_facts"]["previous_approval_limit_cents"] == 25000
    assert r3["condition"] == {"field": "amount_cents", "operator": ">", "value": 10000}


def test_inventory_replenishment_threshold_and_limit_applied_and_added_when_unmatched():
    inventory_rules = [
        {
            "id": "R1",
            "name": "Reorder threshold",
            "category": "eligibility",
            "statement": "Reorder when stock falls to 20 units.",
            "structured_facts": {"reorder_threshold": 20},
            "source": {"person": "ada", "conversation_id": 301},
            "is_default": False,
            "reason": "Ada stated the reorder threshold",
        },
        {
            "id": "R2",
            "name": "Purchase approval limit",
            "category": "approvals",
            "statement": "Purchase orders above $250 require approval.",
            "structured_facts": {"approval_limit_cents": 25000, "amounts_cents": [25000]},
            "source": {"person": "ben", "conversation_id": 302},
            "is_default": False,
            "reason": "Ben stated the purchase approval limit",
        },
    ]
    previous = build_initial_mold(
        order=make_order(order_id="order-inv-1", product_id="inventory", client_name="Acme Supply"),
        version="1.0.0",
        brief={"client_name": "Acme Supply", "people": []},
        brief_conversation_id=300,
        tools=None,
        tools_conversation_id=None,
        answers=[],
        rules=inventory_rules,
        objectives=[],
        delivery_types=[],
        coverage={},
        defaults=[],
        warnings=[],
        now=NOW,
    )
    assert validate_mold_traceability(previous) == []
    change_text = (
        "Reorder threshold changes from 20 to 10 units; purchase approval limit rises to $500"
    )
    changed = build_change_mold(
        order=make_order(order_id="order-inv-2", product_id="inventory", client_name="Acme Supply", request_text=change_text),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=303,
        change_text=change_text,
        followup_answers=[],
        unresolved_topics=[],
        defaults=[],
        now="2026-12-15T06:00:00.000Z",
    )
    assert validate_mold_traceability(changed) == []
    by_id = {rule["id"]: rule for rule in changed["rules"]}
    assert by_id["R1"]["status"] == "modified"
    assert by_id["R1"]["structured_facts"]["reorder_threshold"] == 10
    assert by_id["R1"]["structured_facts"]["threshold_value"] == 10
    assert by_id["R1"]["structured_facts"]["previous_threshold_value"] == 20
    assert "10 units" in by_id["R1"]["statement"]
    assert by_id["R2"]["status"] == "modified"
    assert by_id["R2"]["structured_facts"]["approval_limit_cents"] == 50000
    assert by_id["R2"]["structured_facts"]["amounts_cents"] == [50000]
    assert "$500" in by_id["R2"]["statement"]
    assert changed["rule_changes"]["added"] == []

    unrelated_previous = build_initial_mold(
        order=make_order(order_id="order-inv-3", product_id="inventory", client_name="Acme Supply"),
        version="1.0.0",
        brief={"client_name": "Acme Supply", "people": []},
        brief_conversation_id=300,
        tools=None,
        tools_conversation_id=None,
        answers=[],
        rules=[
            {
                "id": "R1",
                "name": "Office supplies",
                "category": "general",
                "statement": "Office supplies are ordered monthly.",
                "structured_facts": {},
                "source": {"person": "ada", "conversation_id": 301},
                "is_default": False,
                "reason": "Ada stated the office supply schedule",
            }
        ],
        objectives=[],
        delivery_types=[],
        coverage={},
        defaults=[],
        warnings=[],
        now=NOW,
    )
    added_mold = build_change_mold(
        order=make_order(order_id="order-inv-4", product_id="inventory", client_name="Acme Supply", request_text=change_text),
        previous_mold=unrelated_previous,
        version="2.0.0",
        change_conversation_id=304,
        change_text=change_text,
        followup_answers=[],
        unresolved_topics=[],
        defaults=[],
        now="2026-12-15T06:10:00.000Z",
    )
    assert validate_mold_traceability(added_mold) == []
    added_rule_ids = [item["id"] for item in added_mold["rule_changes"]["added"]]
    assert len(added_rule_ids) == 2
    added_rules = [rule for rule in added_mold["rules"] if rule["status"] == "added"]
    assert all(rule["is_default"] is False for rule in added_rules)
    assert all(rule["source"]["conversation_id"] == 304 for rule in added_rules)
    assert any(
        rule["structured_facts"].get("reorder_threshold") == 10
        for rule in added_rules
    )
    assert any(
        rule["structured_facts"].get("approval_limit_cents") == 50000
        for rule in added_rules
    )
    assert added_mold["rule_changes"]["preserved"] == ["R1"]


def test_unattributed_followup_not_applied_and_resolved_followup_retires_default():
    previous = make_halden_v1(
        defaults=[
            {
                "id": "D-approval-boundary",
                "key": "approval_boundary",
                "category": "boundaries",
                "decision": "Amounts strictly above the limit require approval",
                "rationale": "No answer was recorded about the boundary",
                "risk": "Boundary may be off by one cent",
                "source": {"type": "default"},
                "is_default": True,
            },
            {
                "id": "D-base",
                "key": "base_default",
                "category": "general",
                "decision": "Existing default",
                "rationale": "Recorded earlier",
                "risk": "Still unconfirmed",
                "source": {"type": "default"},
                "is_default": True,
            },
            {
                # Duplicate id/key from an earlier corrupted version is deduped.
                "id": "D-approval-boundary",
                "key": "approval_boundary",
                "category": "boundaries",
                "decision": "Duplicate boundary default",
                "rationale": "Duplicate",
                "risk": "Duplicate risk",
                "source": {"type": "default"},
                "is_default": True,
            },
        ]
    )
    unattributed_followup = {
        "person_id": "tomas",
        "person_name": "Tomas Reyes",
        "category": "boundaries",
        "stage": "followup",
        "question": "Does $150 exactly require approval?",
        "answer": "Yes, $150 exactly requires approval too.",
        "topic": "approval_boundary",
        "resolved": True,
        "resolution": {"boundary_inclusive": True},
    }
    unattributed = build_change_mold(
        order=make_order(order_id="order-unattr", request_text=HOLIDAY_CHANGE_TEXT),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=1301,
        change_text=HOLIDAY_CHANGE_TEXT,
        followup_answers=[unattributed_followup],
        unresolved_topics=[],
        defaults=[],
        now="2026-12-15T06:20:00.000Z",
    )
    assert validate_mold_traceability(unattributed) == []
    by_id = {rule["id"]: rule for rule in unattributed["rules"]}
    assert by_id["R10"]["condition"] == {"field": "amount_cents", "operator": ">", "value": 15000}
    assert "boundary_inclusive" not in by_id["R10"]["structured_facts"]
    unattributed_clarification = unattributed["clarifications"][0]
    assert unattributed_clarification["resolved"] is False
    assert unattributed_clarification["is_default"] is True
    assert unattributed_clarification["source"] == {"type": "default"}
    assert unattributed_clarification["rationale"] and unattributed_clarification["risk"]
    uncertainty = next(
        item
        for item in unattributed["outstanding_uncertainties"]
        if item.get("topic") == "approval_boundary" or item.get("key") == "approval_boundary"
    )
    assert uncertainty["is_default"] is True
    assert uncertainty["unresolved"] is True
    assert uncertainty["risk"]

    attributed_followup = dict(unattributed_followup, conversation_id=1302)
    attributed = build_change_mold(
        order=make_order(order_id="order-attr", request_text=HOLIDAY_CHANGE_TEXT),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=1303,
        change_text=HOLIDAY_CHANGE_TEXT,
        followup_answers=[attributed_followup],
        unresolved_topics=[],
        defaults=[],
        now="2026-12-15T06:30:00.000Z",
    )
    assert validate_mold_traceability(attributed) == []
    attributed_by_id = {rule["id"]: rule for rule in attributed["rules"]}
    assert attributed_by_id["R10"]["condition"] == {
        "field": "amount_cents",
        "operator": ">=",
        "value": 15000,
    }
    default_ids = [item["id"] for item in attributed["defaults_and_assumptions"]]
    assert default_ids.count("D-approval-boundary") == 0
    assert "D-base" in default_ids
    uncertainty_ids = [item["id"] for item in attributed["outstanding_uncertainties"]]
    assert "D-approval-boundary" not in uncertainty_ids
    assert "D-base" in uncertainty_ids
    assert len(uncertainty_ids) == len(set(uncertainty_ids))


# ---------------------------------------------------------------------------
# Diffing
# ---------------------------------------------------------------------------


def test_diff_molds_handles_none_added_modified_removed_preserved():
    current = {
        "version": "1.0.0",
        "rules": [
            {"id": "R1", "statement": "Rule one", "status": "active"},
            {"id": "R2", "statement": "Rule two", "status": "active"},
        ],
    }
    initial_diff = diff_molds(None, current)
    assert initial_diff == {
        "previous_version": None,
        "version": "1.0.0",
        "modified": [],
        "added": [
            {"id": "R1", "statement": "Rule one"},
            {"id": "R2", "statement": "Rule two"},
        ],
        "removed": [],
        "preserved": [],
    }

    previous = {
        "version": "1.0.0",
        "rules": [
            {"id": "R1", "statement": "Rule one", "status": "active"},
            {"id": "R2", "statement": "Rule two", "status": "active"},
            {"id": "R3", "statement": "Rule three", "status": "active"},
        ],
    }
    new = {
        "version": "2.0.0",
        "rules": [
            {"id": "R1", "statement": "Rule one changed", "previous_statement": "Rule one", "status": "modified"},
            {"id": "R2", "statement": "Rule two", "status": "preserved"},
            {"id": "R4", "statement": "Rule four", "status": "added"},
        ],
    }
    result = diff_molds(previous, new)
    assert result == {
        "previous_version": "1.0.0",
        "version": "2.0.0",
        "modified": [
            {"id": "R1", "previous_statement": "Rule one", "statement": "Rule one changed"},
        ],
        "added": [{"id": "R4", "statement": "Rule four"}],
        "removed": [{"id": "R3", "statement": "Rule three"}],
        "preserved": ["R2"],
    }


# ---------------------------------------------------------------------------
# Validation and file output
# ---------------------------------------------------------------------------


def test_validate_mold_traceability_reports_problems():
    mold = make_halden_v1()
    assert validate_mold_traceability(mold) == []

    missing_field = copy.deepcopy(mold)
    missing_field.pop("outstanding_uncertainties")
    problems = validate_mold_traceability(missing_field)
    assert any("outstanding_uncertainties" in problem for problem in problems)

    bad_rule = copy.deepcopy(mold)
    bad_rule["rules"][0]["source"] = {"person": "ivy"}
    problems = validate_mold_traceability(bad_rule)
    assert any("R1" in problem and "conversation_id" in problem for problem in problems)

    bad_default_rule = copy.deepcopy(mold)
    bad_default_rule["rules"].append(
        {
            "id": "R-default",
            "name": "Default rule",
            "category": "general",
            "statement": "Something",
            "source": {"type": "default"},
            "is_default": True,
            "reason": "No answer",
            "rationale": "No answer",
            "status": "active",
        }
    )
    problems = validate_mold_traceability(bad_default_rule)
    assert any("R-default" in problem and "risk" in problem for problem in problems)

    bad_default = copy.deepcopy(mold)
    bad_default["defaults_and_assumptions"] = [
        {
            "id": "D-bad",
            "category": "general",
            "decision": "Assume something",
            "rationale": "No answer",
            "source": {"type": "default"},
            "is_default": False,
        }
    ]
    problems = validate_mold_traceability(bad_default)
    assert any("is_default" in problem for problem in problems)
    assert any("risk" in problem for problem in problems)

    bad_metric = copy.deepcopy(mold)
    bad_metric["rules"][0]["reason"] = ""
    problems = validate_mold_traceability(bad_metric)
    assert any("R1" in problem and "reason" in problem for problem in problems)

    not_json = copy.deepcopy(mold)
    not_json["discovery"]["unserializable"] = {1, 2, 3}
    problems = validate_mold_traceability(not_json)
    assert any("JSON-serializable" in problem for problem in problems)


def test_validate_mold_traceability_requires_change_history_on_change_molds():
    previous = make_halden_v1()
    changed = build_change_mold(
        order=make_order(order_id="order-007", request_text=HOLIDAY_CHANGE_TEXT),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=700,
        change_text=HOLIDAY_CHANGE_TEXT,
        followup_answers=[],
        unresolved_topics=[],
        defaults=[],
    )
    assert validate_mold_traceability(changed) == []

    no_history = copy.deepcopy(changed)
    no_history["change_history"] = []
    problems = validate_mold_traceability(no_history)
    assert any("change_history" in problem for problem in problems)

    missing_top_field = copy.deepcopy(changed)
    missing_top_field.pop("stakeholders")
    problems = validate_mold_traceability(missing_top_field)
    assert any("stakeholders" in problem for problem in problems)


def test_defaults_are_domain_neutral_without_domain_rules():
    mold = build_initial_mold(
        order=make_order(product_id="generic-product", client_name="Generic Client"),
        version="1.0.0",
        brief={"client_name": "Generic Client", "request_text": "Build a workflow desk", "people": []},
        brief_conversation_id=None,
        tools=None,
        tools_conversation_id=None,
        answers=[],
        rules=[],
        objectives=[],
        delivery_types=[],
        coverage={},
        defaults=[],
        warnings=[],
        now=NOW,
    )
    assert validate_mold_traceability(mold) == []
    default_sections = (
        "business_objectives",
        "delivery_types",
        "success_metrics",
        "approval_workflows",
        "financial_calculations",
        "error_handling_rules",
        "rule_precedence",
    )
    forbidden = ("refund", "credit", "label fee", "final sale", "final-sale", "defect")
    for section in default_sections:
        assert mold[section], f"{section} should contain marked defaults"
        for item in mold[section]:
            serialized = json.dumps(item).lower()
            for word in forbidden:
                assert word not in serialized, f"{section} default leaked domain term {word!r}: {item}"
            assert item["is_default"] is True
            assert item["source"] == {"type": "default"}
            assert item["rationale"] and item["risk"]
    financial = mold["financial_calculations"][0]
    assert "integer cents or Decimal" in financial["statement"]
    assert "round half-up" in financial["statement"]


def test_validate_mold_traceability_stronger_provenance_and_known_ids():
    previous = make_halden_v1()
    changed = build_change_mold(
        order=make_order(order_id="order-val-1", request_text=HOLIDAY_CHANGE_TEXT),
        previous_mold=previous,
        version="2.0.0",
        change_conversation_id=800,
        change_text=HOLIDAY_CHANGE_TEXT,
        followup_answers=[],
        unresolved_topics=[],
        defaults=[
            {
                "id": "D-validation-default",
                "key": "validation_default",
                "category": "general",
                "decision": "Keep the existing behavior until confirmed",
                "rationale": "No answer recorded for this detail",
                "risk": "The actual behavior may differ",
                "source": {"type": "default"},
                "is_default": True,
            }
        ],
        now="2026-12-15T07:00:00.000Z",
    )
    assert validate_mold_traceability(changed) == []
    known = set(changed["conversation_refs"])
    assert validate_mold_traceability(changed, known_conversation_ids=known) == []
    problems = validate_mold_traceability(changed, known_conversation_ids=known - {101})
    assert any("101" in problem and "known conversation ids" in problem for problem in problems)

    missing_change_source = copy.deepcopy(changed)
    modified = next(rule for rule in missing_change_source["rules"] if rule["status"] == "modified")
    modified["source"].pop("change", None)
    problems = validate_mold_traceability(missing_change_source)
    assert any(
        modified["id"] in problem and "source.change" in problem and "conversation_id" in problem
        for problem in problems
    )

    null_rule_cid = copy.deepcopy(changed)
    non_default = next(rule for rule in null_rule_cid["rules"] if not rule.get("is_default"))
    non_default["source"]["conversation_id"] = None
    problems = validate_mold_traceability(null_rule_cid)
    assert any(non_default["id"] in problem and "conversation_id" in problem for problem in problems)

    missing_rationale = copy.deepcopy(changed)
    missing_rationale["outstanding_uncertainties"][0].pop("rationale", None)
    problems = validate_mold_traceability(missing_rationale)
    assert any("outstanding_uncertainties" in problem and "rationale" in problem for problem in problems)

    missing_risk = copy.deepcopy(changed)
    missing_risk["outstanding_uncertainties"][0].pop("risk", None)
    problems = validate_mold_traceability(missing_risk)
    assert any("outstanding_uncertainties" in problem and "risk" in problem for problem in problems)

    section_mutations = {
        "source_request": lambda mold: mold["source_request"].pop("source", None),
        "input_schema": lambda mold: mold["input_schema"].pop("source", None),
        "service_contracts": lambda mold: mold["service_contracts"][0].pop("source", None),
        "stakeholders": lambda mold: mold["stakeholders"][0].pop("source", None),
        "change_history": lambda mold: mold["change_history"][0].pop("source", None),
    }
    for field, mutate in section_mutations.items():
        broken = copy.deepcopy(changed)
        mutate(broken)
        problems = validate_mold_traceability(broken)
        assert any(field in problem and "provenance" in problem for problem in problems), (
            field,
            problems,
        )


def test_write_mold_file_creates_directories_and_pretty_sorted_json(tmp_path: Path):
    mold = make_halden_v1()
    repo = tmp_path / "repo" / "product"
    path = write_mold_file(repo, mold)
    assert path == repo / "mold" / "v1.0.0.json"
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert json.loads(text) == mold
    assert text.splitlines()[1].strip().startswith('"approval_workflows"')
    # idempotent overwrite
    assert write_mold_file(repo, mold) == path
