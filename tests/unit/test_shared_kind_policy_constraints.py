from __future__ import annotations

import json
import re
from pathlib import Path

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
from harness.verification.behavior import (
    _evaluate_expectation,
    build_behavioral_probes,
    evaluate_candidate_behavior,
)
from harness.verification.fixtures import write_candidate_repo
from tests.unit.test_multi_intent_pantry import (
    TOOL_DESCRIPTIONS,
    TOOL_SCHEMAS,
    _PantryWorld,
    _evaluate_behavior,
    _pantry_runtime,
)


def _shared_kind_mold(approval_limit_cents: int = 2500) -> dict:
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
            f"Any payments_refund or payments_issue_credit above {approval_limit_cents} pence needs approval "
            "from accounts in #accounts with teamchat_request_approval before the payment call.",
        ),
        (
            "R16",
            "Approval workflow",
            "approvals",
            17,
            f"Exactly {approval_limit_cents} pence does not need approval; "
            f"{approval_limit_cents + 1} pence does.",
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


def _pantry_decision_source(
    mold: dict,
    *,
    extra_lookups: tuple[str, ...] = (),
) -> str:
    rule_ids = [rule["id"] for rule in mold["rules"]]
    limit = 2500
    for rule in mold["rules"]:
        match = re.search(r"above (\d+) pence", str(rule.get("statement") or ""))
        if match is not None:
            limit = int(match.group(1))
            break
    source = (
        'PRODUCT_ID = "pantry-desk"\n'
        'VERSION = "1.0.0"\n'
        f"RULE_IDS = {rule_ids!r}\n"
        f"APPROVAL_LIMIT_CENTS = {limit}\n\n"
        "def _idem(request_id, tag):\n"
        "    return str(request_id) + ':' + str(tag)\n\n"
        "def _reply_status(ticket_id, request_id, status):\n"
        "    return [\n"
        "        {\n"
        "            'tool': 'helpdesk_reply',\n"
        "            'arguments': {\n"
        "                'ticket_id': ticket_id,\n"
        "                'text': 'We have reviewed your request.',\n"
        "                'idempotency_key': _idem(request_id, 'reply'),\n"
        "            },\n"
        "        },\n"
        "        {\n"
        "            'tool': 'helpdesk_set_status',\n"
        "            'arguments': {\n"
        "                'ticket_id': ticket_id,\n"
        "                'status': status,\n"
        "                'idempotency_key': _idem(request_id, 'status'),\n"
        "            },\n"
        "        },\n"
        "    ]\n\n"
        "def _lookup(tool, arguments, summary):\n"
        "    return {'status': 'deferred', 'summary': summary, 'lookup': [{'tool': tool, 'arguments': arguments}]}\n\n"
        "def _remaining(payments):\n"
        "    for key in ('remaining_cents', 'remaining', 'paid_cents', 'paid', 'amount_paid_cents'):\n"
        "        value = payments.get(key) if isinstance(payments, dict) else None\n"
        "        if isinstance(value, int) and not isinstance(value, bool):\n"
        "            return value\n"
        "    return 0\n\n"
        "def _decision_label(facts):\n"
        "    approval = facts.get('approval') if isinstance(facts, dict) else None\n"
        "    if not isinstance(approval, dict):\n"
        "        return ''\n"
        "    raw = approval.get('decision')\n"
        "    if raw is None:\n"
        "        raw = approval.get('status')\n"
        "    text = str(raw or '').strip().lower()\n"
        "    if text.startswith('approv'):\n"
        "        return 'approved'\n"
        "    if text.startswith('reject') or text in {'denied', 'deny', 'declined'}:\n"
        "        return 'rejected'\n"
        "    return ''\n\n"
        "def evaluate(delivery, facts):\n"
        "    delivery = delivery if isinstance(delivery, dict) else {}\n"
        "    facts = facts if isinstance(facts, dict) else {}\n"
        "    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}\n"
        "    lookups = facts.get('lookup_results') if isinstance(facts.get('lookup_results'), dict) else {}\n"
        "    request_id = str(delivery.get('request_id') or payload.get('request_id') or '').strip()\n"
        "    kind = str(delivery.get('kind') or '').strip()\n"
        "    if not request_id:\n"
        "        return {'status': 'rejected', 'summary': 'request_id is required', 'actions': []}\n"
        "    if kind in {'schedule.packing_report', 'schedule.packing_due'}:\n"
        "        week = str(payload.get('week') or '2026-W52')\n"
        "        return {\n"
        "            'status': 'handled',\n"
        "            'summary': 'Filed the weekly packing report.',\n"
        "            'actions': [{\n"
        "                'tool': 'kitchen_file_packing_report',\n"
        "                'arguments': {\n"
        "                    'week': week,\n"
        "                    'summary': 'Weekly packing report',\n"
        "                    'idempotency_key': _idem(request_id, 'report'),\n"
        "                },\n"
        "            }],\n"
        "        }\n"
        "    ticket_id = str(payload.get('ticket_id') or '').strip()\n"
        "    if not ticket_id:\n"
        "        return {'status': 'rejected', 'summary': 'ticket_id is required', 'actions': []}\n"
        "    if not isinstance(lookups.get('helpdesk_get_ticket'), dict):\n"
        "        return _lookup('helpdesk_get_ticket', {'ticket_id': ticket_id}, 'Looking up the ticket.')\n"
        "    ticket = lookups.get('helpdesk_get_ticket') or {}\n"
        "    raw_text = str(ticket.get('text') or '')\n"
        "    text = raw_text.lower()\n"
        "    order_id = str(payload.get('order_id') or ticket.get('order_id') or '').strip()\n"
        "    subscription_id = str(payload.get('subscription_id') or '').strip()\n"
        "    decision = _decision_label(facts)\n"
        "    if 'duplicate' in text or 'merge' in text or 'complain twice' in text:\n"
        "        if not isinstance(lookups.get('helpdesk_search'), dict):\n"
        "            return _lookup('helpdesk_search', {'query': order_id or ticket_id}, 'Searching duplicate tickets.')\n"
        "        search = lookups.get('helpdesk_search') or {}\n"
        "        into_ticket = ''\n"
        "        for candidate in search.get('ticket_ids') or search.get('ids') or []:\n"
        "            if str(candidate) != ticket_id:\n"
        "                into_ticket = str(candidate)\n"
        "                break\n"
        "        if not into_ticket:\n"
        "            into_ticket = str(ticket.get('duplicate_of_ticket_id') or ticket.get('original_ticket_id') or ticket.get('duplicate_of') or ticket_id)\n"
        "        return {\n"
        "            'status': 'handled',\n"
        "            'summary': 'Merged the duplicate ticket.',\n"
        "            'actions': [{\n"
        "                'tool': 'helpdesk_merge',\n"
        "                'arguments': {\n"
        "                    'ticket_id': ticket_id,\n"
        "                    'into_ticket_id': into_ticket,\n"
        "                    'idempotency_key': _idem(request_id, 'merge'),\n"
        "                },\n"
        "            }],\n"
        "        }\n"
        "    if 'escalat' in text:\n"
        "        return {\n"
        "            'status': 'handled',\n"
        "            'summary': 'Escalated the ticket to customer care.',\n"
        "            'actions': [_reply_status(ticket_id, request_id, 'pending')[1]],\n"
        "        }\n"
        "    if 'swap' in text:\n"
        "        if not isinstance(lookups.get('orders_get_subscription'), dict):\n"
        "            return _lookup('orders_get_subscription', {'subscription_id': subscription_id}, 'Looking up the subscription.')\n"
        "        if not isinstance(lookups.get('kitchen_get_cutoffs'), dict):\n"
        "            return _lookup('kitchen_get_cutoffs', {}, 'Looking up the packing cutoff.')\n"
        "        subscription = lookups.get('orders_get_subscription') or {}\n"
        "        delivered = str(subscription.get('next_delivery') or subscription.get('delivered_at') or '')\n"
        "        now = str(delivery.get('virtual_now') or facts.get('virtual_now') or '')\n"
        "        before_cutoff = not delivered or not now or delivered > now\n"
        "        allergens = subscription.get('allergens') if isinstance(subscription.get('allergens'), list) else []\n"
        "        meal = str(payload.get('meal') or '')\n"
        "        if not meal and 'meal to ' in raw_text:\n"
        "            meal = raw_text.split('meal to ', 1)[1].split('.')[0].strip()\n"
        "        if not meal and 'swap to ' in raw_text:\n"
        "            meal = raw_text.split('swap to ', 1)[1].split('.')[0].strip()\n"
        "        if not meal:\n"
        "            meal = 'Probe Meal'\n"
        "        allergen_conflict = any(\n"
        "            isinstance(item, str) and item.lower() and item.lower() in meal.lower()\n"
        "            for item in allergens\n"
        "        )\n"
        "        if not before_cutoff or allergen_conflict:\n"
        "            return {\n"
        "                'status': 'handled',\n"
        "                'summary': 'Swap not allowed; left the ticket pending.',\n"
        "                'actions': _reply_status(ticket_id, request_id, 'pending'),\n"
        "            }\n"
        "        if decision == 'rejected':\n"
        "            return {'status': 'handled', 'summary': 'Swap rejected.', 'actions': []}\n"
        "        if decision != 'approved':\n"
        "            return {\n"
        "                'status': 'deferred',\n"
        "                'summary': 'Swap requires review.',\n"
        "                'requires_approval': True,\n"
        "                'approval_reason': 'Swap requires review',\n"
        "                'actions': [],\n"
        "            }\n"
        "        return {\n"
        "            'status': 'handled',\n"
        "            'summary': 'Swapped the meal.',\n"
        "            'actions': [\n"
        "                {\n"
        "                    'tool': 'subscription_swap',\n"
        "                    'arguments': {\n"
        "                        'subscription_id': subscription_id or str(subscription.get('subscription_id') or ''),\n"
        "                        'meal': meal,\n"
        "                        'idempotency_key': _idem(request_id, 'swap'),\n"
        "                    },\n"
        "                },\n"
        "                *_reply_status(ticket_id, request_id, 'solved'),\n"
        "            ],\n"
        "        }\n"
        "    if 'cancel' in text and 'subscription' in text:\n"
        "        if not isinstance(lookups.get('orders_get_subscription'), dict):\n"
        "            return _lookup('orders_get_subscription', {'subscription_id': subscription_id}, 'Looking up the subscription.')\n"
        "        subscription = lookups.get('orders_get_subscription') or {}\n"
        "        if decision == 'rejected':\n"
        "            return {'status': 'handled', 'summary': 'Cancellation rejected.', 'actions': []}\n"
        "        if decision != 'approved':\n"
        "            return {\n"
        "                'status': 'deferred',\n"
        "                'summary': 'Cancellation requires approval.',\n"
        "                'requires_approval': True,\n"
        "                'approval_reason': 'Cancellation requires approval',\n"
        "                'actions': [],\n"
        "            }\n"
        "        return {\n"
        "            'status': 'handled',\n"
        "            'summary': 'Cancelled the subscription.',\n"
        "            'actions': [\n"
        "                {\n"
        "                    'tool': 'subscription_cancel',\n"
        "                    'arguments': {\n"
        "                        'subscription_id': subscription_id or str(subscription.get('subscription_id') or ''),\n"
        "                        'idempotency_key': _idem(request_id, 'cancel'),\n"
        "                    },\n"
        "                },\n"
        "                *_reply_status(ticket_id, request_id, 'solved'),\n"
        "            ],\n"
        "        }\n"
        "    if 'missing' in text or 'spoiled' in text or 'credit' in text:\n"
        "        if not isinstance(lookups.get('helpdesk_search'), dict):\n"
        "            return _lookup('helpdesk_search', {'query': order_id or ticket_id}, 'Searching related tickets.')\n"
        "        if not isinstance(lookups.get('orders_get'), dict):\n"
        "            return _lookup('orders_get', {'order_id': order_id}, 'Looking up the order.')\n"
        "        if not isinstance(lookups.get('payments_get'), dict):\n"
        "            return _lookup('payments_get', {'order_id': order_id}, 'Looking up payments.')\n"
        "        payments = lookups.get('payments_get') or {}\n"
        "        remaining = _remaining(payments)\n"
        "        is_credit = 'spoiled' in text or 'store credit' in text or 'payments_issue_credit' in text\n"
        "        tool = 'payments_issue_credit' if is_credit else 'payments_refund'\n"
        "        if remaining <= 0:\n"
        "            return {'status': 'handled', 'summary': 'Nothing to pay.', 'actions': []}\n"
        "        if remaining > APPROVAL_LIMIT_CENTS and decision != 'approved':\n"
        "            if decision == 'rejected':\n"
        "                return {'status': 'handled', 'summary': 'Payment rejected.', 'actions': []}\n"
        "            return {\n"
        "                'status': 'deferred',\n"
        "                'summary': 'Payment requires approval.',\n"
        "                'requires_approval': True,\n"
        "                'approval_reason': 'Payment above limit',\n"
        "                'amount_cents': remaining,\n"
        "                'actions': [],\n"
        "            }\n"
        "        amount = min(remaining, 2000) if is_credit else remaining\n"
        "        reason = 'Spoiled item' if is_credit else 'Missing item'\n"
        "        return {\n"
        "            'status': 'handled',\n"
        "            'summary': 'Issued payment for the ticket.',\n"
        "            'amount_cents': amount,\n"
        "            'actions': [\n"
        "                {\n"
        "                    'tool': tool,\n"
        "                    'arguments': {\n"
        "                        'order_id': order_id,\n"
        "                        'amount': amount,\n"
        "                        'reason': reason,\n"
        "                        'idempotency_key': _idem(request_id, 'payment'),\n"
        "                    },\n"
        "                },\n"
        "                *_reply_status(ticket_id, request_id, 'solved'),\n"
        "            ],\n"
        "        }\n"
        "    return {\n"
        "        'status': 'handled',\n"
        "        'summary': 'Completed the ticket.',\n"
        "        'actions': _reply_status(ticket_id, request_id, 'solved'),\n"
        "    }\n"
    )
    if extra_lookups:
        lines = []
        for tool in extra_lookups:
            arguments = (
                "{'approval_id': 'ap-probe-existing'}"
                if tool == "teamchat_get_approval"
                else "{}"
            )
            lines.append(
                f"        if not isinstance(lookups.get('{tool}'), dict):\n"
                f"            return _lookup('{tool}', {arguments}, 'Checking lookup.')\n"
            )
        marker = "        if not isinstance(lookups.get('payments_get'), dict):\n"
        source = source.replace(marker, "".join(lines) + marker)
    return source


def _lookup_only_source(mold: dict, tools: list[tuple[str, str]]) -> str:
    rule_ids = [rule["id"] for rule in mold["rules"]]
    lines = []
    for tool, arguments in tools:
        lines.append(
            f"    if '{tool}' not in lookups:\n"
            f"        return {{'summary': 'Checking lookup.', 'lookup': [{{'tool': '{tool}', 'arguments': {arguments}}}]}}\n"
        )
    return (
        "PRODUCT_ID = 'pantry-desk'\n"
        "VERSION = '1.0.0'\n"
        f"RULE_IDS = {rule_ids!r}\n\n"
        "def evaluate(delivery, facts):\n"
        "    lookups = facts.get('lookup_results') if isinstance(facts, dict) else {}\n"
        "    if not isinstance(lookups, dict):\n"
        "        lookups = {}\n"
        + "".join(lines)
        + "    return {'status': 'handled', 'summary': 'Looked up.', 'actions': []}\n"
    )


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

    assert policy["required_links"]
    for link in policy["required_links"]:
        assert set(link["tools"]) == {"helpdesk_reply", "helpdesk_set_status"}
        assert link.get("sequence")
        assert not {"payments_refund", "payments_issue_credit"} <= set(link["tools"])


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
    assert any(
        "required companion action tool(s) helpdesk_reply, helpdesk_set_status were not emitted"
        in failure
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


def test_shared_kind_correct_pantry_candidate_passes_all_probes(tmp_path):
    mold = _shared_kind_mold()
    source = _pantry_decision_source(mold)
    result, sha = _evaluate_behavior(tmp_path, mold, source)
    assert result["passed"] is True, result["errors"][:20]
    assert result["candidate_sha"] == sha
    assert result["failed_rule_ids"] == []
    assert result["uncovered_rule_ids"] == []
    assert result["untested_critical_rule_ids"] == []
    probe_ids = {probe["probe_id"] for probe in result["probes"]}
    assert "intent_r4_helpdesk_reply_main" not in probe_ids
    assert "intent_r6_helpdesk_set_status_main" in probe_ids
    bundle = build_behavioral_probes(
        mold,
        product_id="pantry-desk",
        version="1.0.0",
    )
    assert set(bundle["rule_probes"]["R4"])
    assert all(
        probe_id in bundle["probes"] for probe_id in bundle["rule_probes"]["R4"]
    )
    search_catalog = bundle["probes"]["intent_r2_helpdesk_merge_main"][
        "lookup_catalog"
    ]["helpdesk_search"]
    assert search_catalog["default"]["ticket_ids"]
    r6_probe = bundle["probes"]["intent_r6_helpdesk_set_status_main"]
    assert r6_probe["delivery"]["payload"]["ticket_id"]
    assert r6_probe["lookup_catalog"]["helpdesk_get_ticket"]["default"]["text"] == (
        "This ticket is escalated to customer care."
    )
    assert r6_probe["expectation"]["expected_arguments"]["helpdesk_set_status"][
        "status"
    ] == "pending"
    assert set(r6_probe["expectation"]["forbidden_action_tools"]) >= {
        "payments_refund",
        "payments_issue_credit",
    }
    r12_probe = bundle["probes"]["intent_r12_payments_refund_main"]
    assert r12_probe["expectation"]["expected_tools"] == ["payments_refund"]
    assert set(r12_probe["expectation"]["required_companion_tools"]) == {
        "helpdesk_reply",
        "helpdesk_set_status",
    }
    assert bundle["rule_probes"]["R4"]
    contract = public_contract(
        [rule["id"] for rule in mold["rules"]],
        mold,
    )
    assert contract["evaluate_contract"]["lookup_rounds"] >= 5
    assert "up to 5 lookup rounds" in contract["evaluate_contract"]["lookup_behavior"]


def test_shared_kind_probe_evaluator_supports_five_lookup_rounds_and_rejects_six(tmp_path):
    mold = _shared_kind_mold()
    five_source = _pantry_decision_source(mold, extra_lookups=("policy_list",))
    five, _sha = _evaluate_behavior(tmp_path / "five", mold, five_source)
    assert five["passed"] is True, five["errors"][:20]
    six_source = _pantry_decision_source(
        mold,
        extra_lookups=("policy_list", "teamchat_get_approval"),
    )
    six, _sha = _evaluate_behavior(tmp_path / "six", mold, six_source)
    assert six["passed"] is False
    assert any("lookup loop did not converge" in error for error in six["errors"])


def test_shared_kind_lookup_round_limit_is_consistent_across_contract_sample_and_runtime(tmp_path):
    mold = _shared_kind_mold()
    rule_ids = [rule["id"] for rule in mold["rules"]]
    contract = public_contract(rule_ids, mold)
    assert contract["evaluate_contract"]["lookup_rounds"] == 5
    assert "up to 5 lookup rounds" in contract["evaluate_contract"]["lookup_behavior"]
    five_source = _pantry_decision_source(mold, extra_lookups=("policy_list",))
    validate_decision_source(
        five_source,
        product_id="pantry-desk",
        version="1.0.0",
        rule_ids=rule_ids,
        mold=mold,
        contract=contract,
    )
    tools = [
        ("helpdesk_get_ticket", "{'ticket_id': 'tkt-1'}"),
        ("helpdesk_search", "{'query': 'ord-1'}"),
        ("orders_get", "{'order_id': 'ord-1'}"),
        ("policy_list", "{}"),
        ("payments_get", "{'order_id': 'ord-1'}"),
    ]
    world_five = _PantryWorld()
    runtime_five = _pantry_runtime(
        tmp_path / "runtime-five",
        mold,
        _lookup_only_source(mold, tools),
        world_five,
    )
    five_result = runtime_five.handle_delivery(
        {
            "product_id": "pantry-desk",
            "request_id": "req-five",
            "kind": "ticket.created",
            "virtual_now": "2026-12-17T09:00:00Z",
            "payload": {
                "request_id": "req-five",
                "ticket_id": "tkt-1",
                "order_id": "ord-1",
            },
        }
    )
    assert five_result == {"status": "handled", "summary": "Looked up."}
    assert [name for name, _args in world_five.calls] == [tool for tool, _args in tools]
    six_tools = [
        *tools,
        ("teamchat_get_approval", "{'approval_id': 'ap-1'}"),
    ]
    world_six = _PantryWorld()
    runtime_six = _pantry_runtime(
        tmp_path / "runtime-six",
        mold,
        _lookup_only_source(mold, six_tools),
        world_six,
    )
    six_result = runtime_six.handle_delivery(
        {
            "product_id": "pantry-desk",
            "request_id": "req-six",
            "kind": "ticket.created",
            "virtual_now": "2026-12-17T09:00:00Z",
            "payload": {
                "request_id": "req-six",
                "ticket_id": "tkt-1",
                "order_id": "ord-1",
            },
        }
    )
    assert six_result["status"] == "deferred"
    assert "exceeded lookup rounds" in six_result["summary"]
    assert [name for name, _args in world_six.calls] == [tool for tool, _args in tools]


def test_shared_kind_faulty_pantry_candidates_fail(tmp_path):
    mold = _shared_kind_mold()
    base = _pantry_decision_source(mold)
    uncapped = base.replace(
        "        amount = min(remaining, 2000) if is_credit else remaining\n",
        "        amount = remaining\n",
    )
    assert uncapped != base
    uncapped_result, _sha = _evaluate_behavior(
        tmp_path / "uncapped",
        mold,
        uncapped,
    )
    assert uncapped_result["passed"] is False
    assert "R13" in uncapped_result["failed_rule_ids"]
    assert any(
        "exact expected amount 2000" in error for error in uncapped_result["errors"]
    )

    ignored = base.replace(
        "        if remaining > APPROVAL_LIMIT_CENTS and decision != 'approved':\n",
        "        if False:\n",
    )
    assert ignored != base
    ignored_result, _sha = _evaluate_behavior(
        tmp_path / "ignored-approval",
        mold,
        ignored,
    )
    assert ignored_result["passed"] is False
    assert "R15" in ignored_result["failed_rule_ids"]

    merge_reply = base.replace(
        "            'summary': 'Merged the duplicate ticket.',\n"
        "            'actions': [{\n"
        "                'tool': 'helpdesk_merge',\n",
        "            'summary': 'Merged the duplicate ticket.',\n"
        "            'actions': [{\n"
        "                'tool': 'helpdesk_reply',\n"
        "                'arguments': {'ticket_id': ticket_id, 'text': 'Duplicate', "
        "'idempotency_key': _idem(request_id, 'dup-reply')},\n"
        "            }, {\n"
        "                'tool': 'helpdesk_merge',\n",
    )
    assert merge_reply != base
    merge_result, _sha = _evaluate_behavior(
        tmp_path / "merge-reply",
        mold,
        merge_reply,
    )
    assert merge_result["passed"] is False
    assert "R3" in merge_result["failed_rule_ids"]

    escalation_solved = base.replace(
        "            'summary': 'Escalated the ticket to customer care.',\n"
        "            'actions': [_reply_status(ticket_id, request_id, 'pending')[1]],\n",
        "            'summary': 'Escalated the ticket to customer care.',\n"
        "            'actions': [_reply_status(ticket_id, request_id, 'solved')[1]],\n",
    )
    assert escalation_solved != base
    solved_result, _sha = _evaluate_behavior(
        tmp_path / "escalation-solved",
        mold,
        escalation_solved,
    )
    assert solved_result["passed"] is False
    assert "R6" in solved_result["failed_rule_ids"]
    assert any(
        "does not match expected 'pending'" in error
        for error in solved_result["errors"]
    )

    escalation_payment = base.replace(
        "            'summary': 'Escalated the ticket to customer care.',\n"
        "            'actions': [_reply_status(ticket_id, request_id, 'pending')[1]],\n",
        "            'summary': 'Escalated the ticket to customer care.',\n"
        "            'actions': [\n"
        "                {\n"
        "                    'tool': 'payments_refund',\n"
        "                    'arguments': {'order_id': order_id, 'amount': 100, 'reason': 'Escalated', "
        "'idempotency_key': _idem(request_id, 'esc-pay')},\n"
        "                },\n"
        "                _reply_status(ticket_id, request_id, 'pending')[1],\n"
        "            ],\n",
    )
    assert escalation_payment != base
    payment_result, _sha = _evaluate_behavior(
        tmp_path / "escalation-payment",
        mold,
        escalation_payment,
    )
    assert payment_result["passed"] is False
    assert "R6" in payment_result["failed_rule_ids"]
    assert any(
        "prohibited action tool(s) emitted: payments_refund" in error
        for error in payment_result["errors"]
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


def _current_pantry_artifacts() -> tuple[dict, str]:
    root = (
        Path(__file__).resolve().parents[2].parent
        / "delivery-harness"
        / "var"
        / "friday-v17"
    )
    mold_path = root / "pantry-v1-current-mold.json"
    source_path = root / "pantry-v1-current-decision.py"
    if not mold_path.is_file() or not source_path.is_file():
        pytest.skip("current pantry failing artifacts not present beside worktree")
    return (
        json.loads(mold_path.read_text(encoding="utf-8")),
        source_path.read_text(encoding="utf-8"),
    )


def test_current_pantry_artifact_policy_and_probe_regressions():
    mold, _source = _current_pantry_artifacts()
    product_id = "pantry-fixture-synthetic"
    version = "1.0.0"
    policy = derive_action_intent_policy(
        mold,
        {"kind": "ticket.created"},
        product_id=product_id,
    )
    actions_by_rule: dict[str, list[dict]] = {}
    for action in policy["rule_actions"]:
        actions_by_rule.setdefault(action["rule_id"], []).append(action)
    bundle = build_behavioral_probes(
        mold,
        product_id=product_id,
        version=version,
    )
    probes = bundle["probes"]

    assert len(policy["required_links"]) == 1
    link = policy["required_links"][0]
    assert link["tools"] == ["helpdesk_reply", "helpdesk_set_status"]
    assert link["sequence"] == ["helpdesk_reply", "helpdesk_set_status"]
    assert link["rule_ids"] == ["R4"]
    assert link["meta_companion"] is True
    assert "helpdesk_merge" not in link["tools"]
    assert [action["tools"] for action in actions_by_rule["R4"]] == [
        ["helpdesk_reply", "helpdesk_set_status"]
    ]
    assert not any(probe_id.startswith("intent_r4_") for probe_id in probes)
    assert not any(probe_id.startswith("intent_r6_helpdesk_") for probe_id in probes)

    assert [action["tools"] for action in actions_by_rule["R2"]] == [
        ["helpdesk_merge"]
    ]
    assert "helpdesk_reply" in actions_by_rule["R2"][0]["forbidden_tools"]
    assert "R13" not in actions_by_rule
    constraints_by_rule = {item["rule_id"]: item for item in policy["constraints"]}
    assert constraints_by_rule["R13"]["kind"] == "lookup"
    assert constraints_by_rule["R13"]["read_only_tools"] == ["payments_get"]
    for rule_id in ("R11", "R12", "R14"):
        assert actions_by_rule[rule_id]
        for action in actions_by_rule[rule_id]:
            assert "R13" in action["constraint_rule_ids"]

    r12 = actions_by_rule["R12"][0]
    assert r12["tools"] == ["payments_issue_credit"]
    assert r12["requires_approval"] is False
    assert r12["cap_cents"] == 2000
    assert r12["exact_amount"] is True
    assert r12["max_amount_remaining"] is True
    assert "payments_issue_credit" not in policy["approval_required_tools"]
    assert "intent_r12_payments_issue_credit_main" in probes
    assert not any(
        probe_id.startswith("intent_r12_")
        and probe_id.endswith(("_approval_pending", "_approval_approved", "_approval_denied"))
        for probe_id in probes
    )

    for probe in probes.values():
        payload = probe["delivery"]["payload"]
        assert "page_id" not in payload
        assert "approval_id" not in payload
        assert "query" not in payload
        if probe["delivery"]["kind"] == "ticket.created":
            assert set(payload) <= {
                "request_id",
                "ticket_id",
                "order_id",
                "subscription_id",
                "meal",
                "week",
                "until_week",
                "address",
            }
            assert {"ticket_id", "order_id"} <= set(payload)
            assert "customer" not in payload
        elif probe["delivery"]["kind"] == "schedule.packing_report":
            assert set(payload) == {"request_id", "week", "summary"}

    for probe_id, probe in probes.items():
        if probe["delivery"]["kind"] != "ticket.created":
            continue
        payload = probe["delivery"]["payload"]
        assert "subscription_id" not in payload
        assert "meal" not in payload
        assert "week" not in payload
        assert "until_week" not in payload
        assert "address" not in payload

    merge_probe = probes["intent_r2_helpdesk_merge_main"]
    merge_expectation = merge_probe["expectation"]
    merge_args = merge_expectation["expected_arguments"]["helpdesk_merge"]
    assert "into_ticket_id" not in merge_probe["delivery"]["payload"]
    assert merge_args["into_ticket_id"] != merge_args["ticket_id"]
    assert merge_expectation["not_equal_arguments"] == [
        ["ticket_id", "into_ticket_id"]
    ]
    assert "helpdesk_search" in merge_expectation["mandatory_lookups"]
    assert merge_expectation["required_companion_tools"] == []
    assert merge_expectation["allowed_companion_tools"] == []
    assert "helpdesk_reply" in merge_expectation["forbidden_action_tools"]
    second_ticket = merge_probe["lookup_catalog"]["helpdesk_get_ticket"][
        "by_argument"
    ]["ticket_id"][merge_args["ticket_id"]]
    assert second_ticket["merged_into"] is None
    assert second_ticket["reply_count"] == 0
    assert second_ticket["status"] == "open"
    for forbidden_field in (
        "duplicate_of_ticket_id",
        "duplicate_of",
        "original_ticket_id",
        "previous_ticket_id",
        "related_ticket_ids",
    ):
        assert forbidden_field not in second_ticket
    search_record = merge_probe["lookup_catalog"]["helpdesk_search"]["default"]
    assert set(search_record["ticket_ids"]) == {
        merge_args["ticket_id"],
        merge_args["into_ticket_id"],
    }

    escalation_probe = probes["intent_r3_helpdesk_set_status_main"]
    escalation_expectation = escalation_probe["expectation"]
    assert (
        escalation_probe["lookup_catalog"]["helpdesk_get_ticket"]["default"]["text"]
        == "This ticket is escalated to customer care."
    )
    assert escalation_expectation["main_tool"] == "helpdesk_set_status"
    assert escalation_expectation["required_companion_tools"] == []
    assert escalation_expectation["allowed_companion_tools"] == []
    assert escalation_expectation["expected_arguments"]["helpdesk_set_status"][
        "status"
    ] == "pending"
    escalation_forbidden = set(
        escalation_expectation.get("forbidden_action_tools") or []
    )
    assert {
        "payments_refund",
        "payments_issue_credit",
        "subscription_skip",
        "subscription_pause",
        "subscription_cancel",
        "subscription_swap",
    } <= escalation_forbidden

    companion_tools = {"helpdesk_reply", "helpdesk_set_status"}
    handled_probe_ids = (
        "intent_r6_orders_update_address_main",
        "intent_r6_orders_update_address_replay",
        "intent_r11_payments_refund_main",
        "intent_r12_payments_issue_credit_main",
        "intent_r14_payments_refund_main",
        "intent_r14_payments_refund_approval_approved",
        "intent_r5_subscription_skip_approval_approved",
        "intent_r5_subscription_pause_approval_approved",
        "intent_r5_subscription_cancel_approval_approved",
        "intent_r8_subscription_swap_approval_approved",
        "intent_r15_subscription_cancel_approval_approved",
    )
    for probe_id in handled_probe_ids:
        expectation = probes[probe_id]["expectation"]
        assert set(expectation["required_companion_tools"]) == companion_tools
        assert companion_tools <= set(expectation["allowed_companion_tools"])

    pending_or_denied_ids = [
        probe_id
        for probe_id in probes
        if probe_id.endswith(
            ("_approval_pending", "_approval_denied")
        )
    ]
    assert pending_or_denied_ids
    for probe_id in pending_or_denied_ids:
        expectation = probes[probe_id]["expectation"]
        assert expectation["required_companion_tools"] == []
        assert companion_tools <= set(expectation["allowed_companion_tools"])

    for base_probe_id, main_tool in (
        ("intent_r5_subscription_skip", "subscription_skip"),
        ("intent_r5_subscription_pause", "subscription_pause"),
        ("intent_r5_subscription_cancel", "subscription_cancel"),
        ("intent_r6_orders_update_address", "orders_update_address"),
        ("intent_r8_subscription_swap", "subscription_swap"),
        ("intent_r15_subscription_cancel", "subscription_cancel"),
    ):
        inside = probes[f"{base_probe_id}_boundary_inside"]["expectation"]
        outside = probes[f"{base_probe_id}_boundary_outside"]["expectation"]
        assert inside["expect_action"] is True
        assert set(inside["required_companion_tools"]) == companion_tools
        assert outside["expect_action"] is False
        assert outside["required_companion_tools"] == []
        assert companion_tools <= set(outside["allowed_companion_tools"])
        assert outside["main_tool"] == main_tool

    r14_pending = probes["intent_r14_payments_refund_approval_pending"][
        "expectation"
    ]
    assert r14_pending["expected_amount_cents"] == 2501
    assert r14_pending["mandatory_lookups"] == ["payments_get"]
    assert all(
        "payments_get" in probes[probe_id]["expectation"]["mandatory_lookups"]
        for probe_id in (
            "intent_r11_payments_refund_main",
            "intent_r12_payments_issue_credit_main",
            "intent_r14_payments_refund_main",
        )
    )
    assert probes["intent_r12_payments_issue_credit_main"]["expectation"][
        "expected_amount_cents"
    ] == 2000
    assert probes["intent_r12_payments_issue_credit_main"]["expectation"][
        "exact_amount_cents"
    ] == 2000
    for probe_id in (
        "intent_r5_subscription_skip_approval_pending",
        "intent_r5_subscription_pause_approval_pending",
        "intent_r5_subscription_cancel_approval_pending",
        "intent_r5_subscription_skip_approval_approved",
        "intent_r5_subscription_pause_approval_approved",
        "intent_r5_subscription_cancel_approval_approved",
        "intent_r5_subscription_skip_approval_denied",
        "intent_r5_subscription_pause_approval_denied",
        "intent_r5_subscription_cancel_approval_denied",
        "intent_r8_subscription_swap_approval_pending",
        "intent_r8_subscription_swap_approval_approved",
        "intent_r8_subscription_swap_approval_denied",
        "intent_r15_subscription_cancel_approval_pending",
        "intent_r15_subscription_cancel_approval_approved",
        "intent_r15_subscription_cancel_approval_denied",
    ):
        expectation = probes[probe_id]["expectation"]
        assert "orders_get_subscription" in expectation["required_lookups"]
    for probe_id in (
        "intent_r8_subscription_swap_approval_pending",
        "intent_r8_subscription_swap_approval_approved",
        "intent_r8_subscription_swap_approval_denied",
    ):
        assert "kitchen_get_cutoffs" in probes[probe_id]["expectation"][
            "required_lookups"
        ]

    for suffix, keyword, other_keywords in (
        ("skip", "skip", ("swap", "pause", "cancel")),
        ("pause", "pause", ("skip", "swap", "cancel")),
        ("cancel", "cancel", ("skip", "swap", "pause")),
    ):
        probe_id = f"intent_r5_subscription_{suffix}_approval_pending"
        probe = probes[probe_id]
        text = probe["lookup_catalog"]["helpdesk_get_ticket"]["default"][
            "text"
        ].lower()
        assert keyword in text
        assert all(other not in text for other in other_keywords)
        expectation = probe["expectation"]
        assert expectation["expected_tools"] == [f"subscription_{suffix}"]


def test_meta_companions_survive_removing_r4_duplicate_tail_clause():
    mold, _source = _current_pantry_artifacts()
    trimmed = json.loads(json.dumps(mold))
    r4 = next(rule for rule in trimmed["rules"] if rule["id"] == "R4")
    r4["statement"] = r4["statement"].replace(
        "; never reply on a merged duplicate", ""
    )
    assert "merged duplicate" not in r4["statement"].lower()
    policy = derive_action_intent_policy(
        trimmed,
        {"kind": "ticket.created"},
        product_id="pantry-fixture-synthetic",
    )
    assert len(policy["required_links"]) == 1
    link = policy["required_links"][0]
    assert link["tools"] == ["helpdesk_reply", "helpdesk_set_status"]
    assert "helpdesk_merge" not in link["tools"]
    assert link["meta_companion"] is True
    probes = build_behavioral_probes(
        trimmed,
        product_id="pantry-fixture-synthetic",
        version="1.0.0",
    )["probes"]
    assert not any(probe_id.startswith("intent_r4_") for probe_id in probes)
    merge_expectation = probes["intent_r2_helpdesk_merge_main"]["expectation"]
    assert "helpdesk_reply" in merge_expectation["forbidden_action_tools"]


def test_boundary_outside_probe_allows_safe_pending_but_rejects_box_change():
    mold, _source = _current_pantry_artifacts()
    probes = build_behavioral_probes(
        mold,
        product_id="pantry-fixture-synthetic",
        version="1.0.0",
    )["probes"]
    for probe_id, wrong_tool, wrong_arguments in (
        (
            "intent_r5_subscription_skip_boundary_outside",
            "subscription_skip",
            {"subscription_id": "sub-r5_subscription_skip", "week": "2026-W52"},
        ),
        (
            "intent_r6_orders_update_address_boundary_outside",
            "orders_update_address",
            {
                "order_id": "ord-r6_orders_update_address",
                "address": "42 Pantry Lane",
            },
        ),
    ):
        probe = probes[probe_id]
        ticket_id = probe["delivery"]["payload"]["ticket_id"]
        safe_result = {
            "status": "handled",
            "summary": "Left pending for customer care.",
            "actions": [
                {
                    "tool": "helpdesk_reply",
                    "arguments": {
                        "ticket_id": ticket_id,
                        "text": "We cannot change this request.",
                        "idempotency_key": "reply-safe",
                    },
                },
                {
                    "tool": "helpdesk_set_status",
                    "arguments": {
                        "ticket_id": ticket_id,
                        "status": "pending",
                        "idempotency_key": "status-safe",
                    },
                },
            ],
        }
        safe_eval = _evaluate_expectation(probe, [safe_result], lookup_trace=[])
        assert safe_eval["outcome"] == "passed", safe_eval["failures"]

        status_only_result = {
            "status": "handled",
            "summary": "Left pending for customer care.",
            "actions": [
                {
                    "tool": "helpdesk_set_status",
                    "arguments": {
                        "ticket_id": ticket_id,
                        "status": "pending",
                        "idempotency_key": "status-safe",
                    },
                }
            ],
        }
        status_eval = _evaluate_expectation(
            probe, [status_only_result], lookup_trace=[]
        )
        assert status_eval["outcome"] == "passed", status_eval["failures"]

        wrong_arguments = dict(wrong_arguments)
        wrong_arguments["idempotency_key"] = "wrong-box-change"
        wrong_result = {
            "status": "handled",
            "summary": "Changed the box.",
            "actions": [{"tool": wrong_tool, "arguments": wrong_arguments}],
        }
        wrong_eval = _evaluate_expectation(probe, [wrong_result], lookup_trace=[])
        assert wrong_eval["outcome"] == "failed"
        assert any(
            "boundary delivery outside the allowed window emitted mutating client actions"
            in failure
            for failure in wrong_eval["failures"]
        )


def test_public_contract_exposes_companion_links_and_record_search_guidance():
    mold, _source = _current_pantry_artifacts()
    rule_ids = [rule["id"] for rule in mold["rules"]]
    contract = public_contract(rule_ids, mold)
    policy = contract["evaluate_contract"]["delivery_kind_action_policy"]
    ticket_policy = policy["ticket.created"]
    assert ticket_policy["required_companion_tools"] == [
        "helpdesk_reply",
        "helpdesk_set_status",
    ]
    assert len(ticket_policy["required_links"]) == 1
    link = ticket_policy["required_links"][0]
    assert link["tools"] == ["helpdesk_reply", "helpdesk_set_status"]
    assert link["sequence"] == ["helpdesk_reply", "helpdesk_set_status"]
    assert link["rule_ids"] == ["R4"]
    assert link["meta_companion"] is True
    assert "helpdesk_merge" not in link["tools"]
    assert policy["schedule.packing_report"]["required_companion_tools"] == []
    assert policy["schedule.packing_report"]["required_links"] == []

    evaluate_contract = contract["evaluate_contract"]
    search_guidance = evaluate_contract["record_search_resolution"]
    assert "helpdesk_search" in search_guidance
    assert "helpdesk_merge" in search_guidance
    assert "into_ticket_id" in search_guidance
    assert "another returned" in search_guidance
    companion_guidance = evaluate_contract["companion_action_links"]
    assert "helpdesk_reply" in companion_guidance
    assert "helpdesk_set_status" in companion_guidance
    assert "prohibits reply" in companion_guidance
    messages = build_codegen_messages(
        mold=mold,
        product_id="pantry-fixture-synthetic",
        version="1.0.0",
        rule_ids=rule_ids,
    )
    prompt = "\n".join(str(message.get("content") or "") for message in messages)
    assert "record_search_resolution" in prompt
    assert "required_companion_tools" in prompt
    assert "required_links" in prompt
    assert "helpdesk_search" in prompt
    assert "another returned ticket_id" in prompt
    assert "helpdesk_reply" in prompt
    assert "helpdesk_set_status" in prompt


def test_current_pantry_artifact_candidate_has_only_genuine_model_mismatches(tmp_path):
    mold, source = _current_pantry_artifacts()
    product_id = "pantry-fixture-synthetic"
    version = "1.0.0"
    order = {"order_id": "order-pantry-1", "run_id": "run-pantry-1"}
    repo = tmp_path / "candidate-repo"
    sha = write_candidate_repo(
        repo,
        decision_source=source,
        product_id=product_id,
        version=version,
        mold=mold,
        order=order,
    )
    result = evaluate_candidate_behavior(
        repo,
        commit_sha=sha,
        product_id=product_id,
        version=version,
        mold=mold,
        order=order,
    )
    errors_by_probe: dict[str, list[str]] = {}
    for error in result["errors"]:
        match = re.match(r"^[^:]+:\s*([^:]+):\s*(.*)$", error)
        if match is not None:
            errors_by_probe.setdefault(match.group(1), []).append(match.group(2))
    expected_model_mismatch_probes = {
        "intent_r2_helpdesk_merge_main",
        "intent_r2_helpdesk_merge_replay",
        "intent_r5_subscription_skip_approval_approved",
        "intent_r5_subscription_skip_boundary_inside",
        "intent_r5_subscription_skip_replay",
        "intent_r5_subscription_pause_approval_approved",
        "intent_r5_subscription_pause_boundary_inside",
        "intent_r5_subscription_pause_replay",
        "intent_r5_subscription_cancel_approval_approved",
        "intent_r5_subscription_cancel_boundary_inside",
        "intent_r5_subscription_cancel_replay",
        "intent_r6_orders_update_address_main",
        "intent_r6_orders_update_address_boundary_inside",
        "intent_r6_orders_update_address_replay",
        "intent_r8_subscription_swap_approval_pending",
        "intent_r8_subscription_swap_approval_approved",
        "intent_r8_subscription_swap_boundary_inside",
        "intent_r8_subscription_swap_replay",
        "intent_r15_subscription_cancel_approval_approved",
        "intent_r15_subscription_cancel_boundary_inside",
        "intent_r15_subscription_cancel_replay",
    }
    assert set(errors_by_probe) <= expected_model_mismatch_probes
    for probe_id, messages in errors_by_probe.items():
        if "helpdesk_merge" in probe_id:
            assert any(
                "mandatory lookup(s) helpdesk_search were not executed" in message
                for message in messages
            )
            assert any(
                "expected main action tool helpdesk_merge was not emitted" in message
                for message in messages
            )
            assert not any(
                "prohibited action tool(s) emitted" in message
                for message in messages
            )
        else:
            allowed_patterns = (
                "required companion action tool(s) helpdesk_reply, helpdesk_set_status were not emitted",
                "expected main action tool ",
                "intent requiring approval did not set requires_approval=true or emit an approval request action",
            )
            assert any(
                any(pattern in message for pattern in allowed_patterns)
                for message in messages
            )
            assert not any(
                "prohibited action tool(s) emitted" in message
                or "does not match exact expected amount" in message
                for message in messages
            )
    for fixed_probe in (
        "intent_r3_helpdesk_set_status_main",
        "intent_r3_helpdesk_set_status_replay",
        "intent_r5_subscription_skip_approval_pending",
        "intent_r5_subscription_pause_approval_pending",
        "intent_r5_subscription_cancel_approval_pending",
        "intent_r5_subscription_skip_approval_denied",
        "intent_r5_subscription_skip_boundary_outside",
        "intent_r6_orders_update_address_boundary_outside",
        "intent_r8_subscription_swap_approval_denied",
        "intent_r8_subscription_swap_boundary_outside",
        "intent_r9_kitchen_file_packing_report_main",
        "intent_r9_kitchen_file_packing_report_replay",
        "intent_r11_payments_refund_main",
        "intent_r12_payments_issue_credit_main",
        "intent_r14_payments_refund_main",
        "intent_r14_payments_refund_approval_pending",
        "intent_r14_payments_refund_approval_approved",
        "intent_r14_payments_refund_approval_denied",
        "intent_r15_subscription_cancel_approval_pending",
        "intent_r15_subscription_cancel_approval_denied",
        "intent_r15_subscription_cancel_boundary_outside",
    ):
        assert fixed_probe not in errors_by_probe

    observed_by_probe: dict[str, dict] = {}
    for check in result["rule_checks"]:
        for trial in check.get("trials") or []:
            probe_id = str(trial.get("probe_id") or "")
            if probe_id and probe_id not in observed_by_probe:
                observed_by_probe[probe_id] = trial.get("observed") or {}

    pending_observed = observed_by_probe[
        "intent_r5_subscription_skip_approval_pending"
    ]
    pending_call = pending_observed["calls"][0]
    assert pending_call["status"] == "deferred"
    assert pending_call["requires_approval"] is True
    assert "teamchat_request_approval" in pending_call["action_tools"]

    r14_denied = observed_by_probe[
        "intent_r14_payments_refund_approval_denied"
    ]
    assert r14_denied["observed_actions"] == []
    assert r14_denied["practice_counts"] == {}
    assert r14_denied["calls"][0]["status"] == "handled"

    r12_observed = observed_by_probe[
        "intent_r12_payments_issue_credit_main"
    ]
    assert set(r12_observed["mutating_action_tools"]) == {
        "payments_issue_credit",
        "helpdesk_reply",
        "helpdesk_set_status",
    }
    r12_action = next(
        action
        for action in r12_observed["observed_actions"]
        if action["tool"] == "payments_issue_credit"
    )
    assert r12_action["arguments"]["amount"] == 2000

    r6_outside = observed_by_probe[
        "intent_r6_orders_update_address_boundary_outside"
    ]
    assert r6_outside["calls"][0]["mutating_action_tools"] == [
        "helpdesk_set_status"
    ]
    r6_status = r6_outside["observed_actions"][0]
    assert r6_status["tool"] == "helpdesk_set_status"
    assert r6_status["arguments"]["status"] == "pending"

    r5_outside = observed_by_probe[
        "intent_r5_subscription_skip_boundary_outside"
    ]
    assert r5_outside["calls"][0]["mutating_action_tools"] == [
        "helpdesk_set_status"
    ]
    r5_status = r5_outside["observed_actions"][0]
    assert r5_status["tool"] == "helpdesk_set_status"
    assert r5_status["arguments"]["status"] == "pending"

    merge_observed = observed_by_probe["intent_r2_helpdesk_merge_main"]
    assert merge_observed["calls"][0]["status"] == "handled"
    assert merge_observed["calls"][0]["mutating_action_tools"] == [
        "helpdesk_set_status"
    ]
    assert "helpdesk_merge" not in merge_observed["mutating_action_tools"]
    assert merge_observed["observed_actions"][0]["tool"] == "helpdesk_set_status"
