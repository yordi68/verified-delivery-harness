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
    derive_mold_policy,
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


def _sanitize_value(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "[truncated]"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 40:
                break
            result[redact_text(str(key))[:120]] = _sanitize_value(item, depth + 1)
        return result
    if isinstance(value, list):
        return [_sanitize_value(item, depth + 1) for item in value[:25]]
    if isinstance(value, str):
        return redact_text(value)[:400]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_text(str(value))[:400]


def _base_summary(gateway: ModelGateway) -> dict[str, Any]:
    return {
        "behavioral_gate": None,
        "behavioral_observations": None,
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


def _sample_lookup_result(
    tool_name: str,
    *,
    shipment_id: str = "sh-probe-1",
    request_id: str = "probe-req-1",
    amount_cents: int = 75000,
) -> dict[str, Any]:
    return {
        "ok": True,
        "id": shipment_id,
        "request_id": request_id,
        "shipment_id": shipment_id,
        "quote_cents": int(amount_cents),
        "shipping_charge_cents": int(amount_cents),
        "declared_value_cents": 12000,
        "carrier": "BlueRidge Carriers",
        "destination": "Columbus, OH",
        "amount_cents": int(amount_cents),
        "status": "ready",
        "decision": "approved",
        "approval_id": "ap-probe-1",
        "approved": True,
        "found": True,
        "result": {},
        "tool": tool_name,
    }


def _probe_delivery(
    amount_cents: int = 75000,
    *,
    request_id: str = "probe-req-1",
    shipment_id: str = "sh-probe-1",
    kind: str = SYNTHETIC_DELIVERY_KIND,
) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "kind": kind,
        "virtual_now": "2026-12-18T10:00:00Z",
        "payload": {
            "request_id": request_id,
            "shipment_id": shipment_id,
            "quote_cents": int(amount_cents),
            "idempotency_key": "probe-key",
        },
    }


def _is_approval_request_tool(name: Any) -> bool:
    lowered = str(name or "").strip().lower()
    return "request_approval" in lowered or "approval_request" in lowered


def _plan_observation(plan: dict[str, Any]) -> dict[str, Any]:
    actions = [
        {
            "tool": str(action.get("tool") or ""),
            "arguments": _sanitize_value(
                action.get("arguments") if isinstance(action.get("arguments"), dict) else {}
            ),
        }
        for action in (plan.get("actions") or [])
        if isinstance(action, dict)
    ]
    lookups = [
        str(item.get("tool") or "")
        for item in (plan.get("lookup") or [])
        if isinstance(item, dict)
    ]
    return {
        "status": plan.get("status"),
        "requires_approval": plan.get("requires_approval"),
        "amount_cents": plan.get("amount_cents"),
        "action_tools": [action["tool"] for action in actions],
        "actions": actions,
        "lookup_tools": lookups,
        "summary": str(plan.get("summary") or "")[:200],
    }


def _run_probe_scenario(
    evaluate: Any,
    contract: dict[str, Any],
    delivery: dict[str, Any],
    facts: dict[str, Any],
    amount_cents: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    current = copy.deepcopy(facts)
    for round_index in range(3):
        plan = evaluate(copy.deepcopy(delivery), copy.deepcopy(current))
        validate_plan_arguments(plan, contract)
        if not isinstance(plan, dict):
            raise ValueError("decision module evaluate() must return an object")
        lookup_steps = plan.get("lookup")
        if not isinstance(lookup_steps, list) or not lookup_steps:
            return plan, current
        if round_index >= 2:
            raise ValueError("decision module did not produce a deterministic terminal plan")
        for step in lookup_steps:
            if not isinstance(step, dict):
                continue
            tool = str(step.get("tool") or "").strip()
            arguments = step.get("arguments") if isinstance(step.get("arguments"), dict) else {}
            result = _sample_lookup_result(
                tool,
                shipment_id=str(delivery.get("payload", {}).get("shipment_id") or "sh-probe-1"),
                request_id=str(delivery.get("request_id") or "probe-req-1"),
                amount_cents=int(amount_cents),
            )
            current.setdefault("lookup_results", {})[tool] = copy.deepcopy(result)
            current.setdefault("lookup_steps", []).append(
                {
                    "tool": tool,
                    "arguments": copy.deepcopy(arguments),
                    "result": copy.deepcopy(result),
                }
            )
    raise ValueError("decision module did not produce a deterministic terminal plan")


def _probe_approval_fact(
    decision: str,
    *,
    subject: str,
    product_id: str,
    amount_cents: int | None,
) -> dict[str, Any]:
    fact: dict[str, Any] = {
        "approval_id": "ap-probe-approved" if decision == "approved" else "ap-probe-rejected",
        "decision": decision,
        "status": decision,
        "by": "Probe Manager",
        "subject": subject,
        "product_id": product_id,
    }
    if amount_cents is not None:
        fact["amount_cents"] = int(amount_cents)
    return fact


def _validate_executable_source(
    source: str,
    contract: dict[str, Any],
    mold: dict[str, Any],
) -> dict[str, Any]:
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
    policy = derive_mold_policy(mold)
    raw_threshold = policy.get("approval_amount_cents")
    amount_threshold = (
        raw_threshold
        if isinstance(raw_threshold, int) and not isinstance(raw_threshold, bool) and raw_threshold > 0
        else None
    )
    under_amount = amount_threshold if amount_threshold is not None else 1
    over_amount = amount_threshold + 1 if amount_threshold is not None else under_amount
    request_id = "probe-req-1"
    shipment_id = "sh-probe-1"
    base_facts: dict[str, Any] = {
        "lookup_results": {},
        "lookup_steps": [],
        "approval": None,
        "virtual_now": "2026-12-18T10:00:00Z",
    }
    under_delivery = _probe_delivery(
        under_amount, request_id=request_id, shipment_id=shipment_id
    )
    under_plan, _ = _run_probe_scenario(
        evaluate, contract, under_delivery, base_facts, under_amount
    )
    under_actions = [
        action for action in (under_plan.get("actions") or []) if isinstance(action, dict)
    ]
    if under_plan.get("requires_approval") is True:
        raise ValueError("decision module requires approval at or below the approval threshold")
    if any(_is_approval_request_tool(action.get("tool")) for action in under_actions):
        raise ValueError("decision module requests approval at or below the approval threshold")
    over_delivery = _probe_delivery(
        over_amount, request_id=request_id, shipment_id=shipment_id
    )
    over_plan, _ = _run_probe_scenario(
        evaluate, contract, over_delivery, base_facts, over_amount
    )
    over_actions = [
        action for action in (over_plan.get("actions") or []) if isinstance(action, dict)
    ]
    if over_plan.get("requires_approval") is not True and not any(
        _is_approval_request_tool(action.get("tool")) for action in over_actions
    ):
        raise ValueError("decision module does not require approval above the approval threshold")
    if any(
        not _is_approval_request_tool(action.get("tool")) for action in over_actions
    ):
        raise ValueError(
            "decision module emits a non-approval action above the approval threshold before approval"
        )
    pending_amount = over_plan.get("amount_cents")
    approval_amount = (
        pending_amount
        if isinstance(pending_amount, int)
        and not isinstance(pending_amount, bool)
        and pending_amount >= 0
        else None
    )
    approved_fact = _probe_approval_fact(
        "approved",
        subject=shipment_id,
        product_id=SYNTHETIC_PRODUCT_ID,
        amount_cents=approval_amount,
    )
    approved_input = copy.deepcopy(base_facts)
    approved_input["approval"] = copy.deepcopy(approved_fact)
    approved_plan, _ = _run_probe_scenario(
        evaluate, contract, over_delivery, approved_input, over_amount
    )
    approved_actions = [
        action for action in (approved_plan.get("actions") or []) if isinstance(action, dict)
    ]
    if approved_plan.get("requires_approval") is True:
        raise ValueError("decision module still requires approval after an approved fact")
    if any(_is_approval_request_tool(action.get("tool")) for action in approved_actions):
        raise ValueError("decision module requests approval after an approved fact")
    if not any(str(action.get("tool") or "").strip() for action in approved_actions):
        raise ValueError("decision module emits no client action after an approved fact")
    rejected_fact = _probe_approval_fact(
        "rejected",
        subject=shipment_id,
        product_id=SYNTHETIC_PRODUCT_ID,
        amount_cents=approval_amount,
    )
    rejected_input = copy.deepcopy(base_facts)
    rejected_input["approval"] = copy.deepcopy(rejected_fact)
    rejected_plan, _ = _run_probe_scenario(
        evaluate, contract, over_delivery, rejected_input, over_amount
    )
    rejected_actions = [
        action for action in (rejected_plan.get("actions") or []) if isinstance(action, dict)
    ]
    if any(
        not _is_approval_request_tool(action.get("tool")) for action in rejected_actions
    ):
        raise ValueError(
            "decision module emits a non-approval action after a rejected approval fact"
        )
    lookup_result = _sample_lookup_result(
        "freight_lookup_shipment",
        shipment_id=shipment_id,
        request_id=request_id,
        amount_cents=over_amount,
    )
    observations = {
        "request_id": request_id,
        "delivery_kind": SYNTHETIC_DELIVERY_KIND,
        "shipment_id": shipment_id,
        "payload": over_delivery["payload"],
        "lookup_result_fields": sorted(lookup_result.keys()),
        "approval_fact_keys": sorted(approved_fact.keys()),
        "scenarios": {
            "under_threshold": {"plan": _plan_observation(under_plan)},
            "over_threshold": {"plan": _plan_observation(over_plan)},
            "approved": {
                "approval_fact": approved_fact,
                "plan": _plan_observation(approved_plan),
            },
            "denied": {
                "approval_fact": rejected_fact,
                "plan": _plan_observation(rejected_plan),
            },
        },
        "approved_action_tools": [
            str(action.get("tool") or "") for action in approved_actions
        ],
        "denied_action_tools": [
            str(action.get("tool") or "") for action in rejected_actions
        ],
        "observed_tool_names": sorted(
            {
                str(action.get("tool") or "")
                for action in [*under_actions, *over_actions, *approved_actions, *rejected_actions]
                if str(action.get("tool") or "")
            }
        ),
    }
    return _sanitize_value(observations)


def _run_behavioral_gate(source: str, mold: dict[str, Any]) -> dict[str, Any]:
    import shutil
    import tempfile

    from harness.verification.behavior import evaluate_candidate_behavior
    from harness.verification.fixtures import write_candidate_repo

    order = {
        "order_id": "synthetic-codegen-probe",
        "run_id": "synthetic-codegen-probe",
        "product_id": SYNTHETIC_PRODUCT_ID,
        "kind": "new_product",
        "client_name": "Synthetic Freight Co",
        "request_text": str(mold.get("request_text") or ""),
    }
    root = Path(tempfile.mkdtemp(prefix="forge-codegen-probe-"))
    try:
        repo = root / "repo"
        sha = write_candidate_repo(
            repo,
            order=order,
            product_id=SYNTHETIC_PRODUCT_ID,
            version=SYNTHETIC_VERSION,
            mold=mold,
            decision_source=source,
        )
        result = evaluate_candidate_behavior(
            repo,
            commit_sha=sha,
            product_id=SYNTHETIC_PRODUCT_ID,
            version=SYNTHETIC_VERSION,
            mold=mold,
            order=order,
        )
        rule_checks = []
        for check in result.get("rule_checks") or []:
            if not isinstance(check, dict):
                continue
            probes = []
            for probe in check.get("probes") or []:
                if not isinstance(probe, dict):
                    continue
                probes.append(
                    {
                        "probe_id": probe.get("probe_id"),
                        "outcome": probe.get("outcome"),
                        "trials": [
                            {
                                "trial": trial.get("trial"),
                                "outcome": trial.get("outcome"),
                                "failures": trial.get("failures"),
                                "observed": trial.get("observed"),
                            }
                            for trial in (probe.get("trials") or [])
                            if isinstance(trial, dict)
                        ],
                    }
                )
            rule_checks.append(
                {
                    "rule_id": check.get("rule_id"),
                    "outcome": check.get("outcome"),
                    "covered": check.get("covered"),
                    "probes": probes,
                }
            )
        report = {
            "candidate_sha": sha,
            "passed": bool(result.get("passed")),
            "rule_count": result.get("rule_count"),
            "covered_rule_count": result.get("covered_rule_count"),
            "covered_rule_ids": result.get("covered_rule_ids"),
            "failed_rule_ids": result.get("failed_rule_ids"),
            "errors": result.get("errors"),
            "practice_action_tools": sorted(
                {
                    str(action.get("tool") or "")
                    for action in (result.get("practice_actions") or [])
                    if isinstance(action, dict) and action.get("tool")
                }
            ),
            "practice_actions": result.get("practice_actions"),
            "probes": result.get("probes"),
            "rule_checks": rule_checks,
        }
        return _sanitize_value(report)
    except Exception as exc:
        return {
            "candidate_sha": None,
            "passed": False,
            "errors": [
                "behavioral gate failed: "
                + type(exc).__name__
                + ": "
                + redact_text(str(exc))[:400]
            ],
        }
    finally:
        shutil.rmtree(root, ignore_errors=True)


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
    parser.add_argument(
        "--behavior-gate",
        action="store_true",
        help="Run the behavioral gate on the exact generated commit in a temporary repository.",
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
        summary["behavioral_observations"] = _validate_executable_source(
            source, contract, mold
        )
    except Exception as exc:
        message = redact_text(str(exc))[:500]
        summary["code"] = "invalid_code"
        summary["reason"] = message
        summary["valid"] = False
        summary["errors"].append(message)
        return _emit(summary, args.json_out)
    if args.behavior_gate:
        gate_report = _run_behavioral_gate(source, mold)
        summary["behavioral_gate"] = gate_report
        if gate_report.get("passed") is not True:
            summary["code"] = "behavior_invalid"
            summary["reason"] = "generated decision module failed the behavioral gate"
            summary["valid"] = False
            summary["errors"].append(summary["reason"])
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
