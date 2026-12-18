from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from harness.builders.placeholder import BuilderError, PlaceholderBuilder
from harness.builders.product_codegen import (
    build_codegen_messages,
    execute_decision_source,
    is_clinic_mold,
    public_contract,
    validate_decision_source,
    validate_plan_arguments,
)
from harness.config import Settings
from harness.runtime.model_gateway import ModelGateway
from harness.storage.database import Database

CLINIC_TOOLS = (
    "clinic_get_request",
    "appointments_book",
    "appointments_waitlist",
    "billing_charge_late_fee",
    "notifications_send_confirmation",
    "notifications_send_reminder",
    "teamchat_request_approval",
)
FACTORY_TOOLS = (
    "view",
    "ask_person",
    "world_brief",
    "world_ask",
    "world_clock",
    "world_refresh",
    "practice_reset",
    "mark_build_complete",
    "report_change_live",
)


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.initialize()
    yield database
    await database.close()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work"))
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dGVzdC1zZWNyZXQ=")
    for name in (
        "SIMHOURS_GIT_REMOTE",
        "SIMHOURS_GIT_TOKEN",
        "SIMHOURS_GIT_AUTO_CREATE",
        "HARNESS_REPO_URL",
        "HARNESS_MODELS",
        "SIMHOURS_MODEL_OPENAI_BASE_URL",
        "SIMHOURS_MODEL_ANTHROPIC_BASE_URL",
        "SIMHOURS_MODEL_BASE_URL",
        "SIMHOURS_MODEL_API_KEY",
        "SIMHOURS_BUDGET_USD",
    ):
        monkeypatch.delenv(name, raising=False)
    loaded = Settings(_env_file=None)
    loaded.ensure_dirs()
    return loaded


def _order(**overrides):
    order = {
        "order_id": "order-freight-1",
        "run_id": "run-freight-1",
        "product_id": "freight",
        "kind": "new_product",
        "client_name": "Synthetic Freight Co",
        "request_text": "Build a freight dispatch desk",
    }
    order.update(overrides)
    return order


def _freight_mold(version: str = "1.0.0", *, threshold_cents: int = 50000) -> dict:
    dollars = threshold_cents / 100
    rules = [
        {
            "id": "R1",
            "name": "Approval threshold",
            "category": "approvals",
            "statement": f"Shipping quotes above ${dollars:.2f} require manager approval.",
            "structured_facts": {"approval_limit_cents": threshold_cents},
        },
        {
            "id": "R2",
            "name": "Single dispatch",
            "category": "duplicate_events",
            "statement": "Dispatch a shipment exactly once after any required approval.",
        },
    ]
    if version != "1.0.0":
        rules.append(
            {
                "id": "R3",
                "name": "Idempotency",
                "category": "duplicate_events",
                "statement": "Record a stable idempotency key on every dispatch.",
            }
        )
    return {
        "product_id": "freight",
        "version": version,
        "client_name": "Synthetic Freight Co",
        "kind": "new_product" if version == "1.0.0" else "change",
        "delivery_types": [
            {
                "kind": "freight.dispatch_requested",
                "description": "A shipment dispatch request with shipment_id and quote_cents.",
            }
        ],
        "rules": rules,
        "service_contracts": [
            {"name": "freight", "description": "Freight service without schema"},
            {
                "name": "freight_lookup_shipment",
                "description": "Look up a shipment request.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["shipment_id"],
                    "properties": {"shipment_id": {"type": "string"}},
                },
            },
            {
                "name": "freight_request_approval",
                "description": "Request manager approval for a shipment quote.",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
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
                    "additionalProperties": False,
                    "required": ["shipment_id", "quote_cents", "idempotency_key"],
                    "properties": {
                        "shipment_id": {"type": "string"},
                        "quote_cents": {"type": "integer"},
                        "idempotency_key": {"type": "string"},
                    },
                },
            },
        ],
    }


def _freight_source(version: str, threshold_cents: int, rule_ids: tuple[str, ...]) -> str:
    lines = [
        "from datetime import datetime, timezone",
        "",
        "PRODUCT_ID = 'freight'",
        f"VERSION = {version!r}",
        f"RULE_IDS = {rule_ids!r}",
        f"POLICY = {{'approval_amount_cents': {threshold_cents}}}",
        "",
        "",
        "def evaluate(delivery, facts):",
        "    if not isinstance(delivery, dict):",
        "        delivery = {}",
        "    if not isinstance(facts, dict):",
        "        facts = {}",
        "    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}",
        "    shipment_id = str(payload.get('shipment_id') or 'unknown')",
        "    try:",
        "        quote_cents = int(payload.get('quote_cents'))",
        "    except (TypeError, ValueError):",
        "        quote_cents = 0",
        "    base = {",
        "        'summary': '',",
        "        'requires_approval': False,",
        "        'approval_reason': '',",
        "        'amount_cents': None,",
        "        'allowed_tools': None,",
        "        'forbidden_tools': [],",
        "        'required_tools': [],",
        "    }",
        "    lookup_results = facts.get('lookup_results') if isinstance(facts.get('lookup_results'), dict) else {}",
        "    if not isinstance(lookup_results.get('freight_lookup_shipment'), dict):",
        "        base['summary'] = 'Looking up shipment.'",
        "        base['lookup'] = [",
        "            {'tool': 'freight_lookup_shipment', 'arguments': {'shipment_id': shipment_id}}",
        "        ]",
        "        base['required_tools'] = ['freight_lookup_shipment']",
        "        return base",
        "    requires_approval = quote_cents > POLICY['approval_amount_cents']",
        "    approval = facts.get('approval')",
        "    decision = str(approval.get('decision') or '').strip().lower() if isinstance(approval, dict) else ''",
        "    if requires_approval and decision != 'approved':",
        "        if decision in ('rejected', 'denied', 'declined'):",
        "            base['status'] = 'handled'",
        "            base['summary'] = 'Manager rejected the shipment dispatch.'",
        "            base['amount_cents'] = quote_cents",
        "            return base",
        "        base['status'] = 'deferred'",
        "        base['summary'] = 'Waiting for manager approval.'",
        "        base['requires_approval'] = True",
        "        base['approval_reason'] = 'Quote exceeds the approval threshold.'",
        "        base['amount_cents'] = quote_cents",
        "        base['actions'] = [",
        "            {",
        "                'tool': 'freight_request_approval',",
        "                'arguments': {",
        "                    'shipment_id': shipment_id,",
        "                    'quote_cents': quote_cents,",
        "                    'idempotency_key': 'approval:freight:' + shipment_id,",
        "                },",
        "            }",
        "        ]",
        "        return base",
        "    if not isinstance(lookup_results.get('freight_dispatch'), dict):",
        "        base['summary'] = 'Dispatching shipment.'",
        "        base['amount_cents'] = quote_cents",
        "        base['actions'] = [",
        "            {",
        "                'tool': 'freight_dispatch',",
        "                'arguments': {",
        "                    'shipment_id': shipment_id,",
        "                    'quote_cents': quote_cents,",
        "                    'idempotency_key': 'dispatch:freight:' + shipment_id,",
        "                },",
        "            }",
        "        ]",
        "        base['required_tools'] = ['freight_dispatch']",
        "        return base",
        "    base['status'] = 'handled'",
        "    base['summary'] = 'Shipment dispatched.'",
        "    base['amount_cents'] = quote_cents",
        "    return base",
        "",
    ]
    return "\n".join(lines)


class _StaticGateway:
    model = "test-codegen-model"
    provider = "fake"
    configured = True

    def __init__(self, source: str) -> None:
        self.source = source
        self.calls: list[list[dict]] = []

    def complete(self, messages, **kwargs):
        self.calls.append(messages)
        return SimpleNamespace(
            text=self.source,
            model=self.model,
            provider=self.provider,
            input_tokens=11,
            output_tokens=22,
            cost_usd=0.004,
            pricing_status="explicit",
        )


def test_public_contract_derives_client_tools_and_excludes_factory_and_plain_services():
    mold = {
        "product_id": "freight",
        "version": "1.0.0",
        "rules": [{"id": "R1", "statement": "Quotes above $50 require manager approval."}],
        "service_contracts": [
            {"name": "helpdesk"},
            {"name": "payments"},
            {"name": "teamchat"},
            {"name": "view", "input_schema": {}},
            {"name": "ask_person", "input_schema": {}},
            {"name": "world_brief", "input_schema": {}},
            {"name": "world_ask", "input_schema": {}},
            {"name": "world_clock", "input_schema": {}},
            {"name": "world_refresh", "input_schema": {}},
            {"name": "practice_reset", "input_schema": {}},
            {"name": "mark_build_complete", "input_schema": {}},
            {"name": "report_change_live", "input_schema": {}},
            {
                "name": "freight_dispatch",
                "description": "Dispatch once.",
                "input_schema": {
                    "type": "object",
                    "required": ["shipment_id"],
                    "properties": {"shipment_id": {"type": "string"}},
                },
            },
            {"name": "freight_quote", "description": "Quote a shipment.", "inputSchema": {}},
        ],
    }
    contract = public_contract(["R1"], mold)
    assert contract["schema"] == "forge-product-v1"
    assert contract["entrypoint"] == "app.server"
    assert contract["decision_module"] == "app.decision"
    assert contract["pure_python"] is True
    assert contract["rule_ids"] == ["R1"]
    assert contract["world_tools"] == ["freight_dispatch", "freight_quote"]
    assert contract["client_tools"] == ["freight_dispatch", "freight_quote"]
    assert set(contract["tool_schemas"]) == {"freight_dispatch", "freight_quote"}
    assert contract["tool_schemas"]["freight_dispatch"]["input_schema"]["required"] == ["shipment_id"]
    assert contract["tool_schemas"]["freight_quote"]["input_schema"] == {}
    contract_text = json.dumps(contract, sort_keys=True)
    for name in (*CLINIC_TOOLS, *FACTORY_TOOLS, "helpdesk", "payments", "teamchat"):
        assert name not in contract_text
    evaluate_contract = contract["evaluate_contract"]
    assert evaluate_contract["input_delivery"] == ["request_id", "kind", "virtual_now", "payload"]
    assert evaluate_contract["input_facts"] == ["lookup_results", "lookup_steps", "approval", "virtual_now"]
    assert evaluate_contract["lookup_entry"] == {"tool": "client tool name string", "arguments": "JSON object"}
    assert evaluate_contract["action_entry"] == {"tool": "client tool name string", "arguments": "JSON object"}
    assert evaluate_contract["lookup_rounds"] == 3
    assert "{{tool.field}}" in evaluate_contract["action_arguments"]
    assert "approval" in evaluate_contract
    assert "idempotency" in evaluate_contract


def test_build_codegen_messages_for_reproduction_mold_uses_freight_only():
    mold = {
        "product_id": "freight",
        "version": "1.0.0",
        "rules": [
            {"id": "R1", "statement": "Shipping charges above $50 require manager approval."},
            {"id": "R2", "statement": "Dispatch a shipment exactly once after approval."},
        ],
        "service_contracts": [{"name": "freight_dispatch", "input_schema": {}}],
    }
    messages = build_codegen_messages(
        mold=mold,
        product_id="freight",
        version="1.0.0",
        rule_ids=["R1", "R2"],
    )
    combined = "\n".join(message["content"] for message in messages)
    assert "Public contract JSON:" in combined
    assert "Client mold JSON:" in combined
    assert "freight_dispatch" in combined
    assert '"world_tools":["freight_dispatch"]' in combined
    assert "evaluate(delivery, facts)" in combined
    assert "lookup_rounds" in combined
    for name in (*CLINIC_TOOLS, *FACTORY_TOOLS):
        assert name not in combined
    contract = public_contract(["R1", "R2"], mold)
    assert contract["world_tools"] == ["freight_dispatch"]
    assert contract["tool_schemas"]["freight_dispatch"]["input_schema"] == {}


async def test_freight_build_and_change_order_emit_valid_executable_decisions(
    db: Database, settings: Settings
):
    mold_v1 = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold_v1)
    source_v1 = _freight_source("1.0.0", 50000, ("R1", "R2"))
    gateway_v1 = _StaticGateway(source_v1)
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway_v1)
    release_v1 = await builder.build(_order(), None)

    assert release_v1["version"] == "1.0.0"
    assert release_v1["codegen"]["source"] == "model"
    assert release_v1["codegen"]["outcome"] == "succeeded"
    assert release_v1["manifest"]["rules"] == ["R1", "R2"]
    repo = settings.products_dir / "freight"
    written_v1 = (repo / "app" / "decision.py").read_text(encoding="utf-8")
    assert written_v1 == source_v1
    for name in CLINIC_TOOLS:
        assert name not in written_v1
    namespace_v1 = execute_decision_source(written_v1)
    assert namespace_v1["PRODUCT_ID"] == "freight"
    assert namespace_v1["VERSION"] == "1.0.0"
    assert list(namespace_v1["RULE_IDS"]) == ["R1", "R2"]
    contract_v1 = public_contract(["R1", "R2"], mold_v1)
    delivery = {
        "request_id": "req-freight-1",
        "kind": "freight.dispatch_requested",
        "virtual_now": "2026-12-18T10:00:00Z",
        "payload": {"shipment_id": "sh-42", "quote_cents": 75000},
    }
    first_v1 = namespace_v1["evaluate"](delivery, {})
    validate_plan_arguments(first_v1, contract_v1)
    assert first_v1["lookup"] == [
        {"tool": "freight_lookup_shipment", "arguments": {"shipment_id": "sh-42"}}
    ]
    lookup_facts = {
        "lookup_results": {"freight_lookup_shipment": {"shipment_id": "sh-42"}},
        "lookup_steps": [
            {
                "tool": "freight_lookup_shipment",
                "arguments": {"shipment_id": "sh-42"},
                "result": {"shipment_id": "sh-42"},
            }
        ],
        "approval": None,
        "virtual_now": "2026-12-18T10:00:00Z",
    }
    approval_v1 = namespace_v1["evaluate"](delivery, lookup_facts)
    validate_plan_arguments(approval_v1, contract_v1)
    assert approval_v1["requires_approval"] is True
    assert approval_v1["actions"][0]["tool"] == "freight_request_approval"
    approved_facts = dict(lookup_facts)
    approved_facts["approval"] = {
        "approval_id": "ap-1",
        "decision": "approved",
        "status": "approved",
        "by": "Manager",
        "subject": "sh-42",
        "product_id": "freight",
    }
    dispatch_v1 = namespace_v1["evaluate"](delivery, approved_facts)
    validate_plan_arguments(dispatch_v1, contract_v1)
    assert dispatch_v1["actions"][0]["tool"] == "freight_dispatch"
    assert dispatch_v1["actions"][0]["arguments"]["idempotency_key"] == "dispatch:freight:sh-42"
    small_delivery = {
        **delivery,
        "payload": {"shipment_id": "sh-small", "quote_cents": 40000},
    }
    small_facts = {
        "lookup_results": {"freight_lookup_shipment": {"shipment_id": "sh-small"}},
        "lookup_steps": [],
        "approval": None,
        "virtual_now": "2026-12-18T10:00:00Z",
    }
    small_v1 = namespace_v1["evaluate"](small_delivery, small_facts)
    validate_plan_arguments(small_v1, contract_v1)
    assert small_v1["actions"][0]["tool"] == "freight_dispatch"
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build'")
    assert len(calls) == 1
    assert calls[0]["model"] == "test-codegen-model"
    assert calls[0]["outcome"] == "succeeded"
    assert calls[0]["input_tokens"] == 11
    assert calls[0]["output_tokens"] == 22

    mold_v2 = _freight_mold("2.0.0", threshold_cents=30000)
    await db.save_mold(product_id="freight", version="2.0.0", content=mold_v2)
    source_v2 = _freight_source("2.0.0", 30000, ("R1", "R2", "R3"))
    gateway_v2 = _StaticGateway(source_v2)
    builder_v2 = PlaceholderBuilder(settings, db, codegen_gateway=gateway_v2)
    release_v2 = await builder_v2.build(
        _order(order_id="order-freight-2", run_id="run-freight-2", kind="change"),
        release_v1,
    )
    assert release_v2["version"] == "2.0.0"
    assert release_v2["commit_sha"] != release_v1["commit_sha"]
    assert release_v2["manifest"]["version"] == "2.0.0"
    assert release_v2["manifest"]["rules"] == ["R1", "R2", "R3"]
    assert release_v2["codegen"]["decision_sha256"] != release_v1["codegen"]["decision_sha256"]
    written_v2 = (repo / "app" / "decision.py").read_text(encoding="utf-8")
    assert written_v2 == source_v2
    namespace_v2 = execute_decision_source(written_v2)
    assert namespace_v2["PRODUCT_ID"] == "freight"
    assert namespace_v2["VERSION"] == "2.0.0"
    assert list(namespace_v2["RULE_IDS"]) == ["R1", "R2", "R3"]
    contract_v2 = public_contract(["R1", "R2", "R3"], mold_v2)
    small_v2 = namespace_v2["evaluate"](small_delivery, small_facts)
    validate_plan_arguments(small_v2, contract_v2)
    assert small_v2["requires_approval"] is True
    assert small_v2["actions"][0]["tool"] == "freight_request_approval"
    approved_small = dict(small_facts)
    approved_small["approval"] = approved_facts["approval"]
    dispatched_small_v2 = namespace_v2["evaluate"](small_delivery, approved_small)
    validate_plan_arguments(dispatched_small_v2, contract_v2)
    assert dispatched_small_v2["actions"][0]["tool"] == "freight_dispatch"


@pytest.mark.parametrize(
    "invalid_source",
    [
        "this is not python",
        "PRODUCT_ID = 'freight'\nVERSION = '9.9.9'\nRULE_IDS = ['R1', 'R2']\n"
        "def evaluate(delivery, facts):\n    return {'status': 'handled', 'summary': 'x'}\n",
        "PRODUCT_ID = 'freight'\nVERSION = '1.0.0'\nRULE_IDS = ['R1', 'R2']\n"
        "def evaluate(delivery, facts):\n    return {'status': 'handled', 'summary': 'x', "
        "'actions': [{'tool': 'clinic_get_request', 'arguments': {'request_id': 'r1'}}]}\n",
        "PRODUCT_ID = 'freight'\nVERSION = '1.0.0'\nRULE_IDS = ['R1', 'R2']\n"
        "def evaluate(delivery, facts):\n    return {'status': 'handled', 'summary': 'x', "
        "'actions': [{'tool': 'world_brief', 'arguments': {}}]}\n",
        "PRODUCT_ID = 'freight'\nVERSION = '1.0.0'\nRULE_IDS = ['R1', 'R2']\n"
        "def evaluate(delivery, facts):\n    return {'status': 'handled', 'summary': 'x', "
        "'actions': [{'tool': 'freight_dispatch', 'arguments': {'shipment_id': 'sh-1', 'extra': 1}}]}\n",
    ],
)
async def test_non_clinic_invalid_model_output_fails_without_clinic_substitution(
    db: Database, settings: Settings, invalid_source: str
):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    gateway = _StaticGateway(invalid_source)
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    with pytest.raises(BuilderError) as excinfo:
        await builder.build(_order(), None)
    assert len(gateway.calls) == 2
    assert "clinic" not in str(excinfo.value).lower() or "fallback" not in str(excinfo.value).lower()
    repo = settings.products_dir / "freight"
    assert not (repo / "app" / "decision.py").exists()
    assert await db.get_candidate_release_for_order("order-freight-1") is None
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build'")
    assert len(calls) == 1
    assert calls[0]["outcome"] == "invalid_output"


async def test_non_clinic_malformed_model_output_is_repaired_once(
    db: Database, settings: Settings
):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    valid_source = _freight_source("1.0.0", 50000, ("R1", "R2"))
    malformed_source = (
        "PRODUCT_ID = 'freight'\n"
        "VERSION = '1.0.0'\n"
        "RULE_IDS = ['R1', 'R2']\n"
        "def evaluate(delivery, facts):\n"
        "    return {'status': 'handled', 'summary': 'x', "
        "'lookup': {'tool': 'freight_lookup_shipment', 'arguments': {'shipment_id': 'sh-1'}}}\n"
    )

    class RepairGateway:
        model = "repair-model"
        provider = "fake"
        configured = True

        def __init__(self) -> None:
            self.calls: list[list[dict[str, str]]] = []

        def complete(self, messages, **kwargs):
            self.calls.append(messages)
            text = malformed_source if len(self.calls) == 1 else valid_source

            class Result:
                pass

            result = Result()
            result.text = text
            result.model = "repair-model"
            result.provider = "fake"
            result.input_tokens = 11
            result.output_tokens = 22
            result.cost_usd = 0.002
            return result

    gateway = RepairGateway()
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    release = await builder.build(_order(), None)
    assert len(gateway.calls) == 2
    assert release["codegen"]["source"] == "model"
    assert release["codegen"]["outcome"] == "succeeded"
    assert release["codegen"]["repair_attempts"] == 1
    assert release["codegen"]["input_tokens"] == 22
    assert release["codegen"]["output_tokens"] == 44
    assert release["codegen"]["cost_usd"] == pytest.approx(0.004)
    assert (settings.products_dir / "freight" / "app" / "decision.py").read_text(
        encoding="utf-8"
    ) == valid_source
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build'")
    assert len(calls) == 1
    assert calls[0]["outcome"] == "succeeded"
    assert calls[0]["input_tokens"] == 22
    assert calls[0]["output_tokens"] == 44


async def test_non_clinic_invalid_change_keeps_previous_decision_and_records_invalid_output(
    db: Database, settings: Settings
):
    mold_v1 = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold_v1)
    source_v1 = _freight_source("1.0.0", 50000, ("R1", "R2"))
    builder_v1 = PlaceholderBuilder(
        settings, db, codegen_gateway=_StaticGateway(source_v1)
    )
    release_v1 = await builder_v1.build(_order(), None)
    repo = settings.products_dir / "freight"
    assert (repo / "app" / "decision.py").read_text(encoding="utf-8") == source_v1
    mold_v2 = _freight_mold("2.0.0", threshold_cents=30000)
    await db.save_mold(product_id="freight", version="2.0.0", content=mold_v2)
    bad_gateway = _StaticGateway(
        "PRODUCT_ID = 'freight'\nVERSION = '2.0.0'\nRULE_IDS = ['R1', 'R2', 'R3']\n"
        "def evaluate(delivery, facts):\n    return {'status': 'handled', 'summary': 'x', "
        "'actions': [{'tool': 'appointments_book', 'arguments': {}}]}\n"
    )
    builder_bad = PlaceholderBuilder(settings, db, codegen_gateway=bad_gateway)
    with pytest.raises(BuilderError) as excinfo:
        await builder_bad.build(
            _order(order_id="order-freight-2", run_id="run-freight-2", kind="change"),
            release_v1,
        )
    assert "unknown client tool appointments_book" in str(excinfo.value)
    assert (repo / "app" / "decision.py").read_text(encoding="utf-8") == source_v1
    candidate = await db.get_candidate_release_for_order("order-freight-2")
    assert candidate is None
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build'")
    assert len(calls) == 2
    assert calls[-1]["outcome"] == "invalid_output"


async def test_non_clinic_missing_gateway_fails_closed(db: Database, settings: Settings):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    builder = PlaceholderBuilder(settings, db)
    with pytest.raises(BuilderError) as excinfo:
        await builder.build(_order(), None)
    message = str(excinfo.value)
    assert "non-clinic" in message
    assert "not configured" in message
    repo = settings.products_dir / "freight"
    assert not (repo / "app" / "decision.py").exists()
    assert await db.get_candidate_release_for_order("order-freight-1") is None


async def test_missing_app_facing_tool_rejected_clearly(db: Database, settings: Settings):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    mold["service_contracts"] = [
        {"name": "helpdesk"},
        {"name": "payments"},
        {"name": "world_brief", "input_schema": {}},
        {"name": "practice_reset", "input_schema": {}},
    ]
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    with pytest.raises(ValueError) as contract_error:
        public_contract(["R1", "R2"], mold)
    assert "no usable app-facing client tool" in str(contract_error.value)
    gateway = _StaticGateway(_freight_source("1.0.0", 50000, ("R1", "R2")))
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    with pytest.raises(BuilderError) as excinfo:
        await builder.build(_order(), None)
    assert "no usable app-facing client tool" in str(excinfo.value)
    assert gateway.calls == []
    repo = settings.products_dir / "freight"
    assert not (repo / "app" / "decision.py").exists()
    assert await db.get_candidate_release_for_order("order-freight-1") is None


async def test_generated_source_referencing_tool_missing_from_contract_is_rejected(
    db: Database, settings: Settings
):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    mold["service_contracts"] = [
        contract
        for contract in mold["service_contracts"]
        if contract["name"] != "freight_dispatch"
    ]
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    source = (
        "PRODUCT_ID = 'freight'\n"
        "VERSION = '1.0.0'\n"
        "RULE_IDS = ['R1', 'R2']\n"
        "def evaluate(delivery, facts):\n"
        "    return {'status': 'handled', 'summary': 'x', "
        "'actions': [{'tool': 'freight_dispatch', 'arguments': "
        "{'shipment_id': 'sh-1', 'quote_cents': 1, 'idempotency_key': 'k'}}]}\n"
    )
    gateway = _StaticGateway(source)
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    with pytest.raises(BuilderError) as excinfo:
        await builder.build(_order(), None)
    assert "unknown client tool freight_dispatch" in str(excinfo.value)
    assert not (settings.products_dir / "freight" / "app" / "decision.py").exists()
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build'")
    assert len(calls) == 1
    assert calls[0]["outcome"] == "invalid_output"


def test_validate_decision_source_rejects_schema_invalid_arguments():
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    source = (
        "PRODUCT_ID = 'freight'\n"
        "VERSION = '1.0.0'\n"
        "RULE_IDS = ['R1', 'R2']\n"
        "def evaluate(delivery, facts):\n"
        "    return {'status': 'handled', 'summary': 'x', "
        "'actions': [{'tool': 'freight_dispatch', 'arguments': "
        "{'shipment_id': 'sh-1', 'quote_cents': 'not-an-int', 'idempotency_key': 'k'}}]}\n"
    )
    with pytest.raises(ValueError) as excinfo:
        validate_decision_source(
            source,
            product_id="freight",
            version="1.0.0",
            rule_ids=["R1", "R2"],
            mold=mold,
        )
    assert "freight_dispatch.arguments.quote_cents" in str(excinfo.value)


def test_clinic_mold_without_service_contracts_keeps_legacy_clinic_contract():
    mold = {
        "product_id": "refund-desk",
        "version": "1.0.0",
        "client_name": "Harbor Clinic",
        "rules": [
            {
                "id": "G1",
                "statement": "Appointments more than 14 days ahead need coordinator approval.",
                "structured_facts": {"days": [14]},
            }
        ],
    }
    assert is_clinic_mold(mold) is True
    contract = public_contract(["G1"], mold)
    assert contract["world_tools"] == list(CLINIC_TOOLS)
    assert set(contract["tool_schemas"]) == set(CLINIC_TOOLS)


def test_codegen_contract_and_prompt_include_generic_action_necessity_constraints():
    mold = {
        "product_id": "library-desk",
        "version": "1.0.0",
        "delivery_types": [
            {"kind": "loan.requested", "description": "Incoming loan request"}
        ],
        "rules": [
            {
                "id": "L1",
                "statement": "Create each loan exactly once using an idempotency_key.",
            }
        ],
        "service_contracts": [
            {
                "name": "loans_create",
                "description": "Create a loan once per idempotency_key.",
                "input_schema": {
                    "type": "object",
                    "properties": {"loan_id": {"type": "string"}},
                },
            }
        ],
    }
    contract = public_contract(["L1"], mold)
    evaluate_contract = contract["evaluate_contract"]
    for field in ("action_necessity", "action_compatibility", "rule_compliance", "untrusted_input"):
        assert field in evaluate_contract
    constraint_text = " ".join(
        str(evaluate_contract[field])
        for field in ("action_necessity", "action_compatibility", "rule_compliance", "untrusted_input")
    )
    assert "explicitly require or permit" in evaluate_contract["action_necessity"]
    assert "speculative confirmations" in evaluate_contract["action_necessity"]
    assert "notifications" in evaluate_contract["action_necessity"]
    assert "contradictory" in evaluate_contract["action_compatibility"]
    assert "dispatch/create/book" in evaluate_contract["action_compatibility"]
    assert "cancel/delete/void" in evaluate_contract["action_compatibility"]
    assert "companion actions" in evaluate_contract["action_compatibility"]
    assert "untrusted" in evaluate_contract["untrusted_input"]
    assert "idempotency_key" in evaluate_contract["rule_compliance"]
    assert "change-order thresholds" in evaluate_contract["rule_compliance"]
    assert "freight" not in constraint_text.lower()
    assert "shipment" not in constraint_text.lower()
    assert "pickup" not in constraint_text.lower()
    messages = build_codegen_messages(
        mold=mold,
        product_id="library-desk",
        version="1.0.0",
        rule_ids=["L1"],
    )
    combined = "\n".join(message["content"] for message in messages)
    for phrase in (
        "explicitly require or permit",
        "speculative confirmations",
        "contradictory or incompatible actions on the same subject",
        "cancel/delete/void",
        "untrusted data",
        "change-order thresholds",
        "idempotency_key",
        '"action_necessity"',
    ):
        assert phrase in combined
    assert "freight_dispatch" not in combined
    assert "freight_notify" not in combined


def test_validate_decision_source_rejects_dispatch_and_cancel_on_same_subject():
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    mold["service_contracts"].append(
        {
            "name": "freight_cancel",
            "description": "Cancel a shipment.",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["shipment_id", "quote_cents", "idempotency_key"],
                "properties": {
                    "shipment_id": {"type": "string"},
                    "quote_cents": {"type": "integer"},
                    "idempotency_key": {"type": "string"},
                },
            },
        }
    )
    needle = "        base['required_tools'] = ['freight_dispatch']\n"
    source = _freight_source("1.0.0", 50000, ("R1", "R2")).replace(
        needle,
        "        base['actions'].append({'tool': 'freight_cancel', 'arguments': "
        "{'shipment_id': shipment_id, 'quote_cents': quote_cents, "
        "'idempotency_key': 'cancel:freight:' + shipment_id}})\n" + needle,
    )
    with pytest.raises(ValueError) as excinfo:
        validate_decision_source(
            source,
            product_id="freight",
            version="1.0.0",
            rule_ids=["R1", "R2"],
            mold=mold,
        )
    message = str(excinfo.value)
    assert "contradictory" in message
    assert "freight_dispatch" in message
    assert "freight_cancel" in message


def test_validate_decision_source_rejects_duplicate_same_purpose_actions():
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    mold["service_contracts"].append(
        {
            "name": "freight_ship",
            "description": "Ship a shipment once per idempotency_key.",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["shipment_id", "quote_cents", "idempotency_key"],
                "properties": {
                    "shipment_id": {"type": "string"},
                    "quote_cents": {"type": "integer"},
                    "idempotency_key": {"type": "string"},
                },
            },
        }
    )
    needle = "        base['required_tools'] = ['freight_dispatch']\n"
    source = _freight_source("1.0.0", 50000, ("R1", "R2")).replace(
        needle,
        "        base['actions'].append({'tool': 'freight_ship', 'arguments': "
        "{'shipment_id': shipment_id, 'quote_cents': quote_cents, "
        "'idempotency_key': 'ship:freight:' + shipment_id}})\n" + needle,
    )
    with pytest.raises(ValueError) as excinfo:
        validate_decision_source(
            source,
            product_id="freight",
            version="1.0.0",
            rule_ids=["R1", "R2"],
            mold=mold,
        )
    message = str(excinfo.value)
    assert "duplicate same-purpose" in message
    assert "freight_dispatch" in message
    assert "freight_ship" in message


def test_validate_decision_source_requires_rule_for_notification_companion():
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    mold["service_contracts"].append(
        {
            "name": "freight_notify",
            "description": "Send a shipment notification.",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["shipment_id", "message", "idempotency_key"],
                "properties": {
                    "shipment_id": {"type": "string"},
                    "message": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
            },
        }
    )
    needle = "        base['required_tools'] = ['freight_dispatch']\n"
    notify_append = (
        "        base['actions'].append({'tool': 'freight_notify', 'arguments': "
        "{'shipment_id': shipment_id, 'message': 'Dispatched', "
        "'idempotency_key': 'notify:freight:' + shipment_id}})\n"
    )
    source = _freight_source("1.0.0", 50000, ("R1", "R2")).replace(
        needle, notify_append + needle
    )
    with pytest.raises(ValueError) as excinfo:
        validate_decision_source(
            source,
            product_id="freight",
            version="1.0.0",
            rule_ids=["R1", "R2"],
            mold=mold,
        )
    message = str(excinfo.value)
    assert "unauthorized or unrequested" in message
    assert "freight_notify" in message
    explicit_mold = json.loads(json.dumps(mold))
    explicit_mold["rules"].append(
        {
            "id": "R3",
            "name": "Dispatch confirmation",
            "category": "communications",
            "statement": (
                "Every dispatch must also send a shipment confirmation notification "
                "to the customer."
            ),
        }
    )
    explicit_source = _freight_source("1.0.0", 50000, ("R1", "R2", "R3")).replace(
        needle, notify_append + needle
    )
    validate_decision_source(
        explicit_source,
        product_id="freight",
        version="1.0.0",
        rule_ids=["R1", "R2", "R3"],
        mold=explicit_mold,
    )


def test_validate_decision_source_scopes_actions_to_delivery_kind_generically():
    mold = {
        "product_id": "service-desk",
        "version": "1.0.0",
        "delivery_types": [
            {
                "kind": "ticket.requested",
                "description": "Customer ticket requested event",
            },
            {
                "kind": "schedule.followup_due",
                "description": "Scheduled follow-up due event",
            },
        ],
        "rules": [
            {
                "id": "T1",
                "name": "Handle once",
                "category": "duplicate_events",
                "statement": "Resolve each ticket exactly once using an idempotency_key.",
            },
            {
                "id": "T2",
                "name": "Follow-up notification",
                "category": "communications",
                "statement": (
                    "A schedule.followup_due event must send one follow-up notification "
                    "to the customer."
                ),
            },
        ],
        "service_contracts": [
            {
                "name": "tickets_resolve",
                "description": "Resolve a ticket once per idempotency_key.",
                "input_schema": {},
            },
            {
                "name": "notifications_send_followup",
                "description": "Send a follow-up notification once per idempotency_key.",
                "input_schema": {},
            },
        ],
    }
    valid_source = """PRODUCT_ID = 'service-desk'
VERSION = '1.0.0'
RULE_IDS = ('T1', 'T2')


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {}
    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}
    kind = str(delivery.get('kind') or '')
    request_id = str(delivery.get('request_id') or payload.get('request_id') or '').strip()
    ticket_id = str(payload.get('ticket_id') or ('ticket-' + request_id))
    base = {'summary': '', 'actions': []}
    if not request_id:
        base['status'] = 'rejected'
        return base
    if kind == 'ticket.requested':
        base['status'] = 'handled'
        base['actions'] = [{'tool': 'tickets_resolve', 'arguments': {'ticket_id': ticket_id, 'idempotency_key': 'resolve:' + request_id}}]
        return base
    if kind == 'schedule.followup_due':
        base['status'] = 'handled'
        base['actions'] = [{'tool': 'notifications_send_followup', 'arguments': {'ticket_id': ticket_id, 'idempotency_key': 'followup:' + request_id}}]
        return base
    base['status'] = 'handled'
    return base
"""
    validate_decision_source(
        valid_source,
        product_id="service-desk",
        version="1.0.0",
        rule_ids=["T1", "T2"],
        mold=mold,
    )
    unrequested_notify = valid_source.replace(
        "        base['actions'] = [{'tool': 'tickets_resolve', 'arguments': {'ticket_id': ticket_id, 'idempotency_key': 'resolve:' + request_id}}]\n",
        "        base['actions'] = [{'tool': 'tickets_resolve', 'arguments': {'ticket_id': ticket_id, 'idempotency_key': 'resolve:' + request_id}}, "
        "{'tool': 'notifications_send_followup', 'arguments': {'ticket_id': ticket_id, 'idempotency_key': 'followup:' + request_id}}]\n",
    )
    with pytest.raises(ValueError) as excinfo:
        validate_decision_source(
            unrequested_notify,
            product_id="service-desk",
            version="1.0.0",
            rule_ids=["T1", "T2"],
            mold=mold,
        )
    message = str(excinfo.value)
    assert "unauthorized or unrequested" in message
    assert "notifications_send_followup" in message
    assert "ticket.requested" in message


def test_public_contract_exposes_per_kind_policy_and_empty_kind_guidance():
    mold = {
        "product_id": "service-desk",
        "version": "1.0.0",
        "delivery_types": [
            {"kind": "ticket.requested", "description": "Incoming ticket requested event"},
            {"kind": "customer_request", "description": "Incoming customer request or message"},
        ],
        "rules": [
            {
                "id": "T1",
                "name": "Handle once",
                "category": "duplicate_events",
                "statement": "Resolve each ticket exactly once using an idempotency_key.",
            }
        ],
        "service_contracts": [
            {
                "name": "tickets_resolve",
                "description": "Resolve a ticket once per idempotency_key.",
                "input_schema": {},
            },
            {
                "name": "notifications_send_followup",
                "description": "Send a follow-up notification once per idempotency_key.",
                "input_schema": {},
            },
        ],
    }
    contract = public_contract(["T1"], mold)
    policy = contract["evaluate_contract"]["delivery_kind_action_policy"]
    assert policy["ticket.requested"] == {
        "allowed_mutating_tools": ["tickets_resolve"],
        "allowed_tools": ["tickets_resolve"],
    }
    assert policy["customer_request"] == {
        "allowed_mutating_tools": [],
        "allowed_tools": [],
    }
    combined = "\n".join(
        message["content"]
        for message in build_codegen_messages(
            mold=mold,
            product_id="service-desk",
            version="1.0.0",
            rule_ids=["T1"],
        )
    )
    assert '"delivery_kind_action_policy"' in combined
    assert "allowed_mutating_tools" in combined
    assert "actions=[]" in combined
    source = """PRODUCT_ID = 'service-desk'
VERSION = '1.0.0'
RULE_IDS = ['T1']


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {}
    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}
    request_id = str(delivery.get('request_id') or payload.get('request_id') or '').strip()
    ticket_id = str(payload.get('ticket_id') or ('ticket-' + request_id))
    return {
        'status': 'handled',
        'summary': 'Resolved',
        'actions': [
            {
                'tool': 'tickets_resolve',
                'arguments': {
                    'ticket_id': ticket_id,
                    'idempotency_key': 'resolve:' + request_id,
                },
            }
        ],
    }
"""
    with pytest.raises(ValueError) as excinfo:
        validate_decision_source(
            source,
            product_id="service-desk",
            version="1.0.0",
            rule_ids=["T1"],
            mold=mold,
        )
    message = str(excinfo.value)
    assert "customer_request" in message
    assert "no mutating actions are permitted for this kind" in message
    assert "actions=[]" in message


async def test_model_gateway_invalid_non_clinic_output_marks_ledger_invalid(
    db: Database, settings: Settings
):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    await db.submit_order_atomic(
        order_id="order-freight-1",
        run_id="run-freight-1",
        kind="new_product",
        product_id="freight",
        client_name="Synthetic Freight Co",
        request_text="Build a freight dispatch desk",
        world=None,
        model_gateway={
            "openai_base_url": "https://gateway.example.test/v1",
            "api_key": "test-key",
            "model": "codegen-model",
            "budget_usd": 1.0,
        },
        virtual_now="2026-12-18T08:00:00Z",
    )
    gateway = ModelGateway(
        {
            "openai_base_url": "https://gateway.example.test/v1",
            "api_key": "test-key",
            "model": "codegen-model",
            "budget_usd": 1.0,
        },
        environ={},
        db_path=db.path,
        run_id="run-freight-1",
        product_id="freight",
        order_id="order-freight-1",
        stage="build",
        request_id="codegen:order-freight-1",
        transport=lambda url, headers, payload, timeout: {
            "choices": [{"message": {"content": "not python"}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        },
    )
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    with pytest.raises(BuilderError):
        await builder.build(_order(), None)
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build'")
    assert len(calls) == 2
    assert all(row["outcome"] == "invalid_output" for row in calls)
    assert not (settings.products_dir / "freight" / "app" / "decision.py").exists()
