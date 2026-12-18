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


class _SequencedTransport:
    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.requests: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.requests.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": payload,
                "timeout": timeout,
            }
        )
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


class _ErrorResponse:
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self._message = message
        self.text = ""

    def json(self):
        return {"error": {"message": self._message}}


def _ledger_gateway(
    db: Database,
    transport,
    *,
    environ: dict | None = None,
    timeout_seconds: float = 120.0,
):
    return ModelGateway(
        {
            "openai_base_url": "https://gateway.example.test/v1",
            "api_key": "test-key",
            "model": "codegen-model",
            "budget_usd": 5.0,
        },
        environ={} if environ is None else environ,
        timeout_seconds=timeout_seconds,
        db_path=db.path,
        run_id="run-freight-1",
        product_id="freight",
        order_id="order-freight-1",
        stage="build",
        request_id="codegen:order-freight-1",
        transport=transport,
    )


def _prompt_json(system_text: str) -> tuple[dict, dict]:
    contract_part, mold_part = system_text.split("Public contract JSON:\n", 1)[1].split(
        "\nClient mold JSON:\n", 1
    )
    return json.loads(contract_part), json.loads(mold_part)


def _complete_payload(
    text: str,
    *,
    finish_reason: str | None = "stop",
    stop_reason: str | None = None,
    prompt_tokens: int = 100,
    completion_tokens: int = 200,
    cost_usd: float = 0.01,
) -> dict:
    choice = {"message": {"role": "assistant", "content": text}}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    payload = {
        "choices": [choice],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
        "cost_usd": cost_usd,
    }
    if stop_reason is not None:
        payload["stop_reason"] = stop_reason
    return payload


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
    assert evaluate_contract["lookup_rounds"] == 5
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


def test_build_codegen_messages_deduplicates_uncertainties_and_schemas():
    shared_default = {
        "id": "D-shared",
        "key": "D-shared",
        "category": "approvals",
        "decision": "Keep a single shared default decision statement.",
        "rationale": "Preserve provenance for the shared default.",
        "source": {"type": "harness_default"},
    }
    tool_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["ticket_id"],
        "properties": {
            "ticket_id": {"type": "string", "minLength": 1},
            "reason": {"type": "string", "maxLength": 200},
        },
    }
    mold = {
        "product_id": "service-desk",
        "version": "1.0.0",
        "rules": [
            {
                "id": "T1",
                "statement": "Merge duplicate tickets only after verifying the order.",
                "source": {"conversation_id": 12, "event": "world_brief"},
            }
        ],
        "rule_precedence": [
            {
                "statement": "Safety escalation overrides ordinary merge handling.",
                "source": {"conversation_id": 13},
            }
        ],
        "defaults_and_assumptions": [shared_default],
        "outstanding_uncertainties": [json.loads(json.dumps(shared_default))],
        "service_contracts": [
            {"name": "helpdesk", "description": "Helpdesk service without a schema."},
            {
                "name": "helpdesk_merge",
                "description": "Merge a duplicate ticket.",
                "input_schema": json.loads(json.dumps(tool_schema)),
                "source": {"conversation_id": 14, "event": "world_tools"},
            },
        ],
    }
    messages = build_codegen_messages(
        mold=mold,
        product_id="service-desk",
        version="1.0.0",
        rule_ids=["T1"],
        max_output_tokens=16384,
    )
    system = messages[0]["content"]
    prompt_contract, prompt_mold = _prompt_json(system)
    assert "outstanding_uncertainties" not in prompt_mold
    assert prompt_mold["defaults_and_assumptions"] == [shared_default]
    assert prompt_mold["rule_precedence"] == mold["rule_precedence"]
    assert prompt_mold["rules"] == mold["rules"]
    assert system.count("Keep a single shared default decision statement.") == 1
    assert prompt_contract["tool_schemas"]["helpdesk_merge"]["input_schema"] == tool_schema
    merge_entry = next(
        entry for entry in prompt_mold["service_contracts"] if entry["name"] == "helpdesk_merge"
    )
    assert "input_schema" not in merge_entry
    assert merge_entry["input_schema_ref"] == "public_contract.tool_schemas.helpdesk_merge.input_schema"
    assert merge_entry["source"] == {"conversation_id": 14, "event": "world_tools"}
    plain_entry = next(
        entry for entry in prompt_mold["service_contracts"] if entry["name"] == "helpdesk"
    )
    assert plain_entry == {"name": "helpdesk", "description": "Helpdesk service without a schema."}
    assert "shared deterministic helper" in system
    assert "bounded handler" in system
    assert "16384 output token limit" in system


def test_build_codegen_messages_keeps_only_distinct_uncertainties():
    shared_default = {"id": "D-1", "decision": "Shared default decision."}
    distinct = {"id": "D-2", "decision": "Distinct outstanding question."}
    mold = {
        "product_id": "service-desk",
        "version": "1.0.0",
        "rules": [{"id": "T1", "statement": "Resolve tickets."}],
        "defaults_and_assumptions": [shared_default],
        "outstanding_uncertainties": [
            json.loads(json.dumps(shared_default)),
            distinct,
            json.loads(json.dumps(distinct)),
        ],
        "service_contracts": [{"name": "tickets_resolve", "input_schema": {}}],
    }
    messages = build_codegen_messages(
        mold=mold,
        product_id="service-desk",
        version="1.0.0",
        rule_ids=["T1"],
    )
    _contract, prompt_mold = _prompt_json(messages[0]["content"])
    assert prompt_mold["defaults_and_assumptions"] == [shared_default]
    assert prompt_mold["outstanding_uncertainties"] == [distinct]


def test_build_codegen_repair_messages_drops_cut_off_module_on_truncation():
    from harness.builders.product_codegen import build_codegen_repair_messages

    base = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "user task"},
    ]
    cutoff = "CUT_OFF_MODULE_SENTINEL = 'do not resend'"
    truncated = build_codegen_repair_messages(
        base,
        previous_text=cutoff,
        error="truncated model output: finish_reason=length output_tokens=16384",
        truncated=True,
        max_output_tokens=16384,
    )
    assert all(message.get("role") != "assistant" for message in truncated)
    assert all(cutoff not in message["content"] for message in truncated)
    assert "truncated" in truncated[-1]["content"]
    assert "shared deterministic helper" in truncated[-1]["content"]
    assert "bounded handler" in truncated[-1]["content"]
    assert "16384 output tokens" in truncated[-1]["content"]
    complete_invalid = build_codegen_repair_messages(
        base,
        previous_text=cutoff,
        error="syntax error near line 3",
        truncated=False,
        max_output_tokens=16384,
    )
    assert any(
        message.get("role") == "assistant" and message.get("content") == cutoff
        for message in complete_invalid
    )
    assert "syntax error near line 3" in complete_invalid[-1]["content"]
    assert "shared deterministic helper" in complete_invalid[-1]["content"]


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
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build' ORDER BY id")
    assert len(calls) == 2
    assert all(row["outcome"] == "invalid_output" for row in calls)
    assert calls[0]["attempt_id"] != calls[1]["attempt_id"]
    assert {row["attempt_id"] for row in calls} == {
        "codegen:order-freight-1:attempt-1",
        "codegen:order-freight-1:attempt-2",
    }
    assert all(row["requested_max_tokens"] == 16384 for row in calls)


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
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build' ORDER BY id")
    assert len(calls) == 2
    assert [row["outcome"] for row in calls] == ["invalid_output", "succeeded"]
    assert calls[0]["attempt_id"] != calls[1]["attempt_id"]
    assert calls[0]["input_tokens"] == 11
    assert calls[0]["output_tokens"] == 22
    assert calls[1]["input_tokens"] == 11
    assert calls[1]["output_tokens"] == 22
    assert [attempt["outcome"] for attempt in release["codegen"]["attempts"]] == [
        "invalid_output",
        "succeeded",
    ]
    assert release["codegen"]["finish_reason"] is None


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
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build' ORDER BY id")
    assert len(calls) == 3
    assert calls[0]["outcome"] == "succeeded"
    assert [row["outcome"] for row in calls[1:]] == ["invalid_output", "invalid_output"]
    assert calls[-1]["attempt_id"] != calls[-2]["attempt_id"]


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
    calls = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build' ORDER BY id")
    assert len(calls) == 2
    assert all(row["outcome"] == "invalid_output" for row in calls)
    assert calls[0]["attempt_id"] != calls[1]["attempt_id"]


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
        "approval_required_tools": [],
        "required_lookups_by_rule": [],
        "required_links": [],
        "required_companion_tools": [],
    }
    assert policy["customer_request"] == {
        "allowed_mutating_tools": [],
        "allowed_tools": [],
        "approval_required_tools": [],
        "required_lookups_by_rule": [],
        "required_links": [],
        "required_companion_tools": [],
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


async def test_build_codegen_length_stop_is_truncated_and_repairs_with_distinct_attempts(
    db: Database, settings: Settings
):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    valid_source = _freight_source("1.0.0", 50000, ("R1", "R2"))
    cutoff = (
        "PRODUCT_ID = 'freight'\n"
        "VERSION = '1.0.0'\n"
        "RULE_IDS = ('R1', 'R2')\n\n"
        "def evaluate(delivery, facts):\n"
        "    return {'status': 'handled'"
    )
    transport = _SequencedTransport(
        [
            _complete_payload(
                cutoff,
                finish_reason="length",
                prompt_tokens=1000,
                completion_tokens=16384,
                cost_usd=0.02,
            ),
            _complete_payload(
                valid_source,
                finish_reason="stop",
                prompt_tokens=1200,
                completion_tokens=450,
                cost_usd=0.005,
            ),
        ]
    )
    gateway = _ledger_gateway(db, transport)
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    release = await builder.build(_order(), None)
    assert len(transport.requests) == 2
    assert transport.requests[0]["payload"]["max_tokens"] == 16384
    assert transport.requests[1]["payload"]["max_tokens"] == 16384
    assert all(
        message.get("role") != "assistant"
        for message in transport.requests[1]["payload"]["messages"]
    )
    assert all(
        cutoff not in message["content"]
        for message in transport.requests[1]["payload"]["messages"]
    )
    assert "truncated" in transport.requests[1]["payload"]["messages"][-1]["content"]
    codegen = release["codegen"]
    assert codegen["source"] == "model"
    assert codegen["outcome"] == "succeeded"
    assert codegen["repair_attempts"] == 1
    assert codegen["finish_reason"] == "stop"
    assert codegen["requested_max_tokens"] == 16384
    assert [attempt["outcome"] for attempt in codegen["attempts"]] == [
        "truncated",
        "succeeded",
    ]
    first_attempt, second_attempt = codegen["attempts"]
    assert first_attempt["finish_reason"] == "length"
    assert first_attempt["requested_max_tokens"] == 16384
    assert first_attempt["output_tokens"] == 16384
    assert first_attempt["input_tokens"] == 1000
    assert first_attempt["latency_ms"] >= 0
    assert first_attempt["attempt_id"] != second_attempt["attempt_id"]
    assert "truncated model output" in first_attempt["error"]
    assert second_attempt["finish_reason"] == "stop"
    assert codegen["input_tokens"] == 2200
    assert codegen["output_tokens"] == 16834
    assert codegen["cost_usd"] == pytest.approx(0.025)
    rows = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build' ORDER BY id")
    assert len(rows) == 2
    assert [row["outcome"] for row in rows] == ["truncated", "succeeded"]
    assert rows[0]["attempt_id"] == "codegen:order-freight-1:attempt-1"
    assert rows[1]["attempt_id"] == "codegen:order-freight-1:attempt-2"
    assert rows[0]["finish_reason"] == "length"
    assert rows[0]["stop_reason"] is None
    assert rows[0]["requested_max_tokens"] == 16384
    assert rows[0]["output_tokens"] == 16384
    assert rows[0]["outcome"] == "truncated"
    assert rows[1]["finish_reason"] == "stop"
    assert rows[1]["requested_max_tokens"] == 16384
    assert rows[1]["output_tokens"] == 450
    assert (
        settings.products_dir / "freight" / "app" / "decision.py"
    ).read_text(encoding="utf-8") == valid_source


async def test_build_codegen_missing_finish_reason_at_cap_is_truncated(
    db: Database, settings: Settings
):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    valid_source = _freight_source("1.0.0", 50000, ("R1", "R2"))
    transport = _SequencedTransport(
        [
            _complete_payload(
                valid_source,
                finish_reason=None,
                stop_reason=None,
                prompt_tokens=900,
                completion_tokens=16384,
                cost_usd=0.02,
            ),
            _complete_payload(
                valid_source,
                finish_reason="stop",
                prompt_tokens=1000,
                completion_tokens=300,
                cost_usd=0.004,
            ),
        ]
    )
    gateway = _ledger_gateway(db, transport)
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    release = await builder.build(_order(), None)
    codegen = release["codegen"]
    assert codegen["outcome"] == "succeeded"
    assert codegen["repair_attempts"] == 1
    first_attempt, second_attempt = codegen["attempts"]
    assert first_attempt["outcome"] == "truncated"
    assert first_attempt["finish_reason"] is None
    assert first_attempt["stop_reason"] is None
    assert first_attempt["requested_max_tokens"] == 16384
    assert first_attempt["output_tokens"] == 16384
    assert "truncated model output" in first_attempt["error"]
    assert second_attempt["outcome"] == "succeeded"
    assert second_attempt["finish_reason"] == "stop"
    rows = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build' ORDER BY id")
    assert [row["outcome"] for row in rows] == ["truncated", "succeeded"]
    assert rows[0]["finish_reason"] is None
    assert rows[0]["stop_reason"] is None
    assert rows[0]["requested_max_tokens"] == 16384
    assert rows[0]["attempt_id"] != rows[1]["attempt_id"]
    assert (
        settings.products_dir / "freight" / "app" / "decision.py"
    ).read_text(encoding="utf-8") == valid_source


async def test_build_codegen_complete_but_invalid_code_is_not_truncated_and_repairs(
    db: Database, settings: Settings
):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    valid_source = _freight_source("1.0.0", 50000, ("R1", "R2"))
    invalid_source = (
        "PRODUCT_ID = 'freight'\n"
        "VERSION = '1.0.0'\n"
        "RULE_IDS = ('R1', 'R2')\n\n"
        "def evaluate(delivery, facts):\n"
        "    return {\n"
    )
    transport = _SequencedTransport(
        [
            _complete_payload(
                invalid_source,
                finish_reason="stop",
                prompt_tokens=100,
                completion_tokens=120,
                cost_usd=0.002,
            ),
            _complete_payload(
                valid_source,
                finish_reason="stop",
                prompt_tokens=120,
                completion_tokens=300,
                cost_usd=0.004,
            ),
        ]
    )
    gateway = _ledger_gateway(db, transport)
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    release = await builder.build(_order(), None)
    second_messages = transport.requests[1]["payload"]["messages"]
    assert any(
        message.get("role") == "assistant" and message.get("content") == invalid_source
        for message in second_messages
    )
    assert "The previous decision module was rejected:" in second_messages[-1]["content"]
    codegen = release["codegen"]
    assert codegen["outcome"] == "succeeded"
    assert codegen["repair_attempts"] == 1
    assert [attempt["outcome"] for attempt in codegen["attempts"]] == [
        "invalid_output",
        "succeeded",
    ]
    first_attempt = codegen["attempts"][0]
    assert first_attempt["finish_reason"] == "stop"
    assert first_attempt["requested_max_tokens"] == 16384
    assert first_attempt["error"]
    assert "truncated" not in first_attempt["error"]
    rows = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build' ORDER BY id")
    assert [row["outcome"] for row in rows] == ["invalid_output", "succeeded"]
    assert rows[0]["finish_reason"] == "stop"
    assert rows[0]["output_tokens"] == 120
    assert rows[0]["attempt_id"] != rows[1]["attempt_id"]


async def test_build_codegen_truncated_repair_is_bounded_and_fails_closed(
    db: Database, settings: Settings
):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    transport = _SequencedTransport(
        [
            _complete_payload(
                "PRODUCT_ID = 'freight'\nVERSION = '1.0.0'",
                finish_reason="length",
                completion_tokens=16384,
                cost_usd=0.02,
            ),
            _complete_payload(
                "PRODUCT_ID = 'freight'\nVERSION = '1.0.0'\nRULE_IDS = ('R1', 'R2')",
                finish_reason="length",
                completion_tokens=16384,
                cost_usd=0.02,
            ),
        ]
    )
    gateway = _ledger_gateway(db, transport)
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    with pytest.raises(BuilderError) as excinfo:
        await builder.build(_order(), None)
    assert "truncated model output" in str(excinfo.value)
    assert len(transport.requests) == 2
    assert not (settings.products_dir / "freight" / "app" / "decision.py").exists()
    assert await db.get_candidate_release_for_order("order-freight-1") is None
    rows = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build' ORDER BY id")
    assert len(rows) == 2
    assert [row["outcome"] for row in rows] == ["truncated", "truncated"]
    assert all(row["finish_reason"] == "length" for row in rows)
    assert all(row["requested_max_tokens"] == 16384 for row in rows)
    assert rows[0]["attempt_id"] != rows[1]["attempt_id"]


async def test_build_codegen_output_limit_configurable_and_unsupported_limit_falls_back(
    db: Database, settings: Settings
):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    valid_source = _freight_source("1.0.0", 50000, ("R1", "R2"))
    configured_transport = _SequencedTransport(
        [
            _complete_payload(
                valid_source,
                finish_reason="stop",
                completion_tokens=400,
                cost_usd=0.005,
            )
        ]
    )
    configured_gateway = _ledger_gateway(
        db,
        configured_transport,
        environ={"SIMHOURS_BUILD_MAX_OUTPUT_TOKENS": "12288"},
    )
    configured_builder = PlaceholderBuilder(
        settings, db, codegen_gateway=configured_gateway
    )
    configured_release = await configured_builder.build(_order(), None)
    assert configured_transport.requests[0]["payload"]["max_tokens"] == 12288
    assert configured_release["codegen"]["requested_max_tokens"] == 12288
    configured_rows = await db._fetchall(
        "SELECT * FROM model_calls WHERE stage = 'build' AND order_id = ? ORDER BY id",
        ("order-freight-1",),
    )
    assert len(configured_rows) == 1
    assert configured_rows[0]["requested_max_tokens"] == 12288

    fallback_mold = _freight_mold("2.0.0", threshold_cents=30000)
    await db.save_mold(product_id="freight", version="2.0.0", content=fallback_mold)
    fallback_source = _freight_source("2.0.0", 30000, ("R1", "R2", "R3"))
    fallback_transport = _SequencedTransport(
        [
            _ErrorResponse(400, "max_tokens is too large; maximum is 8192"),
            _complete_payload(
                fallback_source,
                finish_reason="stop",
                completion_tokens=500,
                cost_usd=0.006,
            ),
        ]
    )
    fallback_gateway = ModelGateway(
        {
            "openai_base_url": "https://gateway.example.test/v1",
            "api_key": "test-key",
            "model": "codegen-model",
            "budget_usd": 5.0,
        },
        environ={},
        timeout_seconds=120.0,
        db_path=db.path,
        run_id="run-freight-2",
        product_id="freight",
        order_id="order-freight-2",
        stage="build",
        request_id="codegen:order-freight-2",
        transport=fallback_transport,
    )
    fallback_builder = PlaceholderBuilder(settings, db, codegen_gateway=fallback_gateway)
    fallback_release = await fallback_builder.build(
        _order(order_id="order-freight-2", run_id="run-freight-2", kind="change"),
        configured_release,
    )
    assert [request["payload"]["max_tokens"] for request in fallback_transport.requests] == [
        16384,
        8192,
    ]
    codegen = fallback_release["codegen"]
    assert codegen["outcome"] == "succeeded"
    assert codegen["requested_max_tokens"] == 16384
    assert codegen["effective_max_tokens"] == 8192
    assert [attempt["outcome"] for attempt in codegen["attempts"]] == [
        "failed",
        "succeeded",
    ]
    assert codegen["attempts"][0]["requested_max_tokens"] == 16384
    assert codegen["attempts"][0]["finish_reason"] is None
    assert "max_tokens" in codegen["attempts"][0]["error"]
    assert codegen["attempts"][1]["requested_max_tokens"] == 8192
    assert codegen["attempts"][1]["finish_reason"] == "stop"
    assert codegen["attempts"][0]["attempt_id"] != codegen["attempts"][1]["attempt_id"]
    rows = await db._fetchall(
        "SELECT * FROM model_calls WHERE stage = 'build' AND order_id = ? ORDER BY id",
        ("order-freight-2",),
    )
    assert len(rows) == 2
    assert [row["outcome"] for row in rows] == ["failed", "succeeded"]
    assert rows[0]["requested_max_tokens"] == 16384
    assert rows[0]["finish_reason"] is None
    assert rows[1]["requested_max_tokens"] == 8192
    assert rows[1]["finish_reason"] == "stop"
    assert rows[0]["attempt_id"] != rows[1]["attempt_id"]


async def test_build_codegen_read_timeout_is_recorded_without_releasing_code(
    db: Database, settings: Settings
):
    mold = _freight_mold("1.0.0", threshold_cents=50000)
    await db.save_mold(product_id="freight", version="1.0.0", content=mold)
    transport = _SequencedTransport([TimeoutError("read timed out after 120s")])
    gateway = _ledger_gateway(db, transport, timeout_seconds=120.0)
    builder = PlaceholderBuilder(settings, db, codegen_gateway=gateway)
    with pytest.raises(BuilderError) as excinfo:
        await builder.build(_order(), None)
    assert "timed out" in str(excinfo.value)
    assert transport.requests[0]["timeout"] == 120.0
    assert transport.requests[0]["payload"]["max_tokens"] == 16384
    assert not (settings.products_dir / "freight" / "app" / "decision.py").exists()
    rows = await db._fetchall("SELECT * FROM model_calls WHERE stage = 'build' ORDER BY id")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["requested_max_tokens"] == 16384
    assert rows[0]["attempt_id"] == "codegen:order-freight-1:attempt-1"
    assert rows[0]["finish_reason"] is None
    assert rows[0]["stop_reason"] is None
    assert rows[0]["latency_ms"] is not None and rows[0]["latency_ms"] >= 0
