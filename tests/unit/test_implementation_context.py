from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from harness.builders.product_codegen import _mold_for_prompt, public_contract
from harness.implementation import context as context_module
from harness.implementation.context import build_component_context
from harness.implementation.manifest import Manifest

SAFETY_CONTRACT_KEYS = (
    "untrusted_input",
    "error_safety",
    "idempotency",
    "rule_compliance",
    "action_necessity",
    "action_compatibility",
    "client_tools_only",
    "approval",
    "lookup_behavior",
    "lookup_rounds",
    "record_resolution",
    "record_search_resolution",
    "lookup_tools",
    "identifier_lookup_tools",
    "statuses",
    "output_fields",
    "constants",
    "input_delivery",
    "input_facts",
    "delivery_shape",
    "facts_shape",
)

EXPECTED = {
    "create_workorder": ("workorder.created", {"workorders_lookup", "workorders_create"}),
    "issue_invoice": ("invoice.requested", {"workorders_lookup", "invoices_issue"}),
    "schedule_visit": ("visit.scheduled", {"workorders_lookup", "visits_schedule"}),
    "evaluate": ("visit.scheduled", {"workorders_lookup", "visits_schedule"}),
}


def _fixture():
    mold = {
        "product_id": "field-desk",
        "version": "1.0.0",
        "client_name": "Synthetic Field Desk",
        "kind": "new_product",
        "delivery_types": [
            {"kind": "workorder.created", "description": "A new work order arrives."},
            {"kind": "invoice.requested", "description": "An invoice request arrives."},
            {"kind": "visit.scheduled", "description": "A visit scheduling request arrives."},
        ],
        "rules": [
            {
                "id": "W1",
                "name": "Create work order",
                "category": "duplicate_events",
                "statement": (
                    "Create each workorder exactly once for workorder.created using "
                    "workorders_create with an idempotency_key."
                ),
                "structured_facts": {"keywords": ["workorder"]},
            },
            {
                "id": "I1",
                "name": "Issue invoice",
                "category": "financial_rules",
                "statement": (
                    "Issue an invoice once for invoice.requested using invoices_issue "
                    "with an idempotency_key."
                ),
            },
            {
                "id": "V1",
                "name": "Schedule visit",
                "category": "approvals",
                "statement": (
                    "Schedule a visit once for visit.scheduled using visits_schedule with "
                    "an idempotency_key; manager approval applies above the configured limit."
                ),
            },
        ],
        "rule_precedence": [
            {
                "statement": (
                    "Safety/escalation rules (S1) take precedence over ordinary rules "
                    "(W1, I1, V1) and must be evaluated first."
                ),
                "source": {"type": "default"},
            },
            {
                "statement": "W1 takes priority over I1 for duplicate workorder work.",
                "source": {"conversation_id": 4},
            },
        ],
        "approval_workflows": [
            {
                "rule_id": "V1",
                "statement": "Visits above the limit require manager approval in #approvals.",
                "limit_cents": 40000,
            },
            {
                "rule_id": "I1",
                "statement": "Invoices above the limit require finance approval.",
                "limit_cents": 10000,
            },
            {
                "statement": "Default approval workflow: rejected approvals execute no side effect.",
                "is_default": True,
            },
        ],
        "financial_calculations": [
            {
                "rule_id": "I1",
                "statement": "Invoice totals use integer cents.",
                "structured_facts": {"rounding": "half_up"},
            },
            {
                "rule_id": "W1",
                "statement": "Workorder quantities use integer counts.",
                "structured_facts": {"rounding": "none"},
            },
        ],
        "error_handling_rules": [
            {
                "rule_id": "W1",
                "statement": "Retry repeated workorder webhooks with the same idempotency key.",
            },
            {
                "rule_id": "I1",
                "statement": "Retry invoice failures with the same idempotency key.",
            },
            {
                "statement": "Default error handling: treat malformed events safely.",
                "is_default": True,
            },
        ],
        "defaults_and_assumptions": [
            {
                "id": "D-approval-rejection",
                "category": "approvals",
                "decision": "Rejected approval executes no side effect.",
            },
            {
                "id": "D-ids",
                "category": "duplicate_events",
                "decision": "Use stable idempotency keys.",
            },
        ],
        "outstanding_uncertainties": [
            {"id": "D-ids", "decision": "Use stable idempotency keys."}
        ],
        "discovery": {
            "questions_asked": 99,
            "model": "fixture",
            "tokens": 123,
            "cost_usd": 0.0,
            "warnings": ["telemetry metadata"],
        },
        "conversation_refs": [1, 2, 3],
        "business_objectives": [{"statement": "Keep the field desk fast."}],
        "service_contracts": [
            {
                "name": "workorders_lookup",
                "description": "Look up a work order.",
                "input_schema": {
                    "type": "object",
                    "required": ["workorder_id"],
                    "properties": {"workorder_id": {"type": "string"}},
                },
            },
            {
                "name": "workorders_create",
                "description": "Create a work order once per idempotency_key.",
                "input_schema": {
                    "type": "object",
                    "required": ["workorder_id", "idempotency_key"],
                    "properties": {
                        "workorder_id": {"type": "string"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
            {
                "name": "invoices_issue",
                "description": "Issue an invoice once per idempotency_key.",
                "input_schema": {
                    "type": "object",
                    "required": ["invoice_id", "idempotency_key"],
                    "properties": {
                        "invoice_id": {"type": "string"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
            {
                "name": "visits_schedule",
                "description": "Schedule a visit once per idempotency_key.",
                "input_schema": {
                    "type": "object",
                    "required": ["visit_id", "idempotency_key"],
                    "properties": {
                        "visit_id": {"type": "string"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
            {"name": "policy", "description": "Plain service without schema."},
        ],
    }
    ids = ["W1", "I1", "V1"]
    contract = public_contract(ids, mold)
    evaluate = contract["evaluate_contract"]
    evaluate["identifier_lookup_tools"] = {"workorder_id": "workorders_lookup"}
    workorder_policy = evaluate["delivery_kind_action_policy"]["workorder.created"]
    workorder_policy["approval_required_tools"] = ["workorders_create"]
    workorder_policy["required_lookups_by_rule"] = [
        {
            "rule_id": "W1",
            "primary_tool": "workorders_create",
            "required_lookups": ["workorders_lookup"],
        },
        {
            "rule_id": "Z9",
            "primary_tool": "workorders_create",
            "required_lookups": ["workorders_lookup"],
        },
    ]
    workorder_policy["required_links"] = [
        {
            "tools": ["workorders_create", "workorders_lookup"],
            "sequence": ["workorders_lookup", "workorders_create"],
            "rule_ids": ["W1"],
        }
    ]
    cleaned = _mold_for_prompt(mold, contract)
    rules = {str(rule["id"]): rule for rule in cleaned.pop("rules", [])}
    context = {
        key: value
        for key, value in cleaned.items()
        if key not in {"version", "created_at", "updated_at", "order_id", "kind"}
    }
    manifest = Manifest.model_validate(
        {
            "components": [
                {
                    "name": "create_workorder",
                    "purpose": "Create a work order",
                    "rules": ["W1"],
                    "needs": [],
                },
                {
                    "name": "issue_invoice",
                    "purpose": "Issue an invoice",
                    "rules": ["I1"],
                    "needs": [],
                },
                {
                    "name": "schedule_visit",
                    "purpose": "Schedule a visit",
                    "rules": ["V1"],
                    "needs": [],
                },
                {
                    "name": "evaluate",
                    "purpose": "Combine decision plan",
                    "rules": ["V1"],
                    "needs": ["create_workorder", "issue_invoice", "schedule_visit"],
                },
            ]
        }
    )
    ordered = manifest.ordered(ids)
    signatures = {component.name: component.model_dump() for component in ordered}
    return mold, contract, rules, context, manifest, ordered, signatures


def _old_payloads(ordered, signatures, rules, contract, context):
    payloads = {}
    for component in ordered:
        payloads[component.name] = {
            "function": signatures[component.name],
            "dependencies": [signatures[need] for need in component.needs],
            "rules": [rules[rule_id] for rule_id in component.rules],
            "contract": contract,
            "context": context,
        }
    return payloads


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def test_component_context_reduces_multi_component_prompt_and_preserves_required_data():
    _, contract, rules, context, manifest, ordered, signatures = _fixture()
    original_contract = copy.deepcopy(contract)
    original_context = copy.deepcopy(context)
    old_payloads = _old_payloads(ordered, signatures, rules, contract, context)
    results = {
        component.name: build_component_context(component, manifest, rules, contract, context)
        for component in ordered
    }
    old_encoded = {name: _encoded(payload) for name, payload in old_payloads.items()}
    new_encoded = {name: _encoded(payload) for name, payload in results.items()}
    old_bytes = sum(len(payload.encode("utf-8")) for payload in old_encoded.values())
    new_bytes = sum(len(payload.encode("utf-8")) for payload in new_encoded.values())
    assert new_bytes < old_bytes
    assert old_bytes - new_bytes > old_bytes // 10
    for component in ordered:
        result = results[component.name]
        expected_kind, expected_tools = EXPECTED[component.name]
        assert result["function"] == component.model_dump()
        assert result["rules"] == [rules[rule_id] for rule_id in component.rules]
        assert result["dependencies"] == [
            signatures[need] for need in component.needs
        ]
        assert [
            set(dependency["rules"]) for dependency in result["dependencies"]
        ] == [
            set(manifest_component.rules)
            for name in component.needs
            for manifest_component in ordered
            if manifest_component.name == name
        ]
        sliced_contract = result["contract"]
        sliced_context = result["context"]
        assert set(sliced_contract["tool_schemas"]) == expected_tools
        assert set(sliced_contract["client_tools"]) == expected_tools
        assert set(sliced_contract["world_tools"]) == expected_tools
        policy = sliced_contract["evaluate_contract"]["delivery_kind_action_policy"]
        assert set(policy) == {expected_kind}
        assert set(policy[expected_kind]["allowed_tools"]) <= expected_tools
        assert set(policy[expected_kind]["allowed_mutating_tools"]) <= expected_tools
        assert policy[expected_kind]["allowed_mutating_tools"]
        assert policy[expected_kind]["allowed_tools"]
        for key in SAFETY_CONTRACT_KEYS:
            assert sliced_contract["evaluate_contract"][key] == original_contract[
                "evaluate_contract"
            ][key]
        assert sliced_contract["evaluate_contract"]["lookup_tools"] == [
            "workorders_lookup"
        ]
        assert sliced_contract["evaluate_contract"]["identifier_lookup_tools"] == {
            "workorder_id": "workorders_lookup"
        }
        assert "workorders_lookup" in sliced_contract["tool_schemas"]
        assert sliced_context["defaults_and_assumptions"] == original_context[
            "defaults_and_assumptions"
        ]
        assert sliced_context["outstanding_uncertainties"] == original_context[
            "outstanding_uncertainties"
        ]
        assert sliced_context["business_objectives"] == original_context[
            "business_objectives"
        ]
        assert "discovery" not in sliced_context
        assert "conversation_refs" not in sliced_context
        safety_entries = [
            entry
            for entry in sliced_context["rule_precedence"]
            if "Safety/escalation" in entry.get("statement", "")
        ]
        assert safety_entries == [
            entry
            for entry in original_context["rule_precedence"]
            if "Safety/escalation" in entry.get("statement", "")
        ]
        for entry in sliced_context["approval_workflows"]:
            if entry.get("rule_id"):
                assert entry["rule_id"] in component.rules
        assert any(
            entry.get("is_default")
            for entry in sliced_context["approval_workflows"]
        )
        for entry in sliced_context["financial_calculations"]:
            assert entry.get("rule_id") in component.rules
        for entry in sliced_context["error_handling_rules"]:
            if entry.get("rule_id"):
                assert entry["rule_id"] in component.rules
        assert any(
            entry.get("is_default")
            for entry in sliced_context["error_handling_rules"]
        )
        service_names = {
            entry.get("name") for entry in sliced_context["service_contracts"]
        }
        assert service_names == expected_tools | {"policy"}
        delivery_kinds = {
            entry.get("kind") for entry in sliced_context["delivery_types"]
        }
        assert delivery_kinds == {expected_kind}
        if component.name == "create_workorder":
            assert sliced_contract["evaluate_contract"]["delivery_kind_action_policy"][
                "workorder.created"
            ]["approval_required_tools"] == ["workorders_create"]
            assert sliced_contract["evaluate_contract"]["delivery_kind_action_policy"][
                "workorder.created"
            ]["required_lookups_by_rule"] == [
                {
                    "rule_id": "W1",
                    "primary_tool": "workorders_create",
                    "required_lookups": ["workorders_lookup"],
                }
            ]
            assert sliced_contract["evaluate_contract"]["delivery_kind_action_policy"][
                "workorder.created"
            ]["required_links"] == [
                {
                    "tools": ["workorders_create", "workorders_lookup"],
                    "sequence": ["workorders_lookup", "workorders_create"],
                    "rule_ids": ["W1"],
                }
            ]
            assert any(
                "W1 takes priority" in entry.get("statement", "")
                for entry in sliced_context["rule_precedence"]
            )
        if component.name == "schedule_visit":
            assert not any(
                "W1 takes priority" in entry.get("statement", "")
                for entry in sliced_context["rule_precedence"]
            )
            assert all(
                entry.get("rule_id") != "I1"
                for entry in sliced_context["approval_workflows"]
            )
        if component.name == "issue_invoice":
            assert any(
                entry.get("rule_id") == "I1"
                for entry in sliced_context["approval_workflows"]
            )
            assert all(
                entry.get("rule_id") != "V1"
                for entry in sliced_context["approval_workflows"]
            )


def test_context_slicing_falls_back_to_complete_context_when_uncertain():
    _, contract, rules, context, manifest, ordered, _ = _fixture()
    component = ordered[0]
    broken_contract = copy.deepcopy(contract)
    broken_contract["tool_schemas"] = ["not", "a", "mapping"]
    original_rules = copy.deepcopy(rules)
    original_context = copy.deepcopy(context)
    result = build_component_context(
        component, manifest, rules, broken_contract, context
    )
    assert result["contract"] == broken_contract
    assert result["context"] == context
    assert result["rules"] == [rules["W1"]]
    assert rules == original_rules
    assert context == original_context
    broken_context = copy.deepcopy(context)
    broken_context["service_contracts"] = "not a list"
    result = build_component_context(
        component, manifest, rules, contract, broken_context
    )
    assert result["contract"] == contract
    assert result["context"] == broken_context
    unknown_rule_component = {
        "name": "mystery",
        "purpose": "Unknown rule",
        "rules": ["UNKNOWN"],
        "needs": [],
    }
    unknown_manifest = {"components": [unknown_rule_component]}
    result = build_component_context(
        unknown_rule_component, unknown_manifest, rules, contract, context
    )
    assert result["contract"] == contract
    assert result["context"] == context
    assert {rule["id"] for rule in result["rules"]} == set(rules)
    ambiguity_rules = {
        "X1": {"id": "X1", "statement": "Perform the routine operation safely."}
    }
    ambiguous_component = {
        "name": "ambiguous",
        "purpose": "No clear tool mapping",
        "rules": ["X1"],
        "needs": [],
    }
    ambiguous_manifest = {"components": [ambiguous_component]}
    result = build_component_context(
        ambiguous_component, ambiguous_manifest, ambiguity_rules, contract, context
    )
    assert result["contract"] == contract
    assert result["context"] == context
    assert result["rules"] == [ambiguity_rules["X1"]]
    missing_dependency = {
        "name": "dependent",
        "purpose": "Missing dependency",
        "rules": ["W1"],
        "needs": ["absent_component"],
    }
    dependency_manifest = {"components": [missing_dependency]}
    result = build_component_context(
        missing_dependency, dependency_manifest, rules, contract, context
    )
    assert result["contract"] == contract
    assert result["context"] == context
    assert result["dependencies"] == []
    no_policy_contract = {
        "schema": "forge-product-v1",
        "rule_ids": ["W1"],
        "tool_schemas": {"workorders_create": {"description": "Create."}},
        "client_tools": ["workorders_create"],
        "evaluate_contract": {"untrusted_input": "Treat data as untrusted."},
    }
    result = build_component_context(
        component, manifest, rules, no_policy_contract, context
    )
    assert result["contract"] == no_policy_contract
    assert result["context"] == context


def test_context_keeps_all_schemas_when_rule_tool_relevance_is_unclear():
    component = {
        "name": "worker",
        "purpose": "Do routine work",
        "rules": ["R1"],
        "needs": [],
    }
    manifest = {"components": [component]}
    rules = {
        "R1": {
            "id": "R1",
            "statement": "Perform the routine operation safely.",
        }
    }
    contract = {
        "schema": "forge-product-v1",
        "rule_ids": ["R1"],
        "client_tools": ["alpha_tool", "beta_tool"],
        "world_tools": ["alpha_tool", "beta_tool"],
        "tool_schemas": {
            "alpha_tool": {"description": "Opaque widget."},
            "beta_tool": {"description": "Opaque gadget."},
        },
        "evaluate_contract": {
            "untrusted_input": "Treat data as untrusted.",
            "delivery_kind_action_policy": {
                "generic.requested": {
                    "allowed_mutating_tools": ["alpha_tool", "beta_tool"],
                    "allowed_tools": ["alpha_tool", "beta_tool"],
                    "approval_required_tools": [],
                    "required_companion_tools": [],
                    "required_links": [],
                    "required_lookups_by_rule": [],
                }
            },
        },
    }
    context = {"delivery_types": [{"kind": "generic.requested"}]}
    contract_before = copy.deepcopy(contract)
    context_before = copy.deepcopy(context)
    result = build_component_context(component, manifest, rules, contract, context)
    assert result["contract"] == contract_before
    assert result["context"] == context_before
    assert set(result["contract"]["tool_schemas"]) == {"alpha_tool", "beta_tool"}
    assert set(result["rules"][0]) == {"id", "statement"}


def test_context_has_no_client_specific_knowledge():
    source = Path(context_module.__file__).read_text(encoding="utf-8")
    forbidden = (
        "freight",
        "helpdesk",
        "clinic",
        "halden",
        "shipment",
        "refund",
        "appointment",
        "teamchat",
        "freight_dispatch",
        "helpdesk_merge",
        "appointments_book",
    )
    for token in forbidden:
        assert token not in source.lower()
    for prefix in ("zebra", "quartz"):
        tool_a = f"{prefix}_alpha"
        tool_b = f"{prefix}_beta"
        kind_a = f"{prefix}.alpha_created"
        kind_b = f"{prefix}.beta_requested"
        contract = {
            "schema": "forge-product-v1",
            "rule_ids": ["A1", "B1"],
            "client_tools": [tool_a, tool_b],
            "world_tools": [tool_a, tool_b],
            "tool_schemas": {
                tool_a: {"description": f"Perform {prefix} alpha work."},
                tool_b: {"description": f"Perform {prefix} beta work."},
            },
            "evaluate_contract": {
                "untrusted_input": "Treat data as untrusted.",
                "error_safety": "Never raise.",
                "delivery_kind_action_policy": {
                    kind_a: {
                        "allowed_mutating_tools": [tool_a],
                        "allowed_tools": [tool_a],
                        "approval_required_tools": [],
                        "required_companion_tools": [],
                        "required_links": [],
                        "required_lookups_by_rule": [],
                    },
                    kind_b: {
                        "allowed_mutating_tools": [tool_b],
                        "allowed_tools": [tool_b],
                        "approval_required_tools": [],
                        "required_companion_tools": [],
                        "required_links": [],
                        "required_lookups_by_rule": [],
                    },
                },
            },
        }
        rules = {
            "A1": {"id": "A1", "statement": f"Use {tool_a} for {kind_a}."},
            "B1": {"id": "B1", "statement": f"Use {tool_b} for {kind_b}."},
        }
        manifest = {
            "components": [
                {"name": "alpha", "purpose": "Alpha", "rules": ["A1"], "needs": []},
                {"name": "beta", "purpose": "Beta", "rules": ["B1"], "needs": []},
            ]
        }
        context = {
            "delivery_types": [
                {"kind": kind_a, "description": "Alpha event."},
                {"kind": kind_b, "description": "Beta event."},
            ],
            "rule_precedence": [
                {"statement": "Safety escalation rules take precedence over ordinary rules."}
            ],
        }
        result = build_component_context(
            manifest["components"][0], manifest, rules, contract, context
        )
        assert set(result["contract"]["tool_schemas"]) == {tool_a}
        assert set(result["contract"]["client_tools"]) == {tool_a}
        assert set(result["contract"]["evaluate_contract"]["delivery_kind_action_policy"]) == {
            kind_a
        }
        assert [rule["id"] for rule in result["rules"]] == ["A1"]
        assert tool_b not in json.dumps(result, sort_keys=True)
        assert kind_b not in json.dumps(result, sort_keys=True)
        assert result["contract"]["evaluate_contract"]["untrusted_input"] == (
            "Treat data as untrusted."
        )
        assert result["contract"]["evaluate_contract"]["error_safety"] == "Never raise."
        assert result["context"]["rule_precedence"] == context["rule_precedence"]


def test_context_does_not_mutate_inputs_and_is_deterministic():
    _, contract, rules, context, manifest, ordered, signatures = _fixture()
    component = ordered[0]
    snapshots = {
        "component": _encoded(component.model_dump()),
        "manifest": _encoded(manifest.model_dump()),
        "rules": _encoded(rules),
        "contract": _encoded(contract),
        "context": _encoded(context),
    }
    first = build_component_context(component, manifest, rules, contract, context)
    second = build_component_context(component, manifest, rules, contract, context)
    assert first == second
    assert _encoded(component.model_dump()) == snapshots["component"]
    assert _encoded(manifest.model_dump()) == snapshots["manifest"]
    assert _encoded(rules) == snapshots["rules"]
    assert _encoded(contract) == snapshots["contract"]
    assert _encoded(context) == snapshots["context"]
    dict_component = signatures["create_workorder"]
    dict_manifest = {
        "components": [
            signatures[item.name] for item in ordered
        ]
    }
    rules_list = [rules[rule_id] for rule_id in ("W1", "I1", "V1")]
    third = build_component_context(
        dict_component, dict_manifest, rules_list, contract, context
    )
    assert third == first
    first["function"]["purpose"] = "changed"
    first["dependencies"].append({"name": "changed"})
    first["rules"][0]["statement"] = "changed"
    first["contract"]["tool_schemas"]["workorders_create"]["description"] = "changed"
    first["contract"]["evaluate_contract"]["untrusted_input"] = "changed"
    first["context"]["defaults_and_assumptions"][0]["decision"] = "changed"
    first["context"]["service_contracts"].append({"name": "changed"})
    assert _encoded(component.model_dump()) == snapshots["component"]
    assert _encoded(manifest.model_dump()) == snapshots["manifest"]
    assert _encoded(rules) == snapshots["rules"]
    assert _encoded(contract) == snapshots["contract"]
    assert _encoded(context) == snapshots["context"]
    assert second["function"]["purpose"] == "Create a work order"
    assert second["contract"]["evaluate_contract"]["untrusted_input"] != "changed"


@pytest.mark.parametrize(
    "rule_statement,expect_safety_precedence",
    [
        ("W1 takes priority over I1 for duplicate workorder work.", "W1 takes priority"),
        ("Safety/escalation rules (S1) take precedence over ordinary rules.", "Safety/escalation"),
    ],
)
def test_context_relevant_precedence_markers(rule_statement, expect_safety_precedence):
    _, contract, rules, context, manifest, ordered, _ = _fixture()
    context = copy.deepcopy(context)
    context["rule_precedence"] = [
        {"statement": rule_statement, "source": {"type": "fixture"}}
    ]
    result = build_component_context(
        ordered[2], manifest, rules, contract, context
    )
    kept = result["context"]["rule_precedence"]
    if expect_safety_precedence == "W1 takes priority":
        assert kept == []
    else:
        assert kept == context["rule_precedence"]
