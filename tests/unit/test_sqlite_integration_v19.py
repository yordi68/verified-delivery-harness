from __future__ import annotations

import json
from copy import deepcopy

import pytest

from harness.builders.placeholder import PlaceholderBuilder
from harness.implementation import engine
from harness.implementation.engine import SNAPSHOT_COMPONENT
from harness.implementation.manifest import digest
from tests.unit.test_implementation_context import _fixture as _context_fixture
from tests.unit.test_product_codegen_contract import (
    _freight_mold,
    _order,
    db,
    settings,
)
from tests.unit.test_sqlite_implementation import Gateway


async def test_build_modular_wires_sliced_context_for_generated_and_subdivided_components(
    db, monkeypatch
):
    mold, contract, rules, context, manifest, ordered, signatures = _context_fixture()
    initial_plan = {
        "components": [
            {
                "name": "work_order",
                "purpose": "Create a work order",
                "rules": ["W1"],
                "needs": [],
            },
            {
                "name": "policy",
                "purpose": "Handle invoice and visit policy",
                "rules": ["I1", "V1"],
                "needs": [],
            },
            {
                "name": "evaluate",
                "purpose": "Combine the decision plan",
                "rules": ["W1"],
                "needs": ["work_order", "policy"],
            },
        ]
    }
    revised_plan = {
        "components": [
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
                "name": "work_order",
                "purpose": "Create a work order",
                "rules": ["W1"],
                "needs": [],
            },
            {
                "name": "policy",
                "purpose": "Orchestrate invoice and visit policy",
                "rules": [],
                "needs": ["issue_invoice", "schedule_visit"],
            },
            {
                "name": "evaluate",
                "purpose": "Combine the decision plan",
                "rules": ["W1"],
                "needs": ["work_order", "policy"],
            },
        ]
    }
    order = {
        "order_id": "order-context-wiring",
        "run_id": "run-context-wiring",
        "product_id": "field-desk",
        "kind": "new_product",
        "client_name": "Synthetic Field Desk",
    }
    await db.ensure_run(order["run_id"])
    captured = {}
    revision_payloads = []
    policy_truncations = 0
    attempts = []

    async def call(messages, store=None, name=None):
        nonlocal policy_truncations
        payload = json.loads(messages[-1]["content"])
        task = payload.get("task")
        function = payload.get("function") or {}
        function_name = function.get("name")
        request_name = name or function_name or "@manifest"
        captured[request_name] = payload
        if task == "subdivide_component":
            revision_payloads.append(payload)
            text = json.dumps(revised_plan)
        elif function_name in (None, "@manifest"):
            text = json.dumps(initial_plan)
        else:
            component_name = function_name
            if component_name == "policy" and policy_truncations < 2:
                policy_truncations += 1
                attempt_id = await store.reserve(component_name)
                return {
                    "attempt_id": attempt_id,
                    "text": "def policy(delivery, facts): return ('cutoff-sensitive'",
                    "finish_reason": "length",
                    "model": "fixture",
                    "provider": "local",
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "cost_usd": 0.0,
                    "pricing_status": "explicit",
                }
            needs = function.get("needs") or []
            if component_name in {"policy", "evaluate"}:
                body = "".join(f"    {need}(delivery, facts)\n" for need in needs)
                text = (
                    f"def {component_name}(delivery, facts):\n"
                    f"{body}    return {{'status': 'handled'}}\n"
                )
            else:
                text = (
                    f"def {component_name}(delivery, facts):\n"
                    "    return {'status': 'handled'}\n"
                )
        attempt_id = await store.reserve(request_name)
        return {
            "attempt_id": attempt_id,
            "text": text,
            "finish_reason": "stop",
            "model": "fixture",
            "provider": "local",
            "input_tokens": 1,
            "output_tokens": 1,
            "cost_usd": 0.0,
            "pricing_status": "explicit",
        }

    async def record(parsed, outcome, error=None):
        entry = {
            "attempt_id": parsed["attempt_id"],
            "outcome": outcome,
            "model": parsed["model"],
            "provider": parsed["provider"],
            "input_tokens": parsed["input_tokens"],
            "output_tokens": parsed["output_tokens"],
            "cost_usd": parsed["cost_usd"],
            "pricing_status": parsed["pricing_status"],
            "finish_reason": parsed.get("finish_reason"),
            "stop_reason": parsed.get("stop_reason"),
            "requested_max_tokens": parsed.get("requested_max_tokens"),
            "latency_ms": 0,
        }
        if error:
            entry["error"] = error
        attempts.append(entry)
        return entry

    monkeypatch.setattr(engine, "validate_decision_source", lambda *args, **kwargs: None)
    source, implementation = await engine.build_modular(
        db,
        order,
        "field-desk",
        "1.0.0",
        mold,
        contract,
        call,
        record,
        attempts,
    )
    assert "def evaluate(delivery, facts):" in source
    assert implementation["subdivisions"] == 1
    assert set(implementation["components"]) == {
        "work_order",
        "issue_invoice",
        "schedule_visit",
        "policy",
        "evaluate",
    }
    assert len(revision_payloads) == 1
    assert revision_payloads[0]["failed_component"]["name"] == "policy"
    assert set(captured) >= {
        "@manifest",
        "work_order",
        "issue_invoice",
        "schedule_visit",
        "policy",
        "evaluate",
    }
    for name in (
        "@manifest",
        "work_order",
        "issue_invoice",
        "schedule_visit",
        "policy",
        "evaluate",
    ):
        payload = captured[name]
        if name == "@manifest":
            continue
        assert set(payload) == {"function", "dependencies", "rules", "contract", "context"}
    work_order = captured["work_order"]
    assert [rule["id"] for rule in work_order["rules"]] == ["W1"]
    assert [entry["kind"] for entry in work_order["context"]["delivery_types"]] == [
        "workorder.created"
    ]
    assert set(work_order["contract"]["tool_schemas"]) == {
        "workorders_create",
        "workorders_lookup",
    }
    issue_invoice = captured["issue_invoice"]
    assert [rule["id"] for rule in issue_invoice["rules"]] == ["I1"]
    assert [entry["kind"] for entry in issue_invoice["context"]["delivery_types"]] == [
        "invoice.requested"
    ]
    assert set(
        issue_invoice["contract"]["evaluate_contract"]["delivery_kind_action_policy"]
    ) == {"invoice.requested"}
    assert set(
        issue_invoice["contract"]["evaluate_contract"]["rule_actions_by_kind"]
    ) == {"invoice.requested"}
    schedule_visit = captured["schedule_visit"]
    assert [rule["id"] for rule in schedule_visit["rules"]] == ["V1"]
    assert [entry["kind"] for entry in schedule_visit["context"]["delivery_types"]] == [
        "visit.scheduled"
    ]
    assert set(
        schedule_visit["contract"]["evaluate_contract"]["delivery_kind_action_policy"]
    ) == {"visit.scheduled"}
    policy = captured["policy"]
    assert policy["rules"] == []
    assert policy["function"]["needs"] == ["issue_invoice", "schedule_visit"]
    assert set(policy["contract"]["evaluate_contract"]["rule_actions_by_kind"]) == {
        "invoice.requested",
        "visit.scheduled",
        "workorder.created",
    }
    assert "discovery" not in issue_invoice["context"]
    assert "conversation_refs" not in issue_invoice["context"]


async def _activate_release(db, order, version):
    release = await db.create_candidate_release(
        product_id=order["product_id"],
        version=version,
        order_id=order["order_id"],
        run_id=order["run_id"],
        commit_sha="fixture",
        repo_url=None,
        notes=None,
    )
    await db.activate_release(
        product_id=order["product_id"],
        release_id=release["id"],
        version=version,
    )
    return release


async def test_isolated_rule_change_reuses_only_unaffected_component(
    db, settings, monkeypatch
):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = Gateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    initial = await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    await _activate_release(db, order, "1.0.0")
    gateway.calls.clear()
    change = _order(kind="change", order_id="order-freight-change")
    change_mold = dict(_freight_mold(threshold_cents=70000), version="2.0.0", kind="change")
    changed = await builder._generate_decision(change, "freight", "2.0.0", change_mold)
    assert gateway.calls == ["@manifest", "threshold", "evaluate"]
    assert "return 70000" in changed["source_code"]
    assert "return 50000" not in changed["source_code"]
    previous_build = initial["metadata"]["build_id"]
    current_build = changed["metadata"]["build_id"]
    rows = await db._fetchall(
        "SELECT name, origin FROM implementation_components WHERE build=?",
        (current_build,),
    )
    origins = {row["name"]: row["origin"] for row in rows}
    assert origins["identifier"] == previous_build
    assert origins["threshold"] == current_build
    assert origins["evaluate"] == current_build
    assert SNAPSHOT_COMPONENT in origins


async def test_metadata_only_change_keeps_semantic_fingerprints_and_reuses_all_components(
    db, settings, monkeypatch
):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    first_mold = _freight_mold()
    for rule in first_mold["rules"]:
        rule["updated_at"] = "2026-01-01T00:00:00Z"
        rule["schema_version"] = 1
    gateway = Gateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    await builder._generate_decision(order, "freight", "1.0.0", first_mold)
    await _activate_release(db, order, "1.0.0")
    gateway.calls.clear()
    second_mold = dict(_freight_mold(), version="2.0.0", kind="change")
    for rule in second_mold["rules"]:
        rule["updated_at"] = "2026-12-19T00:00:00Z"
        rule["schema_version"] = 2
    change = _order(kind="change", order_id="order-freight-metadata")
    changed = await builder._generate_decision(change, "freight", "2.0.0", second_mold)
    assert gateway.calls == ["@manifest"]
    assert set(changed["metadata"]["components"]) == {"threshold", "identifier", "evaluate"}


def _mutate_precedence(mold):
    mold["rule_precedence"] = [
        {
            "statement": "Safety escalation rules take precedence over ordinary rules.",
            "source": {"type": "default"},
        }
    ]


def _mutate_shared_constraints(mold):
    mold["shared_constraints"] = [
        {"id": "C1", "statement": "Never dispatch without a shipment identifier."}
    ]


def _mutate_tool_schema(mold):
    for entry in mold["service_contracts"]:
        if entry.get("name") == "freight_lookup_shipment":
            entry["description"] = "Look up a shipment request with a stable identifier."


@pytest.mark.parametrize(
    "mutate",
    [_mutate_precedence, _mutate_shared_constraints, _mutate_tool_schema],
)
async def test_global_changes_invalidate_change_order_reuse(
    db, settings, monkeypatch, mutate
):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = Gateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    await _activate_release(db, order, "1.0.0")
    gateway.calls.clear()
    change_mold = dict(_freight_mold(threshold_cents=70000), version="2.0.0", kind="change")
    mutate(change_mold)
    change = _order(kind="change", order_id="order-freight-global")
    await builder._generate_decision(change, "freight", "2.0.0", change_mold)
    assert gateway.calls == ["@manifest", "identifier", "threshold", "evaluate"]


@pytest.mark.parametrize("mode", ["missing", "corrupt", "ambiguous", "scope"])
async def test_missing_corrupt_or_ambiguous_snapshot_regenerates_all_components(
    db, settings, monkeypatch, mode
):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = Gateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    initial = await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    await _activate_release(db, order, "1.0.0")
    previous_build = initial["metadata"]["build_id"]
    row = await db._fetchone(
        "SELECT source FROM implementation_components WHERE build=? AND name=?",
        (previous_build, SNAPSHOT_COMPONENT),
    )
    assert row is not None
    if mode == "missing":
        await db._write(
            "DELETE FROM implementation_components WHERE build=? AND name=?",
            (previous_build, SNAPSHOT_COMPONENT),
        )
    elif mode == "corrupt":
        await db._write(
            "UPDATE implementation_components SET source=? WHERE build=? AND name=?",
            ("{broken", previous_build, SNAPSHOT_COMPONENT),
        )
    else:
        snapshot = json.loads(row["source"])
        if mode == "ambiguous":
            snapshot["manifest"]["components"].append(
                deepcopy(snapshot["manifest"]["components"][0])
            )
        else:
            snapshot["scope"]["client_id"] = "Different Synthetic Client"
        source = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
        await db._write(
            "UPDATE implementation_components SET source=?, checksum=? "
            "WHERE build=? AND name=?",
            (source, digest(source), previous_build, SNAPSHOT_COMPONENT),
        )
    gateway.calls.clear()
    change_mold = dict(_freight_mold(threshold_cents=70000), version="2.0.0", kind="change")
    change = _order(kind="change", order_id="order-freight-regen")
    await builder._generate_decision(change, "freight", "2.0.0", change_mold)
    assert gateway.calls == ["@manifest", "identifier", "threshold", "evaluate"]


@pytest.mark.parametrize("case", ["client", "run"])
async def test_change_order_never_reuses_across_clients_or_runs(
    db, settings, monkeypatch, case
):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = Gateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    await _activate_release(db, order, "1.0.0")
    gateway.calls.clear()
    change_mold = dict(_freight_mold(threshold_cents=70000), version="2.0.0", kind="change")
    if case == "client":
        change = _order(
            kind="change",
            order_id="order-freight-other-client",
            client_name="Different Synthetic Client",
        )
    else:
        await db.ensure_run("run-freight-2")
        change = _order(
            kind="change",
            order_id="order-freight-other-run",
            run_id="run-freight-2",
        )
    await builder._generate_decision(change, "freight", "2.0.0", change_mold)
    assert gateway.calls == ["@manifest", "identifier", "threshold", "evaluate"]
