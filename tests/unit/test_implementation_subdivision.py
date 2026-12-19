import json
from types import SimpleNamespace

import pytest

from harness.builders.placeholder import BuilderError, PlaceholderBuilder
from harness.builders.product_codegen import validate_decision_source
from harness.implementation import subdivision
from harness.implementation.manifest import Manifest
from harness.storage.database import Database
from tests.unit.test_product_codegen_contract import (
    _freight_mold,
    _freight_source,
    _order,
    db,
    settings,
)


def initial_plan():
    return {
        "components": [
            {
                "name": "identifier",
                "rules": ["R2"],
                "needs": [],
                "purpose": "Return shipment identifier",
            },
            {
                "name": "policy",
                "rules": ["R1", "R2"],
                "needs": [],
                "purpose": "Compute approval limit and dispatch readiness",
            },
            {
                "name": "evaluate",
                "rules": ["R2"],
                "needs": ["identifier", "policy"],
                "purpose": "Plan",
            },
        ]
    }


def revised_plan():
    return {
        "components": [
            {
                "name": "approval_limit",
                "rules": ["R1"],
                "needs": [],
                "purpose": "Return approval limit",
            },
            {
                "name": "dispatch_gate",
                "rules": ["R2"],
                "needs": [],
                "purpose": "Check dispatch payload readiness",
            },
            {
                "name": "identifier",
                "rules": ["R2"],
                "needs": [],
                "purpose": "Return shipment identifier",
            },
            {
                "name": "policy",
                "rules": [],
                "needs": ["approval_limit", "dispatch_gate"],
                "purpose": "Orchestrate approval and dispatch policy components",
            },
            {
                "name": "evaluate",
                "rules": ["R2"],
                "needs": ["identifier", "policy"],
                "purpose": "Plan",
            },
        ]
    }


def _response(text, finish_reason="stop"):
    return SimpleNamespace(
        text=text,
        model="fixture",
        provider="local",
        finish_reason=finish_reason,
        stop_reason=None,
        input_tokens=12,
        output_tokens=20,
        cost_usd=0.0,
    )


class SubdivisionGateway:
    configured = True
    model = "fixture"
    provider = "local"

    def __init__(self):
        self.calls = []

    def complete(self, messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        name = payload.get("function", {}).get("name", "@manifest")
        if payload.get("task") == "subdivide_component":
            self.calls.append("@revision")
            return _response(json.dumps(revised_plan()))
        if name == "@manifest":
            self.calls.append("@manifest")
            return _response(json.dumps(initial_plan()))
        if name == "identifier":
            self.calls.append("identifier")
            return _response(
                "def identifier(delivery, facts):\n"
                "    return str((delivery.get('payload') or {}).get('shipment_id') or 'unknown')"
            )
        if name == "policy":
            self.calls.append("policy")
            if "approval_limit" in payload.get("function", {}).get("needs", []):
                return _response(
                    "def policy(delivery, facts):\n"
                    "    limit = approval_limit(delivery, facts)\n"
                    "    ready = dispatch_gate(delivery, facts)\n"
                    "    if ready:\n"
                    "        return limit\n"
                    "    return 0"
                )
            return _response("def policy(delivery, facts): return ('cutoff-sensitive'", "length")
        if name == "approval_limit":
            self.calls.append("approval_limit")
            value = payload["rules"][0]["structured_facts"]["approval_limit_cents"]
            return _response(f"def approval_limit(delivery, facts):\n    return {value}")
        if name == "dispatch_gate":
            self.calls.append("dispatch_gate")
            return _response(
                "def dispatch_gate(delivery, facts):\n"
                "    payload = delivery.get('payload') or {}\n"
                "    return isinstance(payload, dict)"
            )
        if name == "evaluate":
            self.calls.append("evaluate")
            source = _freight_source("1.0.0", 50000, ("R1", "R2"))
            text = source[source.index("def evaluate"):]
            text = text.replace("POLICY['approval_amount_cents']", "policy(delivery, facts)")
            text = text.replace(
                "str(payload.get('shipment_id') or 'unknown')",
                "identifier(delivery, facts)",
            )
            return _response(text)
        raise AssertionError(f"unexpected gateway request {name}")


async def test_repeated_truncation_subdivides_and_preserves_unrelated_components(
    db, settings, monkeypatch
):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = SubdivisionGateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    result = await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    metadata = result["metadata"]
    assert metadata["workflow"] == "sqlite-v1"
    assert metadata["subdivisions"] == 1
    assert set(metadata["components"]) == {
        "identifier", "approval_limit", "dispatch_gate", "policy", "evaluate"
    }
    assert gateway.calls[:5] == ["@manifest", "identifier", "policy", "policy", "@revision"]
    assert gateway.calls.count("identifier") == 1
    assert "identifier" not in gateway.calls[5:]
    assert set(gateway.calls[5:]) == {"approval_limit", "dispatch_gate", "policy", "evaluate"}
    validate_decision_source(
        result["source_code"],
        product_id="freight",
        version="1.0.0",
        rule_ids=["R1", "R2"],
        mold=_freight_mold(),
    )
    assert "def approval_limit(delivery, facts):" in result["source_code"]
    assert "approval_limit(delivery, facts)" in result["source_code"]
    rows = await db._fetchall(
        "SELECT name, source FROM implementation_components WHERE name LIKE '@revision-%'"
    )
    assert len(rows) == 1
    saved = subdivision.Revision.model_validate_json(rows[0]["source"])
    saved.manifest.ordered(["R1", "R2"])
    assert saved.failed == "policy"
    assert saved.revisions == 1

    gateway.calls.clear()
    reopened = Database(db.path)
    await reopened.initialize()
    try:
        reopened_builder = PlaceholderBuilder(settings, reopened, gateway)
        again = await reopened_builder._generate_decision(
            order, "freight", "1.0.0", _freight_mold()
        )
        assert gateway.calls == []
        assert again["source_code"] == result["source_code"]
        assert again["metadata"]["subdivisions"] == 1
    finally:
        await reopened.close()


async def test_truncated_subdivision_plan_fails_closed(db, settings, monkeypatch):
    class TruncatedRevisionGateway(SubdivisionGateway):
        def complete(self, messages, **kwargs):
            payload = json.loads(messages[-1]["content"])
            if payload.get("task") == "subdivide_component":
                self.calls.append("@revision")
                return _response("{\"components\": [", "length")
            return super().complete(messages, **kwargs)

    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = TruncatedRevisionGateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    with pytest.raises(BuilderError, match="Subdivision of component policy failed"):
        await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    assert gateway.calls == ["@manifest", "identifier", "policy", "policy", "@revision", "@revision"]
    rows = await db._fetchall(
        "SELECT name FROM implementation_components WHERE name LIKE '@revision-%'"
    )
    assert rows == []


async def test_invalid_subdivision_plan_fails_closed(db, settings, monkeypatch):
    class InvalidRevisionGateway(SubdivisionGateway):
        def complete(self, messages, **kwargs):
            payload = json.loads(messages[-1]["content"])
            if payload.get("task") == "subdivide_component":
                self.calls.append("@revision")
                return _response(json.dumps(initial_plan()))
            return super().complete(messages, **kwargs)

    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = InvalidRevisionGateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    with pytest.raises(BuilderError, match="Subdivision of component policy failed"):
        await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    assert gateway.calls == ["@manifest", "identifier", "policy", "policy", "@revision", "@revision"]
    rows = await db._fetchall(
        "SELECT name FROM implementation_components WHERE name LIKE '@revision-%'"
    )
    assert rows == []


def test_subdivision_bounds_and_split_constraints():
    assert subdivision.MAX_COMPONENTS == 24
    components = [
        {
            "name": f"step_{index}",
            "rules": ["R1"] if index == 0 else [],
            "needs": [] if index == 0 else [f"step_{index - 1}"],
            "purpose": f"Step {index}",
        }
        for index in range(22)
    ]
    components.append(
        {"name": "evaluate", "rules": ["R1"], "needs": ["step_21"], "purpose": "Plan"}
    )
    plan = Manifest.model_validate({"components": components})
    assert len(plan.ordered(["R1"])) == 23
    with pytest.raises(ValueError, match="component limit"):
        subdivision.revision_request(plan, "step_0", {}, 0, {"R1": {}}, {}, {})
    small = Manifest.model_validate(initial_plan())
    levels = {"identifier": 0, "policy": subdivision.MAX_DEPTH, "evaluate": 0}
    with pytest.raises(ValueError, match="depth limit"):
        subdivision.revision_request(small, "policy", levels, 0, {"R1": {}, "R2": {}}, {}, {})
    with pytest.raises(ValueError, match="revision limit"):
        subdivision.revision_request(
            small, "policy", {}, subdivision.MAX_REVISIONS, {"R1": {}, "R2": {}}, {}, {}
        )
    levels = {"identifier": 0, "policy": 0, "evaluate": 0}
    generations = {"identifier": 0, "policy": 0, "evaluate": 0}
    with pytest.raises(ValueError, match="preserve unrelated components"):
        subdivision.validate_revision_text(
            json.dumps(
                {
                    "components": [
                        {"name": "identifier", "rules": [], "needs": [], "purpose": "Changed"},
                        *revised_plan()["components"][:2],
                        revised_plan()["components"][3],
                        revised_plan()["components"][4],
                    ]
                }
            ),
            small,
            "policy",
            levels,
            generations,
            0,
            ["R1", "R2"],
            {"R1": {}, "R2": {}},
            {},
            {},
        )


async def test_depth_and_call_budgets_fail_closed(db, settings, monkeypatch):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    monkeypatch.setattr(subdivision, "MAX_DEPTH", 0)
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = SubdivisionGateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    with pytest.raises(BuilderError, match="depth limit"):
        await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    assert gateway.calls == ["@manifest", "identifier", "policy", "policy"]

    monkeypatch.setattr(subdivision, "MAX_DEPTH", 2)
    monkeypatch.setattr(subdivision, "MAX_CALLS", 4)
    order = _order(order_id="order-freight-2", run_id="run-freight-2")
    await db.ensure_run(order["run_id"])
    gateway = SubdivisionGateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    with pytest.raises(BuilderError, match="call budget"):
        await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    assert gateway.calls == ["@manifest", "identifier", "policy", "policy"]


async def test_restart_recovers_persisted_revised_graph_without_regeneration(
    db, settings, monkeypatch
):
    class FailNewComponentGateway(SubdivisionGateway):
        def complete(self, messages, **kwargs):
            payload = json.loads(messages[-1]["content"])
            if payload.get("function", {}).get("name") == "approval_limit":
                self.calls.append("approval_limit")
                raise RuntimeError("simulated disconnect")
            return super().complete(messages, **kwargs)

    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    failing = FailNewComponentGateway()
    builder = PlaceholderBuilder(settings, db, failing)
    with pytest.raises(BuilderError, match="disconnect"):
        await builder._generate_decision(order, "freight", "1.0.0", _freight_mold())
    assert failing.calls == [
        "@manifest", "identifier", "policy", "policy", "@revision", "approval_limit"
    ]
    rows = await db._fetchall(
        "SELECT name, source FROM implementation_components WHERE name LIKE '@revision-%'"
    )
    assert len(rows) == 1
    saved = subdivision.Revision.model_validate_json(rows[0]["source"])
    saved.manifest.ordered(["R1", "R2"])

    recovered = SubdivisionGateway()
    reopened = Database(db.path)
    await reopened.initialize()
    try:
        reopened_builder = PlaceholderBuilder(settings, reopened, recovered)
        result = await reopened_builder._generate_decision(
            order, "freight", "1.0.0", _freight_mold()
        )
        assert recovered.calls == ["approval_limit", "dispatch_gate", "policy", "evaluate"]
        assert "@revision" not in recovered.calls
        assert "@manifest" not in recovered.calls
        assert "identifier" not in recovered.calls
        validate_decision_source(
            result["source_code"],
            product_id="freight",
            version="1.0.0",
            rule_ids=["R1", "R2"],
            mold=_freight_mold(),
        )
        recovered.calls.clear()
        again = await reopened_builder._generate_decision(
            order, "freight", "1.0.0", _freight_mold()
        )
        assert recovered.calls == []
        assert again["source_code"] == result["source_code"]
    finally:
        await reopened.close()
