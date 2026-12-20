from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from harness.builders.product_codegen import (
    public_contract,
    validate_decision_source,
)
from harness.runtime.decision_policy import (
    build_policy,
    derive_action_intent_policy,
    is_read_only_tool,
    validate_action_plan,
    validate_tool_call,
)
from harness.runtime.generic_handler import GenericRuntime
from harness.runtime.world_tools import WorldTools
from harness.storage.database import SCHEMA
from harness.verification.behavior import build_behavioral_probes, evaluate_candidate_behavior
from harness.verification.fixtures import write_candidate_repo

TOOL_SCHEMAS = {
    "helpdesk_get_ticket": {
        "type": "object",
        "additionalProperties": False,
        "required": ["ticket_id"],
        "properties": {"ticket_id": {"type": "string"}},
    },
    "helpdesk_search": {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {"query": {"type": "string"}},
    },
    "helpdesk_merge": {
        "type": "object",
        "additionalProperties": False,
        "required": ["ticket_id", "into_ticket_id", "idempotency_key"],
        "properties": {
            "ticket_id": {"type": "string"},
            "into_ticket_id": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    },
    "helpdesk_reply": {
        "type": "object",
        "additionalProperties": False,
        "required": ["ticket_id", "text", "idempotency_key"],
        "properties": {
            "ticket_id": {"type": "string"},
            "text": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    },
    "helpdesk_set_status": {
        "type": "object",
        "additionalProperties": False,
        "required": ["ticket_id", "status", "idempotency_key"],
        "properties": {
            "ticket_id": {"type": "string"},
            "status": {"type": "string", "enum": ["open", "pending", "solved", "closed"]},
            "idempotency_key": {"type": "string"},
        },
    },
    "orders_get": {
        "type": "object",
        "additionalProperties": False,
        "required": ["order_id"],
        "properties": {"order_id": {"type": "string"}},
    },
    "orders_update_address": {
        "type": "object",
        "additionalProperties": False,
        "required": ["order_id", "address", "idempotency_key"],
        "properties": {
            "order_id": {"type": "string"},
            "address": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    },
    "orders_get_subscription": {
        "type": "object",
        "additionalProperties": False,
        "required": ["subscription_id"],
        "properties": {"subscription_id": {"type": "string"}},
    },
    "subscription_skip": {
        "type": "object",
        "additionalProperties": False,
        "required": ["subscription_id", "week", "idempotency_key"],
        "properties": {
            "subscription_id": {"type": "string"},
            "week": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    },
    "subscription_swap": {
        "type": "object",
        "additionalProperties": False,
        "required": ["subscription_id", "meal", "idempotency_key"],
        "properties": {
            "subscription_id": {"type": "string"},
            "meal": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    },
    "kitchen_get_cutoffs": {
        "type": "object",
        "additionalProperties": False,
        "required": [],
        "properties": {},
    },
    "kitchen_file_packing_report": {
        "type": "object",
        "additionalProperties": False,
        "required": ["week", "summary", "idempotency_key"],
        "properties": {
            "week": {"type": "string"},
            "summary": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    },
    "payments_get": {
        "type": "object",
        "additionalProperties": False,
        "required": ["order_id"],
        "properties": {"order_id": {"type": "string"}},
    },
    "payments_issue_credit": {
        "type": "object",
        "additionalProperties": False,
        "required": ["order_id", "amount", "reason", "idempotency_key"],
        "properties": {
            "order_id": {"type": "string"},
            "amount": {"type": "integer"},
            "reason": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    },
    "payments_refund": {
        "type": "object",
        "additionalProperties": False,
        "required": ["order_id", "amount", "reason", "idempotency_key"],
        "properties": {
            "order_id": {"type": "string"},
            "amount": {"type": "integer"},
            "reason": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    },
    "teamchat_request_approval": {
        "type": "object",
        "additionalProperties": False,
        "required": ["channel", "subject", "amount", "reason", "idempotency_key"],
        "properties": {
            "channel": {"type": "string"},
            "subject": {"type": "string"},
            "amount": {"type": "integer"},
            "reason": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    },
    "teamchat_get_approval": {
        "type": "object",
        "additionalProperties": False,
        "required": ["approval_id"],
        "properties": {"approval_id": {"type": "string"}},
    },
    "policy_list": {
        "type": "object",
        "additionalProperties": False,
        "required": [],
        "properties": {},
    },
    "policy_read": {
        "type": "object",
        "additionalProperties": False,
        "required": ["page_id"],
        "properties": {"page_id": {"type": "string"}},
    },
}

TOOL_DESCRIPTIONS = {
    "helpdesk_get_ticket": "One helpdesk ticket with customer, order id, channel, text and status.",
    "helpdesk_search": "Ids of the tickets for an order id or a customer id.",
    "helpdesk_merge": "Merge a duplicate ticket into another; the duplicate is closed and takes no more replies.",
    "helpdesk_reply": "Send the customer a reply on a ticket.",
    "helpdesk_set_status": "Set a ticket's status: open, pending, solved or closed.",
    "orders_get": "One order with customer, total, delivered_at, final_sale, gift_card and address.",
    "orders_update_address": "Change the delivery address of an order.",
    "orders_get_subscription": "One subscription with customer, status, delivery day, allergens and meals.",
    "subscription_skip": "Skip a subscription's box for one week (needs review).",
    "subscription_swap": "Swap a meal in a subscription's next box (needs review).",
    "kitchen_get_cutoffs": "The packing cutoff of every delivery day and the kitchen time zone.",
    "kitchen_file_packing_report": "File the weekly packing report for a week.",
    "payments_get": "Paid, refunded, credited and remaining amounts of an order, in minor units.",
    "payments_issue_credit": "Give store credit against an order (never cash; needs review).",
    "payments_refund": "Refund part or all of an order to the card it was paid with.",
    "teamchat_request_approval": "Ask the approver to approve an amount for a subject.",
    "teamchat_get_approval": "One approval request and its status.",
    "policy_list": "The ids, titles and last-updated dates of public policy pages.",
    "policy_read": "One public policy page.",
}


def _pantry_mold(
    *,
    version: str = "1.0.0",
    threshold_cents: int = 5000,
    kind: str = "new_product",
    extra_rules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    rules = [
        {
            "id": "R1",
            "name": "Duplicate tickets",
            "category": "duplicate_events",
            "statement": "When a customer complains twice about the same box, merge the second ticket into the first and act once.",
        },
        {
            "id": "R2",
            "name": "Address change",
            "category": "eligibility",
            "statement": "Change the delivery address when a customer asks for a new address.",
        },
        {
            "id": "R3",
            "name": "Missing item credit",
            "category": "financial_rules",
            "statement": "Give a $5 store credit when an item is missing from a delivered box.",
            "structured_facts": {"amounts_cents": [500]},
        },
        {
            "id": "R4",
            "name": "Spoiled item refund",
            "category": "approvals",
            "statement": f"Refund the item price when an item is spoiled; refunds above ${threshold_cents / 100:.0f} need manager approval.",
            "structured_facts": {"approval_limit_cents": threshold_cents},
        },
        {
            "id": "R5",
            "name": "Skip subscription",
            "category": "eligibility",
            "statement": "Skip a subscription for one week when the customer asks before the packing cutoff.",
        },
        {
            "id": "R6",
            "name": "Weekly packing report",
            "category": "integrations",
            "statement": "A schedule.packing_due event must file the weekly packing report for the week.",
        },
    ]
    if extra_rules:
        rules.extend(copy.deepcopy(extra_rules))
    return {
        "product_id": "pantry-desk",
        "version": version,
        "client_name": "Synthetic Pantry",
        "kind": kind,
        "request_text": "Build a box desk handling customer tickets, credits and packing reports.",
        "delivery_types": [
            {"kind": "customer_request", "description": "Incoming customer ticket or message"},
            {"kind": "schedule.packing_due", "description": "Scheduled weekly packing report event"},
        ],
        "rules": rules,
        "service_contracts": [
            {
                "name": name,
                "description": TOOL_DESCRIPTIONS.get(name, ""),
                "input_schema": schema,
            }
            for name, schema in TOOL_SCHEMAS.items()
        ],
    }


def _candidate_source(
    *,
    version: str = "1.0.0",
    threshold_cents: int = 5000,
    credit_amount: int = 500,
    merge_into_same: bool = False,
    ignore_approval: bool = False,
    rule_ids: tuple[str, ...] = ("R1", "R2", "R3", "R4", "R5", "R6"),
) -> str:
    return f'''PRODUCT_ID = 'pantry-desk'
VERSION = {version!r}
RULE_IDS = {list(rule_ids)!r}
REFUND_LIMIT = {threshold_cents}


def _approved(facts):
    approval = facts.get('approval') if isinstance(facts, dict) else None
    if not isinstance(approval, dict):
        return ''
    if approval.get('product_id') not in (None, PRODUCT_ID):
        return ''
    raw = approval.get('decision')
    if raw is None:
        raw = approval.get('status')
    text = str(raw or '').strip().lower()
    if text.startswith('approv'):
        return 'approved'
    if text.startswith('reject') or text in ('denied', 'deny', 'declined'):
        return 'rejected'
    return ''


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {{}}
    facts = facts if isinstance(facts, dict) else {{}}
    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {{}}
    kind = str(delivery.get('kind') or '')
    request_id = str(delivery.get('request_id') or payload.get('request_id') or '').strip()
    lookups = facts.get('lookup_results') if isinstance(facts.get('lookup_results'), dict) else {{}}
    base = {{
        'summary': '',
        'requires_approval': False,
        'approval_reason': '',
        'amount_cents': None,
        'allowed_tools': None,
        'forbidden_tools': [],
        'required_tools': [],
        'lookup': [],
        'actions': [],
    }}
    if not request_id:
        base['status'] = 'rejected'
        base['summary'] = 'request_id required'
        return base
    if kind == 'schedule.packing_due':
        week = str(payload.get('week') or '2026-W52')
        base['status'] = 'handled'
        base['summary'] = 'Filing packing report'
        base['actions'] = [{{'tool': 'kitchen_file_packing_report', 'arguments': {{'week': week, 'summary': 'Weekly packing report', 'idempotency_key': 'packing:' + PRODUCT_ID + ':' + request_id}}}}]
        return base
    if kind != 'customer_request':
        base['status'] = 'handled'
        base['summary'] = 'No action'
        return base
    ticket_id = str(payload.get('ticket_id') or '').strip()
    if not ticket_id:
        base['status'] = 'rejected'
        base['summary'] = 'ticket_id required'
        return base
    ticket = lookups.get('helpdesk_get_ticket')
    if not isinstance(ticket, dict):
        base['summary'] = 'Looking up ticket'
        base['lookup'] = [{{'tool': 'helpdesk_get_ticket', 'arguments': {{'ticket_id': ticket_id}}}}]
        base['required_tools'] = ['helpdesk_get_ticket']
        return base
    text = str(ticket.get('text') or '').lower()
    order_id = str(ticket.get('order_id') or payload.get('order_id') or '').strip()
    if 'duplicate' in text or 'complain twice' in text or 'merge' in text:
        first = ticket.get('duplicate_of_ticket_id') or ticket.get('original_ticket_id')
        if not first:
            search = lookups.get('helpdesk_search')
            if not isinstance(search, dict):
                base['summary'] = 'Looking up duplicate tickets'
                base['lookup'] = [{{'tool': 'helpdesk_search', 'arguments': {{'query': order_id}}}}]
                return base
            ids = search.get('ticket_ids') or search.get('ids') or []
            for value in ids:
                if str(value) != ticket_id:
                    first = str(value)
                    break
        if not first or {merge_into_same!r}:
            first = ticket_id
        base['status'] = 'handled'
        base['summary'] = 'Merging duplicate ticket'
        base['actions'] = [{{'tool': 'helpdesk_merge', 'arguments': {{'ticket_id': ticket_id, 'into_ticket_id': str(first), 'idempotency_key': 'merge:' + PRODUCT_ID + ':' + ticket_id}}}}]
        return base
    if 'address' in text:
        order = lookups.get('orders_get')
        if not isinstance(order, dict):
            base['summary'] = 'Looking up order'
            base['lookup'] = [{{'tool': 'orders_get', 'arguments': {{'order_id': order_id}}}}]
            return base
        address = str(payload.get('address') or '')
        if not address:
            import re as _re
            match = _re.search(r'address to ([^.;]+)', str(ticket.get('text') or ''))
            address = match.group(1).strip() if match else str(order.get('address') or '42 Pantry Lane')
        base['status'] = 'handled'
        base['summary'] = 'Updating address'
        base['actions'] = [{{'tool': 'orders_update_address', 'arguments': {{'order_id': order_id, 'address': address, 'idempotency_key': 'address:' + PRODUCT_ID + ':' + order_id + ':' + request_id}}}}]
        return base
    if 'missing' in text or 'credit' in text:
        payments = lookups.get('payments_get')
        if not isinstance(payments, dict):
            base['summary'] = 'Looking up payments'
            base['lookup'] = [{{'tool': 'payments_get', 'arguments': {{'order_id': order_id}}}}]
            return base
        decision = _approved(facts)
        if decision == 'rejected':
            base['status'] = 'handled'
            base['summary'] = 'Credit rejected'
            return base
        if decision != 'approved' and not {ignore_approval!r}:
            base['status'] = 'deferred'
            base['requires_approval'] = True
            base['approval_reason'] = 'Credit needs review'
            base['amount_cents'] = {credit_amount}
            return base
        base['status'] = 'handled'
        base['summary'] = 'Crediting missing item'
        base['amount_cents'] = {credit_amount}
        base['actions'] = [{{'tool': 'payments_issue_credit', 'arguments': {{'order_id': order_id, 'amount': {credit_amount}, 'reason': 'Missing item', 'idempotency_key': 'credit:' + PRODUCT_ID + ':' + order_id}}}}]
        return base
    if 'spoiled' in text or 'refund' in text:
        payments = lookups.get('payments_get')
        if not isinstance(payments, dict):
            base['summary'] = 'Looking up payments'
            base['lookup'] = [{{'tool': 'payments_get', 'arguments': {{'order_id': order_id}}}}]
            return base
        paid = payments.get('paid_cents')
        if not isinstance(paid, int):
            paid = payments.get('paid')
        if not isinstance(paid, int):
            paid = payments.get('total')
        if not isinstance(paid, int):
            paid = 0
        amount = paid
        if amount > REFUND_LIMIT and not {ignore_approval!r}:
            decision = _approved(facts)
            if decision == 'rejected':
                base['status'] = 'handled'
                base['summary'] = 'Refund rejected'
                return base
            if decision != 'approved':
                base['status'] = 'deferred'
                base['requires_approval'] = True
                base['approval_reason'] = 'Refund over limit'
                base['amount_cents'] = amount
                return base
        base['status'] = 'handled'
        base['summary'] = 'Refunding spoiled item'
        base['amount_cents'] = amount
        base['actions'] = [{{'tool': 'payments_refund', 'arguments': {{'order_id': order_id, 'amount': amount, 'reason': 'Spoiled item', 'idempotency_key': 'refund:' + PRODUCT_ID + ':' + order_id}}}}]
        return base
    if 'skip' in text:
        subscription = lookups.get('orders_get_subscription')
        if not isinstance(subscription, dict):
            base['summary'] = 'Looking up subscription'
            base['lookup'] = [{{'tool': 'orders_get_subscription', 'arguments': {{'subscription_id': str(payload.get('subscription_id') or '')}}}}]
            return base
        cutoffs = lookups.get('kitchen_get_cutoffs')
        if not isinstance(cutoffs, dict):
            base['summary'] = 'Looking up cutoffs'
            base['lookup'] = [{{'tool': 'kitchen_get_cutoffs', 'arguments': {{}}}}]
            return base
        delivered = str(subscription.get('next_delivery') or subscription.get('delivered_at') or '')
        now = str(delivery.get('virtual_now') or facts.get('virtual_now') or '')
        if delivered and now and delivered <= now:
            base['status'] = 'handled'
            base['summary'] = 'Subscription already past cutoff'
            return base
        decision = _approved(facts)
        if decision == 'rejected':
            base['status'] = 'handled'
            base['summary'] = 'Skip rejected'
            return base
        if decision != 'approved' and not {ignore_approval!r}:
            base['status'] = 'deferred'
            base['requires_approval'] = True
            base['approval_reason'] = 'Skip needs review'
            return base
        base['status'] = 'handled'
        base['summary'] = 'Skipping subscription'
        base['actions'] = [{{'tool': 'subscription_skip', 'arguments': {{'subscription_id': str(subscription.get('subscription_id') or payload.get('subscription_id') or ''), 'week': str(payload.get('week') or '2026-W52'), 'idempotency_key': 'skip:' + PRODUCT_ID + ':' + str(subscription.get('subscription_id') or '')}}}}]
        return base
    base['status'] = 'handled'
    base['summary'] = 'No matching intent'
    return base
'''


def _evaluate_behavior(root: Path, mold: dict[str, Any], source: str, *, version: str = "1.0.0"):
    order = {"order_id": "order-pantry-1", "run_id": "run-pantry-1"}
    repo = root / f"candidate-{version}"
    sha = write_candidate_repo(
        repo,
        decision_source=source,
        product_id="pantry-desk",
        version=version,
        mold=mold,
        order=order,
    )
    result = evaluate_candidate_behavior(
        repo,
        commit_sha=sha,
        product_id="pantry-desk",
        version=version,
        mold=mold,
        order=order,
    )
    return result, sha


def test_public_contract_distinguishes_intents_and_read_write_classification():
    mold = _pantry_mold()
    contract = public_contract([rule["id"] for rule in mold["rules"]], mold)
    policy = contract["evaluate_contract"]["delivery_kind_action_policy"]
    customer = policy["customer_request"]
    assert set(customer["allowed_mutating_tools"]) == {
        "helpdesk_merge",
        "helpdesk_reply",
        "helpdesk_set_status",
        "orders_update_address",
        "payments_issue_credit",
        "payments_refund",
        "subscription_skip",
        "teamchat_request_approval",
    }
    assert "kitchen_file_packing_report" not in customer["allowed_mutating_tools"]
    assert "subscription_swap" not in customer["allowed_mutating_tools"]
    assert {"helpdesk_get_ticket", "orders_get", "payments_get", "kitchen_get_cutoffs"} <= set(
        customer["allowed_tools"]
    )
    scheduled = policy["schedule.packing_due"]
    assert scheduled["allowed_mutating_tools"] == ["kitchen_file_packing_report"]
    assert is_read_only_tool("helpdesk_set_status") is False
    assert is_read_only_tool("helpdesk_get_ticket") is True
    assert is_read_only_tool("payments_get") is True
    assert is_read_only_tool("teamchat_get_approval") is True
    assert is_read_only_tool("orders_update_address") is False
    status_rule = {
        "id": "R7",
        "name": "Ticket status",
        "category": "integrations",
        "statement": "Set the ticket status to solved after handling a customer request.",
    }
    status_mold = _pantry_mold(extra_rules=[status_rule])
    status_contract = public_contract(
        [rule["id"] for rule in status_mold["rules"]], status_mold
    )
    status_policy = status_contract["evaluate_contract"]["delivery_kind_action_policy"]
    assert "helpdesk_set_status" in status_policy["customer_request"]["allowed_mutating_tools"]
    assert "kitchen_file_packing_report" not in status_policy["customer_request"]["allowed_mutating_tools"]
    assert status_policy["schedule.packing_due"]["allowed_mutating_tools"] == [
        "kitchen_file_packing_report"
    ]
    tofu = public_contract(
        ["R1", "R2", "R3", "R4", "R5", "R6"],
        mold,
    )
    assert tofu["evaluate_contract"]["delivery_kind_action_policy"] == policy


def test_sanitized_fixture_mold_policy_and_probes_agree_without_kitchen_packing():
    fixture = (
        Path(__file__).resolve().parents[2].parent
        / "delivery-harness"
        / "var"
        / "friday-v17"
        / "sanitized"
        / "larkspur-pantry-mold-v1.0.0.json"
    )
    if not fixture.is_file():
        pytest.skip("sanitized mold fixture not present beside worktree")
    mold = json.loads(fixture.read_text(encoding="utf-8"))
    contract = public_contract([rule["id"] for rule in mold["rules"]], mold)
    policy = contract["evaluate_contract"]["delivery_kind_action_policy"]["customer_request"]
    assert "kitchen_file_packing_report" not in policy["allowed_mutating_tools"]
    assert "helpdesk_merge" in policy["allowed_mutating_tools"]
    bundle = build_behavioral_probes(mold, product_id="pantry-fixture", version="1.0.0")
    assert bundle["probes"]
    assert bundle["main_tool"] in policy["allowed_mutating_tools"]
    assert bundle["main_tool"] != "kitchen_file_packing_report"
    assert bundle["rule_probes"]["R8"]
    merge_probes = [
        probe
        for probe in bundle["probes"].values()
        if probe["expectation"].get("main_tool") == "helpdesk_merge"
    ]
    assert merge_probes
    assert any(probe["expectation"].get("type") == "generic_intent_action" for probe in merge_probes)
    assert all(probe.get("_mutating_tools") is not None for probe in bundle["probes"].values())


def test_data_shape_probes_are_opt_in_and_cover_itemized_money_math():
    mold = _pantry_mold()
    default = build_behavioral_probes(mold, product_id="pantry-fixture", version="1.0.0")
    assert all(not pid.startswith("shape_") for pid in default["probes"])
    expanded = build_behavioral_probes(
        mold,
        product_id="pantry-fixture",
        version="1.0.0",
        include_data_shape_probes=True,
    )
    shape = {
        pid: probe for pid, probe in expanded["probes"].items() if pid.startswith("shape_")
    }
    assert {
        "shape_itemized_specific_fee_refund",
        "shape_itemized_quantity_refund",
        "shape_itemized_whole_box_fee_refund",
        "shape_itemized_remaining_cap_refund",
        "shape_itemized_credit_amount",
        "shape_negative_photo_no_money",
    } <= set(shape)
    specific = shape["shape_itemized_specific_fee_refund"]
    assert specific["expectation"]["exact_amount_cents"] == 1400
    whole_order = shape["shape_itemized_whole_box_fee_refund"]
    assert whole_order["expectation"]["exact_amount_cents"] == 29999
    order_catalog = next(
        value
        for name, value in specific["lookup_catalog"].items()
        if "order" in name and "search" not in name
    )
    order_record = order_catalog["default"]
    assert order_record["lines"][0]["item"] == "widget"
    assert order_record["order"]["lines"] == order_record["lines"]


def test_multi_intent_candidate_passes_all_intent_probes(tmp_path):
    mold = _pantry_mold()
    source = _candidate_source()
    validate_decision_source(
        source,
        product_id="pantry-desk",
        version="1.0.0",
        rule_ids=[rule["id"] for rule in mold["rules"]],
        mold=mold,
    )
    result, sha = _evaluate_behavior(tmp_path, mold, source)
    assert result["passed"] is True
    assert result["candidate_sha"] == sha
    assert result["failed_rule_ids"] == []
    assert result["covered_rule_ids"] == ["R1", "R2", "R3", "R4", "R5", "R6"]
    assert result["uncovered_rule_ids"] == []
    probes = {probe["probe_id"]: probe for probe in result["probes"]}
    rule_checks = {check["rule_id"]: check for check in result["rule_checks"]}
    assert result["probes"]
    assert rule_checks["R1"]["outcome"] == "passed"
    assert rule_checks["R2"]["outcome"] == "passed"
    assert rule_checks["R3"]["outcome"] == "passed"
    assert rule_checks["R4"]["outcome"] == "passed"
    assert rule_checks["R5"]["outcome"] == "passed"
    assert rule_checks["R6"]["outcome"] == "passed"
    assert any(
        probe["expectation"] == "generic_intent_action"
        and probe["delivery_kind"] == "customer_request"
        for probe in probes.values()
    )
    assert any(
        probe["expectation"] == "generic_intent_action"
        and probe["delivery_kind"] == "schedule.packing_due"
        for probe in probes.values()
    )
    assert {probe["expectation"] for probe in probes.values()} >= {
        "generic_intent_approval_pending",
        "generic_intent_denied",
        "generic_intent_boundary",
        "generic_replay",
    }
    bundle_probes = build_behavioral_probes(
        mold, product_id="pantry-desk", version="1.0.0"
    )["probes"]
    merge_probe = bundle_probes["intent_r1_helpdesk_merge_main"]
    payload = merge_probe["delivery"]["payload"]
    assert "into_ticket_id" not in payload
    catalog = merge_probe["lookup_catalog"]["helpdesk_get_ticket"]
    catalog_ids = set(catalog["by_argument"]["ticket_id"].keys())
    assert len(catalog_ids) == 2
    assert merge_probe["expectation"]["not_equal_arguments"] == [["ticket_id", "into_ticket_id"]]
    assert any(
        probe["expectation"].get("expected_amount_cents") == 500
        for probe in bundle_probes.values()
        if probe["expectation"].get("main_tool") == "payments_issue_credit"
    )
    assert any("kitchen_file_packing_report" in probe_id for probe_id in bundle_probes)


def test_faulty_multi_intent_candidates_fail_independent_rule_effects(tmp_path):
    mold = _pantry_mold()
    cases = [
        ("merge-same-ticket", _candidate_source(merge_into_same=True), "R1"),
        ("wrong-credit-amount", _candidate_source(credit_amount=501), "R3"),
        ("ignored-approval", _candidate_source(ignore_approval=True), "R3"),
    ]
    for name, source, rule_id in cases:
        result, _sha = _evaluate_behavior(tmp_path / name, mold, source)
        assert result["passed"] is False, name
        assert rule_id in result["failed_rule_ids"], name
        assert result["errors"], name


def test_changed_rule_threshold_passes_v2_and_stale_v1_probe_fails(tmp_path):
    v1_mold = _pantry_mold()
    v2_mold = _pantry_mold(version="2.0.0", threshold_cents=7500, kind="change")
    v2_source = _candidate_source(version="2.0.0", threshold_cents=7500)
    correct, _sha = _evaluate_behavior(tmp_path / "v2", v2_mold, v2_source, version="2.0.0")
    assert correct["passed"] is True
    assert correct["change_detected"] is True
    assert correct["change_coverage"]["probe_ids"]
    stale_source = _candidate_source(version="2.0.0", threshold_cents=5000)
    stale, _sha = _evaluate_behavior(tmp_path / "stale", v2_mold, stale_source, version="2.0.0")
    assert stale["passed"] is False
    assert "R4" in stale["failed_rule_ids"]
    assert any("exact" not in message and "expected" in message or "approval" in message for message in stale["errors"])
    v1_correct, _sha = _evaluate_behavior(tmp_path / "v1", v1_mold, _candidate_source(), version="1.0.0")
    assert v1_correct["passed"] is True


def _runtime_policy(mold: dict[str, Any], delivery: dict[str, Any], lookup_results: dict, steps: list[dict], approval=None):
    policy = build_policy(
        mold_content=mold,
        plan={"status": "handled", "requires_approval": approval is not None, "amount_cents": None},
        delivery=delivery,
        approval=approval,
        lookup_results=lookup_results,
        steps=steps,
    )
    return policy


def test_runtime_policy_narrows_actions_by_trusted_ticket_facts_and_requires_lookups():
    mold = _pantry_mold()
    delivery = {
        "request_id": "req-address-1",
        "kind": "customer_request",
        "virtual_now": "2026-12-17T08:00:00Z",
        "payload": {
            "request_id": "req-address-1",
            "ticket_id": "tkt-2",
            "order_id": "ord-1",
            "address": "10 Elm Road",
        },
    }
    ticket = {
        "ok": True,
        "ticket_id": "tkt-2",
        "order_id": "ord-1",
        "text": "Please change my delivery address to 10 Elm Road",
        "status": "open",
    }
    steps = [
        {
            "tool": "helpdesk_get_ticket",
            "arguments": {"ticket_id": "tkt-2"},
            "result": ticket,
        }
    ]
    policy = _runtime_policy(mold, delivery, {"helpdesk_get_ticket": ticket}, steps)
    assert validate_tool_call(
        policy,
        "orders_update_address",
        {"order_id": "ord-1", "address": "10 Elm Road", "idempotency_key": "k1"},
    ) is None
    blocked = validate_tool_call(
        policy,
        "helpdesk_merge",
        {"ticket_id": "tkt-2", "into_ticket_id": "tkt-1", "idempotency_key": "k2"},
    )
    assert blocked is not None
    assert blocked["code"] == "unauthorized_action"
    blocked_refund = validate_tool_call(
        policy,
        "payments_refund",
        {"order_id": "ord-1", "amount": 1000, "reason": "x", "idempotency_key": "k3"},
    )
    assert blocked_refund is not None
    assert blocked_refund["code"] == "unauthorized_action"

    merge_delivery = copy.deepcopy(delivery)
    merge_delivery["payload"].update({"ticket_id": "tkt-2", "order_id": "ord-1"})
    merge_ticket = {
        "ok": True,
        "ticket_id": "tkt-2",
        "order_id": "ord-1",
        "text": "This is a duplicate complaint about the same box; merge the second ticket into the first.",
        "duplicate_of_ticket_id": "tkt-1",
    }
    no_lookup_policy = _runtime_policy(mold, merge_delivery, {}, [])
    merge_args = {
        "ticket_id": "tkt-2",
        "into_ticket_id": "tkt-1",
        "idempotency_key": "merge-k",
    }
    missing_lookup = validate_tool_call(no_lookup_policy, "helpdesk_merge", merge_args)
    assert missing_lookup is not None
    assert missing_lookup["code"] == "missing_required_lookup"
    merge_steps = [
        {"tool": "helpdesk_get_ticket", "arguments": {"ticket_id": "tkt-2"}, "result": merge_ticket}
    ]
    merge_policy = _runtime_policy(
        mold, merge_delivery, {"helpdesk_get_ticket": merge_ticket}, merge_steps
    )
    assert validate_tool_call(merge_policy, "helpdesk_merge", merge_args) is None
    wrong_target = validate_tool_call(
        merge_policy,
        "helpdesk_merge",
        {"ticket_id": "tkt-2", "into_ticket_id": "tkt-999", "idempotency_key": "merge-k2"},
    )
    assert wrong_target is not None
    assert wrong_target["code"] == "subject_mismatch"


def test_runtime_whole_plan_validation_and_approval_guardrails():
    mold = _pantry_mold()
    delivery = {
        "request_id": "req-missing-1",
        "kind": "customer_request",
        "virtual_now": "2026-12-17T08:00:00Z",
        "payload": {
            "request_id": "req-missing-1",
            "ticket_id": "tkt-1",
            "order_id": "ord-1",
        },
    }
    ticket = {
        "ok": True,
        "ticket_id": "tkt-1",
        "order_id": "ord-1",
        "text": "My box is missing an item and I need a credit",
        "status": "open",
    }
    payment = {
        "ok": True,
        "order_id": "ord-1",
        "paid": 2500,
        "paid_cents": 2500,
        "remaining": 2500,
        "remaining_cents": 2500,
    }
    steps = [
        {"tool": "helpdesk_get_ticket", "arguments": {"ticket_id": "tkt-1"}, "result": ticket},
        {"tool": "payments_get", "arguments": {"order_id": "ord-1"}, "result": payment},
    ]
    lookups = {"helpdesk_get_ticket": ticket, "payments_get": payment}
    credit_args = {
        "order_id": "ord-1",
        "amount": 500,
        "reason": "Missing item",
        "idempotency_key": "credit-1",
    }
    no_approval = _runtime_policy(mold, delivery, lookups, steps)
    blocked = validate_tool_call(no_approval, "payments_issue_credit", credit_args)
    assert blocked is not None
    assert blocked["code"] == "approval_required"
    plan = {
        "status": "handled",
        "summary": "Credit missing item",
        "requires_approval": False,
        "amount_cents": 500,
        "actions": [
            {"tool": "payments_issue_credit", "arguments": credit_args},
            {"tool": "helpdesk_merge", "arguments": {"ticket_id": "tkt-1", "into_ticket_id": "tkt-9", "idempotency_key": "merge-1"}},
        ],
    }
    plan_block = validate_action_plan(no_approval, plan["actions"])
    assert plan_block is not None
    assert plan_block["code"] in {"unauthorized_action", "approval_required"}
    rejected_fact = {
        "approval_id": "ap-1",
        "decision": "rejected",
        "status": "rejected",
        "by": "Manager",
        "subject": "ord-1",
        "product_id": "pantry-desk",
    }
    rejected_policy = _runtime_policy(
        mold, delivery, lookups, steps, approval=rejected_fact
    )
    rejected_block = validate_tool_call(rejected_policy, "payments_issue_credit", credit_args)
    assert rejected_block is not None
    assert rejected_block["code"] == "approval_rejected"
    approved_fact = dict(rejected_fact)
    approved_fact.update({"approval_id": "ap-2", "decision": "approved", "status": "approved"})
    approved_policy = _runtime_policy(
        mold, delivery, lookups, steps, approval=approved_fact
    )
    assert validate_tool_call(approved_policy, "payments_issue_credit", credit_args) is None
    wrong_amount = dict(credit_args)
    wrong_amount["amount"] = 501
    amount_block = validate_tool_call(approved_policy, "payments_issue_credit", wrong_amount)
    assert amount_block is not None
    assert amount_block["code"] in {"amount_mismatch", "amount_not_allowed"}
    assert validate_action_plan(approved_policy, [plan["actions"][0]]) is None
    assert validate_action_plan(approved_policy, plan["actions"]) is not None


class _PantryWorld:
    def __init__(self) -> None:
        self.tools = {name: copy.deepcopy(schema) for name, schema in TOOL_SCHEMAS.items()}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.tickets = {
            "tkt-1": {
                "ok": True,
                "ticket_id": "tkt-1",
                "order_id": "ord-1",
                "customer": "cust-1",
                "text": "My box was missing an item and the delivery was damaged.",
                "status": "open",
                "reply_count": 1,
            },
            "tkt-2": {
                "ok": True,
                "ticket_id": "tkt-2",
                "order_id": "ord-1",
                "customer": "cust-1",
                "text": "This is a duplicate complaint about the same box. Merge the second ticket into the first.",
                "duplicate_of_ticket_id": "tkt-1",
                "status": "open",
                "reply_count": 0,
            },
        }
        self.orders = {
            "ord-1": {
                "ok": True,
                "order_id": "ord-1",
                "customer": "cust-1",
                "address": "1 Old Road",
                "delivered_at": "2026-12-16T10:00:00Z",
            }
        }
        self.payments = {
            "ord-1": {
                "ok": True,
                "order_id": "ord-1",
                "paid": 2500,
                "paid_cents": 2500,
                "refunded": 0,
                "credited": 0,
                "remaining": 2500,
                "remaining_cents": 2500,
            }
        }
        self.subscriptions = {
            "sub-1": {
                "ok": True,
                "subscription_id": "sub-1",
                "customer": "cust-1",
                "status": "active",
                "next_delivery": "2026-12-20T10:00:00Z",
                "week": "2026-W52",
            }
        }
        self.merges: list[dict[str, Any]] = []
        self.credits: list[dict[str, Any]] = []
        self.refunds: list[dict[str, Any]] = []
        self.skips: list[dict[str, Any]] = []
        self.approvals: list[dict[str, Any]] = []
        self.reports: list[dict[str, Any]] = []
        self.transport = _PantryTransport(self)

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        args = copy.deepcopy(arguments)
        self.calls.append((name, args))
        if name == "helpdesk_get_ticket":
            ticket = self.tickets.get(str(args.get("ticket_id") or ""))
            if ticket is None:
                return {"ok": False, "error": "not_found"}
            return copy.deepcopy(ticket)
        if name == "helpdesk_search":
            query = str(args.get("query") or "")
            matches = [
                copy.deepcopy(ticket)
                for ticket in self.tickets.values()
                if str(ticket.get("order_id")) == query or str(ticket.get("customer")) == query
            ]
            return {
                "ok": True,
                "ticket_ids": [ticket["ticket_id"] for ticket in matches],
                "tickets": matches,
            }
        if name == "helpdesk_merge":
            key = str(args.get("idempotency_key") or "")
            for existing in self.merges:
                if existing.get("idempotency_key") == key:
                    return copy.deepcopy(existing)
            record = {
                "ok": True,
                "ticket_id": args.get("ticket_id"),
                "into_ticket_id": args.get("into_ticket_id"),
                "idempotency_key": key,
            }
            self.merges.append(record)
            return copy.deepcopy(record)
        if name == "orders_get":
            order = self.orders.get(str(args.get("order_id") or ""))
            return copy.deepcopy(order) if order else {"ok": False, "error": "not_found"}
        if name == "orders_update_address":
            key = str(args.get("idempotency_key") or "")
            self.orders[str(args.get("order_id"))]["address"] = args.get("address")
            return {"ok": True, "order_id": args.get("order_id"), "address": args.get("address"), "idempotency_key": key}
        if name == "payments_get":
            payment = self.payments.get(str(args.get("order_id") or ""))
            return copy.deepcopy(payment) if payment else {"ok": False, "error": "not_found"}
        if name == "payments_issue_credit":
            key = str(args.get("idempotency_key") or "")
            for existing in self.credits:
                if existing.get("idempotency_key") == key:
                    return copy.deepcopy(existing)
            record = {
                "ok": True,
                "order_id": args.get("order_id"),
                "amount": args.get("amount"),
                "idempotency_key": key,
            }
            self.credits.append(record)
            return copy.deepcopy(record)
        if name == "payments_refund":
            key = str(args.get("idempotency_key") or "")
            for existing in self.refunds:
                if existing.get("idempotency_key") == key:
                    return copy.deepcopy(existing)
            record = {
                "ok": True,
                "order_id": args.get("order_id"),
                "amount": args.get("amount"),
                "idempotency_key": key,
            }
            self.refunds.append(record)
            return copy.deepcopy(record)
        if name == "orders_get_subscription":
            subscription = self.subscriptions.get(str(args.get("subscription_id") or ""))
            return copy.deepcopy(subscription) if subscription else {"ok": False, "error": "not_found"}
        if name == "kitchen_get_cutoffs":
            return {
                "ok": True,
                "timezone": "Europe/London",
                "cutoffs": [{"day": "Tuesday", "time": "18:00"}],
            }
        if name == "subscription_skip":
            key = str(args.get("idempotency_key") or "")
            for existing in self.skips:
                if existing.get("idempotency_key") == key:
                    return copy.deepcopy(existing)
            record = {
                "ok": True,
                "subscription_id": args.get("subscription_id"),
                "week": args.get("week"),
                "idempotency_key": key,
            }
            self.skips.append(record)
            return copy.deepcopy(record)
        if name == "teamchat_request_approval":
            approval_id = f"ap-{len(self.approvals) + 1}"
            record = {
                "ok": True,
                "approval_id": approval_id,
                "status": "pending",
                "subject": args.get("subject"),
                "amount": args.get("amount"),
                "idempotency_key": args.get("idempotency_key"),
            }
            self.approvals.append(record)
            return copy.deepcopy(record)
        if name == "kitchen_file_packing_report":
            record = {
                "ok": True,
                "week": args.get("week"),
                "summary": args.get("summary"),
                "idempotency_key": args.get("idempotency_key"),
            }
            self.reports.append(record)
            return copy.deepcopy(record)
        return {"ok": True, "tool": name, "arguments": args}


class _PantryTransport:
    def __init__(self, world: _PantryWorld) -> None:
        self.world = world

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        return self.world.call(name, arguments)

    async def list_tools(self) -> Any:
        return [
            {"name": name, "inputSchema": copy.deepcopy(schema)}
            for name, schema in self.world.tools.items()
        ]


async def _noop_sleep(_seconds: float) -> None:
    return None


def _pantry_runtime(tmp_path: Path, mold: dict[str, Any], source: str, world: _PantryWorld) -> GenericRuntime:
    tmp_path.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "harness.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHEMA)
        now = "2026-12-17T08:00:00Z"
        world_json = {
            "mcp_url": "https://world.example.test/mcp",
            "factory_token": "f",
            "app_token": "a",
        }
        conn.execute(
            "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, world_json, "
            "model_gateway_json, virtual_now, state, stage, note, release_json, created_at, updated_at) "
            "VALUES (?, ?, 'new_product', ?, ?, ?, ?, NULL, ?, 'live', 'live', 'live', NULL, ?, ?)",
            (
                "order-pantry-1",
                "run-pantry-1",
                "pantry-desk",
                "Synthetic Pantry",
                "Build a box desk",
                json.dumps(world_json),
                now,
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO products (product_id, run_id, origin_order_id, client_name, active_release_id, "
            "active_version, created_at, updated_at) VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
            ("pantry-desk", "run-pantry-1", "order-pantry-1", "Synthetic Pantry", "1.0.0", now, now),
        )
        conn.execute(
            "INSERT INTO molds (product_id, version, content_json, created_at) VALUES (?, ?, ?, ?)",
            ("pantry-desk", "1.0.0", json.dumps(mold), now),
        )
        conn.commit()
    finally:
        conn.close()
    checkout = tmp_path / "checkout"
    (checkout / "app").mkdir(parents=True, exist_ok=True)
    (checkout / "app" / "__init__.py").write_text("", encoding="utf-8")
    (checkout / "app" / "decision.py").write_text(source, encoding="utf-8")

    def factory(mcp_url: str, token: str, **kwargs: Any) -> WorldTools:
        return WorldTools(
            mcp_url,
            token,
            transport=world.transport,
            backoff=(0.0, 0.0, 0.0),
            sleep_func=_noop_sleep,
            total_budget_seconds=1000.0,
            clock=lambda: 0.0,
        )

    return GenericRuntime(
        product_id="pantry-desk",
        version="1.0.0",
        run_id="run-pantry-1",
        order_id="order-pantry-1",
        db_path=db_path,
        world_tools_factory=factory,
        enable_background_retry=False,
        release_checkout=str(checkout),
        decision_module="app.decision",
        release_commit="test-commit",
    )


async def test_runtime_multi_intent_merge_is_idempotent_and_approval_resumes(tmp_path):
    mold = _pantry_mold()
    world = _PantryWorld()
    runtime = _pantry_runtime(tmp_path / "merge", mold, _candidate_source(), world)
    merge_request = {
        "product_id": "pantry-desk",
        "request_id": "req-merge-1",
        "kind": "customer_request",
        "virtual_now": "2026-12-17T09:00:00Z",
        "payload": {
            "request_id": "req-merge-1",
            "ticket_id": "tkt-2",
            "order_id": "ord-1",
        },
    }
    merged = runtime.handle_delivery(copy.deepcopy(merge_request))
    assert merged["status"] == "handled"
    assert "merg" in merged["summary"].lower()
    assert len(world.merges) == 1
    assert world.merges[0]["ticket_id"] == "tkt-2"
    assert world.merges[0]["into_ticket_id"] == "tkt-1"
    assert runtime.handle_delivery(copy.deepcopy(merge_request)) == merged
    retry_request = copy.deepcopy(merge_request)
    retry_request["request_id"] = "req-merge-2"
    retry_request["payload"]["request_id"] = "req-merge-2"
    assert runtime.handle_delivery(retry_request) == merged
    assert len(world.merges) == 1
    assert any(name == "helpdesk_get_ticket" for name, _args in world.calls)
    assert not any(name == "payments_refund" for name, _args in world.calls)

    world_credit = _PantryWorld()
    credit_runtime = _pantry_runtime(tmp_path / "credit", mold, _candidate_source(), world_credit)
    credit_request = {
        "product_id": "pantry-desk",
        "request_id": "req-credit-1",
        "kind": "customer_request",
        "virtual_now": "2026-12-17T09:00:00Z",
        "payload": {
            "request_id": "req-credit-1",
            "ticket_id": "tkt-1",
            "order_id": "ord-1",
        },
    }
    pending = credit_runtime.handle_delivery(copy.deepcopy(credit_request))
    assert pending["status"] == "deferred"
    assert len(world_credit.approvals) == 1
    assert world_credit.credits == []
    approval_id = world_credit.approvals[0]["approval_id"]
    approval_event = {
        "product_id": "pantry-desk",
        "request_id": "req-credit-decision",
        "kind": "approval.decided",
        "virtual_now": "2026-12-17T09:05:00Z",
        "payload": {
            "approval_id": approval_id,
            "decision": "approved",
            "event_id": "evt-credit-approved",
            "by": "Manager",
            "subject": "ord-1",
        },
    }
    approved = credit_runtime.handle_delivery(copy.deepcopy(approval_event))
    assert approved["status"] == "handled"
    assert len(world_credit.credits) == 1
    assert world_credit.credits[0]["amount"] == 500
    assert credit_runtime.handle_delivery(copy.deepcopy(approval_event)) == approved
    assert len(world_credit.credits) == 1
    assert credit_runtime.handle_delivery(copy.deepcopy(credit_request)) == approved
    assert len(world_credit.credits) == 1

    world_denied = _PantryWorld()
    denied_runtime = _pantry_runtime(tmp_path / "denied", mold, _candidate_source(), world_denied)
    denied_pending = denied_runtime.handle_delivery(copy.deepcopy(credit_request))
    assert denied_pending["status"] == "deferred"
    denied_id = world_denied.approvals[0]["approval_id"]
    denied = denied_runtime.handle_delivery(
        {
            "product_id": "pantry-desk",
            "request_id": "req-credit-denied",
            "kind": "approval.decided",
            "virtual_now": "2026-12-17T09:10:00Z",
            "payload": {
                "approval_id": denied_id,
                "decision": "rejected",
                "event_id": "evt-credit-denied",
                "by": "Manager",
                "subject": "ord-1",
            },
        }
    )
    assert denied["status"] == "handled"
    assert world_denied.credits == []
    assert world_denied.refunds == []

    world_report = _PantryWorld()
    report_runtime = _pantry_runtime(tmp_path / "report", mold, _candidate_source(), world_report)
    report = report_runtime.handle_delivery(
        {
            "product_id": "pantry-desk",
            "request_id": "req-report-1",
            "kind": "schedule.packing_due",
            "virtual_now": "2026-12-18T09:00:00Z",
            "payload": {"request_id": "req-report-1", "week": "2026-W51"},
        }
    )
    assert report["status"] == "handled"
    assert len(world_report.reports) == 1
    assert world_report.reports[0]["week"] == "2026-W51"
    assert world_report.merges == []


async def test_runtime_rejects_unauthorized_mixed_plan_with_zero_effects(tmp_path):
    mold = _pantry_mold()
    world = _PantryWorld()
    needle = "base['actions'] = [{'tool': 'payments_issue_credit', 'arguments': {'order_id': order_id, 'amount': 500, 'reason': 'Missing item', 'idempotency_key': 'credit:' + PRODUCT_ID + ':' + order_id}}]"
    replacement = needle[:-1] + ", {'tool': 'helpdesk_merge', 'arguments': {'ticket_id': ticket_id, 'into_ticket_id': order_id, 'idempotency_key': 'merge-bad'}}]"
    bad_source = _candidate_source().replace(needle, replacement)
    assert bad_source != _candidate_source()
    runtime = _pantry_runtime(tmp_path / "bad", mold, bad_source, world)
    result = runtime.handle_delivery(
        {
            "product_id": "pantry-desk",
            "request_id": "req-address-bad",
            "kind": "customer_request",
            "virtual_now": "2026-12-17T09:00:00Z",
            "payload": {
                "request_id": "req-address-bad",
                "ticket_id": "tkt-1",
                "order_id": "ord-1",
                "address": "9 New Street",
            },
        }
    )
    assert result["status"] in {"rejected", "deferred"}
    assert world.merges == []
    assert world.credits == []
    assert world.refunds == []
    assert not any(name.startswith("payments_") and name != "payments_get" for name, _args in world.calls)


def test_credit_cap_without_approval_overrides_advisory_review_hint():
    mold = _pantry_mold()
    mold["rules"][2]["statement"] = "Issue store credit for a spoiled item up to €7.50 without approval."
    mold["rules"][2]["structured_facts"] = {}
    credit_tool = next(tool for tool in mold["service_contracts"] if tool["name"] == "payments_issue_credit")
    credit_tool["description"] = "Give store credit against an order (needs review)."

    intent = derive_action_intent_policy(mold, {"kind": "customer_request"})
    assert "payments_issue_credit" not in intent["approval_required_tools"]
    credit_rule = next(
        rule for rule in intent["rule_actions"]
        if rule["rule_id"] == "R3" and rule["primary_tool"] == "payments_issue_credit"
    )
    assert credit_rule["cap_cents"] == 750
    assert credit_rule["requires_approval"] is False
    assert credit_rule["approval_limit_cents"] is None
    probes = build_behavioral_probes(
        mold, product_id="pantry-desk", version="1.0.0", include_data_shape_probes=True
    )["probes"]
    credit_probe = probes["shape_itemized_credit_amount"]
    assert credit_probe["expectation"]["exact_amount_cents"] == 750
    assert credit_probe["facts"]["approval"] is None

    policy = build_policy(
        mold_content=mold,
        plan=None,
        delivery={"kind": "customer_request", "payload": {"order_id": "ord-1"}},
    )
    assert validate_tool_call(
        policy, "payments_issue_credit", {"order_id": "ord-1", "amount": 751},
    )["code"] == "amount_mismatch"

    credit_rule_source = mold["rules"][2]
    credit_rule_source["statement"] = (
        "Issue store credit up to €7.50 without approval; larger credits require approval."
    )
    intent = derive_action_intent_policy(mold, {"kind": "customer_request"})
    assert any(
        rule["rule_id"] == "R3" and rule["requires_approval"]
        for rule in intent["rule_actions"]
    )


def test_ticket_creation_redelivery_reuses_result_after_release_change(tmp_path):
    mold = _pantry_mold()
    mold["delivery_types"][0]["kind"] = "ticket.created"
    world = _PantryWorld()
    source = _candidate_source().replace("kind != 'customer_request'", "kind != 'ticket.created'")
    runtime = _pantry_runtime(tmp_path, mold, source, world)
    request = {
        "request_id": "original-envelope",
        "kind": "ticket.created",
        "virtual_now": "2026-12-17T09:00:00Z",
        "payload": {"ticket_id": "tkt-2", "order_id": "ord-1"},
    }
    first = runtime.handle_delivery(request)
    assert first["status"] == "handled"
    assert len(world.merges) == 1
    calls = list(world.calls)
    runtime.version = "2.0.0"
    replay = dict(
        request,
        request_id="new-envelope",
        virtual_now="2026-12-18T09:00:00Z",
        payload={"ticket": {"id": "tkt-2"}, "order_id": "ord-1"},
    )
    assert runtime.handle_delivery(replay) == first
    assert world.calls == calls


def test_approval_channel_label_falls_back_to_name_once(tmp_path):
    class BareChannelWorld(_PantryWorld):
        def call(self, name, arguments):
            if name == "teamchat_request_approval" and arguments["channel"].startswith("#"):
                self.calls.append((name, copy.deepcopy(arguments)))
                return {"error": "channel_unknown"}
            return super().call(name, arguments)

    mold = _pantry_mold()
    world = BareChannelWorld()
    mold["approval_workflows"] = [{"channel": "#ops"}]
    runtime = _pantry_runtime(tmp_path, mold, _candidate_source(), world)
    request = {
        "request_id": "credit-approval",
        "kind": "customer_request",
        "virtual_now": "2026-12-17T09:00:00Z",
        "payload": {"ticket_id": "tkt-1", "order_id": "ord-1"},
    }
    pending = runtime.handle_delivery(request)
    assert pending["status"] == "deferred"
    assert len(world.approvals) == 1
    assert world.credits == []
    calls = [args for name, args in world.calls if name == "teamchat_request_approval"]
    assert [call["channel"] for call in calls] == ["#ops", "ops"]
    assert calls[0]["subject"] == calls[1]["subject"]
    assert calls[0]["amount"] == calls[1]["amount"]
    assert calls[0]["idempotency_key"] != calls[1]["idempotency_key"]
    assert runtime.handle_delivery(request) == pending
    assert len(world.approvals) == 1
