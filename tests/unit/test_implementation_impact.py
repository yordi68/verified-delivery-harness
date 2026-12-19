from copy import deepcopy

import pytest

from harness.implementation.impact import ChangeImpact, analyze_change_impact, semantic_fingerprint
from harness.implementation.manifest import Manifest

ALL_COMPONENTS = ("approval", "compose", "evaluate", "identity", "notice", "schedule")


def _component(snapshot, name):
    for component in snapshot["manifest"]["components"]:
        if component["name"] == name:
            return component
    raise AssertionError(name)


def _base_snapshot():
    return {
        "scope": {
            "client_id": "client-alpha",
            "run_id": "run-001",
            "product_id": "synthetic-desk",
        },
        "version": "1.0.0",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "manifest": {
            "components": [
                {
                    "name": "approval",
                    "purpose": "Decide whether a request needs approval.",
                    "rules": ["R1"],
                    "needs": [],
                },
                {
                    "name": "identity",
                    "purpose": "Resolve the request identity.",
                    "rules": ["R2"],
                    "needs": [],
                },
                {
                    "name": "notice",
                    "purpose": "Select the notice text.",
                    "rules": ["R3"],
                    "needs": [],
                },
                {
                    "name": "schedule",
                    "purpose": "Compute the follow-up schedule.",
                    "rules": ["R4"],
                    "needs": [],
                },
                {
                    "name": "compose",
                    "purpose": "Compose the approval outcome.",
                    "rules": ["R5"],
                    "needs": ["approval"],
                },
                {
                    "name": "evaluate",
                    "purpose": "Assemble the complete decision plan.",
                    "rules": ["R6"],
                    "needs": ["identity", "notice", "schedule", "compose"],
                },
            ]
        },
        "rules": {
            "R1": {
                "id": "R1",
                "name": "Approval threshold",
                "statement": "Requests above 50000 cents require approval.",
                "structured_facts": {"approval_limit_cents": 50000},
                "updated_at": "2026-01-01T00:00:00Z",
            },
            "R2": {
                "id": "R2",
                "name": "Identity",
                "statement": "Resolve the record identity before acting.",
                "structured_facts": {"identifier": "record_id"},
            },
            "R3": {
                "id": "R3",
                "name": "Notice",
                "statement": "Use the standard notice template.",
                "structured_facts": {"template": "standard"},
            },
            "R4": {
                "id": "R4",
                "name": "Schedule",
                "statement": "Schedule follow-up for the next business day.",
                "structured_facts": {"days": 1},
            },
            "R5": {
                "id": "R5",
                "name": "Compose",
                "statement": "Compose only approved outcomes.",
                "structured_facts": {"requires_approval": True},
            },
            "R6": {
                "id": "R6",
                "name": "Plan",
                "statement": "Return one complete decision plan.",
                "structured_facts": {"complete": True},
            },
        },
        "tool_schemas": {
            "lookup_record": {
                "type": "object",
                "additionalProperties": False,
                "required": ["record_id"],
                "properties": {
                    "record_id": {"type": "string"},
                    "version": {"type": "integer"},
                },
            },
            "update_record": {
                "type": "object",
                "additionalProperties": False,
                "required": ["record_id", "amount_cents"],
                "properties": {
                    "record_id": {"type": "string"},
                    "amount_cents": {"type": "integer"},
                },
            },
        },
        "shared_constraints": [
            {"id": "C1", "statement": "Never act when identity is missing."},
            {"id": "C2", "statement": "Use stable idempotency keys."},
        ],
        "precedence": [
            {"before": "R1", "after": "R5", "statement": "Approval outranks composition."},
            {"before": "R6", "after": "R1", "statement": "Plan assembly respects constraints."},
        ],
    }


def test_isolated_rule_change_rebuilds_component_and_dependents_only():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    proposed["version"] = "2.0.0"
    proposed["rules"]["R1"]["structured_facts"]["approval_limit_cents"] = 70000

    result = analyze_change_impact(previous, proposed)

    assert isinstance(result, ChangeImpact)
    assert result.reusable_components == ("identity", "notice", "schedule")
    assert result.directly_affected == ("approval",)
    assert result.transitively_affected == ("compose", "evaluate")
    assert result.removed_components == ()
    assert result.added_components == ()
    assert result.reasons["approval"] == ("rule_changed:R1",)
    assert "dependency_affected:approval" in result.reasons["compose"]
    assert "dependency_affected:compose" in result.reasons["evaluate"]
    assert result.rebuild_components == ("approval", "compose", "evaluate")
    assert set(result.reasons) == {"approval", "compose", "evaluate"}
    assert result.previous_fingerprint != result.proposed_fingerprint
    assert result.to_dict()["directly_affected"] == ["approval"]


def test_metadata_only_changes_do_not_change_fingerprint_or_reuse():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    proposed["version"] = "9.9.9"
    proposed["created_at"] = "2027-02-02T00:00:00Z"
    proposed["updated_at"] = "2027-02-02T00:00:00Z"
    proposed["schema_version"] = 42
    proposed["order_id"] = "order-next"
    proposed["kind"] = "change"
    proposed["manifest"]["version"] = "3"
    proposed["rules"]["R1"]["updated_at"] = "2027-02-02T00:00:00Z"
    proposed["rules"]["R1"]["schema_version"] = 9
    proposed["tool_schemas"]["lookup_record"]["version"] = "3"
    proposed["shared_constraints"][0]["updated_at"] = "2027-02-02T00:00:00Z"
    proposed["precedence"][0]["created_at"] = "2027-02-02T00:00:00Z"

    assert semantic_fingerprint(previous) == semantic_fingerprint(proposed)
    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ALL_COMPONENTS
    assert result.directly_affected == ()
    assert result.transitively_affected == ()
    assert result.reasons == {}
    assert result.global_reasons == ()
    assert result.previous_fingerprint == result.proposed_fingerprint


def test_missing_scope_rejects_all_reuse():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    del proposed["scope"]

    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ()
    assert result.directly_affected == ALL_COMPONENTS
    assert result.transitively_affected == ()
    assert result.global_reasons == ("scope_missing",)
    assert all("scope_missing" in result.reasons[name] for name in ALL_COMPONENTS)
    assert result.previous_fingerprint != result.proposed_fingerprint


def test_snapshot_without_scope_uses_explicit_scope_argument():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    del previous["scope"]
    del proposed["scope"]

    result = analyze_change_impact(
        previous,
        proposed,
        scope={"client_id": "client-alpha", "run_id": "run-001", "product_id": "synthetic-desk"},
    )

    assert result.reusable_components == ALL_COMPONENTS
    assert result.directly_affected == ()
    assert result.global_reasons == ()


@pytest.mark.parametrize("field", ["client_id", "run_id", "product_id"])
def test_scope_mismatch_rejects_all_reuse(field):
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    proposed["scope"][field] = "different"

    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ()
    assert result.directly_affected == ALL_COMPONENTS
    assert result.global_reasons == ("scope_mismatch",)
    assert all("scope_mismatch" in result.reasons[name] for name in ALL_COMPONENTS)
    assert result.previous_fingerprint != result.proposed_fingerprint


def test_scope_conflicting_with_explicit_scope_rejects_reuse():
    previous = _base_snapshot()
    proposed = deepcopy(previous)

    result = analyze_change_impact(
        previous,
        proposed,
        scope={"client_id": "client-beta", "run_id": "run-001", "product_id": "synthetic-desk"},
    )

    assert result.reusable_components == ()
    assert result.global_reasons == ("scope_mismatch",)


def _change_constraint(snapshot):
    snapshot["shared_constraints"].append({"id": "C3", "statement": "Escalate safety events."})


def _change_tool_schema(snapshot):
    snapshot["tool_schemas"]["update_record"]["properties"]["amount_cents"] = {"type": "string"}


def _change_tool_schema_removed(snapshot):
    snapshot["tool_schemas"]["lookup_record"]["properties"]["record_id"]["minLength"] = 1


def _change_precedence(snapshot):
    snapshot["precedence"][0]["before"] = "R5"


def _change_policy(snapshot):
    snapshot["policy"] = {"require_approval": True}


def _change_context(snapshot):
    snapshot["context"] = {"locale": "en-US"}


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (_change_constraint, "shared_constraints_changed"),
        (_change_tool_schema, "tool_schema_changed:update_record"),
        (_change_tool_schema_removed, "tool_schema_changed:lookup_record"),
        (_change_precedence, "precedence_changed"),
        (_change_policy, "global_policy_changed"),
        (_change_context, "global_context_changed:context"),
    ],
)
def test_global_changes_safely_invalidate_all_components(mutate, reason):
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    mutate(proposed)

    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ()
    assert result.directly_affected == ALL_COMPONENTS
    assert result.transitively_affected == ()
    assert result.global_reasons == (reason,)
    assert all(reason in result.reasons[name] for name in ALL_COMPONENTS)
    assert result.previous_fingerprint != result.proposed_fingerprint


def test_added_rule_rebuilds_assigned_component_and_dependents():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    proposed["rules"]["R7"] = {
        "id": "R7",
        "name": "Notice reference",
        "statement": "Notice must include a reference code.",
        "structured_facts": {"include_reference": True},
    }
    _component(proposed, "notice")["rules"].append("R7")

    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ("approval", "compose", "identity", "schedule")
    assert result.directly_affected == ("notice",)
    assert result.transitively_affected == ("evaluate",)
    assert result.reasons["notice"] == ("rule_added:R7",)
    assert result.reasons["evaluate"] == ("dependency_affected:notice",)
    assert result.removed_components == ()
    assert result.added_components == ()


def test_removed_rule_rebuilds_affected_component_and_dependents():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    del proposed["rules"]["R4"]
    _component(proposed, "schedule")["rules"] = []

    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ("approval", "compose", "identity", "notice")
    assert result.directly_affected == ("schedule",)
    assert result.transitively_affected == ("evaluate",)
    assert result.reasons["schedule"] == ("rule_removed:R4",)
    assert result.reasons["evaluate"] == ("dependency_affected:schedule",)
    assert result.removed_components == ()


def test_removed_component_reported_and_dependent_changes_directly():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    proposed["manifest"]["components"] = [
        component for component in proposed["manifest"]["components"] if component["name"] != "schedule"
    ]
    _component(proposed, "evaluate")["needs"].remove("schedule")
    del proposed["rules"]["R4"]

    result = analyze_change_impact(previous, proposed)

    assert result.removed_components == ("schedule",)
    assert result.directly_affected == ("evaluate",)
    assert result.transitively_affected == ()
    assert result.reasons["evaluate"] == ("dependencies_changed",)
    assert result.reusable_components == ("approval", "compose", "identity", "notice")


def test_dependency_change_invalidates_component_and_dependents():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    _component(proposed, "compose")["needs"].append("identity")

    result = analyze_change_impact(previous, proposed)

    assert result.directly_affected == ("compose",)
    assert result.transitively_affected == ("evaluate",)
    assert result.reasons["compose"] == ("dependencies_changed",)
    assert result.reusable_components == ("approval", "identity", "notice", "schedule")


def test_purpose_change_invalidates_component_and_dependents():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    _component(proposed, "approval")["purpose"] = "Decide approval and record an override reason."

    result = analyze_change_impact(previous, proposed)

    assert result.directly_affected == ("approval",)
    assert result.transitively_affected == ("compose", "evaluate")
    assert result.reasons["approval"] == ("purpose_changed",)
    assert result.reusable_components == ("identity", "notice", "schedule")


def test_unknown_dependency_is_conservatively_invalidated():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    _component(proposed, "compose")["needs"].append("ghost")

    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ("approval", "identity", "notice", "schedule")
    assert result.directly_affected == ("compose",)
    assert result.transitively_affected == ("evaluate",)
    assert "ambiguous_dependency:unknown_need:ghost" in result.reasons["compose"]
    assert "dependencies_changed" in result.reasons["compose"]


def test_missing_dependency_field_is_conservatively_invalidated():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    del _component(proposed, "compose")["needs"]

    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ("approval", "identity", "notice", "schedule")
    assert result.directly_affected == ("compose",)
    assert result.transitively_affected == ("evaluate",)
    assert "ambiguous_dependency:invalid_needs" in result.reasons["compose"]


def test_duplicate_dependency_is_conservatively_invalidated():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    _component(proposed, "compose")["needs"] = ["approval", "approval"]

    result = analyze_change_impact(previous, proposed)

    assert result.directly_affected == ("compose",)
    assert result.transitively_affected == ("evaluate",)
    assert any(
        reason.startswith("ambiguous_dependency:duplicate_needs:")
        for reason in result.reasons["compose"]
    )


def test_cyclic_dependencies_are_conservatively_invalidated():
    previous = _base_snapshot()
    _component(previous, "approval")["needs"] = ["compose"]
    proposed = deepcopy(previous)

    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ("identity", "notice", "schedule")
    assert result.directly_affected == ("approval", "compose")
    assert result.transitively_affected == ("evaluate",)
    assert "ambiguous_dependency:cycle" in result.reasons["approval"]
    assert "ambiguous_dependency:cycle" in result.reasons["compose"]
    assert result.reasons["evaluate"] == ("dependency_affected:compose",)


def test_duplicate_component_names_are_conservatively_invalidated():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    proposed["manifest"]["components"].append(deepcopy(_component(proposed, "approval")))

    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ("identity", "notice", "schedule")
    assert result.directly_affected == ("approval",)
    assert result.transitively_affected == ("compose", "evaluate")
    assert "ambiguous_manifest" in result.reasons["approval"]


def test_rule_reassignment_without_value_change_is_direct():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    _component(proposed, "approval")["rules"] = []
    _component(proposed, "identity")["rules"] = ["R1", "R2"]

    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ("notice", "schedule")
    assert result.directly_affected == ("approval", "identity")
    assert result.transitively_affected == ("compose", "evaluate")
    assert "rule_unassigned:R1" in result.reasons["approval"]
    assert "rule_assigned:R1" in result.reasons["identity"]
    assert result.reasons["evaluate"] == (
        "dependency_affected:compose",
        "dependency_affected:identity",
    )


def test_component_added_is_reported_as_directly_affected():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    proposed["rules"]["R7"] = {"id": "R7", "statement": "Record an extra audit marker."}
    proposed["rules"]["R6"]["statement"] = "Return one complete decision plan plus audit marker."
    _component(proposed, "evaluate")["rules"].append("R7")
    proposed["manifest"]["components"].append({
        "name": "audit",
        "purpose": "Record the audit marker.",
        "rules": [],
        "needs": [],
    })
    _component(proposed, "evaluate")["needs"].append("audit")

    result = analyze_change_impact(previous, proposed)

    assert result.added_components == ("audit",)
    assert result.directly_affected == ("audit", "evaluate")
    assert result.transitively_affected == ()
    assert result.reasons["audit"] == ("component_added",)
    assert result.reusable_components == ("approval", "compose", "identity", "notice", "schedule")


def test_accepts_pydantic_manifests_and_rule_lists():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    previous["manifest"] = Manifest.model_validate(previous["manifest"])
    proposed["manifest"] = Manifest.model_validate(proposed["manifest"])
    previous["rules"] = [dict(value) for value in previous["rules"].values()]
    proposed["rules"] = [dict(value) for value in proposed["rules"].values()]

    assert semantic_fingerprint(previous) == semantic_fingerprint(proposed)
    result = analyze_change_impact(previous, proposed)

    assert result.reusable_components == ALL_COMPONENTS
    assert result.directly_affected == ()
    assert result.reasons == {}


def test_inputs_are_not_mutated():
    previous = _base_snapshot()
    proposed = deepcopy(previous)
    before_previous = deepcopy(previous)
    before_proposed = deepcopy(proposed)

    analyze_change_impact(previous, proposed)

    assert previous == before_previous
    assert proposed == before_proposed
