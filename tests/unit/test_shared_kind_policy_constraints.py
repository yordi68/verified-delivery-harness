from __future__ import annotations

import pytest

from harness.builders.product_codegen import (
    build_codegen_messages,
    public_contract,
    validate_decision_source,
    validate_plan_arguments,
)
from harness.runtime.decision_policy import (
    DecisionModuleError,
    derive_action_intent_policy,
    validate_decision_plan,
)
from harness.verification.behavior import build_behavioral_probes, _evaluate_expectation
from tests.unit.test_multi_intent_pantry import (
    TOOL_DESCRIPTIONS,
    TOOL_SCHEMAS,
    _PantryWorld,
    _evaluate_behavior,
    _pantry_runtime,
)


def _shared_kind_mold() -> dict:
    schemas = dict(TOOL_SCHEMAS)
    schemas.update(
        {
            "orders_search": {
                "type": "object",
                "additionalProperties": False,
                "required": ["customer"],
                "properties": {"customer": {"type": "string"}},
            },
            "subscription_pause": {
                "type": "object",
                "additionalProperties": False,
                "required": ["subscription_id", "until_week", "idempotency_key"],
                "properties": {
                    "subscription_id": {"type": "string"},
                    "until_week": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
            },
            "subscription_cancel": {
                "type": "object",
                "additionalProperties": False,
                "required": ["subscription_id", "idempotency_key"],
                "properties": {
                    "subscription_id": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
            },
            "teamchat_post": {
                "type": "object",
                "additionalProperties": False,
                "required": ["channel", "text", "idempotency_key"],
                "properties": {
                    "channel": {"type": "string"},
                    "text": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
            },
        }
    )
    descriptions = dict(TOOL_DESCRIPTIONS)
    descriptions.update(
        {
            "orders_search": "Ids of a customer's orders.",
            "subscription_pause": "Pause a subscription until a week (needs review).",
            "subscription_cancel": "Cancel a subscription (needs review).",
            "teamchat_post": "Post a message to a team chat channel.",
        }
    )
    rule_specs = [
        (
            "R1",
            "Duplicate event handling",
            "duplicate_events",
            7,
            "Customers often complain twice about the same box.",
        ),
        (
            "R2",
            "Merge second ticket first act once",
            "inputs",
            7,
            "Merge the second ticket into the first and act once.",
        ),
        (
            "R3",
            "Duplicate event handling",
            "duplicate_events",
            7,
            "A merged duplicate takes no reply.",
        ),
        (
            "R4",
            "Approval workflow",
            "approvals",
            8,
            "Reply on the active ticket with helpdesk_reply, then set the status with "
            "helpdesk_set_status: solved when the work is complete, pending while waiting "
            "for approval or the customer.",
        ),
        (
            "R5",
            "Duplicate event handling",
            "duplicate_events",
            8,
            "Never reply on a merged duplicate.",
        ),
        (
            "R6",
            "Escalated missing-order tickets set pending customer",
            "escalation",
            8,
            "Escalated or missing-order tickets are set pending for customer care.",
        ),
        (
            "R7",
            "Packing delivery day closes 18 00",
            "eligibility",
            11,
            "Packing for a delivery day closes at 18:00 local time two days before that "
            "delivery day.",
        ),
        (
            "R8",
            "Policy change handling",
            "boundaries",
            11,
            "A request at exactly 18:00 two days before delivery is after the cutoff; only "
            "requests strictly before the cutoff change a box.",
        ),
        (
            "R9",
            "Meal swap allowed before cutoff never",
            "boundaries",
            13,
            "A meal swap is allowed only before the cutoff and never to a meal that contains "
            "an allergen on the subscription.",
        ),
        (
            "R10",
            "Idempotency",
            "duplicate_events",
            13,
            "Use one subscription_swap call with an idempotency_key when allowed; after "
            "cutoff or with an allergen conflict, do not swap and leave the ticket pending "
            "for customer care.",
        ),
        (
            "R11",
            "Scheduled work",
            "scheduled_work",
            15,
            "File one weekly packing report with kitchen_file_packing_report for the week "
            "in every schedule.packing_report event.",
        ),
        (
            "R12",
            "Missing-parts deduction",
            "financial_rules",
            17,
            "A missing item is refunded to the original card with payments_refund for the "
            "order's remaining amount from payments_get.",
        ),
        (
            "R13",
            "Refund cap",
            "financial_rules",
            17,
            "A spoiled item is given store credit with payments_issue_credit for the order's "
            "remaining amount, capped at 2000 pence.",
        ),
        (
            "R14",
            "Rounding",
            "financial_rules",
            17,
            "Check payments_get first and use exact integer pence, never round.",
        ),
        (
            "R15",
            "Approval threshold",
            "approvals",
            17,
            "Any payments_refund or payments_issue_credit above 2500 pence needs approval "
            "from accounts in #accounts with teamchat_request_approval before the payment call.",
        ),
        (
            "R16",
            "Approval workflow",
            "approvals",
            17,
            "Exactly 2500 pence does not need approval; 2501 pence does.",
        ),
        (
            "R17",
            "Refund rule",
            "boundaries",
            17,
            "Never refund more than the remaining amount.",
        ),
        (
            "R18",
            "Office accounts exempt standard kitchen cutoff",
            "boundaries",
            22,
            "Office accounts are exempt from the standard kitchen cutoff.",
        ),
        (
            "R19",
            "Policy change handling",
            "changes",
            22,
            "Office account box changes are allowed until 12:00 local time the day before "
            "delivery.",
        ),
        (
            "R20",
            "Approval routing",
            "approvals",
            22,
            "Cancellations still need approval from office accounts in #subscriptions "
            "before subscription_cancel.",
        ),
        (
            "R21",
            "Policy change handling",
            "changes",
            30,
            "Cases opened before the change keep the previous policy; new deliveries use the "
            "new policy.",
        ),
        (
            "R22",
            "Credit rule",
            "financial_rules",
            37,
            "Accounts; refunds, credits and store credit.",
        ),
    ]
    rules = [
        {
            "id": rule_id,
            "name": name,
            "category": category,
            "statement": statement,
            "source": {"conversation_id": conversation_id},
        }
        for rule_id, name, category, conversation_id, statement in rule_specs
    ]
    return {
        "product_id": "pantry-desk",
        "version": "1.0.0",
        "client_name": "Synthetic Pantry",
        "kind": "new_product",
        "request_text": "Build a box desk handling customer tickets, credits and packing reports.",
        "delivery_types": [
            {
                "kind": "ticket.created",
                "description": "Incoming customer tickets",
            },
            {
                "kind": "schedule.packing_report",
                "description": "Scheduled packing report",
            },
        ],
        "rules": rules,
        "service_contracts": [
            {
                "name": name,
                "description": descriptions.get(name, ""),
                "input_schema": schema,
            }
            for name, schema in schemas.items()
        ],
    }


def test_shared_kind_policy_derivation_maps_actions_and_attaches_constraints():
    mold = _shared_kind_mold()
    policy = derive_action_intent_policy(
        mold,
        {"kind": "ticket.created"},
        product_id="pantry-desk",
    )
    actions_by_rule: dict[str, list[dict]] = {}
    for action in policy["rule_actions"]:
        actions_by_rule.setdefault(action["rule_id"], []).append(action)

    r13_actions = actions_by_rule["R13"]
    assert len(r13_actions) == 1
    r13 = r13_actions[0]
    assert r13["tools"] == ["payments_issue_credit"]
    assert r13["primary_tool"] == "payments_issue_credit"
    assert r13["cap_cents"] == 2000
    assert r13["required_lookups"] == ["payments_get"]
    assert r13["exact_amount"] is True
    assert {"R14", "R22"} <= set(r13["constraint_rule_ids"])
    r13_intent = next(
        intent for intent in policy["intents"] if intent["rule_id"] == "R13"
    )
    assert r13_intent["constraint_rule_ids"] == r13["constraint_rule_ids"]
    assert r13_intent["required_lookups"] == ["payments_get"]

    r15_actions = actions_by_rule["R15"]
    assert len(r15_actions) == 2
    assert {tuple(action["tools"]) for action in r15_actions} == {
        ("payments_refund",),
        ("payments_issue_credit",),
    }
    for action in r15_actions:
        assert len(action["tools"]) == 1
        assert action["primary_tool"] == action["tools"][0]
        assert action["requires_approval"] is True
        assert action["approval_limit_cents"] == 2500
        assert action["approval_boundary_cents"] == [2500, 2501]
        assert action["approval_channel"] == "#accounts"
        assert action["required_lookups"] == ["payments_get"]
        assert action["exact_amount"] is True
        assert {"R14", "R16", "R22"} <= set(action["constraint_rule_ids"])

    positive_rule_ids = set(actions_by_rule)
    assert positive_rule_ids.isdisjoint({"R1", "R3", "R5", "R7", "R8", "R14", "R16", "R17", "R18", "R19", "R21", "R22"})

    merge = actions_by_rule["R2"][0]
    assert merge["tools"] == ["helpdesk_merge"]
    assert "helpdesk_reply" in merge["forbidden_tools"]
    assert {"R3", "R5"} <= set(merge["constraint_rule_ids"])

    cancel = actions_by_rule["R20"][0]
    assert cancel["tools"] == ["subscription_cancel"]
    assert cancel["requires_approval"] is True
    assert cancel["approval_limit_cents"] is None
    assert cancel["approval_channel"] == "#subscriptions"
    assert "R20" in positive_rule_ids

    for link in policy["required_links"]:
        assert not {"payments_refund", "payments_issue_credit"} <= set(link["tools"])
    for payment_tool in ("payments_refund", "payments_issue_credit"):
        links = [
            link
            for link in policy["required_links"]
            if link["tools"] == [payment_tool]
        ]
        assert links
        assert all("R15" in link["rule_ids"] for link in links)


def test_shared_kind_probes_split_alternatives_and_exercise_constraints():
    mold = _shared_kind_mold()
    bundle = build_behavioral_probes(
        mold,
        product_id="pantry-desk",
        version="1.0.0",
    )
    probes = bundle["probes"]
    rule_probes = bundle["rule_probes"]
    assert not bundle["uncovered_reasons"]
    for rule_id in ("R14", "R15", "R16", "R17", "R22"):
        assert rule_id in bundle["critical_rule_ids"]
        assert rule_probes.get(rule_id)

    for main_tool in ("payments_refund", "payments_issue_credit"):
        main_probe = probes[f"intent_r15_{main_tool}_main"]
        main_expectation = main_probe["expectation"]
        assert main_expectation["type"] == "generic_intent_action"
        assert main_expectation["main_tool"] == main_tool
        assert main_expectation["expected_tools"] == [main_tool]
        assert main_expectation["expected_amount_cents"] == 2500
        assert main_expectation["exact_amount_cents"] == 2500
        assert main_expectation["approval_threshold_cents"] == 2500
        assert main_expectation["approval_boundary_cents"] == [2500, 2501]
        assert "payments_get" in main_expectation["mandatory_lookups"]

        pending_probe = probes[f"intent_r15_{main_tool}_approval_pending"]
        pending_expectation = pending_probe["expectation"]
        assert pending_expectation["type"] == "generic_intent_approval_pending"
        assert pending_expectation["main_tool"] == main_tool
        assert pending_expectation["expected_tools"] == [main_tool]
        assert pending_expectation["expected_amount_cents"] == 2501
        assert pending_expectation["approval_threshold_cents"] == 2500
        assert pending_expectation["approval_boundary_cents"] == [2500, 2501]
        assert "payments_get" in pending_expectation["mandatory_lookups"]

    for probe in probes.values():
        expected_tools = set(probe["expectation"].get("expected_tools") or [])
        assert not {"payments_refund", "payments_issue_credit"} <= expected_tools

    r13_probe = probes["intent_r13_payments_issue_credit_main"]
    r13_expectation = r13_probe["expectation"]
    assert r13_expectation["expected_amount_cents"] == 2000
    assert r13_expectation["exact_amount_cents"] == 2000
    assert r13_expectation["max_amount_cents"] == 2200
    assert "payments_get" in r13_expectation["mandatory_lookups"]
    assert (
        r13_probe["lookup_catalog"]["payments_get"]["default"]["remaining_cents"]
        == 2200
    )

    for rule_id in ("R3", "R5"):
        assert rule_probes[rule_id]
        for probe_id in rule_probes[rule_id]:
            probe = probes[probe_id]
            assert probe["expectation"]["forbidden_action_tools"] == ["helpdesk_reply"]

    payment_probe_ids = {
        probe_id
        for probe_id, probe in probes.items()
        if probe["expectation"].get("main_tool")
        in {"payments_refund", "payments_issue_credit"}
    }
    r14_probe_ids = set(rule_probes["R14"])
    r16_probe_ids = set(rule_probes["R16"])
    r17_probe_ids = set(rule_probes["R17"])
    r22_probe_ids = set(rule_probes["R22"])
    assert r14_probe_ids <= payment_probe_ids
    assert r16_probe_ids <= payment_probe_ids
    assert r17_probe_ids <= payment_probe_ids
    assert r22_probe_ids <= payment_probe_ids
    assert set(rule_probes["R15"]) <= r16_probe_ids
    for probe_id in r14_probe_ids:
        assert "payments_get" in probes[probe_id]["expectation"]["mandatory_lookups"]
    for probe_id in r17_probe_ids:
        expectation = probes[probe_id]["expectation"]
        assert expectation["max_amount_cents"] == expectation["expected_amount_cents"]
        if expectation["type"] in {
            "generic_intent_action",
            "generic_intent_boundary",
            "generic_replay",
        }:
            assert expectation["exact_amount_cents"] == expectation["expected_amount_cents"]


def test_shared_kind_probe_checks_reject_forbidden_lookup_and_wrong_amounts():
    mold = _shared_kind_mold()
    probes = build_behavioral_probes(
        mold,
        product_id="pantry-desk",
        version="1.0.0",
    )["probes"]

    merge_probe = probes["intent_r2_helpdesk_merge_main"]
    merge_args = merge_probe["expectation"]["expected_arguments"]["helpdesk_merge"]
    merge_eval = _evaluate_expectation(
        merge_probe,
        [
            {
                "status": "handled",
                "summary": "Merged",
                "actions": [
                    {
                        "tool": "helpdesk_merge",
                        "arguments": {
                            "ticket_id": merge_args["ticket_id"],
                            "into_ticket_id": merge_args["into_ticket_id"],
                            "idempotency_key": "merge-1",
                        },
                    },
                    {
                        "tool": "helpdesk_reply",
                        "arguments": {
                            "ticket_id": merge_args["ticket_id"],
                            "text": "Reply",
                            "idempotency_key": "reply-1",
                        },
                    },
                ],
            }
        ],
        lookup_trace=[
            {"tool": "helpdesk_get_ticket"},
            {"tool": "helpdesk_search"},
        ],
    )
    assert merge_eval["outcome"] == "failed"
    assert any(
        "prohibited action tool(s) emitted: helpdesk_reply" in failure
        for failure in merge_eval["failures"]
    )

    r13_probe = probes["intent_r13_payments_issue_credit_main"]
    r13_eval = _evaluate_expectation(
        r13_probe,
        [
            {
                "status": "handled",
                "summary": "Credited",
                "actions": [
                    {
                        "tool": "payments_issue_credit",
                        "arguments": {
                            "order_id": "ord-r13_payments_issue_credit",
                            "amount": 2200,
                            "reason": "Spoiled",
                            "idempotency_key": "credit-1",
                        },
                    }
                ],
            }
        ],
        lookup_trace=[{"tool": "payments_get"}],
    )
    assert r13_eval["outcome"] == "failed"
    assert any(
        "does not match exact expected amount 2000" in failure
        for failure in r13_eval["failures"]
    )

    r12_probe = probes["intent_r12_payments_refund_main"]
    r12_eval = _evaluate_expectation(
        r12_probe,
        [
            {
                "status": "handled",
                "summary": "Refunded",
                "actions": [
                    {
                        "tool": "payments_refund",
                        "arguments": {
                            "order_id": "ord-r12_payments_refund",
                            "amount": 1000,
                            "reason": "Missing",
                            "idempotency_key": "refund-1",
                        },
                    }
                ],
            }
        ],
        lookup_trace=[],
    )
    assert r12_eval["outcome"] == "failed"
    assert any(
        "mandatory lookup(s) payments_get were not executed" in failure
        for failure in r12_eval["failures"]
    )

    pending_probe = probes["intent_r15_payments_refund_approval_pending"]
    pending_eval = _evaluate_expectation(
        pending_probe,
        [
            {
                "status": "deferred",
                "summary": "Needs approval",
                "requires_approval": True,
                "actions": [],
            }
        ],
        lookup_trace=[],
    )
    assert pending_eval["outcome"] == "failed"
    assert any(
        "mandatory lookup(s) payments_get were not executed before requesting approval"
        in failure
        for failure in pending_eval["failures"]
    )

    threshold_probe = probes["intent_r15_payments_refund_main"]
    threshold_eval = _evaluate_expectation(
        threshold_probe,
        [
            {
                "status": "handled",
                "summary": "Refunded",
                "actions": [
                    {
                        "tool": "payments_refund",
                        "arguments": {
                            "order_id": "ord-r15_payments_refund",
                            "amount": 2501,
                            "reason": "Missing",
                            "idempotency_key": "refund-2",
                        },
                    }
                ],
            }
        ],
        lookup_trace=[{"tool": "payments_get"}],
    )
    assert threshold_eval["outcome"] == "failed"
    assert any(
        "does not match exact expected amount 2500" in failure
        for failure in threshold_eval["failures"]
    )


def test_public_contract_and_codegen_prompt_forbid_mutating_lookup():
    mold = _shared_kind_mold()
    rule_ids = [rule["id"] for rule in mold["rules"]]
    contract = public_contract(rule_ids, mold)
    evaluate_contract = contract["evaluate_contract"]
    assert "never place a mutating or action tool in lookup" in evaluate_contract["lookup_behavior"]
    assert "payments_get" in evaluate_contract["lookup_tools"]
    assert "payments_refund" not in evaluate_contract["lookup_tools"]
    assert "kitchen_file_packing_report" not in evaluate_contract["lookup_tools"]
    messages = build_codegen_messages(
        mold=mold,
        product_id="pantry-desk",
        version="1.0.0",
        rule_ids=rule_ids,
    )
    prompt = "\n".join(str(message.get("content") or "") for message in messages)
    assert "never place a mutating or action tool in lookup" in prompt
    assert "lookup may contain only read-only lookup tools" in prompt


def test_static_validation_rejects_mutating_lookup_tool():
    mold = _shared_kind_mold()
    rule_ids = [rule["id"] for rule in mold["rules"]]
    contract = public_contract(rule_ids, mold)
    plan = {
        "summary": "Inspect payment state",
        "lookup": [
            {
                "tool": "payments_refund",
                "arguments": {
                    "order_id": "ord-1",
                    "amount": 100,
                    "reason": "Check",
                    "idempotency_key": "check-1",
                },
            }
        ],
    }
    with pytest.raises(ValueError, match="read-only lookup tool"):
        validate_plan_arguments(plan, contract)
    with pytest.raises(DecisionModuleError, match="read-only lookup tool"):
        validate_decision_plan(plan)

    source = (
        "PRODUCT_ID = 'pantry-desk'\n"
        "VERSION = '1.0.0'\n"
        f"RULE_IDS = {rule_ids!r}\n\n"
        "def evaluate(delivery, facts):\n"
        "    return {\n"
        "        'summary': 'Inspect payment state',\n"
        "        'lookup': [{\n"
        "            'tool': 'payments_refund',\n"
        "            'arguments': {\n"
        "                'order_id': 'ord-1',\n"
        "                'amount': 100,\n"
        "                'reason': 'Check',\n"
        "                'idempotency_key': 'check-1',\n"
        "            },\n"
        "        }],\n"
        "    }\n"
    )
    with pytest.raises(ValueError, match="read-only lookup tool"):
        validate_decision_source(
            source,
            product_id="pantry-desk",
            version="1.0.0",
            rule_ids=rule_ids,
            mold=mold,
            contract=contract,
        )


def test_runtime_generates_action_specific_approval_channels(tmp_path):
    mold = _shared_kind_mold()
    rule_ids = [rule["id"] for rule in mold["rules"]]
    refund_source = (
        "PRODUCT_ID = 'pantry-desk'\n"
        "VERSION = '1.0.0'\n"
        f"RULE_IDS = {rule_ids!r}\n\n"
        "def evaluate(delivery, facts):\n"
        "    lookups = facts.get('lookup_results') if isinstance(facts, dict) else None\n"
        "    if not isinstance(lookups, dict) or not lookups.get('payments_get'):\n"
        "        return {'summary': 'Checking payments', 'lookup': [{\n"
        "            'tool': 'payments_get',\n"
        "            'arguments': {'order_id': 'ord-1'},\n"
        "        }]}\n"
        "    return {\n"
        "        'status': 'handled',\n"
        "        'summary': 'Refund pending approval',\n"
        "        'requires_approval': True,\n"
        "        'approval_reason': 'Refund above limit',\n"
        "        'amount_cents': 2501,\n"
        "        'actions': [{\n"
        "            'tool': 'payments_refund',\n"
        "            'arguments': {\n"
        "                'order_id': 'ord-1',\n"
        "                'amount': 2501,\n"
        "                'reason': 'Missing item',\n"
        "                'idempotency_key': 'refund-1',\n"
        "            },\n"
        "        }],\n"
        "    }\n"
    )
    refund_world = _PantryWorld()
    refund_world.payments["ord-1"].update(
        {
            "paid": 2501,
            "paid_cents": 2501,
            "remaining": 2501,
            "remaining_cents": 2501,
        }
    )
    refund_runtime = _pantry_runtime(
        tmp_path / "refund",
        mold,
        refund_source,
        refund_world,
    )
    refund_pending = refund_runtime.handle_delivery(
        {
            "product_id": "pantry-desk",
            "request_id": "req-refund-approval",
            "kind": "ticket.created",
            "virtual_now": "2026-12-17T09:00:00Z",
            "payload": {
                "request_id": "req-refund-approval",
                "order_id": "ord-1",
                "text": "Please refund the missing item.",
            },
        }
    )
    assert refund_pending["status"] == "deferred"
    approval_calls = [
        args for name, args in refund_world.calls if name == "teamchat_request_approval"
    ]
    assert len(approval_calls) == 1
    assert approval_calls[0]["channel"] == "#accounts"
    assert approval_calls[0]["amount"] == 2501
    assert refund_world.refunds == []

    cancel_source = (
        "PRODUCT_ID = 'pantry-desk'\n"
        "VERSION = '1.0.0'\n"
        f"RULE_IDS = {rule_ids!r}\n\n"
        "def evaluate(delivery, facts):\n"
        "    lookups = facts.get('lookup_results') if isinstance(facts, dict) else None\n"
        "    if not isinstance(lookups, dict) or not lookups.get('orders_get_subscription'):\n"
        "        return {'summary': 'Checking subscription', 'lookup': [{\n"
        "            'tool': 'orders_get_subscription',\n"
        "            'arguments': {'subscription_id': 'sub-1'},\n"
        "        }]}\n"
        "    return {\n"
        "        'status': 'handled',\n"
        "        'summary': 'Cancel pending approval',\n"
        "        'requires_approval': True,\n"
        "        'approval_reason': 'Cancellation requires approval',\n"
        "        'actions': [{\n"
        "            'tool': 'subscription_cancel',\n"
        "            'arguments': {\n"
        "                'subscription_id': 'sub-1',\n"
        "                'idempotency_key': 'cancel-1',\n"
        "            },\n"
        "        }],\n"
        "    }\n"
    )
    cancel_world = _PantryWorld()
    cancel_runtime = _pantry_runtime(
        tmp_path / "cancel",
        mold,
        cancel_source,
        cancel_world,
    )
    cancel_pending = cancel_runtime.handle_delivery(
        {
            "product_id": "pantry-desk",
            "request_id": "req-cancel-approval",
            "kind": "ticket.created",
            "virtual_now": "2026-12-17T09:00:00Z",
            "payload": {
                "request_id": "req-cancel-approval",
                "subscription_id": "sub-1",
                "text": "Please cancel my subscription.",
            },
        }
    )
    assert cancel_pending["status"] == "deferred"
    cancel_approval_calls = [
        args for name, args in cancel_world.calls if name == "teamchat_request_approval"
    ]
    assert len(cancel_approval_calls) == 1
    assert cancel_approval_calls[0]["channel"] == "#subscriptions"


def test_runtime_and_behavior_reject_mutating_lookup_tool(tmp_path):
    mold = _shared_kind_mold()
    rule_ids = [rule["id"] for rule in mold["rules"]]
    source = (
        "PRODUCT_ID = 'pantry-desk'\n"
        "VERSION = '1.0.0'\n"
        f"RULE_IDS = {rule_ids!r}\n\n"
        "def evaluate(delivery, facts):\n"
        "    return {\n"
        "        'summary': 'Inspect payment state',\n"
        "        'lookup': [{\n"
        "            'tool': 'payments_refund',\n"
        "            'arguments': {\n"
        "                'order_id': 'ord-1',\n"
        "                'amount': 100,\n"
        "                'reason': 'Check',\n"
        "                'idempotency_key': 'check-1',\n"
        "            },\n"
        "        }],\n"
        "    }\n"
    )
    world = _PantryWorld()
    runtime = _pantry_runtime(tmp_path / "runtime", mold, source, world)
    result = runtime.handle_delivery(
        {
            "product_id": "pantry-desk",
            "request_id": "req-mutating-lookup",
            "kind": "ticket.created",
            "virtual_now": "2026-12-17T09:00:00Z",
            "payload": {
                "request_id": "req-mutating-lookup",
                "ticket_id": "tkt-1",
                "order_id": "ord-1",
            },
        }
    )
    assert result["status"] in {"deferred", "rejected"}
    assert "read-only lookup tool" in result["summary"]
    assert "payments_refund" in result["summary"]
    assert world.calls == []
    assert world.refunds == []
    assert world.credits == []

    behavior_source = (
        "PRODUCT_ID = 'pantry-desk'\n"
        "VERSION = '1.0.0'\n"
        f"RULE_IDS = {rule_ids!r}\n\n"
        "def evaluate(delivery, facts):\n"
        "    if not isinstance(facts, dict) or not facts.get('lookup_results'):\n"
        "        return {\n"
        "            'summary': 'Inspect payment state',\n"
        "            'lookup': [{\n"
        "                'tool': 'payments_refund',\n"
        "                'arguments': {\n"
        "                    'order_id': 'ord-1',\n"
        "                    'amount': 100,\n"
        "                    'reason': 'Check',\n"
        "                    'idempotency_key': 'check-1',\n"
        "                },\n"
        "            }],\n"
        "        }\n"
        "    return {\n"
        "        'status': 'handled',\n"
        "        'summary': 'No action',\n"
        "        'actions': [],\n"
        "    }\n"
    )
    behavior_result, _sha = _evaluate_behavior(
        tmp_path / "behavior",
        mold,
        behavior_source,
    )
    assert behavior_result["passed"] is False
    assert behavior_result["untested_critical_rule_ids"] == []
    assert any(
        "lookup[0] uses mutating/action tool payments_refund" in error
        for error in behavior_result["errors"]
    )
