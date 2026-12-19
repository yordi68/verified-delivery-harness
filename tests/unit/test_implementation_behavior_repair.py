import copy
import json
from types import SimpleNamespace

import pytest

from harness.builders.placeholder import BuilderError, PlaceholderBuilder
from harness.builders.product_codegen import validate_decision_source
from harness.implementation import repair
from harness.implementation.manifest import Manifest
from tests.unit.test_product_codegen_contract import (
    _freight_mold,
    _freight_source,
    _order,
    db,
    settings,
)


def _mold():
    mold = copy.deepcopy(_freight_mold())
    mold["rules"].append(
        {
            "id": "R3",
            "name": "Request identity",
            "category": "validation",
            "statement": "Reject a delivery without a request_id without mutating actions.",
        }
    )
    return mold


def _plan():
    return {
        "components": [
            {"name": "threshold", "rules": ["R1"], "needs": [], "purpose": "Return approval limit"},
            {"name": "identifier", "rules": ["R2"], "needs": [], "purpose": "Return shipment identifier"},
            {"name": "guard", "rules": ["R3"], "needs": [], "purpose": "Validate request identity"},
            {
                "name": "evaluate",
                "rules": ["R2"],
                "needs": ["identifier", "threshold", "guard"],
                "purpose": "Plan",
            },
        ]
    }


def _evaluate_source(*, unsafe: bool = False, contract_bug: bool = False) -> str:
    source = _freight_source("1.0.0", 50000, ("R1", "R2", "R3"))
    text = source[source.index("def evaluate"):]
    if contract_bug:
        text = text.replace(
            "def evaluate(delivery, facts):\n",
            "def evaluate(delivery, facts):\n"
            "    if isinstance(delivery, dict) and delivery.get('kind') not in "
            "(None, 'freight.dispatch_requested'):\n"
            "        return {}\n",
            1,
        )
    text = text.replace("POLICY['approval_amount_cents']", "threshold(delivery, facts)")
    text = text.replace(
        "str(payload.get('shipment_id') or 'unknown')",
        "identifier(delivery, facts)",
    )
    marker = (
        "    payload = delivery.get('payload') "
        "if isinstance(delivery.get('payload'), dict) else {}\n"
    )
    assert marker in text
    guard_check = (
        "    if not guard(delivery, facts):\n"
        "        return {'status': 'rejected', 'summary': 'Missing request id', "
        "'requires_approval': False, 'actions': [], 'lookup': []}\n"
    )
    text = text.replace(marker, guard_check + marker, 1)
    if unsafe:
        text = text.replace("'freight_dispatch'", "'undeclared_action'")
    return text


class RepairGateway:
    configured = True
    model = "fixture"
    provider = "local"

    def __init__(
        self,
        *,
        fix_guard: bool = True,
        unsafe_function: bool = False,
        unsafe_evaluate: bool = False,
        contract_bug: bool = False,
    ) -> None:
        self.calls: list[str] = []
        self.messages: list[list[dict[str, str]]] = []
        self.repair_messages: list[list[dict[str, str]]] = []
        self.fix_guard = fix_guard
        self.unsafe_function = unsafe_function
        self.unsafe_evaluate = unsafe_evaluate
        self.contract_bug = contract_bug

    def complete(self, messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        name = payload.get("function", {}).get("name", "@manifest")
        repair_info = payload.get("behavior_repair")
        if isinstance(repair_info, dict):
            round_number = int(repair_info.get("round") or 0)
            self.calls.append(f"repair:{round_number}:{name}")
            self.repair_messages.append(messages)
        else:
            round_number = 0
            self.calls.append(name)
        self.messages.append(messages)
        finish = "stop"
        if name == "@manifest":
            text = json.dumps(_plan())
        elif name == "identifier":
            text = (
                "def identifier(delivery, facts):\n"
                "    return str((delivery.get('payload') or {}).get('shipment_id') or 'unknown')"
            )
        elif name == "threshold":
            limit = 50000
            for rule in payload.get("rules") or []:
                facts = rule.get("structured_facts") if isinstance(rule, dict) else None
                if isinstance(facts, dict) and facts.get("approval_limit_cents") is not None:
                    limit = int(facts["approval_limit_cents"])
                    break
            text = f"def threshold(delivery, facts):\n    return {limit}"
        elif name == "guard":
            if round_number and self.unsafe_function:
                text = "def guard(delivery, facts):\n    import os\n    return True"
            elif (round_number and self.fix_guard) or self.contract_bug:
                text = (
                    "def guard(delivery, facts):\n"
                    "    if not isinstance(delivery, dict):\n"
                    "        return False\n"
                    "    request_id = delivery.get('request_id')\n"
                    "    return isinstance(request_id, str) and bool(request_id.strip())"
                )
            else:
                text = "def guard(delivery, facts):\n    return True"
        elif name == "evaluate":
            text = _evaluate_source(
                unsafe=bool(round_number and self.unsafe_evaluate),
                contract_bug=bool(not round_number and self.contract_bug),
            )
        else:
            raise AssertionError(f"unexpected gateway request {name}")
        return SimpleNamespace(
            text=text,
            model=self.model,
            provider=self.provider,
            finish_reason=finish,
            input_tokens=12,
            output_tokens=20,
            cost_usd=0.0,
        )


INITIAL_CALLS = ["@manifest", "guard", "identifier", "threshold", "evaluate"]


async def test_successful_behavioral_repair(db, settings, monkeypatch):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = RepairGateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    result = await builder._generate_decision(order, "freight", "1.0.0", _mold())

    assert gateway.calls == INITIAL_CALLS + ["repair:1:guard", "repair:1:evaluate"]
    validate_decision_source(
        result["source_code"],
        product_id="freight",
        version="1.0.0",
        rule_ids=["R1", "R2", "R3"],
        mold=_mold(),
    )
    assert "bool(request_id.strip())" in result["source_code"]
    metadata = result["metadata"]
    assert metadata["behavior_repair_rounds"] == 1
    assert metadata["behavior_repair_attempts"] == 2
    assert metadata["repair_attempts"] == 1
    assert metadata["behavior_repair"]["rounds"] == 1
    assert metadata["behavior_repair"]["regenerated_components"] == ["evaluate", "guard"]
    assert metadata["behavior_repair"]["attempt_count"] == 2
    assert [
        entry["component"]
        for entry in metadata["attempts"]
        if str(entry.get("component") or "").startswith("@behavior-repair")
    ] == ["@behavior-repair-r1-guard", "@behavior-repair-r1-evaluate"]

    progress_row = await db._fetchone(
        "SELECT source FROM implementation_components WHERE name=?",
        ("@behavior-repair-progress-r1",),
    )
    assert progress_row is not None
    progress = json.loads(progress_row["source"])
    assert progress["schema"] == repair.PROGRESS_SCHEMA
    assert progress["round"] == 1
    assert progress["failed_rule_ids"] == ["R3"]
    assert progress["affected_components"] == ["evaluate", "guard"]
    assert progress["regenerated_components"] == ["guard", "evaluate"]
    assert progress["reused_components"] == ["identifier", "threshold"]
    assert progress["passed"] is True
    assert progress["attempt_count"] == 2
    summary_row = await db._fetchone(
        "SELECT source FROM implementation_components WHERE name=?",
        ("@behavior-repair-summary",),
    )
    assert summary_row is not None
    summary = json.loads(summary_row["source"])
    assert summary["schema"] == repair.SUMMARY_SCHEMA
    assert summary["rounds"] == 1
    assert summary["attempt_count"] == 2

    # Repair prompts must not contain private probe inputs, expected answers or errors.
    repair_transcript = json.dumps(gateway.repair_messages)
    for private_detail in (
        "missing_request_id",
        "probe-missing-request-id",
        "shipment-probe",
        "observed actions",
    ):
        assert private_detail not in repair_transcript

    # The persisted repair replay does not call the model again.
    gateway.calls.clear()
    again = await builder._generate_decision(order, "freight", "1.0.0", _mold())
    assert gateway.calls == []
    assert again["source_code"] == result["source_code"]


async def test_behavioral_repair_reuses_unrelated_validated_component(db, settings, monkeypatch):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = RepairGateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    result = await builder._generate_decision(order, "freight", "1.0.0", _mold())

    assert gateway.calls.count("identifier") == 1
    assert gateway.calls.count("threshold") == 1
    assert "repair:1:identifier" not in gateway.calls
    assert "repair:1:threshold" not in gateway.calls
    assert result["source_code"].count("def identifier(delivery, facts):") == 1
    row = await db._fetchone(
        "SELECT name, source FROM implementation_components WHERE name=?",
        ("identifier",),
    )
    assert row is not None
    assert "def identifier(delivery, facts):" in row["source"]
    threshold_row = await db._fetchone(
        "SELECT name, source FROM implementation_components WHERE name=?",
        ("threshold",),
    )
    assert threshold_row is not None
    assert "return 50000" in threshold_row["source"]
    for component in ("identifier", "threshold"):
        assert (
            await db._fetchone(
                "SELECT 1 FROM implementation_components WHERE name=?",
                (f"@behavior-repair-r1-{component}",),
            )
            is None
        )
    round_one = result["metadata"]["behavior_repair"]["round_history"][0]
    assert round_one["reused_components"] == ["identifier", "threshold"]
    assert round_one["regenerated_components"] == ["guard", "evaluate"]


async def test_behavioral_repair_exhausts_after_two_bounded_rounds(db, settings, monkeypatch):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = RepairGateway(fix_guard=False)
    builder = PlaceholderBuilder(settings, db, gateway)
    with pytest.raises(BuilderError, match="bounded repair rounds"):
        await builder._generate_decision(order, "freight", "1.0.0", _mold())

    assert gateway.calls == INITIAL_CALLS + [
        "repair:1:guard",
        "repair:1:evaluate",
        "repair:2:guard",
        "repair:2:evaluate",
    ]
    assert not await db.list_releases()
    build_row = await db._fetchone("SELECT source_sha FROM implementation_builds", ())
    assert build_row["source_sha"] is None
    assert (
        await db._fetchone(
            "SELECT 1 FROM implementation_components WHERE name=?",
            ("@semantic_snapshot",),
        )
        is None
    )
    progress_rows = await db._fetchall(
        "SELECT name, source FROM implementation_components WHERE name LIKE '@behavior-repair-progress-%' ORDER BY name",
        (),
    )
    assert [row["name"] for row in progress_rows] == [
        "@behavior-repair-progress-r1",
        "@behavior-repair-progress-r2",
    ]
    assert [json.loads(row["source"])["passed"] for row in progress_rows] == [False, False]
    assert json.loads(progress_rows[-1]["source"])["remaining_failed_rule_ids"] == ["R3"]
    repair_attempts = await db._fetchall(
        "SELECT name FROM implementation_attempts WHERE name LIKE '@behavior-repair-%' ORDER BY rowid",
        (),
    )
    assert [row["name"] for row in repair_attempts] == [
        "@behavior-repair-r1-guard",
        "@behavior-repair-r1-evaluate",
        "@behavior-repair-r2-guard",
        "@behavior-repair-r2-evaluate",
    ]


@pytest.mark.parametrize("mode", ["invalid_function", "unsafe_assembled"])
async def test_behavioral_repair_rejects_unsafe_candidates(
    mode, db, settings, monkeypatch
):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = RepairGateway(
        unsafe_function=mode == "invalid_function",
        unsafe_evaluate=mode == "unsafe_assembled",
    )
    builder = PlaceholderBuilder(settings, db, gateway)
    with pytest.raises(BuilderError, match="unsafe candidate"):
        await builder._generate_decision(order, "freight", "1.0.0", _mold())

    assert not await db.list_releases()
    build_row = await db._fetchone("SELECT source_sha FROM implementation_builds", ())
    assert build_row["source_sha"] is None
    assert "repair:2:guard" not in gateway.calls
    if mode == "invalid_function":
        assert gateway.calls[-2:] == ["repair:1:guard", "repair:1:guard"]
    else:
        assert gateway.calls[-2:] == ["repair:1:guard", "repair:1:evaluate"]


async def test_behavioral_repair_fails_closed_on_unattributable_failure(
    db, settings, monkeypatch
):
    from harness.verification import behavior as behavior_module

    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    secret = "SECRET_HIDDEN_PROBE_CASE_943"
    monkeypatch.setattr(
        behavior_module,
        "evaluate_decision_source_behavior",
        lambda *args, **kwargs: {
            "passed": False,
            "failed_rule_ids": [],
            "errors": ["unattributable internal failure " + secret],
        },
    )
    gateway = RepairGateway()
    builder = PlaceholderBuilder(settings, db, gateway)
    with pytest.raises(BuilderError, match="unattributable"):
        await builder._generate_decision(order, "freight", "1.0.0", _mold())

    assert gateway.calls == INITIAL_CALLS
    assert secret not in json.dumps(gateway.messages)
    assert not await db.list_releases()
    build_row = await db._fetchone("SELECT source_sha FROM implementation_builds", ())
    assert build_row["source_sha"] is None


async def test_behavioral_repair_attributes_public_contract_violation_to_evaluate(
    db, settings, monkeypatch
):
    monkeypatch.setenv("SIMHOURS_SQLITE_IMPLEMENTATION", "1")
    order = _order()
    await db.ensure_run(order["run_id"])
    gateway = RepairGateway(contract_bug=True)
    builder = PlaceholderBuilder(settings, db, gateway)
    result = await builder._generate_decision(order, "freight", "1.0.0", _mold())

    assert gateway.calls == INITIAL_CALLS + ["repair:1:evaluate"]
    round_one = result["metadata"]["behavior_repair"]["round_history"][0]
    assert round_one["failed_rule_ids"] == []
    assert round_one["contract_violation"] is True
    assert round_one["affected_components"] == ["evaluate"]
    assert round_one["regenerated_components"] == ["evaluate"]
    assert round_one["reused_components"] == ["guard", "identifier", "threshold"]
    assert result["metadata"]["behavior_repair"]["regenerated_components"] == ["evaluate"]
    validate_decision_source(
        result["source_code"],
        product_id="freight",
        version="1.0.0",
        rule_ids=["R1", "R2", "R3"],
        mold=_mold(),
    )


def test_attribution_and_repair_payload_exclude_private_probe_details():
    plan = Manifest.model_validate(_plan())
    behavior = {
        "passed": False,
        "failed_rule_ids": ["R1"],
        "errors": ["R1: PRIVATE_CASE_7 expected 4242; observed hidden payload"],
    }
    attribution = repair.attribute_behavior_failure(
        behavior,
        plan,
        ["R1", "R2", "R3"],
        {"R1": {"id": "R1"}, "R2": {"id": "R2"}, "R3": {"id": "R3"}},
    )
    assert attribution.affected == ("evaluate", "threshold")
    assert attribution.failed_rule_ids == ("R1",)
    data = repair.build_repair_data(
        {"function": {"name": "threshold"}, "rules": [{"id": "R1"}]},
        component_name="threshold",
        round_number=1,
        attribution=attribution,
        previous_source="def threshold(delivery, facts):\n    return 60000",
    )
    encoded = json.dumps(data)
    assert "PRIVATE_CASE_7" not in encoded
    assert "4242" not in encoded
    assert "hidden payload" not in encoded
    assert data["behavior_repair"]["failed_rule_ids"] == ["R1"]
    assert data["behavior_repair"]["public_contract_violation"] is False
