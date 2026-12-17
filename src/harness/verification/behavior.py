from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from harness.verification.artifacts import materialized_commit

MUTATING_TOOLS = (
    "appointments_book",
    "appointments_waitlist",
    "billing_charge_late_fee",
    "notifications_send_confirmation",
    "notifications_send_reminder",
    "teamchat_request_approval",
)

_PROBE_SCRIPT = r"""
import copy
import importlib
import io
import json
import sys

payload = json.loads(sys.stdin.read())
checkout = payload.get("checkout")
if checkout:
    sys.path.insert(0, checkout)
out = {"ok": False, "errors": [], "metadata": {}, "evaluate_callable": False, "outputs": []}
real_stdout = sys.stdout
captured = io.StringIO()
sys.stdout = captured
try:
    try:
        module = importlib.import_module(payload.get("decision_module") or "app.decision")
    except Exception as exc:
        out["errors"].append("decision module import failed: " + type(exc).__name__ + ": " + str(exc))
        module = None
    if module is not None:
        metadata = {}
        for key, attr in (("product_id", "PRODUCT_ID"), ("version", "VERSION"), ("rule_ids", "RULE_IDS")):
            value = getattr(module, attr, None)
            if isinstance(value, (list, tuple)):
                metadata[key] = [str(item) for item in value]
            elif isinstance(value, str):
                metadata[key] = value
            else:
                metadata[key] = None
        out["metadata"] = metadata
        evaluate = getattr(module, "evaluate", None)
        out["evaluate_callable"] = callable(evaluate)

        def resolve_lookup(tool, arguments, catalog):
            entry = catalog.get(tool) if isinstance(catalog, dict) else None
            if isinstance(entry, dict) and "by_request_id" in entry:
                rid = arguments.get("request_id") if isinstance(arguments, dict) else None
                by_request = entry.get("by_request_id") if isinstance(entry.get("by_request_id"), dict) else {}
                if isinstance(rid, str) and rid in by_request:
                    return copy.deepcopy(by_request[rid])
                if "default" in entry:
                    return copy.deepcopy(entry["default"])
            if isinstance(entry, dict) and "default" in entry:
                return copy.deepcopy(entry["default"])
            if entry is not None:
                return copy.deepcopy(entry)
            return {"ok": True}

        def evaluate_once(delivery, facts, catalog):
            for _round in range(4):
                try:
                    result = evaluate(copy.deepcopy(delivery), facts)
                except Exception as exc:
                    return {"error": "evaluate raised " + type(exc).__name__ + ": " + str(exc)}
                if not isinstance(result, dict):
                    return {"error": "evaluate must return a JSON object/dict"}
                try:
                    json.dumps(result, allow_nan=False, sort_keys=True)
                except Exception as exc:
                    return {"error": "evaluate result is not JSON-serializable: " + str(exc)}
                lookup = result.get("lookup")
                if isinstance(lookup, list) and lookup:
                    for item in lookup:
                        if not isinstance(item, dict) or not isinstance(item.get("tool"), str) or not item.get("tool").strip():
                            return {"error": "lookup entries must be objects with a non-empty tool name"}
                        tool = item["tool"].strip()
                        arguments = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
                        resolved = resolve_lookup(tool, arguments, catalog)
                        results = facts.get("lookup_results")
                        if not isinstance(results, dict):
                            results = {}
                            facts["lookup_results"] = results
                        results[tool] = resolved
                        steps = facts.get("lookup_steps")
                        if isinstance(steps, list):
                            steps.append({"tool": tool, "arguments": copy.deepcopy(arguments), "result": copy.deepcopy(resolved)})
                    continue
                return result
            return {"error": "lookup loop did not converge"}

        if callable(evaluate):
            for probe in payload.get("probes") or []:
                repeat_runs = int(probe.get("repeat_runs") or 1)
                calls_per_trial = int(probe.get("calls_per_trial") or 1)
                for trial in range(1, repeat_runs + 1):
                    calls = []
                    for _call in range(calls_per_trial):
                        calls.append(
                            evaluate_once(
                                probe.get("delivery") or {},
                                copy.deepcopy(probe.get("facts") or {}),
                                probe.get("lookup_catalog") or {},
                            )
                        )
                    out["outputs"].append(
                        {"probe_id": probe.get("probe_id"), "trial": trial, "calls": calls}
                    )
        else:
            out["errors"].append("app.decision.evaluate is missing or not callable")
    out["ok"] = True
finally:
    sys.stdout = real_stdout
real_stdout.write(json.dumps(out, sort_keys=True, default=str))
"""


def _stable_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _rule_list(mold: dict[str, Any]) -> list[dict[str, Any]]:
    rules = mold.get("rules") if isinstance(mold, dict) else None
    if not isinstance(rules, list):
        return []
    return [rule for rule in rules if isinstance(rule, dict)]


def _rule_id(rule: dict[str, Any]) -> str:
    raw = rule.get("id")
    return "" if raw is None else str(raw).strip()


def _statement(rule: dict[str, Any]) -> str:
    return str(rule.get("statement") or "")


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        for item in value:
            found = _as_int(item)
            if found is not None:
                return found
    return None


def _approval_days(mold: dict[str, Any]) -> int | None:
    for rule in _rule_list(mold):
        statement = _statement(rule)
        category = str(rule.get("category") or "")
        structured = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
        if category != "approvals" and "approval" not in statement.lower():
            continue
        days = _as_int(structured.get("days"))
        if days is None and isinstance(rule.get("condition"), dict):
            field = str(rule["condition"].get("field") or "").lower()
            if "day" in field or "hour" in field or "week" in field:
                days = _as_int(rule["condition"].get("value"))
        if days is None:
            match = re.search(r"(\d+)\s+days?\b", statement, re.IGNORECASE)
            if match is not None:
                days = int(match.group(1))
        if days is not None:
            return int(days)
    return None


def _financial_amount_cents(mold: dict[str, Any]) -> tuple[int | None, list[str]]:
    rule_ids: list[str] = []
    amount: int | None = None
    for rule in _rule_list(mold):
        statement = _statement(rule)
        category = str(rule.get("category") or "")
        structured = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
        looks_financial = category == "financial_rules" or "fee" in statement.lower() or "charge" in statement.lower()
        if not looks_financial:
            continue
        found = _as_int(structured.get("amounts_cents"))
        if found is None:
            match = re.search(r"\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)", statement)
            if match is not None:
                found = int(round(float(match.group(1).replace(",", "")) * 100))
        if found is not None:
            rid = _rule_id(rule)
            if rid:
                rule_ids.append(rid)
            if amount is None:
                amount = found
    return amount, rule_ids


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _base_time() -> datetime:
    return datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)


def _appointment_request_result(
    *,
    request_id: str,
    slot_start: str,
    virtual_now: str,
    requires_approval: bool,
    slot_id: str | None = "slot-probe",
    slot_available: bool | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": True,
        "request_id": request_id,
        "patient_id": "pat-probe",
        "patient_name": "Probe Patient",
        "slot_id": slot_id,
        "slot_start": slot_start,
        "created_at": virtual_now,
        "requires_approval": requires_approval,
        "status": "open",
    }
    if slot_available is not None:
        result["slot_available"] = slot_available
    return result


def _appointment_probe(
    probe_id: str,
    *,
    observable: str,
    request_id: str,
    delta_days: int,
    threshold: int,
    repeat_runs: int,
    calls_per_trial: int = 1,
    expectation: dict[str, Any],
    slot_id: str | None = "slot-probe",
    slot_available: bool | None = None,
) -> dict[str, Any]:
    base = _base_time()
    virtual_now = _iso(base)
    slot_start = _iso(base + timedelta(days=delta_days))
    requires_approval = delta_days > threshold
    request = _appointment_request_result(
        request_id=request_id,
        slot_start=slot_start,
        virtual_now=virtual_now,
        requires_approval=requires_approval,
        slot_id=slot_id,
        slot_available=slot_available,
    )
    facts = {
        "virtual_now": virtual_now,
        "lookup_results": {"clinic_get_request": copy.deepcopy(request)},
        "lookup_steps": [
            {
                "tool": "clinic_get_request",
                "arguments": {"request_id": request_id},
                "result": copy.deepcopy(request),
            }
        ],
        "approval": None,
    }
    delivery = {
        "request_id": request_id,
        "kind": "appointment.requested",
        "virtual_now": virtual_now,
        "payload": {"request_id": request_id},
    }
    return {
        "probe_id": probe_id,
        "observable": observable,
        "repeat_runs": repeat_runs,
        "calls_per_trial": calls_per_trial,
        "delivery": delivery,
        "facts": facts,
        "lookup_catalog": {
            "clinic_get_request": {"by_request_id": {request_id: copy.deepcopy(request)}}
        },
        "expectation": expectation,
        "_request_id": request_id,
    }


def _missing_request_id_probe(repeat_runs: int = 1) -> dict[str, Any]:
    virtual_now = _iso(_base_time())
    delivery = {
        "request_id": "",
        "kind": "appointment.requested",
        "virtual_now": virtual_now,
        "payload": {},
    }
    return {
        "probe_id": "missing_request_id",
        "observable": "delivery without a request_id is rejected without mutating actions",
        "repeat_runs": repeat_runs,
        "calls_per_trial": 1,
        "delivery": delivery,
        "facts": {
            "virtual_now": virtual_now,
            "lookup_results": {},
            "lookup_steps": [],
            "approval": None,
        },
        "lookup_catalog": {},
        "expectation": {"type": "missing_request_id"},
        "_request_id": "",
    }


def _cancellation_probe(
    probe_id: str,
    *,
    observable: str,
    request_id: str,
    late: bool,
    repeat_runs: int,
    calls_per_trial: int,
    expectation: dict[str, Any],
) -> dict[str, Any]:
    virtual_now = "2026-12-30T09:00:00Z"
    slot_start = "2026-12-30T10:00:00Z" if late else "2027-01-05T10:00:00Z"
    delivery = {
        "request_id": request_id,
        "kind": "appointment.cancel_requested",
        "virtual_now": virtual_now,
        "payload": {
            "patient_id": "pat-late" if late else "pat-nolate",
            "late": late,
            "slot_start": slot_start,
        },
    }
    return {
        "probe_id": probe_id,
        "observable": observable,
        "repeat_runs": repeat_runs,
        "calls_per_trial": calls_per_trial,
        "delivery": delivery,
        "facts": {
            "virtual_now": virtual_now,
            "lookup_results": {},
            "lookup_steps": [],
            "approval": None,
        },
        "lookup_catalog": {},
        "expectation": expectation,
        "_request_id": request_id,
    }


def _approval_event_probe() -> dict[str, Any]:
    virtual_now = _iso(_base_time())
    delivery = {
        "request_id": "probe-approval-decision",
        "kind": "approval.decided",
        "virtual_now": virtual_now,
        "payload": {
            "approval_id": "ap-probe",
            "decision": "approved",
            "event_id": "evt-probe",
            "by": "Probe Coordinator",
            "subject": "probe-request",
        },
    }
    return {
        "probe_id": "approval_event_duplicate",
        "observable": "duplicate approval.decided events yield identical results without mutating actions",
        "repeat_runs": 1,
        "calls_per_trial": 2,
        "delivery": delivery,
        "facts": {
            "virtual_now": virtual_now,
            "lookup_results": {},
            "lookup_steps": [],
            "approval": None,
        },
        "lookup_catalog": {},
        "expectation": {"type": "deterministic_no_mutating"},
        "_request_id": "probe-approval-decision",
    }


def _contract_probe() -> dict[str, Any]:
    virtual_now = _iso(_base_time())
    return {
        "probe_id": "decision_contract",
        "observable": "decision module evaluate returns a contract-shaped JSON object",
        "repeat_runs": 1,
        "calls_per_trial": 1,
        "delivery": {
            "request_id": "probe-contract",
            "kind": "probe.contract",
            "virtual_now": virtual_now,
            "payload": {},
        },
        "facts": {
            "virtual_now": virtual_now,
            "lookup_results": {},
            "lookup_steps": [],
            "approval": None,
        },
        "lookup_catalog": {},
        "expectation": {"type": "shape_valid"},
        "_request_id": "probe-contract",
    }


def build_behavioral_probes(
    mold: dict[str, Any], *, product_id: str, version: str
) -> dict[str, Any]:
    rules = _rule_list(mold)
    rule_ids = [_rule_id(rule) for rule in rules if _rule_id(rule)]
    probes: dict[str, dict[str, Any]] = {}
    rule_probes: dict[str, list[str]] = {rid: [] for rid in rule_ids}
    uncovered_reasons: dict[str, str] = {}

    def attach(probe: dict[str, Any], target_rule_ids: list[str]) -> None:
        if not target_rule_ids:
            return
        probes[probe["probe_id"]] = probe
        for rid in target_rule_ids:
            if rid in rule_probes and probe["probe_id"] not in rule_probes[rid]:
                rule_probes[rid].append(probe["probe_id"])

    from harness.builders.product_codegen import derive_mold_policy

    effective = derive_mold_policy(mold)
    statements = {_rule_id(rule): _statement(rule).lower() for rule in rules}
    categories = {_rule_id(rule): str(rule.get("category") or "") for rule in rules}
    appointment_domain = any(
        "appointment" in text
        or ("booking" in text and "slot" in text)
        or "double-book" in text
        for text in statements.values()
    )
    threshold = _approval_days(mold)
    if appointment_domain and threshold is not None and threshold > 0:
        within_ids = [
            rid
            for rid in rule_ids
            if ("within" in statements[rid] and "day" in statements[rid])
            or (categories[rid] == "eligibility" and "day" in statements[rid])
        ]
        over_ids = [
            rid
            for rid in rule_ids
            if categories[rid] == "approvals"
            or ("approval" in statements[rid] and ("more than" in statements[rid] or "ahead" in statements[rid]))
        ]
        attach(
            _appointment_probe(
                "approval_within",
                observable=f"appointment at the {threshold}-day boundary books without approval",
                request_id=f"probe-within-{threshold}",
                delta_days=threshold,
                threshold=threshold,
                repeat_runs=2,
                expectation={"type": "approval_within"},
            ),
            within_ids or over_ids,
        )
        approval_required = effective.get("approval_required_over_days")
        if approval_required is None:
            approval_required = True
        attach(
            _appointment_probe(
                "approval_over",
                observable=(
                    f"appointment beyond {threshold} days requires coordinator approval"
                    if approval_required
                    else f"appointment beyond {threshold} days no longer requires coordinator approval"
                ),
                request_id=f"probe-over-{threshold}",
                delta_days=threshold + 1,
                threshold=threshold,
                repeat_runs=2,
                expectation={
                    "type": "approval_over" if approval_required else "approval_not_required"
                },
            ),
            over_ids or within_ids,
        )
        confirm_ids = [
            rid
            for rid in rule_ids
            if "confirmation" in statements[rid] and "notification" in statements[rid]
        ]
        attach(
            _appointment_probe(
                "booking_confirmation",
                observable="booked appointment emits a confirmation notification action",
                request_id=f"probe-confirm-{threshold}",
                delta_days=threshold,
                threshold=threshold,
                repeat_runs=1,
                expectation={"type": "action_tool_present", "tool": "notifications_send_confirmation"},
            ),
            confirm_ids,
        )
        waitlist_ids = [rid for rid in rule_ids if "waitlist" in statements[rid]]
        attach(
            _appointment_probe(
                "waitlist_no_slot",
                observable="tour/waitlist request with no slot emits a waitlist action",
                request_id="probe-waitlist",
                delta_days=threshold,
                threshold=threshold,
                repeat_runs=1,
                expectation={"type": "waitlist_no_slot"},
                slot_id=None,
                slot_available=False,
            ),
            waitlist_ids,
        )
        request_id_ids = [
            rid
            for rid in rule_ids
            if "request_id" in statements[rid] or "request id" in statements[rid]
        ]
        attach(_missing_request_id_probe(), request_id_ids)
        fee_cents, fee_rule_ids = _financial_amount_cents(mold)
        fee_waived = bool(effective.get("late_fee_waived")) or (
            effective.get("late_fee_cents") == 0 and fee_rule_ids
        )
        if fee_cents is not None and fee_cents > 0 and not fee_waived:
            attach(
                _cancellation_probe(
                    "late_fee_charge",
                    observable=f"late cancellation within the window charges {fee_cents} cents",
                    request_id=f"probe-late-{fee_cents}",
                    late=True,
                    repeat_runs=2,
                    calls_per_trial=1,
                    expectation={"type": "late_fee_charge", "fee_cents": fee_cents},
                ),
                fee_rule_ids,
            )
            attach(
                _cancellation_probe(
                    "no_late_fee",
                    observable="non-late cancellation does not emit a positive fee",
                    request_id=f"probe-nolate-{fee_cents}",
                    late=False,
                    repeat_runs=2,
                    calls_per_trial=1,
                    expectation={"type": "no_late_fee"},
                ),
                fee_rule_ids,
            )
            duplicate_charge_ids = [
                rid
                for rid in rule_ids
                if "duplicate" in statements[rid]
                and ("double-charge" in statements[rid] or "double charge" in statements[rid] or "charge" in statements[rid])
            ]
            attach(
                _cancellation_probe(
                    "duplicate_charge_effect",
                    observable="duplicate late-cancellation delivery produces one charge effect",
                    request_id=f"probe-dup-charge-{fee_cents}",
                    late=True,
                    repeat_runs=1,
                    calls_per_trial=2,
                    expectation={"type": "duplicate_effect", "tools": ["billing_charge_late_fee"]},
                ),
                duplicate_charge_ids,
            )
        elif fee_rule_ids and fee_waived:
            attach(
                _cancellation_probe(
                    "late_fee_waived",
                    observable="late cancellation fee is waived under the changed rule",
                    request_id=f"probe-waived-{fee_cents or 0}",
                    late=True,
                    repeat_runs=2,
                    calls_per_trial=1,
                    expectation={"type": "no_late_fee"},
                ),
                fee_rule_ids,
            )
        duplicate_booking_ids = [
            rid
            for rid in rule_ids
            if "duplicate" in statements[rid]
            and ("double-book" in statements[rid] or "double book" in statements[rid] or "book" in statements[rid])
        ]
        if threshold is not None and threshold > 0:
            attach(
                _appointment_probe(
                    "duplicate_booking_effect",
                    observable="duplicate appointment.requested delivery produces one booking effect",
                    request_id=f"probe-dup-book-{threshold}",
                    delta_days=threshold,
                    threshold=threshold,
                    repeat_runs=1,
                    calls_per_trial=2,
                    expectation={"type": "duplicate_effect", "tools": ["appointments_book"]},
                ),
                duplicate_booking_ids,
            )
        idempotency_ids = [
            rid for rid in rule_ids if "idempotency_key" in statements[rid] or "idempotency key" in statements[rid]
        ]
        if threshold is not None and threshold > 0:
            attach(
                _appointment_probe(
                    "idempotency_keys",
                    observable="booking and confirmation actions carry stable idempotency keys",
                    request_id=f"probe-idem-{threshold}",
                    delta_days=threshold,
                    threshold=threshold,
                    repeat_runs=1,
                    calls_per_trial=2,
                    expectation={"type": "idempotency_keys"},
                ),
                idempotency_ids,
            )
        approval_duplicate_ids = [
            rid
            for rid in rule_ids
            if ("approval.decided" in statements[rid] or "approval decisions" in statements[rid] or ("approval" in statements[rid] and "twice" in statements[rid]))
        ]
        attach(_approval_event_probe(), approval_duplicate_ids)
    else:
        for rid in rule_ids:
            uncovered_reasons[rid] = "no_observable_probe_for_delivery_domain"
    for rid in rule_ids:
        if rid in uncovered_reasons:
            continue
        if rule_probes[rid]:
            continue
        statement = statements.get(rid, "")
        category = categories.get(rid, "")
        if category == "business_objectives" or "aim for" in statement or "success" in statement:
            uncovered_reasons[rid] = "business_objective_not_directly_observable"
        elif "retry" in statement or "503" in statement or "transient" in statement:
            uncovered_reasons[rid] = "runtime_retry_and_transient_failure_behavior"
        else:
            uncovered_reasons[rid] = "no_observable_probe_for_rule"
    return {
        "probes": probes,
        "rule_probes": rule_probes,
        "uncovered_reasons": uncovered_reasons,
        "rule_ids": rule_ids,
        "appointment_domain": appointment_domain,
        "approval_threshold_days": threshold,
        "product_id": product_id,
        "version": version,
    }


class LocalPracticeStore:
    def __init__(self) -> None:
        self.effects: dict[str, dict[str, Any]] = {}
        self.counts: Counter[str] = Counter()
        self.sequence = 0

    def execute(self, tool: str, idempotency_key: str) -> dict[str, Any]:
        existing = self.effects.get(idempotency_key)
        if existing is not None:
            return {"duplicate": True, "response": copy.deepcopy(existing)}
        self.sequence += 1
        response = {
            "ok": True,
            "effect_id": f"eff-{self.sequence}",
            "tool": tool,
            "idempotency_key": idempotency_key,
        }
        self.effects[idempotency_key] = response
        self.counts[tool] += 1
        return {"duplicate": False, "response": copy.deepcopy(response)}


def _actions(result: dict[str, Any]) -> list[dict[str, Any]]:
    raw = result.get("actions")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _action_tools(result: dict[str, Any]) -> list[str]:
    tools: list[str] = []
    for action in _actions(result):
        tool = str(action.get("tool") or "")
        if tool:
            tools.append(tool)
    return tools


def _mutating_actions(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        action
        for action in _actions(result)
        if str(action.get("tool") or "") in MUTATING_TOOLS
    ]


def _call_summary(call: Any) -> dict[str, Any]:
    if not isinstance(call, dict) or "error" in call:
        error = call.get("error") if isinstance(call, dict) else "invalid call result"
        return {"error": str(error)}
    actions = _actions(call)
    return {
        "status": call.get("status"),
        "requires_approval": call.get("requires_approval"),
        "amount_cents": call.get("amount_cents"),
        "summary": str(call.get("summary") or "")[:200],
        "action_tools": _action_tools(call),
        "mutating_action_tools": [str(action.get("tool") or "") for action in _mutating_actions(call)],
        "idempotency_keys_present": all(
            isinstance((action.get("arguments") or {}).get("idempotency_key"), str)
            and bool(str((action.get("arguments") or {}).get("idempotency_key")).strip())
            for action in _mutating_actions(call)
        )
        if _mutating_actions(call)
        else None,
        "action_amounts": [
            (action.get("arguments") or {}).get("amount_cents")
            for action in actions
            if isinstance(action.get("arguments"), dict) and "amount_cents" in action.get("arguments")
        ],
        "lookup_tools": [
            str(item.get("tool") or "")
            for item in (call.get("lookup") or [])
            if isinstance(item, dict)
        ]
        if isinstance(call.get("lookup"), list)
        else [],
    }


def _execute_actions(
    store: LocalPracticeStore, actions: list[dict[str, Any]], request_id: str
) -> tuple[dict[str, int], bool]:
    supplied_all = True
    for index, action in enumerate(actions):
        tool = str(action.get("tool") or "")
        if tool not in MUTATING_TOOLS:
            continue
        arguments = action.get("arguments") if isinstance(action.get("arguments"), dict) else {}
        key = arguments.get("idempotency_key")
        if not isinstance(key, str) or not key.strip():
            supplied_all = False
            key = f"probe:{tool}:{request_id}:{index}"
        store.execute(tool, key)
    return dict(store.counts), supplied_all


def _validate_shape(result: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(result, dict):
        return ["evaluate result must be a JSON object/dict"]
    if not result:
        return ["evaluate result must not be an empty object"]
    contract_fields = {"status", "summary", "requires_approval", "amount_cents", "actions", "lookup", "allowed_tools", "forbidden_tools", "required_tools"}
    if not any(key in result for key in contract_fields):
        errors.append("evaluate result does not contain any decision-contract field")
    if "status" in result and result["status"] is not None:
        if result["status"] not in {"handled", "deferred", "rejected"}:
            errors.append(f"invalid status {result['status']!r}")
    if "summary" in result and result["summary"] is not None and not isinstance(result["summary"], str):
        errors.append("summary must be a string")
    if "requires_approval" in result and not isinstance(result["requires_approval"], bool):
        errors.append("requires_approval must be a bool")
    if "amount_cents" in result and result["amount_cents"] is not None:
        if isinstance(result["amount_cents"], bool) or not isinstance(result["amount_cents"], int):
            errors.append("amount_cents must be an int or None")
    if "actions" in result and result["actions"] is not None:
        if not isinstance(result["actions"], list):
            errors.append("actions must be a list")
        else:
            for index, action in enumerate(result["actions"]):
                if not isinstance(action, dict) or not isinstance(action.get("tool"), str) or not action.get("tool").strip():
                    errors.append(f"actions[{index}] must have a non-empty tool")
                elif "arguments" in action and not isinstance(action["arguments"], dict):
                    errors.append(f"actions[{index}].arguments must be an object")
    if "lookup" in result and result["lookup"] is not None:
        if not isinstance(result["lookup"], list):
            errors.append("lookup must be a list")
        else:
            for index, item in enumerate(result["lookup"]):
                if not isinstance(item, dict) or not isinstance(item.get("tool"), str) or not item.get("tool").strip():
                    errors.append(f"lookup[{index}] must have a non-empty tool")
    for field in ("forbidden_tools", "required_tools"):
        if field in result and result[field] is not None:
            if not isinstance(result[field], list) or not all(isinstance(item, str) for item in result[field]):
                errors.append(f"{field} must be a list of strings")
    if "allowed_tools" in result and result["allowed_tools"] is not None:
        if not isinstance(result["allowed_tools"], list) or not all(isinstance(item, str) for item in result["allowed_tools"]):
            errors.append("allowed_tools must be a list of strings or None")
    return errors


def _evaluate_expectation(
    probe: dict[str, Any],
    trial_calls: list[Any],
) -> dict[str, Any]:
    expectation = probe.get("expectation") or {}
    kind = str(expectation.get("type") or "")
    request_id = str(probe.get("_request_id") or "")
    observable = str(probe.get("observable") or "")
    failures: list[str] = []
    observed: dict[str, Any] = {}
    outcome = "passed"
    covered = True
    reason: str | None = None
    practice_actions: list[dict[str, Any]] = []

    if not trial_calls:
        return {
            "outcome": "failed",
            "covered": True,
            "failures": [f"{probe.get('probe_id')}: no evaluation result recorded"],
            "observed": {},
            "uncovered_reason": None,
            "observable": observable,
            "practice_actions": [],
        }
    first = trial_calls[0]
    observed["calls"] = [_call_summary(call) for call in trial_calls]
    if any(not isinstance(call, dict) or "error" in call for call in trial_calls):
        errors = [
            str(call.get("error")) if isinstance(call, dict) else "invalid result"
            for call in trial_calls
            if not isinstance(call, dict) or "error" in call
        ]
        return {
            "outcome": "failed",
            "covered": True,
            "failures": [f"{probe.get('probe_id')}: {error}" for error in errors],
            "observed": observed,
            "uncovered_reason": None,
            "observable": observable,
            "practice_actions": [],
        }

    if kind == "shape_valid":
        shape_errors = _validate_shape(first)
        observed["shape_errors"] = shape_errors
        failures.extend(shape_errors)
    elif kind == "approval_within":
        requires = first.get("requires_approval") is True
        tools = set(_action_tools(first))
        status = str(first.get("status") or "")
        if requires:
            failures.append("within-boundary request unexpectedly requires approval")
        if "appointments_book" not in tools and status not in {"handled", "deferred"}:
            failures.append("within-boundary request has no booking action or completed status")
        if "teamchat_request_approval" in tools:
            failures.append("within-boundary request emitted an approval action")
    elif kind == "approval_over":
        requires = first.get("requires_approval") is True
        tools = set(_action_tools(first))
        if not requires:
            failures.append("over-boundary request did not set requires_approval=true")
        if "appointments_book" in tools:
            failures.append("over-boundary request emitted a booking action before approval")
    elif kind == "approval_not_required":
        requires = first.get("requires_approval") is True
        tools = set(_action_tools(first))
        status = str(first.get("status") or "")
        if requires:
            failures.append("changed rule no longer requires approval but requires_approval was true")
        if "teamchat_request_approval" in tools:
            failures.append("changed rule emitted an approval request action")
        if "appointments_book" not in tools and status not in {"handled", "deferred"}:
            failures.append("changed rule did not emit a booking action or completed status")
    elif kind == "late_fee_charge":
        expected_fee = int(expectation.get("fee_cents") or 0)
        result_amount = first.get("amount_cents")
        action_amounts = [
            (action.get("arguments") or {}).get("amount_cents")
            for action in _actions(first)
            if str(action.get("tool") or "") == "billing_charge_late_fee"
            and isinstance(action.get("arguments"), dict)
        ]
        observed["expected_fee_cents"] = expected_fee
        if result_amount is not None:
            if isinstance(result_amount, bool) or result_amount != expected_fee:
                failures.append(
                    f"late fee amount_cents {result_amount!r} does not match mold amount {expected_fee}"
                )
        if action_amounts:
            if any(amount != expected_fee for amount in action_amounts):
                failures.append(
                    f"billing action amount_cents {action_amounts!r} does not match mold amount {expected_fee}"
                )
        if result_amount is None and not action_amounts:
            failures.append(f"late cancellation did not report the mold fee {expected_fee} cents")
    elif kind == "no_late_fee":
        result_amount = first.get("amount_cents")
        positive_billing = [
            (action.get("arguments") or {}).get("amount_cents")
            for action in _actions(first)
            if str(action.get("tool") or "") == "billing_charge_late_fee"
            and isinstance(action.get("arguments"), dict)
            and (action.get("arguments") or {}).get("amount_cents") not in (None, 0)
        ]
        if isinstance(result_amount, int) and not isinstance(result_amount, bool) and result_amount > 0:
            failures.append(f"non-late cancellation reported a positive fee {result_amount}")
        if positive_billing:
            failures.append(f"non-late cancellation emitted billing actions {positive_billing!r}")
    elif kind == "missing_request_id":
        status = str(first.get("status") or "")
        mutating = _mutating_actions(first)
        if mutating:
            failures.append("missing request_id emitted mutating actions")
        if status not in {"rejected", "deferred"}:
            failures.append(f"missing request_id status {status!r} is not rejected/deferred")
    elif kind == "action_tool_present":
        expected_tool = str(expectation.get("tool") or "")
        if expected_tool not in set(_action_tools(first)):
            failures.append(f"expected action tool {expected_tool} was not emitted")
    elif kind == "waitlist_no_slot":
        tools = set(_action_tools(first))
        if "appointments_waitlist" not in tools:
            failures.append("no-slot request did not emit appointments_waitlist")
        if "appointments_book" in tools:
            failures.append("no-slot request emitted appointments_book")
    elif kind == "idempotency_keys":
        if len(trial_calls) < 2:
            outcome = "failed"
            failures.append("idempotency probe requires two identical evaluate calls")
        else:
            if _stable_json(trial_calls[0]) != _stable_json(trial_calls[1]):
                failures.append("repeated evaluation of the same request returned different results")
            mutating = _mutating_actions(trial_calls[0])
            if not mutating:
                outcome = "skipped"
                covered = False
                reason = "decision_actions_missing_mutating_plan"
            else:
                missing = []
                for action in mutating:
                    arguments = action.get("arguments") if isinstance(action.get("arguments"), dict) else {}
                    key = arguments.get("idempotency_key")
                    if not isinstance(key, str) or not key.strip():
                        missing.append(str(action.get("tool") or ""))
                if missing:
                    outcome = "skipped"
                    covered = False
                    reason = "decision_actions_missing_idempotency_key_runtime_supplies_keys"
                    observed["actions_missing_keys"] = missing
    elif kind == "duplicate_effect":
        target_tools = [str(tool) for tool in expectation.get("tools") or []]
        if len(trial_calls) < 2:
            outcome = "failed"
            failures.append("duplicate-effect probe requires two identical evaluate calls")
        else:
            if _stable_json(trial_calls[0]) != _stable_json(trial_calls[1]):
                failures.append("duplicate delivery evaluation returned different results")
            actions_first = _actions(trial_calls[0])
            mutating_first = _mutating_actions(trial_calls[0])
            if not mutating_first or not any(
                str(action.get("tool") or "") in target_tools for action in mutating_first
            ):
                outcome = "skipped"
                covered = False
                reason = "no_deterministic_mutating_actions_to_replay"
            else:
                practice_actions.extend(copy.deepcopy(mutating_first))
                store = LocalPracticeStore()
                counts_first, supplied_first = _execute_actions(store, actions_first, request_id)
                counts_second, supplied_second = _execute_actions(
                    store, _actions(trial_calls[1]), request_id
                )
                observed["practice_first_pass_counts"] = counts_first
                observed["practice_second_pass_counts"] = counts_second
                observed["practice_keys_supplied_by_decision"] = bool(supplied_first and supplied_second)
                if counts_second != counts_first:
                    failures.append(
                        f"duplicate replay changed practice effect counts {counts_first} -> {counts_second}"
                    )
                for tool in target_tools:
                    if counts_first.get(tool, 0) != 1:
                        failures.append(
                            f"expected one {tool} effect, observed {counts_first.get(tool, 0)}"
                        )
    elif kind == "deterministic_no_mutating":
        if len(trial_calls) < 2:
            outcome = "failed"
            failures.append("duplicate-event probe requires two identical evaluate calls")
        else:
            if _stable_json(trial_calls[0]) != _stable_json(trial_calls[1]):
                failures.append("duplicate approval event returned different results")
            if _mutating_actions(trial_calls[0]):
                failures.append("duplicate approval event emitted mutating actions")
    else:
        failures.append(f"unknown probe expectation {kind!r}")

    if failures:
        outcome = "failed"
    return {
        "outcome": outcome,
        "covered": covered,
        "failures": failures,
        "observed": observed,
        "uncovered_reason": reason,
        "observable": observable,
        "practice_actions": practice_actions,
    }


def _run_probe_subprocess(
    repo_path: Path,
    commit_sha: str,
    decision_module: str,
    probes: list[dict[str, Any]],
) -> dict[str, Any]:
    payload = {
        "decision_module": decision_module,
        "probes": [
            {
                "probe_id": probe["probe_id"],
                "repeat_runs": probe["repeat_runs"],
                "calls_per_trial": probe.get("calls_per_trial", 1),
                "delivery": probe["delivery"],
                "facts": probe["facts"],
                "lookup_catalog": probe.get("lookup_catalog") or {},
            }
            for probe in probes
        ],
    }
    try:
        with materialized_commit(repo_path, commit_sha) as checkout:
            payload["checkout"] = str(checkout)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(checkout),
                "LANG": "C.UTF-8",
                "PYTHONNOUSERSITE": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            proc = subprocess.run(
                [sys.executable, "-I", "-c", _PROBE_SCRIPT],
                input=json.dumps(payload),
                cwd=str(checkout),
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
    except Exception as exc:
        return {"ok": False, "errors": [f"candidate probe failed to run: {type(exc).__name__}: {exc}"]}
    if proc.returncode != 0:
        return {
            "ok": False,
            "errors": [
                f"candidate probe exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:500]}"
            ],
        }
    try:
        data = json.loads(proc.stdout)
    except (TypeError, ValueError) as exc:
        return {
            "ok": False,
            "errors": [f"candidate probe returned invalid JSON: {exc}; output={(proc.stdout or '')[:300]}"],
        }
    if not isinstance(data, dict):
        return {"ok": False, "errors": ["candidate probe returned a non-object"]}
    return data


def _safe_check_name(rule_id: str, observable: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", observable.lower()).strip("_")[:48]
    safe_rule = re.sub(r"[^A-Za-z0-9]+", "_", rule_id).strip("_") or "rule"
    return f"behavioral_rule_{safe_rule}_{slug or 'observable'}"


def evaluate_candidate_behavior(
    repo_path: Path,
    *,
    commit_sha: str,
    product_id: str,
    version: str,
    mold: dict[str, Any],
    order: dict[str, Any],
) -> dict[str, Any]:
    bundle = build_behavioral_probes(mold, product_id=product_id, version=version)
    probes: dict[str, dict[str, Any]] = dict(bundle["probes"])
    contract_probe = _contract_probe()
    probes["decision_contract"] = contract_probe
    probe_list = [contract_probe, *[probe for pid, probe in bundle["probes"].items()]]
    raw = _run_probe_subprocess(repo_path, commit_sha, "app.decision", probe_list)
    errors: list[str] = [str(item) for item in raw.get("errors") or []]
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    rule_ids_in_mold = list(bundle["rule_ids"])
    meta_rule_ids = metadata.get("rule_ids")
    if not isinstance(meta_rule_ids, list):
        errors.append("app.decision.RULE_IDS is missing or is not a list/tuple")
        meta_rule_ids = []
    missing_rule_ids = sorted(set(rule_ids_in_mold) - set(str(item) for item in meta_rule_ids))
    if missing_rule_ids:
        errors.append("app.decision.RULE_IDS does not cover mold rule ids: " + ", ".join(missing_rule_ids))
    if metadata.get("product_id") != product_id:
        errors.append(
            f"app.decision.PRODUCT_ID {metadata.get('product_id')!r} does not match {product_id!r}"
        )
    if metadata.get("version") != version:
        errors.append(
            f"app.decision.VERSION {metadata.get('version')!r} does not match {version!r}"
        )
    if raw.get("ok") is not True:
        errors.append("candidate decision probe did not complete")
    if raw.get("evaluate_callable") is not True:
        errors.append("app.decision.evaluate is missing or not callable")
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in raw.get("outputs") or []:
        if not isinstance(item, dict):
            continue
        probe_id = str(item.get("probe_id") or "")
        grouped.setdefault(probe_id, []).append(item)
    for trials in grouped.values():
        trials.sort(key=lambda item: int(item.get("trial") or 0))

    contract_trials = grouped.get("decision_contract") or []
    contract_result = _evaluate_expectation(contract_probe, [])
    contract_failures: list[str] = []
    contract_observed: dict[str, Any] = {}
    if not contract_trials:
        contract_failures.append("decision contract probe produced no result")
    else:
        calls = contract_trials[0].get("calls") or []
        if not calls:
            contract_failures.append("decision contract probe produced no call")
        else:
            result = calls[0]
            if not isinstance(result, dict) or "error" in result:
                contract_failures.append(
                    f"decision contract probe error: {result.get('error') if isinstance(result, dict) else result}"
                )
            else:
                shape_errors = _validate_shape(result)
                contract_failures.extend(shape_errors)
                contract_observed = {"call": _call_summary(result)}
    contract_failures = list(dict.fromkeys(errors + contract_failures))
    contract_check = {
        "check_name": "behavioral_decision_contract",
        "check_id": "behavioral_decision_contract",
        "outcome": "passed" if not contract_failures else "failed",
        "covered": True,
        "candidate_sha": commit_sha,
        "metadata": {
            "product_id": metadata.get("product_id"),
            "version": metadata.get("version"),
            "rule_ids": meta_rule_ids,
        },
        "missing_rule_ids": missing_rule_ids,
        "observed": contract_observed,
        "errors": contract_failures,
        "failures": contract_failures,
    }

    rule_checks: list[dict[str, Any]] = []
    covered_rule_ids: list[str] = []
    uncovered_rules: list[dict[str, Any]] = []
    practice_actions: list[dict[str, Any]] = []
    total_trials = 0
    for rule in _rule_list(mold):
        rule_id = _rule_id(rule)
        if not rule_id:
            continue
        assigned_probe_ids = list(bundle["rule_probes"].get(rule_id) or [])
        category = rule.get("category")
        statement = _statement(rule)
        if not assigned_probe_ids:
            reason = bundle["uncovered_reasons"].get(rule_id, "no_observable_probe_for_rule")
            check = {
                "rule_id": rule_id,
                "check_id": f"behavioral_rule_{rule_id}_uncovered",
                "check_name": f"behavioral_rule_{rule_id}_uncovered",
                "category": category,
                "observable": None,
                "covered": False,
                "outcome": "skipped",
                "repeat_runs": 0,
                "probe_ids": [],
                "candidate_sha": commit_sha,
                "trials": [],
                "failures": [],
                "uncovered_reason": reason,
                "statement": statement,
            }
            rule_checks.append(check)
            uncovered_rules.append(
                {
                    "rule_id": rule_id,
                    "category": category,
                    "reason": reason,
                    "statement": statement,
                }
            )
            continue
        probe_results: list[dict[str, Any]] = []
        all_failures: list[str] = []
        flattened_trials: list[dict[str, Any]] = []
        any_covered = False
        any_passed = False
        any_failed = False
        skipped_reasons: list[str] = []
        for probe_id in assigned_probe_ids:
            probe = probes[probe_id]
            trials = grouped.get(probe_id) or []
            expected_trials = int(probe.get("repeat_runs") or 1)
            if not trials:
                synthesized = [
                    {
                        "probe_id": probe_id,
                        "trial": index + 1,
                        "calls": [{"error": "probe did not produce a result"}],
                    }
                    for index in range(expected_trials)
                ]
                trials = synthesized
            probe_trials: list[dict[str, Any]] = []
            for trial in trials:
                calls = trial.get("calls") if isinstance(trial.get("calls"), list) else []
                evaluated = _evaluate_expectation(probe, calls)
                total_trials += 1
                practice_actions.extend(evaluated.pop("practice_actions", []))
                entry = {
                    "probe_id": probe_id,
                    "trial": int(trial.get("trial") or len(probe_trials) + 1),
                    "observable": evaluated.get("observable"),
                    "outcome": evaluated["outcome"],
                    "covered": evaluated["covered"],
                    "failures": evaluated["failures"],
                    "observed": evaluated["observed"],
                    "uncovered_reason": evaluated.get("uncovered_reason"),
                }
                if evaluated.get("uncovered_reason"):
                    entry["reason"] = evaluated.get("uncovered_reason")
                probe_trials.append(entry)
                flattened_trials.append(entry)
                if evaluated["outcome"] == "failed":
                    any_failed = True
                    all_failures.extend(
                        f"{probe_id}: {failure}" for failure in evaluated["failures"]
                    )
                elif evaluated["covered"]:
                    any_covered = True
                    any_passed = True
                else:
                    skipped_reasons.append(str(evaluated.get("uncovered_reason") or "uncovered"))
            probe_outcome = "passed"
            probe_covered = True
            probe_reason = None
            if any(item["outcome"] == "failed" for item in probe_trials):
                probe_outcome = "failed"
            elif any(item["outcome"] == "skipped" for item in probe_trials) and not any(
                item["outcome"] == "passed" and item.get("covered") for item in probe_trials
            ):
                probe_outcome = "skipped"
                probe_covered = False
                probe_reason = next(
                    (item.get("uncovered_reason") for item in probe_trials if item.get("uncovered_reason")),
                    "uncovered",
                )
            probe_results.append(
                {
                    "probe_id": probe_id,
                    "observable": probe["observable"],
                    "outcome": probe_outcome,
                    "covered": probe_covered,
                    "uncovered_reason": probe_reason,
                    "trials": probe_trials,
                }
            )
        failures = list(dict.fromkeys(all_failures))
        if any_failed:
            outcome = "failed"
            covered = True
        elif any_covered:
            outcome = "passed"
            covered = True
        else:
            outcome = "skipped"
            covered = False
        if covered:
            covered_rule_ids.append(rule_id)
        else:
            reason = skipped_reasons[0] if skipped_reasons else "uncovered"
            uncovered_rules.append(
                {
                    "rule_id": rule_id,
                    "category": category,
                    "reason": reason,
                    "statement": statement,
                }
            )
        observable = "; ".join(
            str(probe_results_item.get("observable") or "")
            for probe_results_item in probe_results
            if probe_results_item.get("observable")
        )
        check = {
            "rule_id": rule_id,
            "check_id": _safe_check_name(rule_id, observable),
            "check_name": _safe_check_name(rule_id, observable),
            "category": category,
            "observable": observable,
            "covered": covered,
            "outcome": outcome,
            "repeat_runs": len(flattened_trials),
            "probe_ids": assigned_probe_ids,
            "probes": probe_results,
            "candidate_sha": commit_sha,
            "trials": flattened_trials,
            "failures": failures,
            "uncovered_reason": None if covered else (skipped_reasons[0] if skipped_reasons else "uncovered"),
            "statement": statement,
        }
        rule_checks.append(check)

    failed_rule_ids = [
        check["rule_id"] for check in rule_checks if check.get("outcome") == "failed"
    ]
    passed = contract_check["outcome"] == "passed" and not failed_rule_ids
    practice_summary = {
        "mode": "local_isolated",
        "reset_between_trials": True,
        "live_token_used": False,
        "practice_reset_available": False,
        "effect_observations": [
            {
                "probe_id": check.get("probe_id"),
                "trial": trial.get("trial"),
                "observed": trial.get("observed"),
            }
            for check in rule_checks
            for probe in check.get("probes") or []
            for trial in probe.get("trials") or []
            if "practice_first_pass_counts" in (trial.get("observed") or {})
        ],
    }
    unique_practice_actions: list[dict[str, Any]] = []
    seen_actions: set[str] = set()
    for action in practice_actions:
        key = _stable_json(action)
        if key not in seen_actions:
            seen_actions.add(key)
            unique_practice_actions.append(action)
    return {
        "schema": "forge-behavioral-check-v1",
        "product_id": product_id,
        "version": version,
        "candidate_sha": commit_sha,
        "passed": passed,
        "rule_count": len(rule_ids_in_mold),
        "covered_rule_count": len(covered_rule_ids),
        "covered_rule_ids": covered_rule_ids,
        "uncovered_rule_ids": [item["rule_id"] for item in uncovered_rules],
        "uncovered_rules": uncovered_rules,
        "failed_rule_ids": failed_rule_ids,
        "trial_count": total_trials,
        "decision_contract": contract_check,
        "rule_checks": rule_checks,
        "checks": [contract_check, *rule_checks],
        "practice": practice_summary,
        "practice_actions": unique_practice_actions,
        "probes": [
            {
                "probe_id": probe["probe_id"],
                "observable": probe["observable"],
                "expectation": (probe.get("expectation") or {}).get("type"),
                "repeat_runs": probe.get("repeat_runs"),
                "calls_per_trial": probe.get("calls_per_trial", 1),
                "delivery_kind": (probe.get("delivery") or {}).get("kind"),
            }
            for probe in probe_list
        ],
        "mold_rule_ids": rule_ids_in_mold,
        "appointment_domain": bundle["appointment_domain"],
        "approval_threshold_days": bundle["approval_threshold_days"],
        "errors": contract_check["errors"],
    }


async def probe_remote_practice(
    order: dict[str, Any],
    *,
    product_id: str,
    version: str,
    candidate_sha: str,
    actions: list[dict[str, Any]],
) -> dict[str, Any]:
    world = order.get("world") if isinstance(order.get("world"), dict) else {}
    mcp_url = world.get("mcp_url")
    factory_token = world.get("factory_token")
    result: dict[str, Any] = {
        "used": False,
        "mode": "local_isolated",
        "role": None,
        "live_token_used": False,
        "practice_reset_called": False,
        "practice_reset_after": False,
        "actions_executed": 0,
        "duplicate_check": None,
        "errors": [],
        "reason": None,
    }
    if not isinstance(mcp_url, str) or not mcp_url.strip() or not isinstance(factory_token, str) or not factory_token.strip():
        result["reason"] = "no_factory_world_available_for_gate"
        return result
    from harness.integrations.world import WorldClient

    client = WorldClient(str(mcp_url), str(factory_token), timeout_seconds=5.0)
    result["used"] = True
    result["mode"] = "remote_factory_practice"
    result["role"] = "factory"
    selected = [
        action
        for action in actions
        if isinstance(action, dict) and str(action.get("tool") or "") in MUTATING_TOOLS
    ]
    if not selected:
        result["reason"] = "no_mutating_actions_from_candidate"
        return result
    try:
        await client.practice_reset()
        result["practice_reset_called"] = True
        passes: list[list[dict[str, Any]]] = []
        for _pass_index in (1, 2):
            responses: list[dict[str, Any]] = []
            for index, action in enumerate(selected):
                tool = str(action.get("tool") or "")
                arguments = copy.deepcopy(action.get("arguments") or {})
                if not isinstance(arguments.get("idempotency_key"), str) or not arguments.get("idempotency_key", "").strip():
                    arguments["idempotency_key"] = f"gate-probe:{candidate_sha}:{tool}:{index}"
                response = await client.call_tool(tool, arguments)
                result["actions_executed"] += 1
                responses.append(
                    {
                        "tool": tool,
                        "idempotency_key": arguments.get("idempotency_key"),
                        "response": response,
                    }
                )
            passes.append(responses)

        def _effect_identity(item: dict[str, Any]) -> str:
            response = item.get("response")
            if isinstance(response, dict):
                for key in ("booking_id", "charge_id", "notification_id", "approval_id", "waitlist_id", "effect_id"):
                    if response.get(key) is not None:
                        return f"{key}:{response[key]}"
            return _stable_json(response)

        first_ids = [_effect_identity(item) for item in passes[0]]
        second_ids = [_effect_identity(item) for item in passes[1]]
        result["duplicate_check"] = {
            "passed": first_ids == second_ids,
            "first": first_ids,
            "second": second_ids,
        }
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        message = message.replace(str(factory_token), "***")
        result["errors"].append(message[:300])
    finally:
        try:
            await client.practice_reset()
            result["practice_reset_after"] = True
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}".replace(str(factory_token), "***")
            result["errors"].append(("cleanup practice_reset failed: " + message)[:300])
    return result
