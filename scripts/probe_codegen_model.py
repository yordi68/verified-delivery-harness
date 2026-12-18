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
from harness.runtime.model_gateway import (
    FALLBACK_BUILD_MAX_OUTPUT_TOKENS,
    ModelGateway,
    is_model_output_truncated,
    is_unsupported_build_limit_error,
)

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


def _positive_int(value: str) -> int:
    try:
        parsed = int(str(value).strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError("max tokens must be a positive integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("max tokens must be a positive integer")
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


def _clean_reason(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


def _load_mold_file(path_text: str) -> dict[str, Any]:
    path = Path(path_text).expanduser()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("mold JSON must be an object")
    return data


def _mold_rule_ids(mold: dict[str, Any]) -> list[str]:
    rule_ids: list[str] = []
    rules = mold.get("rules")
    if isinstance(rules, list):
        for rule in rules:
            if isinstance(rule, dict) and rule.get("id") is not None:
                rule_ids.append(str(rule.get("id")))
    return rule_ids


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
        "attempt_id": None,
        "attempts": [],
        "behavioral_gate": None,
        "behavioral_observations": None,
        "code": "not_configured",
        "configured": bool(gateway.configured),
        "contract_tool_names": [],
        "cost_usd": None,
        "decision_sha256": None,
        "errors": [],
        "finish_reason": None,
        "input_tokens": None,
        "latency_ms": None,
        "model": gateway.model,
        "outcome": None,
        "output_tokens": None,
        "pricing_status": None,
        "provider": gateway.provider,
        "ready": False,
        "reason": "model gateway URL is not configured",
        "requested_max_tokens": None,
        "source_tool_names": [],
        "stop_reason": None,
        "timeout_seconds": None,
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
    *,
    product_id: str = SYNTHETIC_PRODUCT_ID,
    version: str = SYNTHETIC_VERSION,
    rule_ids: list[str] | None = None,
) -> dict[str, Any]:
    effective_rule_ids = list(rule_ids if rule_ids is not None else SYNTHETIC_RULE_IDS)
    validate_decision_source(
        source,
        product_id=product_id,
        version=version,
        rule_ids=effective_rule_ids,
        mold=mold,
        contract=contract,
    )
    namespace = execute_decision_source(source)
    evaluate = namespace.get("evaluate")
    if not callable(evaluate):
        raise ValueError("decision module evaluate is not callable")
    client_tools = {str(name) for name in contract.get("client_tools") or []}
    is_freight_probe = str(product_id) == SYNTHETIC_PRODUCT_ID and any(
        name.startswith("freight_") for name in client_tools
    )
    if not is_freight_probe:
        plan = evaluate({}, {})
        if not isinstance(plan, dict):
            raise ValueError("decision module evaluate() must return an object")
        validate_plan_arguments(plan, contract)
        return _sanitize_value(
            {
                "product_id": product_id,
                "version": version,
                "rule_ids": effective_rule_ids,
                "evaluate_callable": True,
                "empty_delivery_plan": _plan_observation(plan),
                "observed_tool_names": sorted(
                    {
                        str(action.get("tool") or "")
                        for action in (plan.get("actions") or [])
                        if isinstance(action, dict) and str(action.get("tool") or "")
                    }
                    | {
                        str(item.get("tool") or "")
                        for item in (plan.get("lookup") or [])
                        if isinstance(item, dict) and str(item.get("tool") or "")
                    }
                ),
            }
        )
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


def _run_behavioral_gate(
    source: str,
    mold: dict[str, Any],
    *,
    product_id: str = SYNTHETIC_PRODUCT_ID,
    version: str = SYNTHETIC_VERSION,
) -> dict[str, Any]:
    import shutil
    import tempfile

    from harness.verification.behavior import evaluate_candidate_behavior
    from harness.verification.fixtures import write_candidate_repo

    order = {
        "order_id": "synthetic-codegen-probe",
        "run_id": "synthetic-codegen-probe",
        "product_id": product_id,
        "kind": "new_product",
        "client_name": str(mold.get("client_name") or "Synthetic Freight Co"),
        "request_text": str(mold.get("request_text") or mold.get("source_request") or ""),
    }
    root = Path(tempfile.mkdtemp(prefix="forge-codegen-probe-"))
    try:
        repo = root / "repo"
        sha = write_candidate_repo(
            repo,
            order=order,
            product_id=product_id,
            version=version,
            mold=mold,
            decision_source=source,
        )
        result = evaluate_candidate_behavior(
            repo,
            commit_sha=sha,
            product_id=product_id,
            version=version,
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
        description="Probe model code generation for a synthetic or sanitized non-clinic mold."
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
    parser.add_argument(
        "--mold",
        default=None,
        help="Optional path to a sanitized mold JSON file instead of the synthetic freight mold.",
    )
    parser.add_argument(
        "--product-id",
        default=None,
        help="Optional product id override for the probe mold.",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Optional version override for the probe mold.",
    )
    parser.add_argument(
        "--rule-ids",
        default=None,
        help="Optional comma-separated rule ids override for the probe mold.",
    )
    parser.add_argument(
        "--max-tokens",
        type=_positive_int,
        default=None,
        help="Optional output token limit override (default: shared build limit).",
    )
    return parser


def _apply_result_fields(
    summary: dict[str, Any],
    result: Any,
    attempt: dict[str, Any],
) -> None:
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
    summary["latency_ms"] = attempt.get("latency_ms")
    summary["attempt_id"] = attempt.get("attempt_id")
    summary["requested_max_tokens"] = attempt.get("requested_max_tokens")
    summary["finish_reason"] = attempt.get("finish_reason")
    summary["stop_reason"] = attempt.get("stop_reason")


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    env_key = os.environ.get("SIMHOURS_MODEL_API_KEY")
    if env_key:
        register_secret(env_key)
    gateway = ModelGateway(environ=os.environ, timeout_seconds=args.timeout, stage="build")
    summary = _base_summary(gateway)
    summary["timeout_seconds"] = args.timeout
    mold = synthetic_mold()
    if args.mold:
        try:
            mold = _load_mold_file(args.mold)
        except Exception as exc:
            summary["code"] = "contract_error"
            summary["reason"] = redact_text(str(exc))[:500]
            summary["errors"].append(summary["reason"])
            return _emit(summary, args.json_out)
    product_id = args.product_id or str(mold.get("product_id") or SYNTHETIC_PRODUCT_ID)
    version = args.version or str(mold.get("version") or SYNTHETIC_VERSION)
    if args.rule_ids:
        rule_ids = [item.strip() for item in args.rule_ids.split(",") if item.strip()]
    else:
        rule_ids = _mold_rule_ids(mold) or list(SYNTHETIC_RULE_IDS)
    summary["product_id"] = product_id
    summary["version"] = version
    summary["rule_ids"] = list(rule_ids)
    try:
        contract = public_contract(list(rule_ids), mold)
        tool_names = [str(name) for name in contract.get("world_tools") or []]
        summary["tool_names"] = tool_names
        summary["contract_tool_names"] = list(tool_names)
    except Exception as exc:
        summary["code"] = "contract_error"
        summary["reason"] = redact_text(str(exc))[:500]
        summary["errors"].append(summary["reason"])
        return _emit(summary, args.json_out)
    requested_limit = (
        args.max_tokens
        if args.max_tokens is not None
        else getattr(gateway, "build_max_output_tokens", None)
    )
    if not isinstance(requested_limit, int) or isinstance(requested_limit, bool) or requested_limit <= 0:
        requested_limit = 16384
    summary["requested_max_tokens"] = requested_limit
    if not gateway.configured:
        return _emit(summary, args.json_out)
    try:
        messages = build_codegen_messages(
            mold=mold,
            product_id=product_id,
            version=version,
            rule_ids=list(rule_ids),
            max_output_tokens=requested_limit,
        )
    except Exception as exc:
        summary["code"] = "contract_error"
        summary["reason"] = redact_text(str(exc))[:500]
        summary["errors"].append(summary["reason"])
        return _emit(summary, args.json_out)
    attempts = summary["attempts"]
    limits = [requested_limit]
    if requested_limit > FALLBACK_BUILD_MAX_OUTPUT_TOKENS:
        limits.append(FALLBACK_BUILD_MAX_OUTPUT_TOKENS)
    last_error_message = ""
    for limit in limits:
        attempt_id = f"codegen-probe:attempt-{len(attempts) + 1}"
        started = time.perf_counter()
        try:
            result = gateway.complete(
                messages,
                max_tokens=limit,
                temperature=0.0,
                timeout_seconds=args.timeout,
                request_id="codegen-probe",
                stage="build",
                attempt_id=attempt_id,
            )
        except Exception as exc:
            elapsed_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
            message = redact_text(str(exc))[:500]
            failed_attempt = _sanitize_value(
                {
                    "attempt_id": attempt_id,
                    "request_id": "codegen-probe",
                    "model": getattr(gateway, "model", None),
                    "provider": getattr(gateway, "provider", None),
                    "outcome": "failed",
                    "finish_reason": None,
                    "stop_reason": None,
                    "requested_max_tokens": limit,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                    "pricing_status": "not_billed",
                    "latency_ms": elapsed_ms,
                    "error": message,
                }
            )
            attempts.append(failed_attempt)
            if limit > FALLBACK_BUILD_MAX_OUTPUT_TOKENS and is_unsupported_build_limit_error(exc):
                last_error_message = message
                continue
            summary["latency_ms"] = elapsed_ms
            summary["attempt_id"] = attempt_id
            summary["requested_max_tokens"] = limit
            summary["ready"] = False
            summary["outcome"] = "failed"
            summary["code"] = str(getattr(exc, "code", "") or "error")
            summary["reason"] = message
            summary["errors"].append(message)
            return _emit(summary, args.json_out)
        elapsed_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
        result_latency = _safe_latency(getattr(result, "latency_ms", None))
        latency_ms = result_latency if result_latency is not None else elapsed_ms
        finish_reason = _clean_reason(getattr(result, "finish_reason", None))
        stop_reason = _clean_reason(getattr(result, "stop_reason", None))
        input_tokens = _safe_tokens(getattr(result, "input_tokens", None))
        output_tokens = _safe_tokens(getattr(result, "output_tokens", None))
        attempt = _sanitize_value(
            {
                "attempt_id": attempt_id,
                "request_id": "codegen-probe",
                "model": getattr(result, "model", None) or gateway.model,
                "provider": getattr(result, "provider", None) or gateway.provider,
                "outcome": "succeeded",
                "finish_reason": finish_reason,
                "stop_reason": stop_reason,
                "requested_max_tokens": limit,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": _finite_number(getattr(result, "cost_usd", None)),
                "pricing_status": getattr(result, "pricing_status", None),
                "latency_ms": latency_ms,
            }
        )
        attempts.append(attempt)
        summary["ready"] = True
        _apply_result_fields(summary, result, attempt)
        if is_model_output_truncated(
            finish_reason=finish_reason,
            stop_reason=stop_reason,
            output_tokens=output_tokens,
            requested_max_tokens=limit,
        ):
            truncation = (
                "model response truncated before completion: "
                f"finish_reason={finish_reason} stop_reason={stop_reason} "
                f"output_tokens={output_tokens} requested_max_tokens={limit}"
            )
            attempt["outcome"] = "truncated"
            attempt["error"] = truncation
            summary["outcome"] = "truncated"
            summary["code"] = "truncated"
            summary["reason"] = truncation
            summary["valid"] = False
            summary["errors"].append(truncation)
            return _emit(summary, args.json_out)
        text = getattr(result, "text", "")
        try:
            source = extract_decision_source(text)
            if source:
                summary["decision_sha256"] = hashlib.sha256(source.encode("utf-8")).hexdigest()
            summary["source_tool_names"] = extract_literal_tool_references(source)
            summary["behavioral_observations"] = _validate_executable_source(
                source,
                contract,
                mold,
                product_id=product_id,
                version=version,
                rule_ids=list(rule_ids),
            )
        except Exception as exc:
            message = redact_text(str(exc))[:500]
            attempt["outcome"] = "invalid_output"
            attempt["error"] = message
            summary["outcome"] = "invalid_output"
            summary["code"] = "invalid_code"
            summary["reason"] = message
            summary["valid"] = False
            summary["errors"].append(message)
            return _emit(summary, args.json_out)
        if args.behavior_gate:
            gate_report = _run_behavioral_gate(
                source,
                mold,
                product_id=product_id,
                version=version,
            )
            summary["behavioral_gate"] = gate_report
            if gate_report.get("passed") is not True:
                attempt["outcome"] = "invalid_output"
                attempt["error"] = "behavioral gate failed"
                summary["outcome"] = "invalid_output"
                summary["code"] = "behavior_invalid"
                summary["reason"] = "generated decision module failed the behavioral gate"
                summary["valid"] = False
                summary["errors"].append(summary["reason"])
                return _emit(summary, args.json_out)
        summary["valid"] = True
        summary["outcome"] = "succeeded"
        summary["code"] = "valid"
        summary["reason"] = "generated non-clinic decision module is valid and executable"
        return _emit(summary, args.json_out)
    summary["ready"] = False
    summary["outcome"] = "failed"
    summary["code"] = "error"
    summary["reason"] = last_error_message or "model gateway probe failed"
    summary["errors"].append(summary["reason"])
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
