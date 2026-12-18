from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from harness.builders.product_codegen import (
    derive_mold_policy,
    execute_decision_source,
    public_contract,
    validate_decision_source,
)
from harness.runtime.decision_policy import build_policy, validate_tool_call
from harness.runtime.generic_handler import GenericRuntime
from harness.runtime.world_tools import WorldTools
from harness.storage.database import SCHEMA


def _freight_mold() -> dict[str, Any]:
    return {
        "product_id": "freight",
        "version": "1.0.0",
        "client_name": "Northline Freight",
        "kind": "new_product",
        "request_text": "Dispatch freight shipments, requiring manager approval above the shipping charge or declared value limits.",
        "delivery_types": [
            {
                "kind": "freight.shipment_requested",
                "description": "A shipment request with shipment_id; the world lookup returns shipping_charge_cents and declared_value_cents.",
            }
        ],
        "rules": [
            {
                "id": "R1",
                "name": "Approval threshold",
                "category": "approvals",
                "statement": "Shipping charges above $50 or declared values above $500 require manager approval in #dispatch-approvals.",
                "structured_facts": {
                    "approval_limit_cents": 5000,
                    "amounts_cents": [5000, 50000],
                },
            },
            {
                "id": "R2",
                "name": "Single dispatch",
                "category": "duplicate_events",
                "statement": "Dispatch a shipment exactly once after any required approval.",
            },
        ],
        "service_contracts": [
            {
                "name": "freight_get_shipment",
                "description": "Get a shipment record including shipping charge and declared value in cents.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["shipment_id"],
                    "properties": {"shipment_id": {"type": "string"}},
                },
            },
            {
                "name": "freight_request_approval",
                "description": "Request manager approval for a shipment.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["shipment_id", "reason", "idempotency_key"],
                    "properties": {
                        "shipment_id": {"type": "string"},
                        "reason": {"type": "string"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
            {
                "name": "freight_dispatch",
                "description": "Dispatch a shipment exactly once with a stable idempotency key.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["shipment_id", "amount_cents", "idempotency_key"],
                    "properties": {
                        "shipment_id": {"type": "string"},
                        "amount_cents": {"type": "integer"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
        ],
    }


def _freight_source() -> str:
    return '''PRODUCT_ID = 'freight'
VERSION = '1.0.0'
RULE_IDS = ['R1', 'R2']
SHIPPING_THRESHOLD_CENTS = 5000
DECLARED_THRESHOLD_CENTS = 50000


def _as_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _approval_decision(facts):
    approval = facts.get('approval') if isinstance(facts, dict) else None
    if not isinstance(approval, dict):
        return '', {}
    if approval.get('product_id') != PRODUCT_ID:
        return '', approval
    raw = approval.get('decision')
    if raw is None:
        raw = approval.get('status')
    text = str(raw or '').strip().lower()
    if text.startswith('approv'):
        return 'approved', approval
    if text.startswith('reject') or text in ('denied', 'deny', 'declined'):
        return 'rejected', approval
    return '', approval


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {}
    facts = facts if isinstance(facts, dict) else {}
    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}
    request_id = str(delivery.get('request_id') or payload.get('request_id') or '').strip()
    shipment_id = str(payload.get('shipment_id') or '').strip()
    base = {
        'summary': '',
        'requires_approval': False,
        'approval_reason': '',
        'amount_cents': None,
        'allowed_tools': None,
        'forbidden_tools': [],
        'required_tools': [],
        'lookup': [],
        'actions': [],
    }
    if not request_id or not shipment_id:
        base['status'] = 'rejected'
        base['summary'] = 'A request_id and shipment_id are required.'
        return base
    lookup_results = facts.get('lookup_results') if isinstance(facts.get('lookup_results'), dict) else {}
    shipment = lookup_results.get('freight_get_shipment')
    if not isinstance(shipment, dict) or shipment.get('ok') is False or shipment.get('error'):
        base['summary'] = 'Looking up shipment ' + shipment_id + '.'
        base['lookup'] = [{'tool': 'freight_get_shipment', 'arguments': {'shipment_id': shipment_id}}]
        base['required_tools'] = ['freight_get_shipment']
        return base
    charge = _as_int(shipment.get('shipping_charge_cents'))
    declared = _as_int(shipment.get('declared_value_cents'))
    if charge is None or declared is None:
        base['status'] = 'rejected'
        base['summary'] = 'Shipment record is missing charge or declared value.'
        return base
    base['amount_cents'] = charge
    over_threshold = charge > SHIPPING_THRESHOLD_CENTS or declared > DECLARED_THRESHOLD_CENTS
    if over_threshold:
        decision, approval = _approval_decision(facts)
        if decision == 'rejected':
            base['status'] = 'handled'
            base['summary'] = 'Manager rejected the shipment dispatch.'
            return base
        if decision != 'approved':
            base['status'] = 'deferred'
            base['requires_approval'] = True
            base['approval_reason'] = 'Shipping charge or declared value requires manager approval.'
            base['allowed_tools'] = ['freight_request_approval']
            base['forbidden_tools'] = ['freight_dispatch']
            base['actions'] = [
                {
                    'tool': 'freight_request_approval',
                    'arguments': {
                        'shipment_id': shipment_id,
                        'reason': 'Shipping charge or declared value requires manager approval.',
                        'idempotency_key': 'approval:' + PRODUCT_ID + ':' + request_id,
                    },
                }
            ]
            return base
        subject = approval.get('subject')
        if subject not in (None, '', shipment_id, request_id):
            base['status'] = 'deferred'
            base['summary'] = 'Approval subject does not match trusted shipment facts.'
            return base
        approved_amount = approval.get('amount_cents')
        if isinstance(approved_amount, int) and not isinstance(approved_amount, bool):
            if approved_amount != charge:
                base['status'] = 'deferred'
                base['summary'] = 'Approval amount does not match the shipment charge.'
                return base
    base['status'] = 'handled'
    base['summary'] = 'Dispatch shipment ' + shipment_id + ' exactly once.'
    base['allowed_tools'] = ['freight_dispatch']
    base['forbidden_tools'] = ['freight_request_approval']
    base['required_tools'] = ['freight_dispatch']
    base['actions'] = [
        {
            'tool': 'freight_dispatch',
            'arguments': {
                'shipment_id': shipment_id,
                'amount_cents': charge,
                'idempotency_key': 'dispatch:' + PRODUCT_ID + ':' + request_id,
            },
        }
    ]
    return base
'''


class _FreightWorld:
    def __init__(self) -> None:
        self.tools: dict[str, dict[str, Any]] = {
            "freight_get_shipment": {
                "type": "object",
                "properties": {"shipment_id": {"type": "string"}},
            },
            "freight_request_approval": {
                "type": "object",
                "properties": {
                    "shipment_id": {"type": "string"},
                    "reason": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
            },
            "freight_dispatch": {
                "type": "object",
                "properties": {
                    "shipment_id": {"type": "string"},
                    "amount_cents": {"type": "integer"},
                    "idempotency_key": {"type": "string"},
                },
            },
        }
        self.shipments = {
            "shp-approval-charge": {
                "ok": True,
                "shipment_id": "shp-approval-charge",
                "carrier": "BlueRidge Carriers",
                "shipping_charge_cents": 6000,
                "declared_value_cents": 12000,
                "status": "ready",
            },
            "shp-normal": {
                "ok": True,
                "shipment_id": "shp-normal",
                "carrier": "BlueRidge Carriers",
                "shipping_charge_cents": 1500,
                "declared_value_cents": 12000,
                "status": "ready",
            },
            "shp-approval-value": {
                "ok": True,
                "shipment_id": "shp-approval-value",
                "carrier": "Summit Freight Lines",
                "shipping_charge_cents": 1500,
                "declared_value_cents": 60000,
                "status": "ready",
            },
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.approvals: list[dict[str, Any]] = []
        self.dispatches: list[dict[str, Any]] = []
        self.transport = _FreightTransport(self)

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        args = copy.deepcopy(arguments)
        self.calls.append((name, args))
        if name == "freight_get_shipment":
            shipment = self.shipments.get(str(args.get("shipment_id") or ""))
            if shipment is None:
                return {"ok": False, "error": "not_found", "shipment_id": args.get("shipment_id")}
            return copy.deepcopy(shipment)
        if name == "freight_request_approval":
            approval_id = f"ap-{len(self.approvals) + 1}"
            record = {
                "ok": True,
                "approval_id": approval_id,
                "shipment_id": args.get("shipment_id"),
                "reason": args.get("reason"),
                "idempotency_key": args.get("idempotency_key"),
                "status": "pending",
            }
            self.approvals.append(record)
            return copy.deepcopy(record)
        if name == "freight_dispatch":
            key = args.get("idempotency_key")
            for existing in self.dispatches:
                if existing.get("idempotency_key") == key:
                    return copy.deepcopy(existing)
            record = {
                "ok": True,
                "dispatch_id": f"dp-{len(self.dispatches) + 1}",
                "shipment_id": args.get("shipment_id"),
                "amount_cents": args.get("amount_cents"),
                "idempotency_key": key,
                "status": "dispatched",
            }
            self.dispatches.append(record)
            return copy.deepcopy(record)
        raise AssertionError(f"unexpected world tool {name}")


class _FreightTransport:
    def __init__(self, world: _FreightWorld) -> None:
        self.world = world

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        return self.world.call(name, arguments)

    async def list_tools(self) -> Any:
        return [
            {"name": name, "inputSchema": schema}
            for name, schema in self.world.tools.items()
        ]


async def _noop_sleep(_seconds: float) -> None:
    return None


def _world_factory(world: _FreightWorld) -> Any:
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

    return factory


def _make_db(root: Path, mold: dict[str, Any]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "harness.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        now = "2026-12-17T08:00:00Z"
        world = {
            "mcp_url": "https://world.example.test/mcp",
            "app_token": "test-app-token",
        }
        conn.execute(
            "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, "
            "world_json, model_gateway_json, virtual_now, state, stage, note, release_json, "
            "created_at, updated_at) VALUES (?, ?, 'new_product', ?, ?, ?, ?, NULL, ?, 'live', "
            "'live', 'live', NULL, ?, ?)",
            (
                "order-freight-1",
                "run-freight-1",
                "freight",
                "Northline Freight",
                "Dispatch freight",
                json.dumps(world),
                now,
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO products (product_id, run_id, origin_order_id, client_name, "
            "active_release_id, active_version, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
            ("freight", "run-freight-1", "order-freight-1", "Northline Freight", "1.0.0", now, now),
        )
        conn.execute(
            "INSERT INTO molds (product_id, version, content_json, created_at) VALUES (?, ?, ?, ?)",
            ("freight", "1.0.0", json.dumps(mold), now),
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _write_checkout(root: Path, source: str) -> Path:
    checkout = root / "checkout"
    (checkout / "app").mkdir(parents=True, exist_ok=True)
    (checkout / "app" / "__init__.py").write_text("", encoding="utf-8")
    (checkout / "app" / "decision.py").write_text(source, encoding="utf-8")
    return checkout


def _make_runtime(root: Path, mold: dict[str, Any], source: str, world: _FreightWorld) -> GenericRuntime:
    db = _make_db(root, mold)
    checkout = _write_checkout(root, source)
    return GenericRuntime(
        product_id="freight",
        version="1.0.0",
        run_id="run-freight-1",
        order_id="order-freight-1",
        db_path=db,
        world_tools_factory=_world_factory(world),
        enable_background_retry=False,
        release_checkout=str(checkout),
        decision_module="app.decision",
        release_commit="test-commit",
    )


async def test_runtime_decision_flow_approved_dispatch_once_and_denied_zero_dispatch(tmp_path):
    mold = _freight_mold()
    source = _freight_source()
    world = _FreightWorld()
    runtime = _make_runtime(tmp_path / "approved", mold, source, world)
    request = {
        "product_id": "freight",
        "request_id": "req-approval-1",
        "kind": "freight.shipment_requested",
        "virtual_now": "2026-12-17T09:10:00Z",
        "payload": {"shipment_id": "shp-approval-charge"},
    }
    pending = runtime.handle_delivery(request)
    assert pending["status"] == "deferred"
    assert world.dispatches == []
    assert len(world.approvals) == 1
    approval_id = world.approvals[0]["approval_id"]
    duplicate_pending = runtime.handle_delivery(copy.deepcopy(request))
    assert duplicate_pending == pending
    assert len(world.approvals) == 1
    assert world.dispatches == []
    approval_event = {
        "product_id": "freight",
        "request_id": "req-approval-decision-1",
        "kind": "approval.decided",
        "virtual_now": "2026-12-17T09:15:00Z",
        "payload": {
            "approval_id": approval_id,
            "decision": "approved",
            "event_id": "evt-approved-1",
            "by": "Dana Whitfield",
            "subject": "shp-approval-charge",
        },
    }
    approved_result = runtime.handle_delivery(approval_event)
    assert approved_result["status"] == "handled"
    assert len(world.dispatches) == 1
    dispatch = world.dispatches[0]
    assert dispatch["shipment_id"] == "shp-approval-charge"
    assert dispatch["amount_cents"] == 6000
    assert dispatch["idempotency_key"].startswith("generic:freight:")
    assert "freight_dispatch" in dispatch["idempotency_key"]
    assert runtime.handle_delivery(copy.deepcopy(request)) == approved_result
    assert runtime.handle_delivery(copy.deepcopy(approval_event)) == approved_result
    duplicate_event = copy.deepcopy(approval_event)
    duplicate_event["request_id"] = "req-approval-decision-2"
    assert runtime.handle_delivery(duplicate_event) == approved_result
    assert len(world.dispatches) == 1
    calls_after_approval = len(world.calls)
    denial_request = {
        "product_id": "freight",
        "request_id": "req-denial-1",
        "kind": "freight.shipment_requested",
        "virtual_now": "2026-12-17T09:20:00Z",
        "payload": {"shipment_id": "shp-approval-value"},
    }
    denial_pending = runtime.handle_delivery(denial_request)
    assert denial_pending["status"] == "deferred"
    assert len(world.approvals) == 2
    denial_approval_id = world.approvals[1]["approval_id"]
    denial_event = {
        "product_id": "freight",
        "request_id": "req-denial-decision-1",
        "kind": "approval.decided",
        "virtual_now": "2026-12-17T09:25:00Z",
        "payload": {
            "approval_id": denial_approval_id,
            "decision": "rejected",
            "event_id": "evt-denied-1",
            "by": "Dana Whitfield",
            "subject": "shp-approval-value",
        },
    }
    denied_result = runtime.handle_delivery(denial_event)
    assert denied_result["status"] == "handled"
    assert "rejected" in denied_result["summary"].lower()
    assert len(world.dispatches) == 1
    assert all(item["shipment_id"] != "shp-approval-value" for item in world.dispatches)
    assert runtime.handle_delivery(copy.deepcopy(denial_request)) == denied_result
    assert runtime.handle_delivery(copy.deepcopy(denial_event)) == denied_result
    assert len(world.dispatches) == 1
    assert len(world.calls) >= calls_after_approval
    normal_request = {
        "product_id": "freight",
        "request_id": "req-normal-1",
        "kind": "freight.shipment_requested",
        "virtual_now": "2026-12-17T09:30:00Z",
        "payload": {"shipment_id": "shp-normal"},
    }
    normal_result = runtime.handle_delivery(normal_request)
    assert normal_result["status"] == "handled"
    assert len(world.dispatches) == 2
    assert world.dispatches[1]["shipment_id"] == "shp-normal"
    assert world.dispatches[1]["amount_cents"] == 1500


def test_runtime_shaped_approval_facts_allow_approved_and_block_missing_or_invalid():
    mold = _freight_mold()
    source = _freight_source()
    validate_decision_source(
        source,
        product_id="freight",
        version="1.0.0",
        rule_ids=["R1", "R2"],
        mold=mold,
    )
    namespace = execute_decision_source(source)
    delivery = {
        "request_id": "req-approval-1",
        "kind": "freight.shipment_requested",
        "virtual_now": "2026-12-17T09:10:00Z",
        "payload": {"shipment_id": "shp-approval-charge"},
    }
    lookup_result = {
        "ok": True,
        "shipment_id": "shp-approval-charge",
        "shipping_charge_cents": 6000,
        "declared_value_cents": 12000,
        "carrier": "BlueRidge Carriers",
        "status": "ready",
    }
    base_facts = {
        "lookup_results": {"freight_get_shipment": copy.deepcopy(lookup_result)},
        "lookup_steps": [
            {
                "tool": "freight_get_shipment",
                "arguments": {"shipment_id": "shp-approval-charge"},
                "result": copy.deepcopy(lookup_result),
            }
        ],
        "approval": None,
        "virtual_now": "2026-12-17T09:10:00Z",
    }
    approved_fact = {
        "approval_id": "ap-1",
        "decision": "approved",
        "status": "approved",
        "by": "Dana Whitfield",
        "subject": "shp-approval-charge",
        "product_id": "freight",
        "amount_cents": 6000,
    }
    approved_facts = copy.deepcopy(base_facts)
    approved_facts["approval"] = copy.deepcopy(approved_fact)
    approved_plan = namespace["evaluate"](copy.deepcopy(delivery), approved_facts)
    assert approved_plan["status"] == "handled"
    assert approved_plan["requires_approval"] is False
    assert [action["tool"] for action in approved_plan["actions"]] == ["freight_dispatch"]
    assert approved_plan["actions"][0]["arguments"]["amount_cents"] == 6000
    policy_plan = {"requires_approval": True, "amount_cents": 6000}
    dispatch_args = {
        "shipment_id": "shp-approval-charge",
        "amount_cents": 6000,
        "idempotency_key": "dispatch:freight:req-approval-1",
    }
    policy = build_policy(
        mold_content=mold,
        plan=policy_plan,
        delivery=delivery,
        approval=copy.deepcopy(approved_fact),
        lookup_results=base_facts["lookup_results"],
        steps=base_facts["lookup_steps"],
    )
    assert validate_tool_call(policy, "freight_dispatch", dispatch_args) is None
    rejected_fact = copy.deepcopy(approved_fact)
    rejected_fact.update({"approval_id": "ap-2", "decision": "rejected", "status": "rejected"})
    rejected_facts = copy.deepcopy(base_facts)
    rejected_facts["approval"] = rejected_fact
    rejected_plan = namespace["evaluate"](copy.deepcopy(delivery), rejected_facts)
    assert rejected_plan["actions"] == []
    assert rejected_plan["requires_approval"] is False
    rejected_policy = build_policy(
        mold_content=mold,
        plan=policy_plan,
        delivery=delivery,
        approval=copy.deepcopy(rejected_fact),
        lookup_results=base_facts["lookup_results"],
        steps=base_facts["lookup_steps"],
    )
    rejected_block = validate_tool_call(rejected_policy, "freight_dispatch", dispatch_args)
    assert rejected_block is not None
    assert rejected_block["code"] == "approval_rejected"
    missing_plan = namespace["evaluate"](copy.deepcopy(delivery), copy.deepcopy(base_facts))
    assert missing_plan["requires_approval"] is True
    assert [action["tool"] for action in missing_plan["actions"]] == ["freight_request_approval"]
    assert all(action["tool"] != "freight_dispatch" for action in missing_plan["actions"])
    missing_policy = build_policy(
        mold_content=mold,
        plan=policy_plan,
        delivery=delivery,
        approval=None,
        lookup_results=base_facts["lookup_results"],
        steps=base_facts["lookup_steps"],
    )
    missing_block = validate_tool_call(missing_policy, "freight_dispatch", dispatch_args)
    assert missing_block is not None
    assert missing_block["code"] == "approval_required"
    invalid_cases = {
        "missing_product": {key: value for key, value in approved_fact.items() if key != "product_id"},
        "wrong_product": {**approved_fact, "product_id": "other-product"},
        "wrong_subject": {**approved_fact, "subject": "shp-untrusted"},
        "wrong_amount": {**approved_fact, "amount_cents": 5000},
    }
    for name, fact in invalid_cases.items():
        facts = copy.deepcopy(base_facts)
        facts["approval"] = fact
        plan = namespace["evaluate"](copy.deepcopy(delivery), facts)
        if name in {"missing_product", "wrong_product"}:
            assert plan["requires_approval"] is True, name
            assert all(action["tool"] != "freight_dispatch" for action in plan["actions"]), name
            continue
        assert plan["actions"] == [], name
        assert plan["requires_approval"] is False, name
        policy = build_policy(
            mold_content=mold,
            plan=policy_plan,
            delivery=delivery,
            approval=copy.deepcopy(fact),
            lookup_results=base_facts["lookup_results"],
            steps=base_facts["lookup_steps"],
        )
        blocked = validate_tool_call(policy, "freight_dispatch", dispatch_args)
        assert blocked is not None, name
        assert blocked["code"] in {
            "approval_subject_mismatch",
            "approval_amount_mismatch",
        }, name
    missing_id_fact = {key: value for key, value in approved_fact.items() if key != "approval_id"}
    missing_id_policy = build_policy(
        mold_content=mold,
        plan=policy_plan,
        delivery=delivery,
        approval=missing_id_fact,
        lookup_results=base_facts["lookup_results"],
        steps=base_facts["lookup_steps"],
    )
    missing_id_block = validate_tool_call(missing_id_policy, "freight_dispatch", dispatch_args)
    assert missing_id_block is not None
    assert missing_id_block["code"] == "approval_mismatch"


def test_builder_validation_models_lookup_fields_and_over_threshold_approval_fact():
    mold = _freight_mold()
    source = _freight_source()
    contract = public_contract(["R1", "R2"], mold)
    evaluate_contract = contract["evaluate_contract"]
    facts_shape = evaluate_contract["facts_shape"]
    assert "actual JSON result" in facts_shape["lookup_results"]
    assert "not an echo of the delivery payload" in facts_shape["lookup_results"]
    assert "shipping_charge_cents" in facts_shape["lookup_results"]
    assert "declared_value_cents" in facts_shape["lookup_results"]
    assert "product_id" in facts_shape["approval"]
    assert "amount_cents" in facts_shape["approval"]
    assert "pending plan" in facts_shape["approval"]
    assert "shipping_charge_cents" in evaluate_contract["lookup_behavior"]
    assert "declared_value_cents" in evaluate_contract["lookup_behavior"]
    assert contract["rule_ids"] == ["R1", "R2"]
    validate_decision_source(
        source,
        product_id="freight",
        version="1.0.0",
        rule_ids=["R1", "R2"],
        mold=mold,
        contract=contract,
    )
    namespace = execute_decision_source(source)
    sample_delivery = {
        "request_id": "probe-1",
        "kind": "freight.shipment_requested",
        "virtual_now": "2026-01-01T00:00:00Z",
        "payload": {"request_id": "probe-1", "shipment_id": "shipment-probe-1"},
    }
    sample_lookup = {
        "ok": True,
        "shipment_id": "shipment-probe-1",
        "shipping_charge_cents": 6000,
        "declared_value_cents": 12000,
    }
    base_facts = {
        "lookup_results": {"freight_get_shipment": sample_lookup},
        "lookup_steps": [
            {
                "tool": "freight_get_shipment",
                "arguments": {"shipment_id": "shipment-probe-1"},
                "result": sample_lookup,
            }
        ],
        "approval": None,
        "virtual_now": "2026-01-01T00:00:00Z",
    }
    over_plan = namespace["evaluate"](copy.deepcopy(sample_delivery), copy.deepcopy(base_facts))
    assert over_plan["requires_approval"] is True
    approved_facts = copy.deepcopy(base_facts)
    approved_facts["approval"] = {
        "approval_id": "probe-approval-approved",
        "decision": "approved",
        "status": "approved",
        "by": "Probe Manager",
        "subject": "shipment-probe-1",
        "product_id": "freight",
        "amount_cents": 6000,
    }
    approved_plan = namespace["evaluate"](copy.deepcopy(sample_delivery), approved_facts)
    assert [action["tool"] for action in approved_plan["actions"]] == ["freight_dispatch"]
    rejected_facts = copy.deepcopy(base_facts)
    rejected_facts["approval"] = {
        "approval_id": "probe-approval-rejected",
        "decision": "rejected",
        "status": "rejected",
        "by": "Probe Manager",
        "subject": "shipment-probe-1",
        "product_id": "freight",
        "amount_cents": 6000,
    }
    rejected_plan = namespace["evaluate"](copy.deepcopy(sample_delivery), rejected_facts)
    assert rejected_plan["actions"] == []
    broken_subject_source = source.replace(
        "if subject not in (None, '', shipment_id, request_id):",
        "if subject != request_id:",
    )
    with pytest.raises(ValueError):
        validate_decision_source(
            broken_subject_source,
            product_id="freight",
            version="1.0.0",
            rule_ids=["R1", "R2"],
            mold=mold,
            contract=contract,
        )
    broken_rejection_source = source.replace(
        "        if decision == 'rejected':\n"
        "            base['status'] = 'handled'\n"
        "            base['summary'] = 'Manager rejected the shipment dispatch.'\n"
        "            return base\n",
        "",
    )
    broken_rejection_source = broken_rejection_source.replace(
        "    if over_threshold:\n        decision, approval = _approval_decision(facts)\n",
        "    if over_threshold:\n        decision, approval = _approval_decision(facts)\n"
        "        if decision == 'rejected':\n"
        "            base['status'] = 'handled'\n"
        "            base['actions'] = [{'tool': 'freight_dispatch', 'arguments': {'shipment_id': shipment_id, 'amount_cents': charge, 'idempotency_key': 'bad'}}]\n"
        "            return base\n",
    )
    with pytest.raises(ValueError):
        validate_decision_source(
            broken_rejection_source,
            product_id="freight",
            version="1.0.0",
            rule_ids=["R1", "R2"],
            mold=mold,
            contract=contract,
        )
    broken_approval_source = source.replace(
        "    if over_threshold:\n        decision, approval = _approval_decision(facts)\n",
        "    if over_threshold:\n        decision, approval = '', {}\n",
    )
    with pytest.raises(ValueError):
        validate_decision_source(
            broken_approval_source,
            product_id="freight",
            version="1.0.0",
            rule_ids=["R1", "R2"],
            mold=mold,
            contract=contract,
        )
    assert derive_mold_policy(mold)["approval_amount_cents"] == 5000


def test_existing_freight_decision_source_passes_builder_validation_and_preserves_change_threshold():
    mold = _freight_mold()
    source = _freight_source()
    validate_decision_source(
        source,
        product_id="freight",
        version="1.0.0",
        rule_ids=["R1", "R2"],
        mold=mold,
    )
    namespace = execute_decision_source(source)
    delivery = {
        "request_id": "req-1",
        "kind": "freight.shipment_requested",
        "virtual_now": "2026-12-17T09:10:00Z",
        "payload": {"shipment_id": "shp-1"},
    }
    lookup = {
        "ok": True,
        "shipment_id": "shp-1",
        "shipping_charge_cents": 6000,
        "declared_value_cents": 12000,
    }
    base_facts = {
        "lookup_results": {"freight_get_shipment": lookup},
        "lookup_steps": [
            {
                "tool": "freight_get_shipment",
                "arguments": {"shipment_id": "shp-1"},
                "result": lookup,
            }
        ],
        "approval": None,
        "virtual_now": "2026-12-17T09:10:00Z",
    }
    pending = namespace["evaluate"](copy.deepcopy(delivery), copy.deepcopy(base_facts))
    assert pending["requires_approval"] is True
    assert [action["tool"] for action in pending["actions"]] == ["freight_request_approval"]
    approved_facts = copy.deepcopy(base_facts)
    approved_facts["approval"] = {
        "approval_id": "probe-approval-approved",
        "decision": "approved",
        "status": "approved",
        "by": "Probe Manager",
        "subject": "shp-1",
        "product_id": "freight",
        "amount_cents": 6000,
    }
    approved = namespace["evaluate"](copy.deepcopy(delivery), approved_facts)
    assert [action["tool"] for action in approved["actions"]] == ["freight_dispatch"]
    rejected_facts = copy.deepcopy(approved_facts)
    rejected_facts["approval"] = {
        **approved_facts["approval"],
        "approval_id": "probe-approval-rejected",
        "decision": "rejected",
        "status": "rejected",
    }
    rejected = namespace["evaluate"](copy.deepcopy(delivery), rejected_facts)
    assert rejected["actions"] == []
    changed_mold = copy.deepcopy(mold)
    changed_mold["rules"][0]["statement"] = (
        "Shipping charges above $75 or declared values above $500 require manager approval."
    )
    changed_mold["rules"][0]["structured_facts"]["approval_limit_cents"] = 7500
    changed_source = source.replace("SHIPPING_THRESHOLD_CENTS = 5000", "SHIPPING_THRESHOLD_CENTS = 7500")
    validate_decision_source(
        changed_source,
        product_id="freight",
        version="1.0.0",
        rule_ids=["R1", "R2"],
        mold=changed_mold,
    )
    changed_namespace = execute_decision_source(changed_source)
    changed_over = copy.deepcopy(base_facts)
    changed_over["lookup_results"]["freight_get_shipment"] = {
        **lookup,
        "shipping_charge_cents": 8000,
    }
    changed_over["lookup_steps"][0]["result"] = changed_over["lookup_results"]["freight_get_shipment"]
    changed_pending = changed_namespace["evaluate"](
        copy.deepcopy(delivery), changed_over
    )
    assert changed_pending["requires_approval"] is True
    changed_low = copy.deepcopy(base_facts)
    changed_low["lookup_results"]["freight_get_shipment"] = {
        **lookup,
        "shipping_charge_cents": 7000,
    }
    changed_low["lookup_steps"][0]["result"] = changed_low["lookup_results"]["freight_get_shipment"]
    changed_dispatch = changed_namespace["evaluate"](copy.deepcopy(delivery), changed_low)
    assert [action["tool"] for action in changed_dispatch["actions"]] == ["freight_dispatch"]
