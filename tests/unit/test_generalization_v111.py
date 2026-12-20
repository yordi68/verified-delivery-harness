from __future__ import annotations

import json

from harness.builders.product_codegen import (
    _approval_subject,
    _delivery_kind_sample_plan,
    _sample_lookup_result,
    _sample_payload,
    derive_mold_policy,
    generate_decision_source,
    public_contract,
    validate_decision_source,
)
from harness.runtime.decision_policy import build_policy, validate_tool_call
from harness.verification.behavior import (
    _infer_identifier_fields,
    build_behavioral_probes,
)


def _seed_vault_mold() -> dict:
    return {
        "product_id": "seed-vault-desk",
        "version": "1.0.0",
        "client_name": "Synthetic Seed Vault",
        "kind": "new_product",
        "request_text": "Build a seed vault desk that issues curator-approved seed accession loans.",
        "delivery_types": [
            {
                "kind": "seedloan.requested",
                "description": "A seed loan request with accession_id, loan_cents and request_id.",
            }
        ],
        "rules": [
            {
                "id": "V1",
                "name": "Curator approval",
                "category": "approvals",
                "statement": "Issue seed loans only with curator approval when the amount is above $120.",
                "structured_facts": {"approval_limit_cents": 12000},
            },
            {
                "id": "V2",
                "name": "Single issuance",
                "category": "duplicate_events",
                "statement": "Issue the seed loan exactly once after approval with a stable idempotency key.",
            },
        ],
        "service_contracts": [
            {
                "name": "vault_lookup_accession",
                "description": "Look up a seed accession record.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["accession_id"],
                    "properties": {"accession_id": {"type": "string"}},
                },
            },
            {
                "name": "vault_request_approval",
                "description": "Request curator approval for a seed loan.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["accession_id", "loan_cents", "idempotency_key"],
                    "properties": {
                        "accession_id": {"type": "string"},
                        "loan_cents": {"type": "integer"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
            {
                "name": "vault_issue_loan",
                "description": "Issue a seed accession loan exactly once.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["accession_id", "loan_cents", "idempotency_key"],
                    "properties": {
                        "accession_id": {"type": "string"},
                        "loan_cents": {"type": "integer"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
        ],
    }


def _seed_vault_decision_source() -> str:
    return '''PRODUCT_ID = 'seed-vault-desk'
VERSION = '1.0.0'
RULE_IDS = ['V1', 'V2']
APPROVAL_LIMIT_CENTS = 12000


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {}
    facts = facts if isinstance(facts, dict) else {}
    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}
    request_id = str(delivery.get('request_id') or payload.get('request_id') or '').strip()
    accession_id = str(payload.get('accession_id') or '').strip()
    try:
        loan_cents = int(payload.get('loan_cents'))
    except (TypeError, ValueError):
        loan_cents = 0
    base = {'summary': '', 'actions': [], 'requires_approval': False,
            'amount_cents': loan_cents, 'approval_reason': ''}
    if not request_id or not accession_id:
        base['status'] = 'rejected'
        base['summary'] = 'request_id and accession_id are required.'
        return base
    lookups = facts.get('lookup_results') if isinstance(facts.get('lookup_results'), dict) else {}
    accession = lookups.get('vault_lookup_accession')
    if not isinstance(accession, dict):
        base['summary'] = 'Looking up accession.'
        base['lookup'] = [{'tool': 'vault_lookup_accession', 'arguments': {'accession_id': accession_id}}]
        return base
    if loan_cents > APPROVAL_LIMIT_CENTS:
        approval = facts.get('approval') if isinstance(facts.get('approval'), dict) else None
        raw = approval.get('decision') if isinstance(approval, dict) else None
        if raw is None and isinstance(approval, dict):
            raw = approval.get('status')
        decision = str(raw or '').strip().lower()
        if decision.startswith('reject') or decision in ('denied', 'deny', 'declined'):
            base['status'] = 'handled'
            base['summary'] = 'Curator rejected the seed loan.'
            return base
        if not decision.startswith('approv'):
            base['requires_approval'] = True
            base['approval_reason'] = 'Seed loan exceeds the curator approval limit.'
            base['actions'] = [{
                'tool': 'vault_request_approval',
                'arguments': {
                    'accession_id': accession_id,
                    'loan_cents': loan_cents,
                    'idempotency_key': 'approval:' + request_id,
                },
            }]
            return base
        if approval.get('subject') != accession_id:
            base['status'] = 'deferred'
            base['summary'] = 'Approval subject does not match the accession.'
            return base
    base['status'] = 'handled'
    base['summary'] = 'Issued the seed loan.'
    base['actions'] = [{
        'tool': 'vault_issue_loan',
        'arguments': {
            'accession_id': accession_id,
            'loan_cents': loan_cents,
            'idempotency_key': 'issue:' + request_id,
        },
    }]
    return base
'''


def _specimen_mold(*, lookup_only: bool = False) -> dict:
    description = (
        "A specimen permit request with request_code."
        if lookup_only
        else "A specimen loan request with case_reference and storehouse_code."
    )
    return {
        "product_id": "specimen-desk",
        "version": "1.0.0",
        "client_name": "Synthetic Specimen Desk",
        "kind": "new_product",
        "delivery_types": [
            {
                "kind": "specimen.loan_requested",
                "description": description,
            }
        ],
        "rules": [
            {
                "id": "S1",
                "name": "Supervisor approval",
                "category": "approvals",
                "statement": "Issue specimen loans only with supervisor approval when the amount is above $80.",
                "structured_facts": {"approval_limit_cents": 8000},
            },
            {
                "id": "S2",
                "name": "Single issuance",
                "category": "duplicate_events",
                "statement": "Issue each specimen loan exactly once with an idempotency_key.",
            },
        ],
        "service_contracts": [
            {
                "name": "catalog_lookup_request" if lookup_only else "catalog_lookup_specimen",
                "description": "Look up a specimen request record.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["request_code" if lookup_only else "case_reference"],
                    "properties": {
                        ("request_code" if lookup_only else "case_reference"): {"type": "string"}
                    },
                },
            },
            {
                "name": "catalog_request_approval",
                "description": "Request supervisor approval for a specimen loan.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "specimen_reference" if lookup_only else "case_reference",
                        "loan_cents",
                        "idempotency_key",
                    ],
                    "properties": {
                        ("specimen_reference" if lookup_only else "case_reference"): {"type": "string"},
                        "loan_cents": {"type": "integer"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
            {
                "name": "catalog_issue_loan",
                "description": "Issue an approved specimen loan exactly once.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "specimen_reference" if lookup_only else "case_reference",
                        "loan_cents",
                        "idempotency_key",
                    ]
                    + ([] if lookup_only else ["storehouse_code"]),
                    "properties": {
                        ("specimen_reference" if lookup_only else "case_reference"): {"type": "string"},
                        "loan_cents": {"type": "integer"},
                        "idempotency_key": {"type": "string"},
                        **({} if lookup_only else {"storehouse_code": {"type": "string"}}),
                    },
                },
            },
        ],
    }


def test_seed_vault_reproduction_has_no_unrelated_shipment_identifier():
    mold = _seed_vault_mold()
    assert "shipment_id" not in json.dumps(mold)
    contract = public_contract(["V1", "V2"], mold)
    plan = _delivery_kind_sample_plan(contract, mold, "seedloan.requested")
    payload = _sample_payload(
        contract,
        mold=mold,
        kind="seedloan.requested",
        plan=plan,
        amount_cents=12000,
    )
    assert "shipment_id" not in payload
    assert "appointment_id" not in payload
    assert "patient_id" not in payload
    assert "ticket_id" not in payload
    assert payload["accession_id"] == "accession-probe-1"
    assert payload["request_id"] == "probe-1"
    subject = _approval_subject(payload, "probe-1", plan=plan)
    assert subject == payload["accession_id"]
    assert subject != "shipment-probe-1"
    lookup = _sample_lookup_result(
        "vault_lookup_accession",
        mold=mold,
        contract=contract,
        payload=payload,
        amount_cents=12001,
        plan=plan,
    )
    assert lookup["accession_id"] == payload["accession_id"]
    assert "shipment_id" not in lookup
    assert lookup["loan_cents"] == 12001
    validate_decision_source(
        _seed_vault_decision_source(),
        product_id="seed-vault-desk",
        version="1.0.0",
        rule_ids=["V1", "V2"],
        mold=mold,
    )


def test_unfamiliar_identifier_that_does_not_end_in_id_is_derived_consistently():
    mold = _specimen_mold()
    contract = public_contract(["S1", "S2"], mold)
    plan = _delivery_kind_sample_plan(contract, mold, "specimen.loan_requested")
    payload = _sample_payload(
        contract,
        mold=mold,
        kind="specimen.loan_requested",
        plan=plan,
        amount_cents=8000,
    )
    assert payload["case_reference"] == "case-probe-1"
    assert payload["storehouse_code"] == "storehouse-probe-1"
    assert "shipment_id" not in payload
    assert "accession_id" not in payload
    assert "order_id" not in payload
    assert "ticket_id" not in payload
    assert _approval_subject(payload, "probe-1", plan=plan) == payload["case_reference"]
    assert _approval_subject(payload, "probe-1", plan=plan) != payload["storehouse_code"]

    # Identifiers ending in _reference and _code are also inferred generically
    # by independent behavioral verification.
    schemas = {entry["name"]: entry for entry in mold["service_contracts"]}
    identifiers = _infer_identifier_fields(mold, schemas)
    assert "case_reference" in identifiers
    assert "storehouse_code" in identifiers
    bundle = build_behavioral_probes(mold, product_id="specimen-desk", version="1.0.0")
    assert bundle["probes"]
    for probe in bundle["probes"].values():
        probe_payload = probe["delivery"]["payload"]
        assert "shipment_id" not in probe_payload
        assert "accession_id" not in probe_payload
        if isinstance(probe.get("facts", {}).get("approval"), dict):
            approval = probe["facts"]["approval"]
            assert approval["subject"] == probe_payload["case_reference"]
            assert approval["subject"] != probe_payload["storehouse_code"]


def test_multiple_identifiers_with_different_purposes_keep_distinct_values():
    mold = _specimen_mold()
    mold["delivery_types"][0]["description"] = (
        "A specimen loan request with case_reference, storehouse_code and custodian_reference."
    )
    contract = public_contract(["S1", "S2"], mold)
    plan = _delivery_kind_sample_plan(contract, mold, "specimen.loan_requested")
    payload = _sample_payload(
        contract,
        mold=mold,
        kind="specimen.loan_requested",
        plan=plan,
        amount_cents=8001,
    )
    assert payload["case_reference"] == "case-probe-1"
    assert payload["storehouse_code"] == "storehouse-probe-1"
    assert payload["custodian_reference"] == "custodian-probe-1"
    assert len({payload["case_reference"], payload["storehouse_code"], payload["custodian_reference"]}) == 3
    assert _approval_subject(payload, "probe-1", plan=plan) == payload["case_reference"]


def test_multiple_delivery_kinds_get_separate_payload_schemas_and_samples():
    mold = {
        "product_id": "dual-desk",
        "version": "1.0.0",
        "delivery_types": [
            {
                "kind": "specimen.loan_requested",
                "description": "A specimen loan request with case_reference.",
            },
            {
                "kind": "inventory.audit_due",
                "description": "An inventory audit event with batch_code.",
            },
        ],
        "rules": [
            {
                "id": "D1",
                "name": "Specimen issuance",
                "category": "integrations",
                "statement": "For specimen.loan_requested issue specimen_issue_loan exactly once.",
            },
            {
                "id": "D2",
                "name": "Inventory audit",
                "category": "integrations",
                "statement": "For inventory.audit_due record the audit with inventory_record_audit.",
            },
        ],
        "service_contracts": [
            {
                "name": "specimen_lookup_case",
                "description": "Look up a specimen case.",
                "input_schema": {
                    "type": "object",
                    "required": ["case_reference"],
                    "properties": {"case_reference": {"type": "string"}},
                },
            },
            {
                "name": "specimen_issue_loan",
                "description": "Issue a specimen loan once.",
                "input_schema": {
                    "type": "object",
                    "required": ["case_reference", "idempotency_key"],
                    "properties": {
                        "case_reference": {"type": "string"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
            {
                "name": "inventory_record_audit",
                "description": "Record an inventory audit.",
                "input_schema": {
                    "type": "object",
                    "required": ["batch_code", "idempotency_key"],
                    "properties": {
                        "batch_code": {"type": "string"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
        ],
    }
    contract = public_contract(["D1", "D2"], mold)
    specimen_plan = _delivery_kind_sample_plan(contract, mold, "specimen.loan_requested")
    audit_plan = _delivery_kind_sample_plan(contract, mold, "inventory.audit_due")
    specimen_payload = _sample_payload(
        contract, mold=mold, kind="specimen.loan_requested", plan=specimen_plan
    )
    audit_payload = _sample_payload(
        contract, mold=mold, kind="inventory.audit_due", plan=audit_plan
    )
    assert specimen_payload["case_reference"] == "case-probe-1"
    assert "batch_code" not in specimen_payload
    assert audit_payload["batch_code"] == "batch-probe-1"
    assert "case_reference" not in audit_payload
    assert "request_id" in specimen_payload and "request_id" in audit_payload


def test_required_identifier_can_come_from_lookup_result_not_delivery_payload():
    mold = _specimen_mold(lookup_only=True)
    contract = public_contract(["S1", "S2"], mold)
    plan = _delivery_kind_sample_plan(contract, mold, "specimen.loan_requested")
    payload = _sample_payload(
        contract,
        mold=mold,
        kind="specimen.loan_requested",
        plan=plan,
        amount_cents=8001,
    )
    assert payload["request_code"] == "request-probe-1"
    assert "specimen_reference" not in payload
    assert "shipment_id" not in payload
    lookup = _sample_lookup_result(
        "catalog_lookup_request",
        mold=mold,
        contract=contract,
        payload=payload,
        amount_cents=8001,
        plan=plan,
    )
    assert lookup["request_code"] == payload["request_code"]
    assert lookup["specimen_reference"] == "specimen-probe-1"
    subject = _approval_subject(
        payload,
        "probe-1",
        plan=plan,
        lookup_results={"catalog_lookup_request": lookup},
    )
    assert subject == "specimen-probe-1"


def _permit_mold(*, unconditional: bool = False, threshold_cents: int = 10000) -> dict:
    approval_statement = (
        "Every permit request requires supervisor approval from supervisors in #permits "
        "with ledger_request_approval before ledger_issue_permit."
        if unconditional
        else "Any ledger_issue_permit above 10000 pence needs supervisor approval from "
        "supervisors in #permits with ledger_request_approval before the permit call."
    )
    rule: dict = {
        "id": "P1",
        "name": "Permit approval",
        "category": "approvals",
        "statement": approval_statement,
    }
    if not unconditional:
        rule["structured_facts"] = {"approval_limit_cents": threshold_cents}
    return {
        "product_id": "permit-desk",
        "version": "1.0.0",
        "client_name": "Synthetic Permit Desk",
        "kind": "new_product",
        "delivery_types": [
            {
                "kind": "permit.requested",
                "description": "A permit request with case_reference and fee_cents.",
            }
        ],
        "rules": [
            rule,
            {
                "id": "P2",
                "name": "Single permit",
                "category": "duplicate_events",
                "statement": "Issue each permit exactly once with ledger_issue_permit and an idempotency_key.",
            },
        ],
        "service_contracts": [
            {
                "name": "ledger_lookup_permit",
                "description": "Look up a permit record.",
                "input_schema": {
                    "type": "object",
                    "required": ["case_reference"],
                    "properties": {"case_reference": {"type": "string"}},
                },
            },
            {
                "name": "ledger_request_approval",
                "description": "Request supervisor approval for a permit.",
                "input_schema": {
                    "type": "object",
                    "required": ["case_reference", "fee_cents", "idempotency_key"],
                    "properties": {
                        "case_reference": {"type": "string"},
                        "fee_cents": {"type": "integer"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
            {
                "name": "ledger_issue_permit",
                "description": "Issue a permit exactly once.",
                "input_schema": {
                    "type": "object",
                    "required": ["case_reference", "fee_cents", "idempotency_key"],
                    "properties": {
                        "case_reference": {"type": "string"},
                        "fee_cents": {"type": "integer"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
        ],
    }


def _permit_policy(
    approval: dict | None,
    *,
    fee_cents: int,
    unconditional: bool = False,
    extra_payload: dict | None = None,
) -> dict:
    mold = _permit_mold(unconditional=unconditional)
    payload = {"request_id": "req-permit-1", "case_reference": "case-7", "fee_cents": fee_cents}
    if extra_payload:
        payload.update(extra_payload)
    delivery = {
        "request_id": "req-permit-1",
        "kind": "permit.requested",
        "virtual_now": "2026-12-19T10:00:00Z",
        "payload": payload,
    }
    plan = {
        "status": "handled" if approval else "deferred",
        "requires_approval": bool(
            approval is None and (unconditional or fee_cents > 10000)
        ),
        "amount_cents": fee_cents,
    }
    return build_policy(
        mold_content=mold,
        plan=plan,
        delivery=delivery,
        approval=approval,
        lookup_results={"ledger_lookup_permit": {"case_reference": "case-7"}},
        steps=[
            {
                "tool": "ledger_lookup_permit",
                "arguments": {"case_reference": "case-7"},
                "result": {"case_reference": "case-7"},
            }
        ],
    )


def _approval_fact(
    *,
    subject: object = "case-7",
    decision: str = "approved",
    amount_cents: int | None = 10001,
) -> dict:
    fact = {
        "approval_id": "ap-1",
        "decision": decision,
        "status": decision,
        "by": "Supervisor",
        "subject": subject,
        "product_id": "permit-desk",
    }
    if amount_cents is not None:
        fact["amount_cents"] = amount_cents
    return fact


def test_approval_requires_matching_subject_record_and_action():
    args = {"case_reference": "case-7", "fee_cents": 10001, "idempotency_key": "issue:case-7"}
    policy = _permit_policy(_approval_fact(), fee_cents=10001)
    assert validate_tool_call(policy, "ledger_issue_permit", args) is None

    wrong_record = _permit_policy(_approval_fact(subject="case-8"), fee_cents=10001)
    blocked = validate_tool_call(wrong_record, "ledger_issue_permit", args)
    assert blocked is not None
    assert blocked["code"] in {"approval_subject_mismatch", "subject_mismatch"}

    # A trusted identifier for a different purpose in the same delivery must not
    # authorize the permit action when it does not match the action subject.
    wrong_purpose = _permit_policy(
        _approval_fact(subject="site-9"),
        fee_cents=10001,
        extra_payload={"site_code": "site-9"},
    )
    blocked_purpose = validate_tool_call(wrong_purpose, "ledger_issue_permit", args)
    assert blocked_purpose is not None
    assert blocked_purpose["code"] == "approval_subject_mismatch"

    missing = validate_tool_call(
        _permit_policy(None, fee_cents=10001),
        "ledger_issue_permit",
        args,
    )
    assert missing is not None
    assert missing["code"] == "approval_required"


def test_pending_denied_and_missing_or_ambiguous_approval_fail_safely():
    args = {"case_reference": "case-7", "fee_cents": 10001, "idempotency_key": "issue:case-7"}
    pending = validate_tool_call(
        _permit_policy(_approval_fact(decision="pending"), fee_cents=10001),
        "ledger_issue_permit",
        args,
    )
    assert pending is not None
    assert pending["code"] == "approval_required"

    denied = validate_tool_call(
        _permit_policy(_approval_fact(decision="denied"), fee_cents=10001),
        "ledger_issue_permit",
        args,
    )
    assert denied is not None
    assert denied["code"] == "approval_rejected"

    for subject in (None, "", ["case-7"], {"id": "case-7"}):
        fact = _approval_fact(subject=subject)
        policy = _permit_policy(fact, fee_cents=10001)
        blocked = validate_tool_call(policy, "ledger_issue_permit", args)
        assert blocked is not None
        assert blocked["code"] == "approval_mismatch"

    no_id = _approval_fact()
    no_id.pop("approval_id")
    blocked_missing_id = validate_tool_call(
        _permit_policy(no_id, fee_cents=10001),
        "ledger_issue_permit",
        args,
    )
    assert blocked_missing_id is not None
    assert blocked_missing_id["code"] == "approval_mismatch"


def test_exact_monetary_approval_boundary_at_threshold_and_one_above():
    exact_args = {"case_reference": "case-7", "fee_cents": 10000, "idempotency_key": "issue:exact"}
    over_args = {"case_reference": "case-7", "fee_cents": 10001, "idempotency_key": "issue:over"}
    mold = _permit_mold()
    assert derive_mold_policy(mold)["approval_amount_cents"] == 10000

    exact_policy = _permit_policy(None, fee_cents=10000)
    assert exact_policy.get("requires_approval") is False
    assert validate_tool_call(exact_policy, "ledger_issue_permit", exact_args) is None

    over_policy = _permit_policy(None, fee_cents=10001)
    blocked_over = validate_tool_call(over_policy, "ledger_issue_permit", over_args)
    assert blocked_over is not None
    assert blocked_over["code"] == "approval_required"

    approved_exact = _permit_policy(
        _approval_fact(amount_cents=10000), fee_cents=10000
    )
    assert validate_tool_call(approved_exact, "ledger_issue_permit", exact_args) is None
    approved_over = _permit_policy(
        _approval_fact(amount_cents=10001), fee_cents=10001
    )
    assert validate_tool_call(approved_over, "ledger_issue_permit", over_args) is None
    wrong_amount = _permit_policy(
        _approval_fact(amount_cents=10000), fee_cents=10001
    )
    blocked_amount = validate_tool_call(wrong_amount, "ledger_issue_permit", over_args)
    assert blocked_amount is not None
    assert blocked_amount["code"] == "approval_amount_mismatch"


def test_non_monetary_approval_workflow_pending_approved_and_denied(tmp_path):
    args = {"case_reference": "case-7", "fee_cents": 0, "idempotency_key": "issue:case-7"}
    policy_unconditional = _permit_policy(
        _approval_fact(amount_cents=None), fee_cents=0, unconditional=True
    )
    assert validate_tool_call(policy_unconditional, "ledger_issue_permit", args) is None
    pending = validate_tool_call(
        _permit_policy(None, fee_cents=0, unconditional=True),
        "ledger_issue_permit",
        args,
    )
    assert pending is not None
    assert pending["code"] == "approval_required"
    denied = validate_tool_call(
        _permit_policy(_approval_fact(decision="rejected", amount_cents=None), fee_cents=0, unconditional=True),
        "ledger_issue_permit",
        args,
    )
    assert denied is not None
    assert denied["code"] == "approval_rejected"

    # Builder validation also succeeds for a correct unconditional approval
    # workflow with no monetary threshold.
    mold = _permit_mold(unconditional=True)
    source = '''PRODUCT_ID = 'permit-desk'
VERSION = '1.0.0'
RULE_IDS = ['P1', 'P2']


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {}
    facts = facts if isinstance(facts, dict) else {}
    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}
    request_id = str(delivery.get('request_id') or payload.get('request_id') or '').strip()
    case_reference = str(payload.get('case_reference') or '').strip()
    base = {'summary': '', 'actions': [], 'requires_approval': False, 'approval_reason': ''}
    if not request_id or not case_reference:
        base['status'] = 'rejected'
        base['summary'] = 'request_id and case_reference are required.'
        return base
    lookups = facts.get('lookup_results') if isinstance(facts.get('lookup_results'), dict) else {}
    if not isinstance(lookups.get('ledger_lookup_permit'), dict):
        base['summary'] = 'Looking up permit.'
        base['lookup'] = [{'tool': 'ledger_lookup_permit', 'arguments': {'case_reference': case_reference}}]
        return base
    approval = facts.get('approval') if isinstance(facts.get('approval'), dict) else None
    raw = approval.get('decision') if isinstance(approval, dict) else None
    if raw is None and isinstance(approval, dict):
        raw = approval.get('status')
    decision = str(raw or '').strip().lower()
    if decision.startswith('reject') or decision in ('denied', 'deny', 'declined'):
        base['status'] = 'handled'
        base['summary'] = 'Supervisor rejected the permit.'
        return base
    if not decision.startswith('approv'):
        base['requires_approval'] = True
        base['approval_reason'] = 'Supervisor approval is required.'
        base['actions'] = [{
            'tool': 'ledger_request_approval',
            'arguments': {
                'case_reference': case_reference,
                'fee_cents': 0,
                'idempotency_key': 'approval:' + request_id,
            },
        }]
        return base
    base['status'] = 'handled'
    base['summary'] = 'Issued the permit.'
    base['actions'] = [{
        'tool': 'ledger_issue_permit',
        'arguments': {
            'case_reference': case_reference,
            'fee_cents': 0,
            'idempotency_key': 'issue:' + request_id,
        },
    }]
    return base
'''
    validate_decision_source(
        source,
        product_id="permit-desk",
        version="1.0.0",
        rule_ids=["P1", "P2"],
        mold=mold,
    )


def test_existing_clinic_freight_and_pantry_contracts_remain_valid():
    from harness.verification.fixtures import freight_decision_source, freight_mold, harbor_mold
    from tests.unit.test_multi_intent_pantry import _candidate_source, _pantry_mold

    clinic_mold = harbor_mold()
    clinic_policy = derive_mold_policy(clinic_mold)
    clinic_source = generate_decision_source(clinic_mold)
    validate_decision_source(
        clinic_source,
        product_id=str(clinic_mold.get("product_id") or "refund-desk"),
        version=str(clinic_mold.get("version") or "1.0.0"),
        rule_ids=[str(item) for item in clinic_policy.get("rule_ids") or []],
        mold=clinic_mold,
    )

    freight = freight_mold(
        service_contracts=[
            {
                "name": "freight_lookup_shipment",
                "description": "Look up a shipment record.",
                "input_schema": {
                    "type": "object",
                    "required": ["shipment_id"],
                    "properties": {"shipment_id": {"type": "string"}},
                },
            },
            {
                "name": "freight_request_approval",
                "description": "Request manager approval for a shipment quote.",
                "input_schema": {
                    "type": "object",
                    "required": ["shipment_id", "quote_cents", "idempotency_key"],
                    "properties": {
                        "shipment_id": {"type": "string"},
                        "quote_cents": {"type": "integer"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
            {
                "name": "freight_dispatch",
                "description": "Dispatch a shipment exactly once.",
                "input_schema": {
                    "type": "object",
                    "required": ["shipment_id", "amount_cents", "idempotency_key"],
                    "properties": {
                        "shipment_id": {"type": "string"},
                        "amount_cents": {"type": "integer"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
        ]
    )
    freight["delivery_types"] = [
        {
            "kind": "freight.shipment_requested",
            "description": "A shipment dispatch request with shipment_id.",
        }
    ]
    freight_contract = public_contract(["R1", "R2"], freight)
    freight_plan = _delivery_kind_sample_plan(
        freight_contract, freight, "freight.shipment_requested"
    )
    freight_payload = _sample_payload(
        freight_contract,
        mold=freight,
        kind="freight.shipment_requested",
        plan=freight_plan,
    )
    assert freight_payload["shipment_id"] == "shipment-probe-1"
    assert _approval_subject(freight_payload, "probe-1", plan=freight_plan) == "shipment-probe-1"
    assert "appointment_id" not in freight_payload and "ticket_id" not in freight_payload
    validate_decision_source(
        freight_decision_source(),
        product_id="freight",
        version="1.0.0",
        rule_ids=["R1", "R2"],
        mold=freight,
    )

    pantry = _pantry_mold()
    validate_decision_source(
        _candidate_source(),
        product_id="pantry-desk",
        version="1.0.0",
        rule_ids=[str(rule["id"]) for rule in pantry["rules"]],
        mold=pantry,
    )
