from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from harness.builders.product_codegen import (
    build_codegen_messages,
    execute_decision_source,
    extract_decision_source,
    extract_literal_tool_references,
    public_contract,
    validate_decision_source,
    validate_plan_arguments,
)
from harness.redaction import redact_text, register_secret
from harness.runtime.model_gateway import ModelGateway

SYNTHETIC_PRODUCT_ID = "freight"
SYNTHETIC_VERSION = "1.0.0"
SYNTHETIC_RULE_IDS = ["R1", "R2"]
SYNTHETIC_DELIVERY_KIND = "freight.dispatch_requested"


def synthetic_mold() -> dict[str, Any]:
    return {
        "product_id": SYNTHETIC_PRODUCT_ID,
        "version": SYNTHETIC_VERSION,
        "client_name": "Synthetic Freight Co",
        "kind": "new_product",
        "request_text": "Dispatch freight shipments and require manager approval for quotes above $500.",
        "delivery_types": [
            {
                "kind": SYNTHETIC_DELIVERY_KIND,
                "description": "A shipment dispatch request with a shipment id and quote amount.",
            }
        ],
        "rules": [
            {
                "id": "R1",
                "statement": "Shipping quotes above $500 require manager approval.",
            },
            {
                "id": "R2",
                "statement": "Dispatch a shipment exactly once after any required approval.",
            },
        ],
        "service_contracts": [
            {
                "name": "freight",
                "description": "Freight dispatch service without a tool schema.",
            },
            {
                "name": "freight_lookup_shipment",
                "description": "Look up a shipment request by shipment_id.",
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
                "description": "Dispatch a shipment exactly once with a stable idempotency key.",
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


def _finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a positive number") from exc
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise argparse.ArgumentTypeError("timeout must be a positive number")
    return parsed


def _safe_latency(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _safe_tokens(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _base_summary(gateway: ModelGateway) -> dict[str, Any]:
    return {
        "code": "not_configured",
        "configured": bool(gateway.configured),
        "contract_tool_names": [],
        "cost_usd": None,
        "decision_sha256": None,
        "errors": [],
        "input_tokens": None,
        "latency_ms": None,
        "model": gateway.model,
        "output_tokens": None,
        "pricing_status": None,
        "provider": gateway.provider,
        "ready": False,
        "reason": "model gateway URL is not configured",
        "source_tool_names": [],
        "tool_names": [],
        "total_tokens": None,
        "valid": False,
    }


def _sample_lookup_result(tool_name: str) -> dict[str, Any]:
    return {
        "ok": True,
        "id": "sh-probe-1",
        "request_id": "probe-req-1",
        "shipment_id": "sh-probe-1",
        "quote_cents": 75000,
        "status": "approved",
        "decision": "approved",
        "approval_id": "ap-probe-1",
        "approved": True,
        "found": True,
        "result": {},
        "tool": tool_name,
    }


def _probe_delivery() -> dict[str, Any]:
    return {
        "request_id": "probe-req-1",
        "kind": SYNTHETIC_DELIVERY_KIND,
        "virtual_now": "2026-12-18T10:00:00Z",
        "payload": {
            "request_id": "probe-req-1",
            "shipment_id": "sh-probe-1",
            "quote_cents": 75000,
            "idempotency_key": "probe-key",
        },
    }


def _validate_executable_source(
    source: str,
    contract: dict[str, Any],
    mold: dict[str, Any],
) -> None:
    validate_decision_source(
        source,
        product_id=SYNTHETIC_PRODUCT_ID,
        version=SYNTHETIC_VERSION,
        rule_ids=list(SYNTHETIC_RULE_IDS),
        mold=mold,
        contract=contract,
    )
    namespace = execute_decision_source(source)
    evaluate = namespace.get("evaluate")
    if not callable(evaluate):
        raise ValueError("decision module evaluate is not callable")
    delivery = _probe_delivery()
    facts: dict[str, Any] = {
        "lookup_results": {},
        "lookup_steps": [],
        "approval": None,
        "virtual_now": delivery["virtual_now"],
    }
    terminal_seen = False
    for _round in range(3):
        plan = evaluate(copy.deepcopy(delivery), copy.deepcopy(facts))
        validate_plan_arguments(plan, contract)
        lookup = plan.get("lookup") if isinstance(plan, dict) else None
        if isinstance(lookup, list) and lookup:
            for step in lookup:
                if not isinstance(step, dict):
                    continue
                tool = str(step.get("tool") or "").strip()
                arguments = step.get("arguments") if isinstance(step.get("arguments"), dict) else {}
                result = _sample_lookup_result(tool)
                facts["lookup_results"][tool] = copy.deepcopy(result)
                facts["lookup_steps"].append(
                    {"tool": tool, "arguments": copy.deepcopy(arguments), "result": copy.deepcopy(result)}
                )
            continue
        validate_plan_arguments(plan, contract, require_deterministic=True)
        terminal_seen = True
        break
    if not terminal_seen:
        raise ValueError("decision module did not produce a deterministic terminal plan")
    approved_facts: dict[str, Any] = {
        "lookup_results": {},
        "lookup_steps": [],
        "approval": {
            "approval_id": "ap-probe-1",
            "decision": "approved",
            "status": "approved",
            "by": "Probe Manager",
            "subject": "probe-req-1",
            "product_id": SYNTHETIC_PRODUCT_ID,
            "amount_cents": 75000,
        },
        "virtual_now": delivery["virtual_now"],
    }
    schemas = contract.get("tool_schemas") if isinstance(contract.get("tool_schemas"), dict) else {}
    for name in schemas:
        result = _sample_lookup_result(str(name))
        approved_facts["lookup_results"][str(name)] = copy.deepcopy(result)
        approved_facts["lookup_steps"].append(
            {"tool": str(name), "arguments": {}, "result": copy.deepcopy(result)}
        )
    approved_plan = evaluate(copy.deepcopy(delivery), copy.deepcopy(approved_facts))
    validate_plan_arguments(approved_plan, contract, require_deterministic=True)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Probe model code generation for a synthetic non-clinic mold."
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional path to write the JSON summary.",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=120.0,
        help="Probe timeout in seconds (default: 120.0).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    env_key = os.environ.get("SIMHOURS_MODEL_API_KEY")
    if env_key:
        register_secret(env_key)
    gateway = ModelGateway(environ=os.environ, timeout_seconds=args.timeout, stage="build")
    summary = _base_summary(gateway)
    mold = synthetic_mold()
    try:
        contract = public_contract(list(SYNTHETIC_RULE_IDS), mold)
        tool_names = [str(name) for name in contract.get("world_tools") or []]
        summary["tool_names"] = tool_names
        summary["contract_tool_names"] = list(tool_names)
    except Exception as exc:
        summary["code"] = "contract_error"
        summary["reason"] = redact_text(str(exc))[:500]
        summary["errors"].append(summary["reason"])
        return _emit(summary, args.json_out)
    if not gateway.configured:
        return _emit(summary, args.json_out)
    try:
        messages = build_codegen_messages(
            mold=mold,
            product_id=SYNTHETIC_PRODUCT_ID,
            version=SYNTHETIC_VERSION,
            rule_ids=list(SYNTHETIC_RULE_IDS),
        )
    except Exception as exc:
        summary["code"] = "contract_error"
        summary["reason"] = redact_text(str(exc))[:500]
        summary["errors"].append(summary["reason"])
        return _emit(summary, args.json_out)
    started = time.perf_counter()
    try:
        result = gateway.complete(
            messages,
            max_tokens=8192,
            temperature=0.0,
            timeout_seconds=args.timeout,
            request_id="codegen-probe",
            stage="readiness",
        )
    except Exception as exc:
        elapsed_ms = int(round((time.perf_counter() - started) * 1000))
        message = redact_text(str(exc))[:500]
        summary["latency_ms"] = max(0, elapsed_ms)
        summary["ready"] = False
        summary["code"] = str(getattr(exc, "code", "") or "error")
        summary["reason"] = message
        summary["errors"].append(message)
        return _emit(summary, args.json_out)
    elapsed_ms = int(round((time.perf_counter() - started) * 1000))
    result_latency = _safe_latency(getattr(result, "latency_ms", None))
    summary["latency_ms"] = result_latency if result_latency is not None else max(0, elapsed_ms)
    summary["ready"] = True
    result_model = getattr(result, "model", None)
    result_provider = getattr(result, "provider", None)
    if isinstance(result_model, str) and result_model.strip():
        summary["model"] = result_model.strip()
    if isinstance(result_provider, str) and result_provider.strip():
        summary["provider"] = result_provider.strip()
    summary["cost_usd"] = _finite_number(getattr(result, "cost_usd", None))
    summary["pricing_status"] = getattr(result, "pricing_status", None)
    input_tokens = _safe_tokens(getattr(result, "input_tokens", None))
    output_tokens = _safe_tokens(getattr(result, "output_tokens", None))
    summary["input_tokens"] = input_tokens
    summary["output_tokens"] = output_tokens
    if input_tokens is not None or output_tokens is not None:
        summary["total_tokens"] = (input_tokens or 0) + (output_tokens or 0)
    text = getattr(result, "text", "")
    try:
        source = extract_decision_source(text)
        if source:
            summary["decision_sha256"] = hashlib.sha256(source.encode("utf-8")).hexdigest()
        summary["source_tool_names"] = extract_literal_tool_references(source)
        _validate_executable_source(source, contract, mold)
    except Exception as exc:
        message = redact_text(str(exc))[:500]
        summary["code"] = "invalid_code"
        summary["reason"] = message
        summary["valid"] = False
        summary["errors"].append(message)
        return _emit(summary, args.json_out)
    summary["valid"] = True
    summary["code"] = "valid"
    summary["reason"] = "generated non-clinic decision module is valid and executable"
    return _emit(summary, args.json_out)


def _emit(summary: dict[str, Any], json_out: str | None) -> int:
    safe = {
        key: (redact_text(value) if isinstance(value, str) else value)
        for key, value in summary.items()
    }
    payload = json.dumps(safe, indent=2, sort_keys=True, ensure_ascii=False)
    if json_out:
        out_path = Path(json_out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if safe.get("valid") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
