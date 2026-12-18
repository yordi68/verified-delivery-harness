from __future__ import annotations

from pathlib import Path

from harness.verification.behavior import build_behavioral_probes, evaluate_candidate_behavior
from harness.verification.fixtures import (
    freight_decision_source,
    freight_mold,
    write_candidate_repo,
)

NOOP_SOURCE = """PRODUCT_ID = 'freight'
VERSION = '1.0.0'
RULE_IDS = ['R1', 'R2']


def evaluate(delivery, facts):
    return {
        'status': 'handled',
        'summary': 'Done',
        'actions': [],
        'requires_approval': False,
    }
"""


def _evaluate(
    root: Path,
    mold: dict,
    source: str,
    *,
    product_id: str = "freight",
    version: str = "1.0.0",
):
    order = {"order_id": "order-test", "run_id": "run-test"}
    repo = root / "candidate"
    key = {
        "product_id": product_id,
        "version": version,
        "mold": mold,
        "order": order,
    }
    sha = write_candidate_repo(repo, decision_source=source, **key)
    result = evaluate_candidate_behavior(repo, commit_sha=sha, **key)
    return result, sha


def test_faulty_noop_candidate_fails_freight_behavior(tmp_path):
    mold = freight_mold()
    result, sha = _evaluate(tmp_path / "noop", mold, NOOP_SOURCE)

    assert result["passed"] is False
    assert result["candidate_sha"] == sha
    assert result["rule_count"] == 2
    assert result["covered_rule_count"] == 2
    assert result["meaningful_coverage"] is True
    assert result["failed_rule_ids"] == ["R1", "R2"]
    assert result["untested_critical_rule_ids"] == []
    assert result["decision_contract"]["outcome"] == "passed"
    assert result["decision_contract"]["candidate_sha"] == sha
    assert any("R1: approval_within" in message for message in result["errors"])
    assert any("R2: main_action" in message for message in result["errors"])
    for check in result["rule_checks"]:
        assert check["candidate_sha"] == sha
        assert check["outcome"] == "failed"
        assert check["failures"]
        assert check["trials"]
        assert all(trial["probe_id"] for trial in check["trials"])


def test_correct_freight_candidate_passes_all_generic_probes(tmp_path):
    mold = freight_mold()
    result, sha = _evaluate(tmp_path / "correct", mold, freight_decision_source())

    assert result["passed"] is True
    assert result["candidate_sha"] == sha
    assert result["covered_rule_count"] == 2
    assert result["covered_rule_ids"] == ["R1", "R2"]
    assert result["uncovered_rule_ids"] == []
    assert result["failed_rule_ids"] == []
    assert result["critical_rule_ids"] == ["R1", "R2"]
    assert result["untested_critical_rule_ids"] == []
    assert result["meaningful_coverage"] is True
    assert result["decision_contract"]["outcome"] == "passed"
    assert result["errors"] == []
    assert result["client_tools"] == ["freight_dispatch"]
    assert result["mutating_tools"] == ["freight_dispatch"]
    expectation_types = {probe["expectation"] for probe in result["probes"]}
    assert {
        "generic_main_action",
        "generic_approval_within",
        "generic_approval_over",
        "generic_approval_over_approved",
        "generic_approval_over_rejected",
        "generic_replay",
    } <= expectation_types
    assert all(check["candidate_sha"] == sha for check in result["rule_checks"])
    assert all(
        trial["outcome"] == "passed"
        for check in result["rule_checks"]
        for trial in check["trials"]
    )


def test_freight_candidate_emitting_approval_request_action_is_accepted(tmp_path):
    mold = freight_mold(
        service_contracts=[
            {"name": "freight_dispatch", "input_schema": {}},
            {
                "name": "freight_request_approval",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "reason": {"type": "string"},
                        "idempotency_key": {"type": "string"},
                    },
                    "required": ["reason"],
                    "additionalProperties": False,
                },
            },
        ]
    )
    source = """PRODUCT_ID = 'freight'
VERSION = '1.0.0'
RULE_IDS = ['R1', 'R2']


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {}
    facts = facts if isinstance(facts, dict) else {}
    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}
    request_id = str(delivery.get('request_id') or '')
    shipment_id = str(payload.get('shipment_id') or ('shipment-' + request_id))
    amount = int(payload.get('amount_cents') or 0)
    approval = facts.get('approval') if isinstance(facts.get('approval'), dict) else {}
    decision = str(approval.get('decision') or '').strip().lower()
    if amount > 5000:
        if decision.startswith('reject') or decision in ('denied', 'declined'):
            return {'status': 'handled', 'summary': 'Rejected', 'requires_approval': False, 'actions': []}
        if not decision.startswith('approv'):
            return {
                'status': 'deferred',
                'summary': 'Approval needed',
                'requires_approval': True,
                'actions': [
                    {
                        'tool': 'freight_request_approval',
                        'arguments': {
                            'reason': 'above threshold',
                            'idempotency_key': 'approval:' + request_id,
                        },
                    }
                ],
            }
    return {
        'status': 'handled',
        'summary': 'Dispatched',
        'requires_approval': False,
        'actions': [
            {
                'tool': 'freight_dispatch',
                'arguments': {
                    'shipment_id': shipment_id,
                    'amount_cents': amount,
                    'request_id': request_id,
                    'idempotency_key': 'dispatch:' + request_id,
                },
            }
        ],
    }
"""
    result, _sha = _evaluate(tmp_path / "approval-action", mold, source)
    assert result["passed"] is True
    assert result["failed_rule_ids"] == []
    assert result["untested_critical_rule_ids"] == []
    assert result["covered_rule_ids"] == ["R1", "R2"]


def test_freight_candidate_using_read_only_lookup_catalog_passes(tmp_path):
    mold = freight_mold(
        service_contracts=[
            {
                "name": "freight_get_shipment",
                "input_schema": {
                    "type": "object",
                    "properties": {"shipment_id": {"type": "string"}},
                    "required": ["shipment_id"],
                    "additionalProperties": False,
                },
            },
            {"name": "freight_dispatch", "input_schema": {}},
        ]
    )
    source = """PRODUCT_ID = 'freight'
VERSION = '1.0.0'
RULE_IDS = ['R1', 'R2']


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {}
    facts = facts if isinstance(facts, dict) else {}
    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}
    request_id = str(delivery.get('request_id') or '')
    shipment_id = str(payload.get('shipment_id') or 'shipment-probe')
    lookup = facts.get('lookup_results') if isinstance(facts.get('lookup_results'), dict) else {}
    if 'freight_get_shipment' not in lookup:
        return {
            'summary': 'Looking up shipment',
            'lookup': [{'tool': 'freight_get_shipment', 'arguments': {'shipment_id': shipment_id}}],
        }
    detail = lookup.get('freight_get_shipment') if isinstance(lookup.get('freight_get_shipment'), dict) else {}
    amount = int(detail.get('amount_cents') or payload.get('amount_cents') or 0)
    approval = facts.get('approval') if isinstance(facts.get('approval'), dict) else {}
    decision = str(approval.get('decision') or '').strip().lower()
    if amount > 5000:
        if decision.startswith('reject') or decision in ('denied', 'declined'):
            return {'status': 'handled', 'summary': 'Rejected', 'requires_approval': False, 'actions': []}
        if not decision.startswith('approv'):
            return {'status': 'deferred', 'summary': 'Approval needed', 'requires_approval': True, 'actions': []}
    return {
        'status': 'handled',
        'summary': 'Dispatched',
        'requires_approval': False,
        'actions': [
            {
                'tool': 'freight_dispatch',
                'arguments': {
                    'shipment_id': shipment_id,
                    'amount_cents': amount,
                    'idempotency_key': 'dispatch:' + request_id,
                },
            }
        ],
    }
"""
    result, _sha = _evaluate(tmp_path / "lookup", mold, source)
    assert result["passed"] is True
    assert result["client_tools"] == ["freight_get_shipment", "freight_dispatch"]
    assert result["mutating_tools"] == ["freight_dispatch"]
    assert result["failed_rule_ids"] == []
    assert result["covered_rule_ids"] == ["R1", "R2"]


def test_freight_change_threshold_passes_v2_and_fails_stale_v1(tmp_path):
    v2_mold = freight_mold(
        version="2.0.0",
        threshold_dollars=75,
        kind="change",
        order_id="order-freight-2",
    )
    correct_result, correct_sha = _evaluate(
        tmp_path / "v2",
        v2_mold,
        freight_decision_source(version="2.0.0", threshold_cents=7500),
        version="2.0.0",
    )
    assert correct_result["passed"] is True
    assert correct_result["candidate_sha"] == correct_sha
    assert correct_result["change_detected"] is True
    assert correct_result["change_coverage"]["detected"] is True
    assert correct_result["change_coverage"]["probe_ids"]
    assert any(
        isinstance(probe.get("change"), dict) and probe["change"].get("detected") is True
        for probe in correct_result["probes"]
    )
    assert set(correct_result["covered_rule_ids"]) == {"R1", "R2"}

    stale_result, stale_sha = _evaluate(
        tmp_path / "stale",
        v2_mold,
        freight_decision_source(version="2.0.0", threshold_cents=5000),
        version="2.0.0",
    )
    assert stale_result["passed"] is False
    assert stale_result["candidate_sha"] == stale_sha
    assert stale_sha != correct_sha
    assert "R1" in stale_result["failed_rule_ids"]
    assert any("approval_within" in message for message in stale_result["errors"])
    assert all(check["candidate_sha"] == stale_sha for check in stale_result["rule_checks"])


def test_freight_invalid_action_arguments_fail_behavior(tmp_path):
    schema = {
        "type": "object",
        "properties": {
            "shipment_id": {"type": "string"},
            "amount_cents": {"type": "integer"},
            "idempotency_key": {"type": "string"},
        },
        "required": ["shipment_id"],
        "additionalProperties": False,
    }
    mold = freight_mold(
        service_contracts=[{"name": "freight_dispatch", "input_schema": schema}]
    )
    correct = freight_decision_source()

    missing_required = correct.replace('"shipment_id": shipment_id,', "")
    missing_result, _sha = _evaluate(
        tmp_path / "missing-arg", mold, missing_required
    )
    assert missing_result["passed"] is False
    assert any(
        "missing required argument shipment_id" in message
        for message in missing_result["errors"]
    )

    extra_argument = correct.replace(
        '"shipment_id": shipment_id,',
        '"shipment_id": shipment_id, "unexpected": True,',
    )
    extra_result, _sha = _evaluate(tmp_path / "extra-arg", mold, extra_argument)
    assert extra_result["passed"] is False
    assert any(
        "unknown argument unexpected" in message for message in extra_result["errors"]
    )

    wrong_type = correct.replace('"amount_cents": amount,', '"amount_cents": "5000",')
    type_result, _sha = _evaluate(tmp_path / "wrong-type", mold, wrong_type)
    assert type_result["passed"] is False
    assert any("expected type 'integer'" in message for message in type_result["errors"])


def test_service_contract_discovery_filters_and_rejects_factory_or_unknown_tools(tmp_path):
    mold = freight_mold(
        service_contracts=[
            {"name": "freight_dispatch", "input_schema": {}},
            {"name": "world_brief", "input_schema": {}},
            {"name": "view", "input_schema": {}},
            {"name": "practice_reset", "input_schema": {}},
            {"name": "mark_build_complete", "input_schema": {}},
            {"name": "report_change_live", "input_schema": {}},
            {"name": "shipping_service", "description": "Plain service without schema"},
        ]
    )
    bundle = build_behavioral_probes(mold, product_id="freight", version="1.0.0")
    assert bundle["client_tools"] == ["freight_dispatch"]
    assert bundle["mutating_tools"] == ["freight_dispatch"]
    assert bundle["plain_services"] == ["shipping_service"]
    assert {"world_brief", "view", "practice_reset", "mark_build_complete", "report_change_live"} <= set(
        bundle["factory_tools"]
    )

    for tool_name, expected in (
        ("world_brief", "factory/discovery tool world_brief"),
        ("shipping_service", "unknown tool shipping_service"),
        ("mystery_tool", "unknown tool mystery_tool"),
    ):
        result, _sha = _evaluate(
            tmp_path / tool_name,
            mold,
            freight_decision_source(tool_name=tool_name),
        )
        assert result["passed"] is False
        assert any(expected in message for message in result["errors"])


def test_zero_coverage_candidate_fails_meaningful_coverage(tmp_path):
    mold = {
        "product_id": "freight",
        "version": "1.0.0",
        "rules": [
            {
                "id": "R9",
                "category": "business_objectives",
                "statement": "Aim for customer satisfaction.",
            }
        ],
        "service_contracts": [],
    }
    source = """PRODUCT_ID = 'freight'
VERSION = '1.0.0'
RULE_IDS = ['R9']


def evaluate(delivery, facts):
    return {'status': 'handled', 'summary': 'Done', 'actions': [], 'requires_approval': False}
"""
    result, sha = _evaluate(tmp_path / "zero", mold, source)
    assert result["passed"] is False
    assert result["candidate_sha"] == sha
    assert result["covered_rule_count"] == 0
    assert result["covered_rule_ids"] == []
    assert result["meaningful_coverage"] is False
    assert "behavioral checks exercised no business rules" in result["errors"]
    assert result["uncovered_rule_ids"] == ["R9"]


def test_v11_freight_mutations_fail_generic_behavior(tmp_path):
    schema = {
        "type": "object",
        "required": ["shipment_id", "amount_cents", "idempotency_key"],
        "properties": {
            "shipment_id": {"type": "string"},
            "amount_cents": {"type": "integer"},
            "idempotency_key": {"type": "string"},
        },
    }
    mold = freight_mold(
        service_contracts=[
            {"name": "freight_dispatch", "input_schema": schema},
            {"name": "freight_cancel", "input_schema": schema},
        ]
    )
    source = freight_decision_source()

    correct, correct_sha = _evaluate(tmp_path / "v11-correct", mold, source)
    assert correct["passed"] is True
    assert correct["candidate_sha"] == correct_sha
    assert correct["covered_rule_ids"] == ["R1", "R2"]
    assert correct["failed_rule_ids"] == []
    assert correct["errors"] == []

    cases = [
        (
            "wrong-amount",
            source.replace('"amount_cents": amount,', '"amount_cents": amount + 1,'),
            ["R1", "R2"],
            "does not match trusted expected amount",
        ),
        (
            "cancel",
            freight_decision_source(tool_name="freight_cancel"),
            ["R1", "R2"],
            "expected main action tool freight_dispatch",
        ),
        (
            "wrong-shipment",
            source.replace('"shipment_id": shipment_id,', '"shipment_id": "other",'),
            ["R1", "R2"],
            "does not match requested identifier",
        ),
        (
            "threshold",
            freight_decision_source(threshold_cents=7000),
            ["R1"],
            "approval_over",
        ),
    ]
    for name, mutated_source, expected_rules, expected_error in cases:
        result, sha = _evaluate(tmp_path / f"v11-{name}", mold, mutated_source)
        assert result["passed"] is False, name
        assert result["candidate_sha"] == sha
        assert set(expected_rules) <= set(result["failed_rule_ids"]), name
        assert any(expected_error in message for message in result["errors"]), name
        assert all(check["candidate_sha"] == sha for check in result["rule_checks"])
        if name == "cancel":
            assert any("freight_cancel" in message for message in result["errors"])
        if name == "wrong-shipment":
            assert any("'other'" in message for message in result["errors"])


def test_v14_dispatch_plus_cancel_fails_behavior_with_candidate_sha_and_clear_error(tmp_path):
    schema = {
        "type": "object",
        "required": ["shipment_id", "amount_cents", "idempotency_key"],
        "properties": {
            "shipment_id": {"type": "string"},
            "amount_cents": {"type": "integer"},
            "idempotency_key": {"type": "string"},
        },
    }
    mold = freight_mold(
        service_contracts=[
            {"name": "freight_dispatch", "input_schema": schema},
            {"name": "freight_cancel", "input_schema": schema},
        ]
    )
    source = freight_decision_source()
    mutated = (
        source.rstrip().removesuffix("return base")
        + """base['actions'].append({'tool':'freight_cancel','arguments':{'shipment_id':shipment_id,'amount_cents':amount,'idempotency_key':'cancel:'+request_id}})
    return base
"""
    )
    result, sha = _evaluate(tmp_path / "v14-dispatch-cancel", mold, mutated)
    assert result["passed"] is False
    assert result["candidate_sha"] == sha
    assert result["failed_rule_ids"]
    assert any("freight_cancel" in message for message in result["errors"])
    assert any("Contradictory/incompatible" in message for message in result["errors"])
    assert any("not permitted" in message for message in result["errors"])
    assert all(check["candidate_sha"] == sha for check in result["rule_checks"])
    from harness.runtime.decision_policy import build_policy, validate_tool_call

    delivery = {
        "request_id": "test-1",
        "kind": "freight.dispatch_requested",
        "payload": {"shipment_id": "s-123", "amount_cents": 1200},
    }
    namespace: dict = {}
    exec(mutated, namespace)
    plan = namespace["evaluate"](delivery, {})
    policy = build_policy(mold_content=mold, plan=plan, delivery=delivery)
    action = plan["actions"][1]
    blocked = validate_tool_call(policy, action["tool"], action["arguments"])
    assert blocked is not None
    assert blocked["code"] == "unauthorized_action"
    assert "freight_cancel" in blocked["message"]


def test_generic_probes_allow_valid_companion_action_and_reject_bad_companion(tmp_path):
    dispatch_schema = {
        "type": "object",
        "required": ["shipment_id", "amount_cents", "idempotency_key"],
        "properties": {
            "shipment_id": {"type": "string"},
            "amount_cents": {"type": "integer"},
            "idempotency_key": {"type": "string"},
        },
    }
    notify_schema = {
        "type": "object",
        "required": ["shipment_id", "message", "idempotency_key"],
        "properties": {
            "shipment_id": {"type": "string"},
            "message": {"type": "string"},
            "idempotency_key": {"type": "string"},
        },
    }
    contracts = [
        {"name": "freight_dispatch", "input_schema": dispatch_schema},
        {"name": "freight_cancel", "input_schema": dispatch_schema},
        {"name": "freight_notify", "input_schema": notify_schema},
    ]
    mold = freight_mold(service_contracts=contracts)
    mold["rules"].append(
        {
            "id": "R3",
            "statement": "Send a dispatch notification to the customer after each dispatch.",
        }
    )
    source = freight_decision_source(rule_ids=("R1", "R2", "R3"))
    companion_action = (
        '        {\n'
        '            "tool": "freight_notify",\n'
        '            "arguments": {\n'
        '                "shipment_id": shipment_id,\n'
        '                "message": "Dispatched " + shipment_id,\n'
        '                "idempotency_key": "notify:" + PRODUCT_ID + ":" + request_id,\n'
        '            },\n'
        '        },\n'
    )
    marker = '    base["actions"] = [\n'
    assert marker in source
    companion_source = source.replace(marker, marker + companion_action, 1)
    correct, correct_sha = _evaluate(
        tmp_path / "companion-correct", mold, companion_source
    )
    assert correct["passed"] is True
    assert correct["candidate_sha"] == correct_sha
    assert correct["failed_rule_ids"] == []
    assert correct["errors"] == []

    dispatch_only, dispatch_only_sha = _evaluate(
        tmp_path / "companion-missing", mold, source
    )
    assert dispatch_only["passed"] is False
    assert dispatch_only["candidate_sha"] == dispatch_only_sha
    assert any("missing required side effect" in message for message in dispatch_only["errors"])
    assert any("freight_notify" in message for message in dispatch_only["errors"])

    wrong_shipment = companion_source.replace(
        '"shipment_id": shipment_id,\n                "message": "Dispatched "',
        '"shipment_id": "other",\n                "message": "Dispatched "',
    )
    assert wrong_shipment != companion_source
    bad, bad_sha = _evaluate(tmp_path / "companion-wrong-shipment", mold, wrong_shipment)
    assert bad["passed"] is False
    assert bad["candidate_sha"] == bad_sha
    assert any("does not match requested identifier" in message for message in bad["errors"])
    assert any("'other'" in message for message in bad["errors"])

    unrequested_mold = freight_mold(service_contracts=contracts)
    unrequested_source = freight_decision_source()
    unrequested_companion = unrequested_source.replace(marker, marker + companion_action, 1)
    unrequested, unrequested_sha = _evaluate(
        tmp_path / "companion-unrequested", unrequested_mold, unrequested_companion
    )
    assert unrequested["passed"] is False
    assert unrequested["candidate_sha"] == unrequested_sha
    assert any("freight_notify" in message for message in unrequested["errors"])
    assert any("not permitted" in message for message in unrequested["errors"])


def test_generic_probes_align_runtime_approval_facts_and_lookup_catalog():
    schema = {
        "type": "object",
        "required": ["shipment_id", "amount_cents", "idempotency_key"],
        "properties": {
            "shipment_id": {"type": "string"},
            "amount_cents": {"type": "integer"},
            "idempotency_key": {"type": "string"},
        },
    }
    mold = freight_mold(
        service_contracts=[
            {
                "name": "freight_get_shipment",
                "input_schema": {
                    "type": "object",
                    "required": ["shipment_id"],
                    "properties": {"shipment_id": {"type": "string"}},
                },
            },
            {"name": "freight_dispatch", "input_schema": schema},
        ]
    )
    bundle = build_behavioral_probes(mold, product_id="freight", version="1.0.0")
    approved = bundle["probes"]["approval_over_approved"]
    rejected = bundle["probes"]["approval_over_rejected"]
    for probe, decision, approval_id in (
        (approved, "approved", "ap-probe-approved"),
        (rejected, "rejected", "ap-probe-rejected"),
    ):
        payload = probe["delivery"]["payload"]
        shipment_id = payload["shipment_id"]
        assert probe["delivery"]["request_id"] == payload["request_id"]
        approval = probe["facts"]["approval"]
        assert approval["approval_id"] == approval_id
        assert approval["decision"] == decision
        assert approval["status"] == decision
        assert approval["product_id"] == "freight"
        assert approval["amount_cents"] == 5001
        assert approval["subject"] == shipment_id
        assert approval["by"] == "Probe Manager"
    payload = bundle["probes"]["main_action"]["delivery"]["payload"]
    shipment_id = payload["shipment_id"]
    catalog = bundle["probes"]["main_action"]["lookup_catalog"]["freight_get_shipment"]
    detail = catalog["default"]
    assert detail["ok"] is True
    assert detail["request_id"] == payload["request_id"]
    assert detail["id"] == shipment_id
    assert detail["shipment_id"] == shipment_id
    assert detail["shipping_charge_cents"] == 4999
    assert detail["declared_value_cents"] == 4999
    assert detail["quote_cents"] == 4999
    assert detail["carrier"] == "Probe Carrier"


def test_candidate_requiring_runtime_approval_subject_product_and_amount_passes(tmp_path):
    schema = {
        "type": "object",
        "required": ["shipment_id", "amount_cents", "idempotency_key"],
        "properties": {
            "shipment_id": {"type": "string"},
            "amount_cents": {"type": "integer"},
            "idempotency_key": {"type": "string"},
        },
    }
    mold = freight_mold(service_contracts=[{"name": "freight_dispatch", "input_schema": schema}])
    source = """PRODUCT_ID = 'freight'
VERSION = '1.0.0'
RULE_IDS = ['R1', 'R2']


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {}
    facts = facts if isinstance(facts, dict) else {}
    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}
    request_id = str(delivery.get('request_id') or '')
    shipment_id = str(payload.get('shipment_id') or ('shipment-' + request_id))
    amount = int(payload.get('amount_cents') or 0)
    approval = facts.get('approval') if isinstance(facts.get('approval'), dict) else {}
    decision = str(approval.get('decision') or '').strip().lower()
    if amount > 5000:
        if decision == 'rejected':
            return {
                'status': 'handled',
                'summary': 'Rejected',
                'requires_approval': False,
                'amount_cents': amount,
                'actions': [],
            }
        if (
            decision != 'approved'
            or approval.get('product_id') != PRODUCT_ID
            or approval.get('amount_cents') != amount
            or approval.get('subject') != shipment_id
        ):
            return {
                'status': 'deferred',
                'summary': 'Approval needed',
                'requires_approval': True,
                'approval_reason': 'above threshold',
                'amount_cents': amount,
                'actions': [],
            }
    return {
        'status': 'handled',
        'summary': 'Dispatched',
        'requires_approval': False,
        'amount_cents': amount,
        'actions': [
            {
                'tool': 'freight_dispatch',
                'arguments': {
                    'shipment_id': shipment_id,
                    'amount_cents': amount,
                    'idempotency_key': 'dispatch:' + PRODUCT_ID + ':' + request_id,
                },
            }
        ],
    }
"""
    result, sha = _evaluate(tmp_path / "runtime-facts", mold, source)
    assert result["passed"] is True
    assert result["candidate_sha"] == sha
    assert result["failed_rule_ids"] == []
    assert result["errors"] == []


def test_generic_behavior_accepts_rule_derived_fee_and_rejects_self_asserted_wrong_amount(tmp_path):
    schema = {
        "type": "object",
        "required": ["order_id", "amount_cents", "idempotency_key"],
        "properties": {
            "order_id": {"type": "string"},
            "amount_cents": {"type": "integer"},
            "idempotency_key": {"type": "string"},
        },
    }
    mold = {
        "product_id": "ledger",
        "version": "1.0.0",
        "rules": [
            {
                "id": "R1",
                "category": "financial_rules",
                "statement": "Charge a 10% processing fee on each order.",
                "structured_facts": {"percentages": [10]},
            }
        ],
        "service_contracts": [{"name": "ledger_process", "input_schema": schema}],
    }
    template = """PRODUCT_ID = 'ledger'
VERSION = '1.0.0'
RULE_IDS = ['R1']


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {}
    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}
    request_id = str(delivery.get('request_id') or '')
    amount = int(payload.get('amount_cents') or 0)
    fee = __FEE_EXPR__
    return {
        'status': 'handled',
        'summary': 'Processed',
        'requires_approval': False,
        'amount_cents': fee,
        'actions': [
            {
                'tool': 'ledger_process',
                'arguments': {
                    'order_id': str(payload.get('order_id') or ''),
                    'amount_cents': fee,
                    'idempotency_key': 'process:' + PRODUCT_ID + ':' + request_id,
                },
            }
        ],
    }
"""
    correct, correct_sha = _evaluate(
        tmp_path / "derived-correct",
        mold,
        template.replace("__FEE_EXPR__", "int(round(amount * 0.1))"),
        product_id="ledger",
    )
    assert correct["passed"] is True
    assert correct["candidate_sha"] == correct_sha
    assert correct["failed_rule_ids"] == []

    wrong, wrong_sha = _evaluate(
        tmp_path / "derived-wrong",
        mold,
        template.replace("__FEE_EXPR__", "int(round(amount * 0.1)) + 1"),
        product_id="ledger",
    )
    assert wrong["passed"] is False
    assert wrong["candidate_sha"] == wrong_sha
    assert "R1" in wrong["failed_rule_ids"]
    assert any("does not match trusted expected amount" in message for message in wrong["errors"])


def test_uncovered_critical_money_rule_fails(tmp_path):
    mold = {
        "product_id": "freight",
        "version": "1.0.0",
        "rules": [
            {
                "id": "R1",
                "category": "financial_rules",
                "statement": "Maintain accurate ledger entries.",
            },
            {
                "id": "R2",
                "category": "inputs",
                "statement": "Dispatch a shipment for each order.",
            },
        ],
        "service_contracts": [{"name": "freight_dispatch", "input_schema": {}}],
    }
    source = freight_decision_source(rule_ids=("R1", "R2"), threshold_cents=5000)
    result, sha = _evaluate(tmp_path / "critical", mold, source)
    assert result["passed"] is False
    assert result["candidate_sha"] == sha
    assert result["critical_rule_ids"] == ["R1"]
    assert result["untested_critical_rule_ids"] == ["R1"]
    assert result["covered_rule_ids"] == ["R2"]
    assert result["covered_rule_count"] == 1
    assert result["failed_rule_ids"] == []
    assert result["meaningful_coverage"] is True
    assert "untested_critical_money_rule: R1" in result["errors"]
    assert "behavioral checks exercised no business rules" not in result["errors"]
