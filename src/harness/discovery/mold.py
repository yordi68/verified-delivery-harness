"""Traceable, versioned mold generation and comparison.

A mold is the JSON-serializable source of truth for a generated product.  Every
rule or decision in it either cites a real recorded conversation or is an
explicitly marked default with a rationale and a risk.  This module is
self-contained (stdlib only) so discovery, builders, examiners and change
orders can all use the same contract.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

MOLD_SCHEMA_VERSION = "1"

REQUIRED_MOLD_FIELDS = (
    "client_name",
    "product_id",
    "version",
    "mold_schema_version",
    "kind",
    "order_id",
    "run_id",
    "status",
    "created_at",
    "updated_at",
    "source_request",
    "business_objectives",
    "stakeholders",
    "delivery_types",
    "input_schema",
    "output_schema",
    "rules",
    "rule_precedence",
    "approval_workflows",
    "financial_calculations",
    "service_contracts",
    "error_handling_rules",
    "defaults_and_assumptions",
    "success_metrics",
    "outstanding_uncertainties",
    "change_history",
    "discovery",
    "conversation_refs",
)

_MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_MONTH_PATTERN = (
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
)

_UNSET = object()


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------


def _now(now: str | None = None) -> str:
    if now is not None and str(now).strip():
        return str(now)
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        return None
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return None
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"-?\d+", text):
            return int(text)
    return None


def _normalize_cid(value: Any) -> Any:
    """Return an int conversation id when int-like, else the original value."""
    number = _as_int(value)
    if number is not None:
        return number
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return value


def _int_cents(value: Any) -> int | None:
    """Coerce an already-in-cents value (from structured facts) to int."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value)) if value.is_integer() else int(round(value))
    if isinstance(value, Decimal):
        return int(value.to_integral_value(rounding=ROUND_HALF_UP))
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if re.fullmatch(r"-?\d+", text):
            return int(text)
        try:
            return int(Decimal(text).to_integral_value(rounding=ROUND_HALF_UP))
        except (InvalidOperation, ValueError):
            return None
    return None


def _dollars_to_cents(raw: str) -> int | None:
    cleaned = str(raw).replace("$", "").replace(",", "").strip()
    if not cleaned:
        return None
    try:
        amount = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _format_dollars(cents: int | None) -> str:
    if cents is None:
        return "unknown"
    if cents % 100 == 0:
        return str(cents // 100)
    return f"{cents / 100:.2f}"


def _coerce_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "yes", "1", "inclusive", "exempt", "required", "require", "allowed"}:
            return True
        if text in {"false", "no", "0", "exclusive", "not exempt", "not required", "none", "never"}:
            return False
    return None


def _truthy_bool(value: Any) -> bool:
    result = _coerce_bool(value)
    return bool(result)


def _slug(value: Any) -> str:
    text = re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")
    return text or "item"


def _append_change_note(structured_facts: dict[str, Any], note: str) -> None:
    existing = structured_facts.get("change_notes")
    if isinstance(existing, list):
        existing.append(note)
    elif isinstance(existing, str) and existing:
        structured_facts["change_notes"] = [existing, note]
    else:
        structured_facts["change_notes"] = [note]


def _normalize_source(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        source = copy.deepcopy(raw)
        if "conversation_id" in source:
            cid = _as_int(source.get("conversation_id"))
            if cid is not None:
                source["conversation_id"] = cid
        elif "conversationId" in source:
            cid = _as_int(source.get("conversationId"))
            if cid is not None:
                source["conversation_id"] = cid
        return source
    if isinstance(raw, (int, str)) and _as_int(raw) is not None:
        return {"conversation_id": _as_int(raw), "type": "conversation"}
    if raw is None:
        return {}
    return {"value": copy.deepcopy(raw)}


def _source_has_cid(source: Any) -> bool:
    return isinstance(source, dict) and _as_int(source.get("conversation_id")) is not None


def _answer_source(answer: dict[str, Any]) -> dict[str, Any]:
    source: dict[str, Any] = {}
    person_id = answer.get("person_id") or answer.get("person")
    if person_id is not None:
        source["person"] = person_id
    if answer.get("person_name") is not None:
        source["person_name"] = answer.get("person_name")
    if answer.get("role") is not None:
        source["role"] = answer.get("role")
    cid = _as_int(answer.get("conversation_id"))
    if cid is None and isinstance(answer.get("source"), dict):
        cid = _as_int(answer["source"].get("conversation_id"))
    if cid is not None:
        source["conversation_id"] = cid
    source["event"] = answer.get("event") or "world_ask"
    return source


# ---------------------------------------------------------------------------
# Conversation reference collection
# ---------------------------------------------------------------------------


def _add_id(out: set[int], value: Any) -> None:
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _add_id(out, item)
        return
    number = _as_int(value)
    if number is not None:
        out.add(number)


def _collect_conversation_ids(value: Any, out: set[int] | None = None) -> set[int]:
    if out is None:
        out = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {
                "conversation_id",
                "conversation_ids",
                "conversation_refs",
                "followup_conversation_ids",
                "clarification_conversation_ids",
            }:
                _add_id(out, item)
                continue
            _collect_conversation_ids(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_conversation_ids(item, out)
    return out


# ---------------------------------------------------------------------------
# Versioning
# ---------------------------------------------------------------------------


def compute_next_version(
    kind: str,
    previous_mold: dict | None = None,
    active_version: str | None = None,
) -> str:
    """Compute the next mold version using the builder's major-bump contract."""
    if kind != "change":
        return "1.0.0"
    base: Any = None
    if isinstance(previous_mold, dict) and previous_mold.get("version"):
        base = previous_mold.get("version")
    elif active_version:
        base = active_version
    if not base:
        return "1.0.0"
    major = str(base).split(".")[0]
    try:
        next_major = int(major) + 1
    except (TypeError, ValueError):
        next_major = 2
    return f"{next_major}.0.0"


# ---------------------------------------------------------------------------
# Rule / requirement normalization
# ---------------------------------------------------------------------------


def _window_condition_field(unit: str) -> str:
    normalized = str(unit or "days").lower().rstrip("s")
    if normalized == "day":
        return "days_since_delivery"
    return f"window_{normalized}s"


def _numeric_values(raw: Any) -> list[int]:
    """Coerce a scalar or list-like structured fact into integer values."""
    if isinstance(raw, (list, tuple)):
        values: list[int] = []
        for item in raw:
            value = _int_cents(item)
            if value is not None:
                values.append(value)
        return values
    value = _int_cents(raw)
    return [value] if value is not None else []


def _condition_from_window_values(field: str, raw: Any) -> dict[str, Any] | None:
    values = sorted(set(_numeric_values(raw)))
    if not values:
        return None
    positive = [value for value in values if value > 0]
    if not positive:
        return None
    if len(positive) == 1:
        return {"field": field, "operator": "<=", "value": positive[0]}
    low, high = positive[0], positive[-1]
    if low <= 0:
        return {"field": field, "operator": "<=", "value": high}
    # Lists such as [0, 30] describe an upper-bounded window, whereas [31, 60]
    # describes a bounded late window.  Preserve both bounds in a meaningful
    # condition rather than dropping the rule's condition entirely.
    if values and values[0] <= 0:
        return {"field": field, "operator": "<=", "value": high}
    return {
        "field": field,
        "operator": "between",
        "min": low,
        "max": high,
        "value": high,
    }


def _rule_disclaims_approval(statement: str) -> bool:
    text = str(statement or "").lower()
    negative = bool(
        re.search(
            r"\b(?:never\s+(?:needs?|requires?)\s+(?:any\s+)?approval|"
            r"does\s+not\s+need\s+(?:any\s+)?approval|"
            r"doesn't\s+need\s+(?:any\s+)?approval|"
            r"no\s+approval\s+(?:is\s+)?(?:required|needed)|"
            r"exempt\s+from\s+approval)\b",
            text,
            re.IGNORECASE,
        )
    )
    if not negative:
        return False
    affirmative = bool(
        re.search(
            r"\b(?:above|over|more\s+than|greater\s+than|exceeds?|exceeding|at\s+least)\b"
            r"[^.;\n]{0,60}\b(?:needs?|requires?)\s+approval\b",
            text,
            re.IGNORECASE,
        )
    ) or bool(
        re.search(
            r"\b(?:needs?|requires?)\s+approval\b[^.;\n]{0,60}"
            r"\b(?:above|over|more\s+than|greater\s+than|exceeds?|exceeding|at\s+least)\b",
            text,
            re.IGNORECASE,
        )
    )
    return not affirmative


def _derive_condition(category: str, statement: str, structured_facts: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(structured_facts, dict):
        return None
    if isinstance(structured_facts.get("condition"), dict):
        return copy.deepcopy(structured_facts["condition"])
    cat = str(category or "").lower()
    text = str(statement or "").lower()
    if _rule_disclaims_approval(statement):
        return None
    if cat == "approvals" or "approval" in text:
        inclusive = _truthy_bool(structured_facts.get("inclusive", structured_facts.get("boundary_inclusive")))
        for key in (
            "approval_limit_cents",
            "threshold_cents",
            "limit_cents",
            "approval_threshold_cents",
            "amount_cents",
        ):
            if key in structured_facts:
                value = _int_cents(structured_facts.get(key))
                if value is not None:
                    return {"field": "amount_cents", "operator": ">=" if inclusive else ">", "value": value}
        amounts = structured_facts.get("amounts_cents")
        if isinstance(amounts, list) and amounts:
            value = _int_cents(amounts[0])
            if value is not None:
                return {"field": "amount_cents", "operator": ">=" if inclusive else ">", "value": value}
        elif amounts is not None:
            value = _int_cents(amounts)
            if value is not None:
                return {"field": "amount_cents", "operator": ">=" if inclusive else ">", "value": value}
    if cat in {
        "approvals",
        "escalation",
        "failures",
        "duplicate_events",
        "integrations",
        "communications",
    }:
        return None
    day_keys = (
        "days",
        "return_window_days",
        "window_days",
        "refund_window_days",
        "late_return_days",
        "late_days",
        "holiday_days",
        "standard_days",
    )
    for key in day_keys:
        if key in structured_facts:
            condition = _condition_from_window_values(
                "days_since_delivery", structured_facts.get(key)
            )
            if condition is not None:
                return condition
    for unit, keys in (
        (
            "hours",
            ("hours", "window_hours", "return_window_hours", "late_hours", "standard_hours"),
        ),
        ("weeks", ("weeks", "window_weeks", "late_weeks", "standard_weeks")),
        ("months", ("months", "window_months", "late_months", "standard_months")),
    ):
        field = _window_condition_field(unit)
        for key in keys:
            if key in structured_facts:
                condition = _condition_from_window_values(field, structured_facts.get(key))
                if condition is not None:
                    return condition
    if structured_facts.get("window_value") is not None and structured_facts.get("window_unit"):
        unit = str(structured_facts.get("window_unit") or "days")
        return _condition_from_window_values(
            _window_condition_field(unit), structured_facts.get("window_value")
        )
    return None


def _derive_action(category: str, statement: str) -> str | None:
    cat = str(category or "").lower()
    text = str(statement or "").lower()
    if _rule_disclaims_approval(statement):
        return None
    if cat == "approvals" or ("approval" in text and any(w in text for w in ("above", "over", "wait", "requires approval"))):
        return "request_approval"
    if cat == "escalation" or "hand to a person" in text or "hand off" in text:
        return "hand_to_person"
    return None


def _normalize_rule(rule: Any, index: int, *, preserve_extra: bool = True) -> dict[str, Any]:
    is_dict = isinstance(rule, dict)
    base = copy.deepcopy(rule) if is_dict else {}

    raw_source = rule.get("source") if is_dict else None
    original_source = copy.deepcopy(raw_source)
    source = _normalize_source(raw_source)
    raw_sf = rule.get("structured_facts") if is_dict else None
    if isinstance(raw_sf, dict):
        structured_facts = copy.deepcopy(raw_sf)
    elif raw_sf is None:
        structured_facts = {}
    else:
        structured_facts = {"value": copy.deepcopy(raw_sf)}

    raw_id = base.get("id")
    if raw_id is None and is_dict:
        raw_id = rule.get("id")
    rid = str(raw_id) if raw_id not in (None, "") else f"R{index + 1}"

    is_default_input = bool(base.get("is_default", False))
    old_reason = base.get("reason")
    if old_reason is None and is_dict:
        old_reason = rule.get("reason")
    has_cid = _source_has_cid(source)

    if is_default_input:
        is_default = True
        if not source:
            source = {"type": "default"}
        elif not has_cid and "type" not in source:
            source["type"] = "default"
        reason_raw = base.get("reason") or base.get("rationale") or "Explicit default rule from discovery"
        reason = str(reason_raw)
        rationale = base.get("rationale") or reason
        risk = base.get("risk") or "Rule is an unconfirmed default and may not match client intent"
    elif not has_cid:
        is_default = True
        if original_source not in (None, {}, ""):
            base["unattributed_source"] = copy.deepcopy(original_source)
        if old_reason not in (None, "") and old_reason != "Unattributed rule from discovery":
            base["original_reason"] = copy.deepcopy(old_reason)
        source = {"type": "default"}
        reason = "Unattributed rule from discovery"
        rationale = "No recorded conversation citation was attached to this discovered rule"
        risk = "Rule may be incorrect or unsupported because no recorded answer backs it"
    else:
        is_default = False
        reason_raw = base.get("reason")
        if reason_raw is None:
            reason_raw = base.get("rationale")
        if reason_raw in (None, ""):
            reason = f"Stated in recorded conversation {source.get('conversation_id')}"
        else:
            reason = str(reason_raw)
        rationale = base.get("rationale")
        risk = base.get("risk")

    name = base.get("name") or base.get("title") or f"Rule {rid}"
    category = base.get("category") or "general"
    statement_raw = base.get("statement")
    if statement_raw is None:
        statement_raw = base.get("text") or ""
    statement = str(statement_raw)

    condition_in = base.get("condition")
    if condition_in is not None:
        condition = copy.deepcopy(condition_in)
    else:
        condition = _derive_condition(str(category), statement, structured_facts)
    action = base.get("action") or _derive_action(str(category), statement)

    applies_raw = base.get("applies_to")
    if applies_raw is None and isinstance(structured_facts, dict):
        applies_raw = structured_facts.get("applies_to")
    if isinstance(applies_raw, (list, tuple)):
        applies_to = copy.deepcopy(list(applies_raw))
    elif isinstance(applies_raw, str) and applies_raw.strip():
        applies_to = [applies_raw]
    else:
        applies_to = []

    status = base.get("status") if preserve_extra and base.get("status") else "active"
    base.update(
        {
            "id": rid,
            "name": str(name),
            "category": str(category),
            "statement": statement,
            "condition": condition,
            "action": action,
            "applies_to": applies_to,
            "structured_facts": structured_facts,
            "source": source,
            "is_default": is_default,
            "reason": reason,
            "status": status,
        }
    )
    if is_default:
        base["rationale"] = rationale if rationale not in (None, "") else reason
        base["risk"] = risk if risk not in (None, "") else "Rule is an unconfirmed default and may not match client intent"
    if not preserve_extra:
        allowed = {
            "id",
            "name",
            "category",
            "statement",
            "condition",
            "action",
            "applies_to",
            "structured_facts",
            "source",
            "is_default",
            "reason",
            "status",
            "also_sourced_from",
            "rationale",
            "risk",
            "original_reason",
            "unattributed_source",
        }
        base = {key: value for key, value in base.items() if key in allowed}
    return base


# ---------------------------------------------------------------------------
# Section builders and defaults
# ---------------------------------------------------------------------------


def _default_objective() -> dict[str, Any]:
    return {
        "id": "OBJ-default",
        "statement": "Deliver the behaviour described in the client request with zero policy breaches",
        "source": {"type": "default"},
        "is_default": True,
        "reason": "No business objective answer was recorded",
        "rationale": "No business objective answer was recorded during discovery",
        "risk": "The app may optimise for a generic outcome that differs from the client's real success criteria",
    }


def _default_delivery_type() -> dict[str, Any]:
    return {
        "kind": "customer_request",
        "description": "Incoming customer requests delivered to the product",
        "source": {"type": "default"},
        "is_default": True,
        "reason": "No delivery types were recorded during discovery",
        "rationale": "Assume ordinary customer requests are the primary delivery type until the client specifies scheduled or event deliveries",
        "risk": "Scheduled work, integration callbacks or non-message events may be missed if the client uses them",
    }


def _default_approval_workflow() -> dict[str, Any]:
    return {
        "id": "D-approvals-default",
        "statement": "Actions that require human approval are deferred to a person or configured approval channel; if no channel is configured, defer the request rather than acting above the limit.",
        "source": {"type": "default"},
        "is_default": True,
        "reason": "No approval workflow rule was recorded during discovery",
        "rationale": "Actions above an approval limit should wait for a person when the client has not specified an approval process.",
        "risk": "The default channel and threshold may not match the client's actual approval workflow.",
    }


def _default_financial_calculation() -> dict[str, Any]:
    return {
        "id": "D-financial-default",
        "statement": "Compute monetary amounts in integer cents or Decimal and round half-up only if a rule requires rounding; never exceed limits stated in discovered rules.",
        "structured_facts": {},
        "source": {"type": "default"},
        "is_default": True,
        "reason": "No financial calculation rule was recorded during discovery",
        "rationale": "Deterministic integer-cent or Decimal arithmetic with rule-driven capping is the safest default for monetary calculations.",
        "risk": "Fees, percentages, caps or rounding conventions may differ from the client's actual policy.",
    }


def _default_error_handling_rule() -> dict[str, Any]:
    return {
        "id": "D-error-handling-default",
        "statement": "Retry transient failures a bounded number of times with backoff, reuse the same idempotency key for every retry of the same operation, and treat redelivered events as duplicates so side effects happen at most once.",
        "source": {"type": "default"},
        "is_default": True,
        "reason": "No failure, duplicate-event or integration handling rule was recorded during discovery",
        "rationale": "Services and event delivery may fail transiently or deliver duplicates; idempotency prevents side effects from happening twice.",
        "risk": "The client's services may have different retry, idempotency or duplicate-delivery semantics than assumed.",
    }


def _default_success_metric() -> dict[str, Any]:
    return {
        "id": "METRIC-default",
        "statement": "All requests are handled within the agreed response deadline, routine requests close without human involvement, and zero decisions breach the mold rules.",
        "source": {"type": "default"},
        "is_default": True,
        "reason": "No measurable success metric was recorded during discovery",
        "rationale": "A concrete baseline is needed to verify the product even when the client has not stated a metric.",
        "risk": "The default metric may not match the client's actual definition of success.",
    }


def _default_precedence_entries(rules: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    rules = rules if isinstance(rules, list) else []
    escalation_ids = [
        r["id"]
        for r in rules
        if isinstance(r, dict)
        and r.get("id") is not None
        and (
            str(r.get("category", "")).lower() == "escalation"
            or "hand to a person" in str(r.get("statement", "")).lower()
            or "escalation" in str(r.get("category", "")).lower()
        )
    ]
    ordinary_ids = [
        r["id"]
        for r in rules
        if isinstance(r, dict)
        and r.get("id") is not None
        and str(r.get("id")) not in {str(item) for item in escalation_ids}
    ]
    defect_ids = [
        r["id"]
        for r in rules
        if isinstance(r, dict)
        and r.get("id") is not None
        and any(
            word in f"{r.get('name', '')} {r.get('statement', '')}".lower()
            for word in ("defect", "defective")
        )
    ]
    final_sale_ids = [
        r["id"]
        for r in rules
        if isinstance(r, dict)
        and r.get("id") is not None
        and (
            "final sale" in f"{r.get('name', '')} {r.get('statement', '')}".lower()
            or "final-sale" in f"{r.get('name', '')} {r.get('statement', '')}".lower()
        )
    ]

    if escalation_ids:
        statement_one = (
            f"Safety/escalation rules ({', '.join(str(i) for i in escalation_ids)}) take precedence over ordinary rules"
            + (f" ({', '.join(str(i) for i in ordinary_ids)})" if ordinary_ids else "")
            + ": evaluate escalation first and hand the request to a person before applying ordinary rules or taking any action."
        )
    else:
        statement_one = (
            "Safety and escalation rules take precedence over ordinary rules: "
            "evaluate escalation first and hand the request to a person before applying ordinary rules or taking any action."
        )

    if defect_ids and final_sale_ids:
        statement_two = (
            f"Defect exceptions ({', '.join(str(i) for i in defect_ids)}) take precedence over final-sale restrictions "
            f"({', '.join(str(i) for i in final_sale_ids)}): defective items are handled under the defect rule even when marked final sale."
        )
        second_reason = "No explicit precedence answer was recorded for defect exceptions versus final sale"
        second_rationale = "A defect exception normally overrides final-sale restrictions and should be checked before declining a request."
        second_risk = "If the client's final-sale policy has no defect exception, the app may accept a request that should have been declined."
    elif defect_ids:
        statement_two = (
            f"Defect exceptions ({', '.join(str(i) for i in defect_ids)}) take precedence over ordinary restrictions: "
            "defective items are handled under the defect rule."
        )
        second_reason = "No explicit precedence answer was recorded for defect exceptions"
        second_rationale = "A defect exception normally overrides ordinary restrictions and should be checked first."
        second_risk = "If the client has no defect exception, the app may treat a case too leniently."
    elif final_sale_ids:
        statement_two = (
            f"Final-sale restrictions ({', '.join(str(i) for i in final_sale_ids)}) take precedence over ordinary rules "
            "unless an explicit exception applies."
        )
        second_reason = "No explicit precedence answer was recorded for final-sale restrictions"
        second_rationale = "Final-sale restrictions are usually applied unless an explicit exception rule exists."
        second_risk = "If the client allows exceptions, the app may decline a request that should have been accepted."
    else:
        statement_two = (
            "Explicitly recorded client rules and later change orders take precedence over harness defaults; "
            "when two rules conflict, safety and escalation handling is evaluated first."
        )
        second_reason = "No explicit precedence answer was recorded for conflicts between ordinary rules and defaults"
        second_rationale = "Recorded client intent should override harness defaults, with safety and escalation evaluated before ordinary rules."
        second_risk = "If two recorded rules conflict, the app may choose the wrong precedence without a client clarification."

    return [
        {
            "statement": statement_one,
            "source": {"type": "default"},
            "is_default": True,
            "reason": "No explicit precedence answer was recorded for safety or escalation cases",
            "rationale": "Safety incidents, legal threats and other escalation triggers should never be overridden by ordinary rules.",
            "risk": "If the client intends an exception, the app may hand off work that could be automated or take an ordinary action on a case that needed a person.",
        },
        {
            "statement": statement_two,
            "source": {"type": "default"},
            "is_default": True,
            "reason": second_reason,
            "rationale": second_rationale,
            "risk": second_risk,
        },
    ]


def _build_rule_precedence(rules: list[dict[str, Any]], answers: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    precedence_answers: list[dict[str, Any]] = []
    for answer in answers or []:
        if not isinstance(answer, dict):
            continue
        category = str(answer.get("category") or "").lower()
        text = f"{answer.get('question', '')} {answer.get('answer', '')}".lower()
        if category in {"precedence", "rule_precedence", "conflicts"} or re.search(
            r"\bprecedence\b|\bprecedes?\b|\btakes? priority\b|\boverrides? (?:the |ordinary |final|eligibility)|\bconflicts?\b|\bwhich rule wins\b",
            text,
        ):
            precedence_answers.append(answer)
    for answer in precedence_answers:
        statement = str(answer.get("answer") or answer.get("statement") or "").strip()
        if not statement:
            continue
        source = _answer_source(answer)
        entry: dict[str, Any]
        if _source_has_cid(source):
            entry = {
                "statement": statement,
                "source": source,
                "is_default": False,
                "reason": answer.get("reason")
                or f"Recorded precedence answer from {answer.get('person_name') or answer.get('person_id') or 'client'} in conversation {source['conversation_id']}",
            }
        else:
            entry = {
                "statement": statement,
                "source": {"type": "default"},
                "is_default": True,
                "reason": "Unattributed precedence answer from discovery",
                "rationale": "A precedence answer was recorded without a conversation citation",
                "risk": "Precedence may be applied incorrectly because the recorded answer cannot be verified",
            }
        if answer.get("category") is not None:
            entry["category"] = answer.get("category")
        if answer.get("question") is not None:
            entry["question"] = answer.get("question")
        entries.append(entry)
    defaults = _default_precedence_entries(rules)
    if precedence_answers:
        for item in defaults:
            if "safety" in item["statement"].lower() or "escalation" in item["statement"].lower():
                item["reason"] = "Harness default retained alongside recorded precedence answers for safety and escalation cases"
            elif "defect" in item["statement"].lower():
                item["reason"] = "Harness default retained alongside recorded precedence answers for defect exceptions versus final sale"
    entries.extend(defaults)
    return entries


def _approval_workflow_entry(rule: dict[str, Any]) -> dict[str, Any] | None:
    text = f"{rule.get('name', '')} {rule.get('statement', '')}".lower()
    if str(rule.get("category", "")).lower() != "approvals" and "approval" not in text:
        return None
    if _rule_disclaims_approval(str(rule.get("statement") or "")):
        return None
    source = copy.deepcopy(rule.get("source")) if isinstance(rule.get("source"), dict) else {"type": "default"}
    reason = str(rule.get("reason") or f"Approval workflow from rule {rule.get('id')}")
    is_default = bool(rule.get("is_default", False))
    entry: dict[str, Any] = {
        "rule_id": rule.get("id"),
        "statement": rule.get("statement") or "",
        "source": source,
        "reason": reason,
        "is_default": is_default,
    }
    if rule.get("category") is not None:
        entry["category"] = rule.get("category")
    structured_facts = rule.get("structured_facts")
    if isinstance(structured_facts, dict) and structured_facts:
        entry["structured_facts"] = copy.deepcopy(structured_facts)
        if "channel" in structured_facts:
            entry["channel"] = structured_facts.get("channel")
    limit = _rule_limit_cents(rule)
    if limit is not None:
        entry["limit_cents"] = limit
    if is_default:
        entry["rationale"] = rule.get("rationale") or reason
        entry["risk"] = rule.get("risk") or "Default approval workflow may not match required approval channel or threshold"
    return entry


def _derive_approval_workflows(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries = [entry for rule in rules if (entry := _approval_workflow_entry(rule)) is not None]
    if not entries:
        return [_default_approval_workflow()]
    return entries


_FINANCIAL_RE = re.compile(
    r"\b(?:refund|refunds|refunded|fee|fees|credit|credits|percent|percentage|day|days|paid|pay|payment|"
    r"price|prices|shipping|label|deduct|deducted|deduction|cap|tax|money|dollar|dollars|cost|costs|"
    r"charge|charged|discount|bonus)\b|%|\$",
    re.I,
)


def _financial_calculation_entry(rule: dict[str, Any]) -> dict[str, Any] | None:
    text = f"{rule.get('name', '')} {rule.get('statement', '')}"
    if str(rule.get("category", "")).lower() != "financial_rules" and not _FINANCIAL_RE.search(text):
        return None
    structured_facts = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
    reason = str(rule.get("reason") or f"Financial calculation from rule {rule.get('id')}")
    is_default = bool(rule.get("is_default", False))
    entry: dict[str, Any] = {
        "rule_id": rule.get("id"),
        "statement": rule.get("statement") or "",
        "structured_facts": copy.deepcopy(structured_facts),
        "source": copy.deepcopy(rule.get("source")) if isinstance(rule.get("source"), dict) else {"type": "default"},
        "reason": reason,
        "is_default": is_default,
    }
    if is_default:
        entry["rationale"] = rule.get("rationale") or reason
        entry["risk"] = rule.get("risk") or "Default financial calculation may not match the client's fee or rounding rules"
    return entry


def _derive_financial_calculations(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries = [entry for rule in rules if (entry := _financial_calculation_entry(rule)) is not None]
    if not entries:
        return [_default_financial_calculation()]
    return entries


def _error_handling_from_rule(rule: dict[str, Any]) -> dict[str, Any]:
    reason = str(rule.get("reason") or f"Error handling from rule {rule.get('id')}")
    is_default = bool(rule.get("is_default", False))
    entry: dict[str, Any] = {
        "rule_id": rule.get("id"),
        "category": rule.get("category"),
        "statement": rule.get("statement") or "",
        "source": copy.deepcopy(rule.get("source")) if isinstance(rule.get("source"), dict) else {"type": "default"},
        "reason": reason,
        "is_default": is_default,
    }
    if is_default:
        entry["rationale"] = rule.get("rationale") or reason
        entry["risk"] = rule.get("risk") or "Default error handling may not match the client's failure or duplicate-event behaviour"
    return entry


def _derive_error_handling_rules(
    rules: list[dict[str, Any]], answers: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    categories = {"failures", "duplicate_events", "integrations"}
    entries: list[dict[str, Any]] = []
    for rule in rules:
        if str(rule.get("category", "")).lower() in categories:
            entries.append(_error_handling_from_rule(rule))
    for answer in answers or []:
        if not isinstance(answer, dict):
            continue
        category = str(answer.get("category") or "").lower()
        if category not in categories:
            continue
        statement = str(answer.get("answer") or answer.get("statement") or "").strip()
        source = _answer_source(answer)
        if _source_has_cid(source):
            entry = {
                "category": answer.get("category"),
                "question": answer.get("question"),
                "statement": statement,
                "source": source,
                "reason": answer.get("reason")
                or f"Recorded answer from {answer.get('person_name') or answer.get('person_id') or 'client'} about {answer.get('category')} in conversation {source['conversation_id']}",
                "is_default": False,
            }
        else:
            entry = {
                "category": answer.get("category"),
                "question": answer.get("question"),
                "statement": statement,
                "source": {"type": "default"},
                "reason": "Unattributed error-handling answer from discovery",
                "rationale": "An error-handling answer was recorded without a conversation citation",
                "risk": "Error or duplicate handling may be wrong because the recorded answer cannot be verified",
                "is_default": True,
            }
        entries.append(entry)
    if not entries:
        return [_default_error_handling_rule()]
    return entries


def _normalize_objective(obj: Any, index: int) -> dict[str, Any]:
    base = copy.deepcopy(obj) if isinstance(obj, dict) else {}
    raw_source = base.get("source")
    original_source = copy.deepcopy(raw_source)
    source = _normalize_source(raw_source)
    is_default = bool(base.get("is_default", False))
    rid = base.get("id") or f"OBJ-{index + 1}"
    statement = base.get("statement") or base.get("text") or base.get("objective") or ""
    if is_default:
        if not source:
            source = {"type": "default"}
        elif not _source_has_cid(source) and "type" not in source:
            source["type"] = "default"
        reason = str(base.get("reason") or base.get("rationale") or "Explicit default objective from discovery")
        rationale = base.get("rationale") or reason
        risk = base.get("risk") or "Objective is an unconfirmed default and may be incomplete"
    elif not _source_has_cid(source):
        is_default = True
        if original_source not in (None, {}, ""):
            base["unattributed_source"] = original_source
        if base.get("reason"):
            base["original_reason"] = base.get("reason")
        source = {"type": "default"}
        reason = "Unattributed objective from discovery"
        rationale = "No recorded conversation citation was attached to this objective"
        risk = "Objective may not reflect the client's actual success criteria"
    else:
        reason = str(base.get("reason") or base.get("rationale") or f"Stated in recorded conversation {source.get('conversation_id')}")
        rationale = base.get("rationale")
        risk = base.get("risk")
    base.update(
        {
            "id": str(rid),
            "statement": str(statement),
            "source": source,
            "is_default": is_default,
            "reason": reason,
        }
    )
    if is_default:
        base["rationale"] = rationale
        base["risk"] = risk
    return base


def _normalize_delivery_type(item: Any, index: int) -> dict[str, Any]:
    base = copy.deepcopy(item) if isinstance(item, dict) else {}
    raw_source = base.get("source")
    original_source = copy.deepcopy(raw_source)
    source = _normalize_source(raw_source)
    is_default = bool(base.get("is_default", False))
    kind = base.get("kind") or base.get("name") or "unknown"
    description = base.get("description") or base.get("summary") or ""
    if is_default:
        if not source:
            source = {"type": "default"}
        elif not _source_has_cid(source) and "type" not in source:
            source["type"] = "default"
        reason = str(base.get("reason") or base.get("rationale") or "Explicit default delivery type from discovery")
        rationale = base.get("rationale") or reason
        risk = base.get("risk") or "Delivery type is an unconfirmed default and may be incomplete"
    elif not _source_has_cid(source):
        is_default = True
        if original_source not in (None, {}, ""):
            base["unattributed_source"] = original_source
        if base.get("reason"):
            base["original_reason"] = base.get("reason")
        source = {"type": "default"}
        reason = "Unattributed delivery type from discovery"
        rationale = "No recorded conversation citation was attached to this delivery type"
        risk = "Delivery type may not reflect how requests actually reach the product"
    else:
        reason = str(base.get("reason") or base.get("rationale") or f"Stated in recorded conversation {source.get('conversation_id')}")
        rationale = base.get("rationale")
        risk = base.get("risk")
    base.update(
        {
            "kind": str(kind),
            "description": str(description),
            "source": source,
            "is_default": is_default,
            "reason": reason,
        }
    )
    if is_default:
        base["rationale"] = rationale
        base["risk"] = risk
    return base


def _normalize_default(item: Any, index: int) -> dict[str, Any]:
    if isinstance(item, dict):
        base = copy.deepcopy(item)
    else:
        base = {"decision": str(item)}
    if not base.get("id"):
        if base.get("key"):
            base["id"] = f"D-{base['key']}"
        else:
            base["id"] = f"D-default-{index + 1}"
    base["is_default"] = True
    raw_source = base.get("source")
    if isinstance(raw_source, dict):
        source = copy.deepcopy(raw_source)
        cid = _as_int(source.get("conversation_id"))
        if cid is not None:
            source["conversation_id"] = cid
        if "type" not in source:
            source["type"] = "default"
    elif isinstance(raw_source, (int, str)) and _as_int(raw_source) is not None:
        source = {"type": "default", "conversation_id": _as_int(raw_source)}
    else:
        source = {"type": "default"}
    base["source"] = source
    decision = base.get("decision")
    if decision in (None, ""):
        decision = base.get("statement") or base.get("value") or base.get("key") or "Unconfirmed default"
        base["decision"] = decision
    rationale = base.get("rationale") or base.get("reason") or base.get("decision") or "Explicit default assumption recorded during discovery"
    risk = base.get("risk") or "Assumption may differ from client intent because it was not confirmed in a recorded answer"
    reason = base.get("reason") or rationale
    base["rationale"] = str(rationale)
    base["risk"] = str(risk)
    base["reason"] = str(reason)
    if not base.get("category"):
        base["category"] = "general"
    return base


def _normalize_defaults(defaults: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(defaults or []):
        normalized.append(_normalize_default(item, index))
    return normalized


def _merge_defaults(previous: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    combined = copy.deepcopy(previous)
    for item in new:
        match_index = None
        for idx, existing in enumerate(combined):
            if not isinstance(existing, dict):
                continue
            if item.get("id") and existing.get("id") == item.get("id"):
                match_index = idx
                break
            if item.get("key") and existing.get("key") == item.get("key"):
                match_index = idx
                break
        if match_index is None:
            combined.append(copy.deepcopy(item))
        else:
            combined[match_index] = copy.deepcopy(item)
    deduped: list[dict[str, Any]] = []
    for item in combined:
        if not isinstance(item, dict):
            deduped.append(item)
            continue
        match_index = None
        for idx, existing in enumerate(deduped):
            if not isinstance(existing, dict):
                continue
            if item.get("id") is not None and existing.get("id") == item.get("id"):
                match_index = idx
                break
            if item.get("key") is not None and existing.get("key") == item.get("key"):
                match_index = idx
                break
        if match_index is None:
            deduped.append(item)
        else:
            deduped[match_index] = item
    return deduped


def _default_is_uncertain(default: dict[str, Any]) -> bool:
    source = default.get("source") if isinstance(default.get("source"), dict) else {}
    question = default.get("question") or source.get("question")
    if question:
        return True
    source_type = str(source.get("type") or "").lower()
    if source_type == "default":
        return True
    if source_type in {"unanswered", "unanswered_question", "warning", "unresolved"}:
        return True
    text = f"{default.get('rationale', '')} {default.get('reason', '')}".lower()
    return any(word in text for word in ("unanswered", "unresolved", "no answer", "not answered", "assumption", "warning"))


def _uncertainty_from_default(default: dict[str, Any]) -> dict[str, Any]:
    source = copy.deepcopy(default.get("source")) if isinstance(default.get("source"), dict) else {"type": "default"}
    question = default.get("question") or (source.get("question") if isinstance(source, dict) else None)
    entry: dict[str, Any] = {
        "id": default.get("id") or f"U-{default.get('key') or 'default'}",
        "category": default.get("category") or "general",
        "decision": default.get("decision") or default.get("statement") or default.get("rationale") or "",
        "risk": default.get("risk") or "Assumption may differ from client intent because it was not confirmed in a recorded answer",
        "source": source,
        "is_default": True,
        "rationale": default.get("rationale") or default.get("reason") or "Unconfirmed default recorded during discovery",
        "reason": default.get("reason") or default.get("rationale") or "Unconfirmed default recorded during discovery",
    }
    if default.get("key"):
        entry["key"] = default.get("key")
    if default.get("topic"):
        entry["topic"] = default.get("topic")
    if question:
        entry["question"] = question
    return entry


def _build_outstanding_uncertainties(defaults: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_uncertainty_from_default(default) for default in defaults if _default_is_uncertain(default)]


_METRIC_RE = re.compile(r"%|\bzero\b|\d|\bmeasures?\b|\bmeasured\b|\bmetrics?\b|\bkpis?\b", re.I)


def _derive_success_metrics(objectives: list[dict[str, Any]]) -> list[dict[str, Any]]:
    metrics: list[dict[str, Any]] = []
    for objective in objectives:
        if objective.get("is_default"):
            continue
        statement = str(objective.get("statement") or "")
        if not _METRIC_RE.search(statement):
            continue
        entry: dict[str, Any] = {
            "statement": statement,
            "source": copy.deepcopy(objective.get("source")) if isinstance(objective.get("source"), dict) else {"type": "default"},
            "reason": objective.get("reason") or f"Objective {objective.get('id')} states a measurable outcome",
            "is_default": False,
        }
        if objective.get("id") is not None:
            entry["objective_id"] = objective.get("id")
        metrics.append(entry)
    if not metrics:
        return [_default_success_metric()]
    return metrics


def _normalize_brief_people(brief: dict[str, Any] | None, brief_cid: Any) -> list[dict[str, Any]]:
    if not isinstance(brief, dict):
        return []
    people = brief.get("people")
    if isinstance(people, dict):
        converted = []
        for key, value in people.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("person_id", item.get("id") or key)
            else:
                item = {"person_id": key, "name": key, "role": value if isinstance(value, str) else None}
            converted.append(item)
        people = converted
    if not isinstance(people, list):
        return []
    out: list[dict[str, Any]] = []
    for index, person in enumerate(people):
        if isinstance(person, str):
            name = person.strip()
            if not name:
                continue
            out.append(
                {
                    "person_id": _slug(name),
                    "name": name,
                    "role": None,
                    "ask_about": None,
                    "source": {"conversation_id": brief_cid, "event": "world_brief"},
                }
            )
            continue
        if not isinstance(person, dict):
            continue
        person_id = person.get("person_id") or person.get("id") or person.get("person") or person.get("name") or f"person_{index + 1}"
        name = person.get("name") or person.get("person_name") or person.get("full_name") or str(person_id)
        role = person.get("role") or person.get("title")
        ask_about = (
            person.get("ask_about")
            if person.get("ask_about") is not None
            else person.get("ask")
            if person.get("ask") is not None
            else person.get("about")
            if person.get("about") is not None
            else person.get("topics")
            if person.get("topics") is not None
            else person.get("knowledge")
            if person.get("knowledge") is not None
            else person.get("expertise")
            if person.get("expertise") is not None
            else person.get("area")
        )
        out.append(
            {
                "person_id": person_id,
                "name": name,
                "role": role,
                "ask_about": copy.deepcopy(ask_about),
                "source": {"conversation_id": brief_cid, "event": "world_brief"},
            }
        )
    return out


def _build_service_contracts(
    brief: dict[str, Any] | None,
    brief_cid: Any,
    tools: Any,
    tools_cid: Any,
) -> list[dict[str, Any]]:
    contracts: list[dict[str, Any]] = []
    if isinstance(brief, dict):
        services = brief.get("services")
        if isinstance(services, str):
            services = [services]
        service_items: list[Any] = []
        if isinstance(services, list):
            service_items = services
        elif isinstance(services, dict):
            for name, value in services.items():
                if isinstance(value, dict):
                    item = dict(value)
                    item.setdefault("name", name)
                else:
                    item = {"name": name, "description": value if isinstance(value, str) else None}
                service_items.append(item)
        for service in service_items:
            if isinstance(service, str):
                name = service.strip()
                if not name:
                    continue
                contracts.append(
                    {"name": name, "source": {"conversation_id": brief_cid, "event": "world_brief"}}
                )
            elif isinstance(service, dict):
                name = service.get("name") or service.get("service") or service.get("id")
                if not name:
                    continue
                entry: dict[str, Any] = {
                    "name": str(name),
                    "source": {"conversation_id": brief_cid, "event": "world_brief"},
                }
                if service.get("description") is not None:
                    entry["description"] = service.get("description")
                contracts.append(entry)
    if tools is not None:
        tool_items: list[Any] = []
        if isinstance(tools, list):
            tool_items = tools
        elif isinstance(tools, dict):
            if isinstance(tools.get("tools"), list):
                tool_items = tools["tools"]
        for tool in tool_items:
            if not isinstance(tool, dict):
                continue
            name = tool.get("name") or tool.get("tool") or tool.get("id")
            if not name:
                continue
            input_schema = tool.get("inputSchema")
            if input_schema is None:
                input_schema = tool.get("input_schema")
            if input_schema is None:
                input_schema = tool.get("schema", {})
            contracts.append(
                {
                    "name": str(name),
                    "description": tool.get("description") or "",
                    "input_schema": copy.deepcopy(input_schema) if input_schema is not None else {},
                    "source": {"conversation_id": tools_cid, "event": "world_tools"},
                }
            )
    return contracts


# ---------------------------------------------------------------------------
# Initial mold
# ---------------------------------------------------------------------------


def build_initial_mold(
    *,
    order: dict,
    version: str,
    brief: dict | None,
    brief_conversation_id: int | None,
    tools: list[dict] | None,
    tools_conversation_id: int | None,
    answers: list[dict],
    rules: list[dict],
    objectives: list[dict],
    delivery_types: list[dict],
    coverage: dict,
    defaults: list[dict],
    warnings: list[str] | None = None,
    now: str | None = None,
) -> dict:
    """Build a complete, traceable v1 mold for a new product order."""
    created_at = _now(now)
    order = order if isinstance(order, dict) else {}
    answers = answers or []
    raw_rules = rules or []
    raw_objectives = objectives or []
    raw_delivery_types = delivery_types or []
    raw_defaults = defaults or []

    has_brief = brief is not None
    brief_dict = brief if isinstance(brief, dict) else {}
    brief_cid = _normalize_cid(brief_conversation_id)
    tools_cid = _normalize_cid(tools_conversation_id)
    event = "world_brief" if has_brief else "client_request"

    product_id = order.get("product_id") if order.get("product_id") is not None else ""
    product_id = str(product_id)
    order_id = order.get("order_id")
    run_id = order.get("run_id")
    client_name = order.get("client_name") or brief_dict.get("client_name") or product_id
    request_text = order.get("request_text")
    if request_text is None:
        request_text = brief_dict.get("request_text") or ""
    request_text = str(request_text)

    normalized_rules = [
        _normalize_rule(rule, index, preserve_extra=False)
        for index, rule in enumerate(raw_rules)
        if isinstance(rule, dict)
    ]
    normalized_objectives = [
        _normalize_objective(obj, index)
        for index, obj in enumerate(raw_objectives)
        if isinstance(obj, dict)
    ]
    if not normalized_objectives:
        normalized_objectives = [_default_objective()]
    normalized_delivery_types = [
        _normalize_delivery_type(item, index)
        for index, item in enumerate(raw_delivery_types)
        if isinstance(item, dict)
    ]
    if not normalized_delivery_types:
        normalized_delivery_types = [_default_delivery_type()]
    normalized_defaults = _normalize_defaults(raw_defaults)
    normalized_warnings = [str(w) for w in (warnings or [])]

    stakeholders = _normalize_brief_people(brief_dict if has_brief else None, brief_cid)
    input_schema = {
        "delivery_types": [item.get("kind") for item in normalized_delivery_types if item.get("kind")],
        "source": {
            "type": "derived",
            "from": "delivery_types",
            "event": event,
            "conversation_id": brief_cid,
        },
    }
    output_schema = {
        "statuses": ["handled", "deferred", "rejected"],
        "fields": ["status", "summary", "data"],
        "source": {"type": "harness_contract"},
    }
    rule_precedence = _build_rule_precedence(normalized_rules, answers)
    approval_workflows = _derive_approval_workflows(normalized_rules)
    financial_calculations = _derive_financial_calculations(normalized_rules)
    service_contracts = _build_service_contracts(
        brief_dict if has_brief else None, brief_cid, tools, tools_cid
    )
    error_handling_rules = _derive_error_handling_rules(normalized_rules, answers)
    outstanding_uncertainties = _build_outstanding_uncertainties(normalized_defaults)
    success_metrics = _derive_success_metrics(normalized_objectives)

    source_event = event
    client_label = order.get("client_name") or product_id
    change_history_entry = {
        "version": str(version),
        "kind": "new_product",
        "order_id": order_id,
        "run_id": run_id,
        "created_at": created_at,
        "summary": f"Initial discovery for {client_label}",
        "modified_rule_ids": [],
        "source": {"event": source_event, "conversation_id": brief_cid},
    }
    discovery = {
        "coverage": copy.deepcopy(coverage) if coverage is not None else {},
        "questions_asked": len(answers),
        "rules_count": len(raw_rules),
        "defaults_count": len(raw_defaults),
        "warnings": normalized_warnings,
        "model": None,
        "tokens": None,
        "cost_usd": None,
    }

    mold: dict[str, Any] = {
        "client_name": client_name,
        "product_id": product_id,
        "version": str(version),
        "mold_schema_version": MOLD_SCHEMA_VERSION,
        "kind": "new_product",
        "order_id": order_id,
        "run_id": run_id,
        "status": "active",
        "created_at": created_at,
        "updated_at": created_at,
        "source_request": {
            "text": request_text,
            "source": {"conversation_id": brief_cid, "event": source_event},
        },
        "business_objectives": normalized_objectives,
        "stakeholders": stakeholders,
        "delivery_types": normalized_delivery_types,
        "input_schema": input_schema,
        "output_schema": output_schema,
        "rules": normalized_rules,
        "rule_precedence": rule_precedence,
        "approval_workflows": approval_workflows,
        "financial_calculations": financial_calculations,
        "service_contracts": service_contracts,
        "error_handling_rules": error_handling_rules,
        "defaults_and_assumptions": normalized_defaults,
        "success_metrics": success_metrics,
        "outstanding_uncertainties": outstanding_uncertainties,
        "change_history": [change_history_entry],
        "discovery": discovery,
        "conversation_refs": [],
    }

    refs = _collect_conversation_ids(mold)
    if has_brief and _as_int(brief_cid) is not None:
        refs.add(_as_int(brief_cid))
    if tools is not None and _as_int(tools_cid) is not None:
        refs.add(_as_int(tools_cid))
    for answer in answers:
        _collect_conversation_ids(answer, refs)
    for item in raw_rules:
        _collect_conversation_ids(item, refs)
    for item in raw_objectives:
        _collect_conversation_ids(item, refs)
    for item in raw_delivery_types:
        _collect_conversation_ids(item, refs)
    for item in raw_defaults:
        _collect_conversation_ids(item, refs)
    mold["conversation_refs"] = sorted(refs)
    return mold


# ---------------------------------------------------------------------------
# Change-order parsing and derived-view refresh
# ---------------------------------------------------------------------------


def _rule_limit_cents(rule: dict[str, Any]) -> int | None:
    structured_facts = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
    for key in (
        "approval_limit_cents",
        "limit_cents",
        "threshold_cents",
        "approval_threshold_cents",
        "amount_cents",
    ):
        if key in structured_facts:
            value = _int_cents(structured_facts.get(key))
            if value is not None:
                return value
    amounts = structured_facts.get("amounts_cents")
    if isinstance(amounts, list) and amounts:
        value = _int_cents(amounts[0])
        if value is not None:
            return value
    elif amounts is not None:
        value = _int_cents(amounts)
        if value is not None:
            return value
    condition = rule.get("condition")
    if isinstance(condition, dict) and "amount" in str(condition.get("field", "")).lower():
        value = _int_cents(condition.get("value"))
        if value is not None:
            return value
    return None


_WINDOW_EXCLUDED_CATEGORIES = {
    "approvals",
    "escalation",
    "failures",
    "duplicate_events",
    "integrations",
    "communications",
}

_COMMUNICATION_STYLE_RE = re.compile(
    r"\brepl(?:y|ies|ied)\b|\breply\s+style\b|\bcustomer[- ]facing\b|"
    r"\bsign\s+['\"]|\bplain\s+and\s+short\b|\bname\s+the\s+clause\b|"
    r"\bmessage\s+templates?\b|\bwording\b|\btone\b",
    re.I,
)

_WINDOW_CONTEXT_RE = re.compile(
    r"\b(?:return|returns|refund|refunds|credit|credits|window|holiday|"
    r"deliver(?:ed|y|ies)?|cancel(?:lation|led|s)?|reschedul(?:e|ed|ing)?|"
    r"appointment|bookings?|schedul(?:e|ed|ing)|grace|notice|turnaround)\b",
    re.I,
)

_EXPLICIT_WINDOW_PATTERNS = (
    re.compile(r"\bwithin\s+\d+(?:\.\d+)?\s*(?:business\s+)?(?:days?|hours?|weeks?|months?)\b", re.I),
    re.compile(
        r"\b(?:within|after|before|for|in|at\s+least|up\s+to|no\s+later\s+than)\s+"
        r"\d+(?:\.\d+)?\s+(?:days?|hours?|weeks?|months?)\b",
        re.I,
    ),
    re.compile(
        r"\bdays?\s+\d+\s*(?:to|through|thru|until|-|–|—|and)\s*(?:day\s+)?\d+\b",
        re.I,
    ),
    re.compile(
        r"\b(?:days?|hours?|weeks?|months?)\s+\d+\s*(?:to|through|thru|until|-|–|—|and)\s*(?:days?|hours?|weeks?|months?\s+)?\d+\b",
        re.I,
    ),
    re.compile(r"\b\d+(?:\.\d+)?\s*-\s*(?:day|days|hour|hours|week|weeks|month|months)\b", re.I),
    re.compile(r"\b\d+(?:\.\d+)?\s*(?:hours?|weeks?|months?)\b", re.I),
    re.compile(r"\b(?:return|refund|cancellation|delivery|grace|service|response|resolution|holiday)\s+window\b", re.I),
    re.compile(r"\bwindow\b", re.I),
)


def _time_fact_is_nonempty(value: Any) -> bool:
    if isinstance(value, (list, tuple, set)):
        for item in value:
            number = _int_cents(item)
            if number is not None and number > 0:
                return True
        return False
    if isinstance(value, dict):
        return bool(value)
    if isinstance(value, str):
        return bool(value.strip())
    number = _int_cents(value)
    return number is not None and number > 0


def _has_time_facts(structured_facts: dict[str, Any]) -> bool:
    if not isinstance(structured_facts, dict):
        return False
    time_keys = (
        "days",
        "hours",
        "weeks",
        "months",
        "window_days",
        "return_window_days",
        "refund_window_days",
        "late_return_days",
        "late_days",
        "holiday_days",
        "standard_days",
        "window_hours",
        "return_window_hours",
        "late_hours",
        "standard_hours",
        "window_weeks",
        "late_weeks",
        "standard_weeks",
        "window_months",
        "late_months",
        "standard_months",
        "time_window",
    )
    for key in time_keys:
        if key in structured_facts and _time_fact_is_nonempty(structured_facts.get(key)):
            return True
    if structured_facts.get("window_value") is not None:
        number = _int_cents(structured_facts.get("window_value"))
        if number is not None and number > 0:
            return True
    return False


def _explicit_window_phrasing(text: str) -> bool:
    value = str(text or "")
    if not value.strip():
        return False
    return any(pattern.search(value) for pattern in _EXPLICIT_WINDOW_PATTERNS)


def _matches_approval_limit_rule(rule: dict[str, Any]) -> bool:
    if not isinstance(rule, dict):
        return False
    structured_facts = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
    name = str(rule.get("name", "") or "")
    statement = str(rule.get("statement", "") or "")
    text = f"{name} {statement}".lower()
    category = str(rule.get("category", "")).lower()
    if category not in {"approvals", "financial_rules"}:
        return False
    if category == "duplicate_events":
        return False
    if _rule_disclaims_approval(statement):
        return False
    if re.search(r"\barriv(?:e|es|ed)\s+twice\b|\bduplicate(?:s|d)?\b|\bprocessed\s+twice\b", text):
        return False

    condition_value: int | None = None
    condition = rule.get("condition")
    if isinstance(condition, dict) and "amount" in str(condition.get("field", "")).lower():
        condition_value = _int_cents(condition.get("value"))

    threshold_value = _rule_limit_cents(rule)
    has_threshold_value = threshold_value is not None or condition_value is not None

    near_amount_change = bool(
        re.search(
            r"\b(?:above|over|more\s+than|greater\s+than|at\s+least|exceeds?)\b[^.\n]{0,30}?(?:\$|\b\d)",
            statement,
            re.I,
        )
    )
    limit_wording = bool(re.search(r"\b(?:limit|threshold|ceiling)\b", text))
    limit_with_context = limit_wording and (
        has_threshold_value
        or "approval" in text
        or "approve" in text
        or "$" in statement
        or re.search(r"\d", statement) is not None
    )
    explicit_limit_phrase = bool(
        near_amount_change
        or limit_with_context
        or re.search(r"\b(?:requires?|needs?)\s+approval\b[^.\n]{0,30}?(?:\$|\b\d)", text)
    )

    channel_only = bool(structured_facts.get("channel")) and not has_threshold_value
    if not channel_only and re.search(r"\bgo(?:es)?\s+to\s+#[\w-]+", text) and not has_threshold_value:
        channel_only = True
    if re.search(r"#(?:[a-z0-9-]*approv[a-z0-9-]*)", text, re.I) and not has_threshold_value and not near_amount_change:
        channel_only = True
    if channel_only:
        return False

    if category == "approvals":
        return bool(has_threshold_value or explicit_limit_phrase)
    # Financial rules can mention amounts for unrelated fees/refunds; require
    # explicit limit/threshold wording as well as a numeric threshold.
    return bool(has_threshold_value and explicit_limit_phrase)


def _matches_window_rule(rule: dict[str, Any]) -> bool:
    if not isinstance(rule, dict):
        return False
    category = str(rule.get("category", "")).lower()
    if category in _WINDOW_EXCLUDED_CATEGORIES:
        return False
    structured_facts = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
    name = str(rule.get("name", "") or "")
    statement = str(rule.get("statement", "") or "")
    text = f"{name} {statement}"
    if _COMMUNICATION_STYLE_RE.search(text):
        return False
    if re.search(r"\b(?:approval|approvals)\b", text.lower()) and (
        "channel" in structured_facts
        or re.search(r"\bgo(?:es)?\s+to\s+#", text.lower())
        or re.search(r"\barriv(?:e|es|ed)\s+twice\b", text.lower())
    ):
        return False
    return bool(_has_time_facts(structured_facts) or _explicit_window_phrasing(statement))


def _matches_credit_bonus_rule(rule: dict[str, Any]) -> bool:
    if not isinstance(rule, dict):
        return False
    text = f"{rule.get('name', '')} {rule.get('statement', '')}".lower()
    if "late" in text and ("credit" in text or "return" in text):
        return True
    if "bonus" in text and ("credit" in text or "late" in text):
        return True
    if str(rule.get("category", "")).lower() == "approvals" or "approval" in text:
        return False
    if "credit" in text or "store credit" in text:
        excluded = (
            "never exceeds",
            "cannot exceed",
            "not exceed",
            " cap",
            "cap ",
            "gift",
            "exceeds what was paid",
        )
        if any(marker in f" {text} " for marker in excluded):
            return False
        if "return" in text or "refund" in text or "exchange" in text:
            return True
    return False


def _is_bonus_rule(rule: dict[str, Any]) -> bool:
    structured_facts = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
    if "credit_bonus_percent" in structured_facts or "bonus_percent" in structured_facts:
        return True
    text = f"{rule.get('name', '')} {rule.get('statement', '')}".lower()
    if "change credit bonus" in text:
        return True
    return _matches_credit_bonus_rule(rule)


def _extract_approval_limit_cents(text: str) -> int | None:
    if not text or not isinstance(text, str):
        return None
    if not re.search(r"\b(approval|limit|threshold)\b", text, re.I):
        return None
    clauses = [clause for clause in _split_clauses(text) if clause.strip()]
    candidates = [
        clause
        for clause in clauses
        if re.search(r"\b(approval|limit|threshold)\b", clause, re.I)
        and re.search(r"\$\s*\d|\b\d[\d,]*(?:\.\d+)?\s*(?:dollars?|cents?|pence|pennies)\b", clause, re.I)
    ]
    # Prefer clauses that look like a change statement.
    change_re = re.compile(
        r"\b(?:drops?|falls?|rises?|increases?|decreases?|changes?|moves?|"
        r"becomes?|is\s+now|from|to|above|over|more\s+than|set\s+to|"
        r"raised\s+to|lowered\s+to|cut\s+to|now)\b",
        re.I,
    )
    ordered = sorted(
        candidates,
        key=lambda clause: (0 if change_re.search(clause) else 1, text.find(clause)),
    )
    def _parse_amount(raw: str, context: str) -> int | None:
        if "$" not in context and re.search(r"\b(?:pence|pennies|cents?)\b", context, re.I):
            try:
                return int(Decimal(str(raw).replace(",", "")).to_integral_value(rounding=ROUND_HALF_UP))
            except (InvalidOperation, ValueError):
                return None
        return _dollars_to_cents(raw)

    for clause in ordered:
        from_to = list(
            re.finditer(
                r"\bfrom\s+\$?\s*\d[\d,]*(?:\.\d+)?\s+(?:to|down\s+to|up\s+to)\s+"
                r"\$?\s*(\d[\d,]*(?:\.\d+)?)",
                clause,
                re.I,
            )
        )
        if from_to:
            cents = _parse_amount(from_to[-1].group(1), clause)
            if cents is not None:
                return cents
        # Explicit post-change phrases: "drops to $150", "rises to $500", "to $150"
        patterns = (
            r"(?:drops?|falls?|rises?|increases?|decreases?|changes?|moves?|"
            r"becomes?|is\s+now|now|set\s+to|raised\s+to|lowered\s+to|cut\s+to|"
            r"to)\s+(?:to\s+)?\$?\s*(\d[\d,]*(?:\.\d+)?)",
            r"\$\s*(\d[\d,]*(?:\.\d+)?)",
            r"\b(\d[\d,]*(?:\.\d+)?)\b",
        )
        for pattern in patterns:
            matches = list(re.finditer(pattern, clause, re.I))
            if matches:
                for match in reversed(matches):
                    raw = match.group(1)
                    cents = _parse_amount(raw, clause)
                    if cents is not None:
                        return cents
    # Last resort: a sentence with approval/limit/threshold and a dollar amount.
    for sentence in _split_clauses(text):
        if not re.search(r"\b(approval|limit|threshold)\b", sentence, re.I):
            continue
        dollar = re.search(r"\$\s*(\d[\d,]*(?:\.\d+)?)", sentence)
        if dollar:
            cents = _parse_amount(dollar.group(1), sentence)
            if cents is not None:
                return cents
        if re.search(r"\b(limit|threshold)\b", sentence, re.I):
            verb = re.search(
                r"(?:drops?|falls?|rises?|increases?|changes?|moves?|is\s+now|becomes?|to|above)"
                r"\s+(?:to\s+)?\$?\s*(\d[\d,]*(?:\.\d+)?)",
                sentence,
                re.I,
            )
            if verb:
                cents = _parse_amount(verb.group(1), sentence)
                if cents is not None:
                    return cents
    return None


def _parse_number(raw: str) -> int | float:
    text = str(raw or "").strip().replace(",", "")
    if "." in text:
        value = float(text)
        return int(value) if value.is_integer() else value
    return int(text)


def _split_clauses(text: str) -> list[str]:
    if not text:
        return []
    return [part.strip() for part in re.split(r"(?<=[.!?;])\s+|\n+", str(text)) if part.strip()]


def _sentence_containing(text: str, position: int) -> str:
    if not text:
        return ""
    start = 0
    for match in re.finditer(r"[.!?;]\s+|\n+", text):
        if match.end() <= position:
            start = match.end()
        elif match.start() >= position:
            return text[start : match.start()].strip()
    return text[start:].strip()


def _full_sentence_containing(text: str, position: int) -> str:
    if not text:
        return ""
    start = 0
    for match in re.finditer(r"[.!?]\\s+|\\n+", text):
        if match.end() <= position:
            start = match.end()
        elif match.start() >= position:
            return text[start : match.start()].strip()
    return text[start:].strip()


def _parse_delivery_window(text: str) -> tuple[dict[str, Any] | None, str | None]:
    pattern = re.compile(
        rf"\b({_MONTH_PATTERN})\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*"
        rf"(?:to|through|throughout|until|till|and|[-–—])\s*"
        rf"(?:({_MONTH_PATTERN})\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\b",
        re.I,
    )
    match = pattern.search(text)
    if not match:
        return None, None
    month_one = _MONTHS.get(match.group(1).lower())
    month_two = _MONTHS.get(match.group(3).lower()) if match.group(3) else month_one
    day_one = int(match.group(2))
    day_two = int(match.group(4))
    if not month_one or not month_two or not (1 <= day_one <= 31 and 1 <= day_two <= 31):
        return None, None
    window = {"start": f"{month_one:02d}-{day_one:02d}", "end": f"{month_two:02d}-{day_two:02d}"}
    return window, match.group(0)


def _normalize_time_unit(raw_unit: str) -> str:
    lower = str(raw_unit or "days").lower()
    if lower.startswith("day"):
        return "days"
    if lower.startswith("hour"):
        return "hours"
    if lower.startswith("week"):
        return "weeks"
    if lower.startswith("month"):
        return "months"
    return "days"


def _parse_window_change(text: str) -> dict[str, Any] | None:
    if not text or not isinstance(text, str):
        return None
    time_re = re.compile(
        r"(\d+(?:\.\d+)?)(?:\s*-\s*|\s+)(days?|hours?|weeks?|months?)\b",
        re.I,
    )
    matches = list(time_re.finditer(text))
    if not matches:
        return None
    # Explicit "from <old time> to <new time>" supplies the new value directly.
    from_to = list(
        re.finditer(
            r"\bfrom\s+\d+(?:\.\d+)?\s*(?:days?|hours?|weeks?|months?)\s+"
            r"(?:to|down\s+to|up\s+to)\s+(\d+(?:\.\d+)?)\s*(days?|hours?|weeks?|months?)\b",
            text,
            re.I,
        )
    )
    new_spans = {match.start(1): match for match in from_to}
    old_spans = set()
    for match in from_to:
        prefix = text[: match.start()]
        old_match = None
        for old in time_re.finditer(prefix):
            old_match = old
        if old_match is not None:
            old_spans.add(old_match.start(1))

    change_indicator = re.compile(
        r"\b(?:now|new|changed?|changes?|becomes?|begins?|starts?|effective|"
        r"instead|updated?|moves?|drops?|rises?|extends?|shortens?|get|gets|from)\b",
        re.I,
    )
    standard_indicator = re.compile(
        r"\b(?:standard|regular|normal|other|others|previous|prior|old|was|were|"
        r"used\s+to|keeps?|remains?)\b",
        re.I,
    )

    best: tuple[int, int, re.Match[str]] | None = None
    for match in matches:
        unit = _normalize_time_unit(match.group(2))
        value = _parse_number(match.group(1))
        if float(value) <= 0:
            continue
        clause = _sentence_containing(text, match.start())
        full_sentence = _full_sentence_containing(text, match.start())
        if not _WINDOW_CONTEXT_RE.search(full_sentence):
            continue
        clause_lower = clause.lower()
        score = 0
        if _WINDOW_CONTEXT_RE.search(full_sentence):
            score += 1
        has_change = bool(change_indicator.search(clause_lower))
        if has_change:
            score += 3
        if standard_indicator.search(clause_lower) and not re.search(
            r"\b(?:now|new|changed?|changes?|instead)\b", clause_lower
        ):
            score -= 4
        before = clause_lower[: max(0, clause_lower.find(match.group(1)))] if match.group(1) in clause_lower else ""
        if re.search(r"\bfrom\s*$", before[-20:]):
            score -= 4
        if re.search(r"\b(?:to|now|becomes?|is\s+now)\s*$", before[-25:]):
            score += 4
        if match.start(1) in new_spans:
            score += 10
        if match.start(1) in old_spans:
            score -= 10
        candidate = (score, match.start(), match)
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    if best is None:
        return None
    score, _, chosen = best
    if score <= 0:
        return None
    clause = _sentence_containing(text, chosen.start())
    unit = _normalize_time_unit(chosen.group(2))
    value = _parse_number(chosen.group(1))
    new_days = value if unit == "days" else None

    standard_value: int | float | None = None
    standard_unit: str | None = None
    standard_match = re.search(
        r"\b(?:other|others|standard|regular|normal|non-holiday)\b[^.;]{0,80}?"
        r"(\d+(?:\.\d+)?)\s*(days?|hours?|weeks?|months?)?\b",
        text,
        re.I,
    )
    if standard_match:
        raw_standard_unit = standard_match.group(2)
        standard_unit = _normalize_time_unit(raw_standard_unit or unit)
        if standard_unit == unit:
            standard_value = _parse_number(standard_match.group(1))
            if not (0 < float(standard_value) <= 10000):
                standard_value = None
    standard_days = standard_value if unit == "days" else None

    delivery_window, raw_date = _parse_delivery_window(text)
    lower = text.lower()
    if delivery_window is None:
        raw_range = re.search(
            rf"\bfrom\b[^.;]{{1,80}}(?:{_MONTH_PATTERN}|\d{{1,2}}/\d{{1,2}}|\bdate\b)",
            text,
            re.I,
        )
        if raw_range:
            delivery_window = {"raw": raw_range.group(0).strip()}
        elif "holiday" in lower:
            delivery_window = {"raw": clause or text.strip()[:200]}
    unit_plural = unit
    result: dict[str, Any] = {
        "new_value": value,
        "new_unit": unit_plural,
        "new_days": new_days,
        "new_hours": value if unit == "hours" else None,
        "new_weeks": value if unit == "weeks" else None,
        "new_months": value if unit == "months" else None,
        "standard_value": standard_value,
        "standard_unit": standard_unit,
        "standard_days": standard_days,
        "delivery_window": delivery_window,
        "window_label": f"from {raw_date}" if raw_date else None,
        "raw": clause or text.strip()[:200],
        "mentions_holiday": "holiday" in lower,
    }
    return result


_PERCENT_STOPWORDS = {
    "a", "an", "the", "of", "to", "from", "by", "on", "in", "at", "for", "with",
    "and", "or", "is", "are", "be", "been", "was", "were", "will", "shall",
    "should", "would", "can", "could", "may", "might", "gets", "get", "get",
    "now", "new", "changed", "changes", "change", "reduced", "reduces",
    "increased", "increases", "raised", "lowered", "drops", "falls", "rises",
    "moves", "becomes", "instead", "only", "all", "that", "this", "it", "its",
    "their", "under", "over", "up", "down", "more", "less", "percent",
    "percentage", "policy", "updated", "latest", "also", "still", "same",
    "everything", "else", "stays", "starts", "start", "our",
}

_KIND_KEYWORDS: dict[str, set[str]] = {
    "credit_bonus": {"bonus", "credit", "credits", "late"},
    "bonus": {"bonus", "bonuses"},
    "discount": {"discount", "discounts"},
    "penalty": {"penalty", "penalties"},
    "fee": {"fee", "fees", "charge", "charges", "surcharge", "surcharges"},
    "credit": {"credit", "credits"},
    "price": {"price", "prices", "cost", "costs", "rate", "rates"},
    "percent": set(),
}


def _meaningful_tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z][a-z0-9_]*", str(text or "").lower())
    tokens: list[str] = []
    for word in words:
        if len(word) < 2 or word in _PERCENT_STOPWORDS:
            continue
        if word not in tokens:
            tokens.append(word)
    return tokens


def _parse_percent_changes(text: str) -> list[dict[str, Any]]:
    if not text or not isinstance(text, str):
        return []
    changes: list[dict[str, Any]] = []
    change_clause_re = re.compile(
        r"\b(?:changed?|changes?|now|new|becomes?|begins?|starts?|effective|"
        r"instead|updated?|reduced|reduces|increased|increases|raised|lowered|"
        r"drops?|falls?|rises?|moves?|cuts?|gets?|to)\b|\bfrom\s+\d",
        re.I,
    )
    standard_clause_re = re.compile(
        r"\b(?:standard|regular|normal|other|others|previous|prior|old|was|were|"
        r"used\s+to|keeps?|remains?)\b",
        re.I,
    )
    raw_clauses: list[str] = []
    for clause in _split_clauses(text):
        parts = re.split(
            r"\s+(?:and|while|but)\s+(?=[^.!?;]*\d+(?:\.\d+)?\s*(?:%|percent))",
            clause,
            flags=re.I,
        )
        raw_clauses.extend(parts)
    for clause in raw_clauses:
        if not re.search(r"%|\bpercent\b", clause, re.I):
            continue
        percent_re = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent\b)", re.I)
        matches = list(percent_re.finditer(clause))
        if not matches:
            continue
        from_to = list(
            re.finditer(
                r"\bfrom\s+(\d+(?:\.\d+)?)\s*(?:%|percent)?\s+"
                r"(?:to|down\s+to|up\s+to)\s+(\d+(?:\.\d+)?)\s*(?:%|percent)\b",
                clause,
                re.I,
            )
        )
        if from_to:
            chosen = matches[-1]
            value = _parse_number(from_to[-1].group(2))
        else:
            best_match = matches[0]
            best_score = -999
            for match in matches:
                before = clause[: match.start()].lower()[-40:]
                score = 0
                if re.search(r"\b(?:to|now|at|by|of|gets?|reduced\s+by|increased\s+by)\s*$", before):
                    score += 2
                if re.search(r"\b(?:now|new|changes?\s+to|increases?\s+to|drops?\s+to)\b[^%]{0,15}$", before):
                    score += 3
                if re.search(r"\b(?:was|old|previous|current|standard|from)\b[^%]{0,20}$", before):
                    score -= 3
                if score >= best_score:
                    best_score = score
                    best_match = match
            chosen = best_match
            value = _parse_number(chosen.group(1))
        lower = clause.lower()
        if re.search(r"\bbonus\b", lower) and re.search(r"\b(?:credit|credits|late)\b", lower):
            kind = "credit_bonus"
        elif re.search(r"\bbonus(?:es)?\b", lower):
            kind = "bonus"
        elif re.search(r"\bdiscounts?\b", lower):
            kind = "discount"
        elif re.search(r"\bpenalt(?:y|ies)\b", lower):
            kind = "penalty"
        elif re.search(r"\bfees?\b|\bcharg(?:e|es|ed)\b|\bsurcharges?\b", lower):
            kind = "fee"
        elif re.search(r"\bcredits?\b", lower):
            kind = "credit"
        elif re.search(r"\b(?:price|prices|cost|costs|rate|rates)\b", lower):
            kind = "price"
        else:
            if not re.search(
                r"\b(?:changed?|changes?|now|new|reduced|increased|raised|lowered|"
                r"drops?|rises?|gets?|from\s+\d|to\s+\d)\b",
                lower,
            ):
                continue
            kind = "percent"
        direction = "increase"
        if re.search(r"\b(?:reduced|decreases?|decreased|lowered|drops?|falls?|cuts?|down|less)\b", lower):
            direction = "decrease"
        raw_subject = clause[: chosen.start()].strip() if chosen.start() <= len(clause) else clause
        subject = re.sub(r"[.;:,]+$", "", raw_subject).strip()
        keywords = _meaningful_tokens(subject + " " + clause)
        has_change_signal = bool(from_to or change_clause_re.search(lower))
        if standard_clause_re.search(lower) and not re.search(
            r"\b(?:now|new|changed?|changes?|instead)\b", lower
        ):
            has_change_signal = False
        changes.append(
            {
                "percent": value,
                "kind": kind,
                "direction": direction,
                "clause": re.sub(r"[.;,]+$", "", clause).strip(),
                "subject": subject,
                "keywords": keywords,
                "raw": clause,
                "_has_change_signal": has_change_signal,
            }
        )
    if not changes:
        return []
    changed_only = [item for item in changes if item["_has_change_signal"]]
    selected = changed_only or changes
    for item in selected:
        item.pop("_has_change_signal", None)
    return selected


def _extract_bonus_percent(text: str) -> int | float | None:
    for change in _parse_percent_changes(text):
        if change["kind"] == "credit_bonus":
            return change["percent"]
        if change["kind"] == "bonus" and re.search(r"\b(?:credit|late)\b", change["raw"], re.I):
            return change["percent"]
    return None


def _extract_in_flight_policy(payload: dict[str, Any], answer_text: str = "") -> str | None:
    view = _resolution_view(payload)
    for key in ("in_flight_policy", "pending_policy", "policy_version"):
        value = view.get(key)
        if isinstance(value, str) and value.strip() and value.strip().lower() not in {"resolved", "details"}:
            return value.strip().rstrip(".")
    treatment = view.get("treatment")
    if isinstance(treatment, str) and treatment.strip():
        normalized = re.sub(r"[\s-]+", "_", treatment.strip().lower())
        if normalized in {
            "retain_previous_policy",
            "keep_previous_policy",
            "previous_policy",
            "retain_previous",
            "grandfather_previous_policy",
        }:
            return "retain_previous_policy"
        if normalized in {
            "apply_new_policy",
            "new_policy",
            "apply_new",
            "retroactive_new_policy",
        }:
            return "apply_new_policy"
        if "previous" in normalized and any(word in normalized for word in ("retain", "keep", "old")):
            return "retain_previous_policy"
        if "new" in normalized and any(word in normalized for word in ("apply", "adopt", "use", "switch")):
            return "apply_new_policy"
        if normalized not in {"exempt_from_cap", "counts_toward_cap"}:
            return treatment.strip().rstrip(".")
    for key in ("policy", "value"):
        value = view.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().rstrip(".")
    decision = view.get("decision")
    if isinstance(decision, str) and decision.strip():
        return decision.strip().rstrip(".")
    answer = str(answer_text or "").strip()
    if answer:
        lower = answer.lower()
        if re.search(r"\b(?:keep|keeps|retain|retains|retain|grandfather|previous|prior|old|existing)\b", lower):
            if re.search(r"\b(?:keep|keeps|retain|retains|grandfather|previous|prior|old|existing)\b", lower):
                if not re.search(r"\b(?:new\s+policy|new\s+rules?|retroactive)\b", lower) or re.search(
                    r"\b(?:keep|retain|prior|previous|old)\b", lower
                ):
                    return "retain_previous_policy"
        if re.search(r"\b(?:new\s+policy|new\s+rules?|retroactive|use\s+the\s+new)\b", lower):
            return "apply_new_policy"
        return answer.rstrip(".")
    return None


def _parse_threshold_changes(text: str) -> list[dict[str, Any]]:
    if not text or not isinstance(text, str):
        return []
    changes: list[dict[str, Any]] = []
    threshold_re = re.compile(
        r"\b(?:threshold|limit|minimum|maximum|cutoff|cut-off|reorder\s+point)\b",
        re.I,
    )
    for clause in _split_clauses(text):
        if not threshold_re.search(clause):
            continue
        # Money threshold/limit clauses are handled by the dedicated approval
        # limit parser; generic threshold parsing covers counts/units/etc.
        if re.search(r"\b(?:approval|approve|limit|threshold)\b", clause, re.I) and re.search(
            r"\$|\b\d[\d,]*(?:\.\d+)?\s*(?:dollars?|cents?)\b", clause, re.I
        ):
            continue
        value_unit = r"(\$?\s*\d[\d,]*(?:\.\d+)?)\s*([a-zA-Z%]+)?"
        from_to = list(
            re.finditer(
                r"\bfrom\s+" + value_unit + r"\s+(?:to|down\s+to|up\s+to)\s+" + value_unit,
                clause,
                re.I,
            )
        )
        if from_to:
            match = from_to[-1]
            old_raw = match.group(1)
            new_raw = match.group(3)
            unit_raw = match.group(4) or match.group(2)
        else:
            change_match = re.search(
                r"(?:drops?|falls?|rises?|increases?|decreases?|changes?|moves?|"
                r"becomes?|is\s+now|set\s+to|raised\s+to|lowered\s+to|cut\s+to|"
                r"to)\s+(?:to\s+)?(?:the\s+)?(\$?\s*\d[\d,]*(?:\.\d+)?)\s*([a-zA-Z%]+)?(?!\s*%)",
                clause,
                re.I,
            )
            if not change_match:
                continue
            match = change_match
            old_raw = None
            new_raw = change_match.group(1)
            unit_raw = change_match.group(2)
        if not new_raw:
            continue
        new_clean = str(new_raw).replace("$", "").replace(",", "").strip()
        try:
            new_number: int | float = _parse_number(new_clean)
        except ValueError:
            continue
        old_number: int | float | None = None
        if old_raw:
            try:
                old_number = _parse_number(str(old_raw).replace("$", "").replace(",", "").strip())
            except ValueError:
                old_number = None
        is_money = "$" in clause or bool(re.search(r"\b(?:dollars?|cents?)\b", clause, re.I))
        if is_money:
            new_value: int | float = _int_cents(new_number) if _int_cents(new_number) is not None else new_number
            # For dollar thresholds keep a readable number as well as cents.
            if "cents" in clause.lower():
                new_value = _int_cents(new_number) or new_number
            else:
                cents = _dollars_to_cents(new_clean)
                if cents is not None:
                    new_value = cents
            if old_number is not None:
                if "cents" in clause.lower():
                    old_number = _int_cents(old_number) or old_number
                else:
                    old_clean = str(old_raw or "").replace("$", "").replace(",", "").strip()
                    old_cents = _dollars_to_cents(old_clean)
                    if old_cents is not None:
                        old_number = old_cents
        else:
            new_value = new_number
        unit = None
        if unit_raw and unit_raw.lower() not in {
            "the", "a", "an", "to", "is", "now", "it", "they", "this", "that"
        }:
            unit = unit_raw.lower()
        subject = clause
        threshold_match = threshold_re.search(clause)
        if threshold_match:
            subject = clause[: threshold_match.end()]
        subject = re.sub(r"\b(?:from|to|the|a|an)\b", " ", subject, flags=re.I)
        keywords = _meaningful_tokens(subject + " " + clause)
        changes.append(
            {
                "new_value": new_value,
                "old_value": old_number,
                "unit": unit,
                "is_money": is_money,
                "clause": re.sub(r"[.;,]+$", "", clause).strip(),
                "subject": subject.strip(),
                "keywords": keywords,
                "raw": clause,
            }
        )
    return changes


def _match_rules_by_tokens(
    rules: list[dict[str, Any]],
    keywords: list[str],
    kind_tokens: set[str],
    *,
    allowed_categories: set[str] | None = None,
    require_specific: bool = True,
) -> list[dict[str, Any]]:
    subject_tokens = {token for token in keywords if token}
    if not subject_tokens:
        return []
    specific_tokens = subject_tokens - kind_tokens
    best_score = 0
    best_rules: list[dict[str, Any]] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        category = str(rule.get("category", "")).lower()
        text = f"{rule.get('name', '')} {rule.get('statement', '')}".lower()
        rule_tokens = set(_meaningful_tokens(text))
        shared = subject_tokens & rule_tokens
        shared_kind = (kind_tokens & subject_tokens) & rule_tokens
        shared_specific = specific_tokens & rule_tokens
        if allowed_categories is not None and category not in allowed_categories and not shared_kind:
            continue
        if require_specific and specific_tokens and not shared_specific:
            continue
        if not specific_tokens and not shared_kind:
            continue
        if specific_tokens and not shared_kind and len(shared) < 2:
            continue
        score = len(shared) + 2 * len(shared_kind)
        if score <= 0:
            continue
        if score > best_score:
            best_score = score
            best_rules = [rule]
        elif score == best_score:
            best_rules.append(rule)
    return best_rules


def _next_rule_id(rules: list[dict[str, Any]]) -> str:
    largest = 0
    for rule in rules:
        match = re.match(r"^R(\d+)$", str(rule.get("id", "")).strip(), re.I)
        if match:
            largest = max(largest, int(match.group(1)))
    return f"R{largest + 1}"


def _refresh_approval_workflows(
    existing: Any, rules: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    derived = [entry for rule in rules if (entry := _approval_workflow_entry(rule)) is not None]
    existing_list = copy.deepcopy(existing) if isinstance(existing, list) else []
    if not derived:
        if existing_list:
            return existing_list
        return [_default_approval_workflow()]
    derived_map = {entry["rule_id"]: entry for entry in derived}
    out: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for item in existing_list:
        if not isinstance(item, dict):
            continue
        rid = item.get("rule_id")
        if rid in derived_map:
            if rid not in seen:
                out.append(derived_map[rid])
                seen.add(rid)
            continue
        if rid is None and item.get("id") == "D-approvals-default":
            continue
        out.append(item)
    for entry in derived:
        if entry["rule_id"] not in seen:
            out.append(entry)
            seen.add(entry["rule_id"])
    return out


def _refresh_financial_calculations(
    existing: Any, rules: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    derived = [entry for rule in rules if (entry := _financial_calculation_entry(rule)) is not None]
    existing_list = copy.deepcopy(existing) if isinstance(existing, list) else []
    if not derived:
        if existing_list:
            return existing_list
        return [_default_financial_calculation()]
    derived_map = {entry["rule_id"]: entry for entry in derived}
    current_rule_ids = {rule.get("id") for rule in rules}
    out: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for item in existing_list:
        if not isinstance(item, dict):
            continue
        rid = item.get("rule_id")
        if rid in derived_map:
            if rid not in seen:
                out.append(derived_map[rid])
                seen.add(rid)
            continue
        if rid is None and item.get("id") == "D-financial-default":
            continue
        if rid is not None and rid in current_rule_ids:
            # Existing rule still exists but no longer matches; drop stale derived view.
            continue
        out.append(item)
    for entry in derived:
        if entry["rule_id"] not in seen:
            out.append(entry)
            seen.add(entry["rule_id"])
    return out


def _refresh_error_handling_rules(
    existing: Any, rules: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    categories = {"failures", "duplicate_events", "integrations"}
    derived = [
        _error_handling_from_rule(rule)
        for rule in rules
        if str(rule.get("category", "")).lower() in categories
    ]
    existing_list = copy.deepcopy(existing) if isinstance(existing, list) else []
    if not derived:
        if existing_list:
            return existing_list
        return [_default_error_handling_rule()]
    derived_map = {entry["rule_id"]: entry for entry in derived}
    out: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for item in existing_list:
        if not isinstance(item, dict):
            continue
        rid = item.get("rule_id")
        if rid in derived_map:
            if rid not in seen:
                out.append(derived_map[rid])
                seen.add(rid)
            continue
        if rid is None and item.get("id") == "D-error-handling-default":
            continue
        out.append(item)
    for entry in derived:
        if entry["rule_id"] not in seen:
            out.append(entry)
            seen.add(entry["rule_id"])
    return out


# ---------------------------------------------------------------------------
# Clarification / unresolved-topic helpers
# ---------------------------------------------------------------------------


_CLARIFICATION_METADATA_KEYS = {
    "resolved",
    "decision",
    "details",
    "resolution",
    "topic",
    "conversation_id",
    "treatment",
    "scope",
    "boundary",
    "exact_limit_requires_approval",
    "exact_limit_approval_required",
    "requires_approval_at_limit",
    "requires_approval",
    "exact_requires_approval",
    "boundary_requires_approval",
    "approval_boundary_exact",
    "approval_boundary_inclusive",
    "approval_boundary",
    "boundary_inclusive",
    "inclusive",
    "policy_version",
    "exempt",
    "exempt_from_cap",
    "credit_bonus_cap_exempt",
    "bonus_cap_exempt",
    "credit_bonus_exempt",
    "cap_exempt",
    "cap_applies",
    "counts_toward_cap",
    "in_flight_policy",
    "pending_policy",
    "policy",
    "bonus_scope",
    "value",
    "result",
    "limit",
}

# Only resolution-envelope metadata is stripped from already-persisted rule
# facts; explicit derived fields such as boundary_inclusive, bonus_scope,
# credit_bonus_cap_exempt and in_flight_policy are legitimate rule facts.
_RULE_FACT_METADATA_KEYS = {
    "resolved",
    "decision",
    "details",
    "resolution",
    "topic",
    "conversation_id",
    "treatment",
    "scope",
    "boundary",
    "value",
    "result",
    "limit",
    "exact_limit_requires_approval",
    "exact_limit_approval_required",
    "requires_approval_at_limit",
    "exact_requires_approval",
    "boundary_requires_approval",
    "approval_boundary_exact",
    "approval_boundary",
    "exempt",
    "cap_applies",
    "counts_toward_cap",
    "pending_policy",
    "policy",
}


def _resolution_payload(resolution: Any) -> dict[str, Any]:
    return _resolution_view(resolution)


def _resolution_view(resolution: Any) -> dict[str, Any]:
    if not isinstance(resolution, dict):
        return {}
    payload = {key: copy.deepcopy(value) for key, value in resolution.items()}
    for key in ("decision", "details", "value", "result", "resolution"):
        value = resolution.get(key)
        if isinstance(value, dict):
            for nested_key, nested_value in value.items():
                payload.setdefault(nested_key, copy.deepcopy(nested_value))
    return payload


def _build_clarification(followup: dict[str, Any], index: int) -> dict[str, Any]:
    raw = followup if isinstance(followup, dict) else {}
    topic = raw.get("topic") or raw.get("category") or ""
    category = raw.get("category") or "general"
    question = raw.get("question")
    answer = raw.get("answer")
    person_id = raw.get("person_id") or raw.get("person")
    person_name = raw.get("person_name")
    role = raw.get("role")
    stage = raw.get("stage")
    cid = _as_int(raw.get("conversation_id"))
    if cid is None and isinstance(raw.get("source"), dict):
        cid = _as_int(raw["source"].get("conversation_id"))
    attributed = cid is not None
    # An unattributed answer cannot be applied as a resolved fact: it is kept
    # as a marked default/uncertainty and never updates rules.
    resolved = bool(raw.get("resolved", False)) and attributed
    resolution = raw.get("resolution") if isinstance(raw.get("resolution"), dict) else None
    status = raw.get("status")

    decision: Any = None
    if attributed:
        if resolution is not None:
            if resolution.get("decision") is not None:
                decision = copy.deepcopy(resolution["decision"])
            elif resolution.get("value") is not None:
                decision = copy.deepcopy(resolution["value"])
            elif resolution.get("details") is not None and not isinstance(resolution["details"], dict):
                decision = copy.deepcopy(resolution["details"])
            else:
                non_meta = {k: v for k, v in resolution.items() if k not in ("topic", "conversation_id")}
                if len(non_meta) == 1:
                    decision = copy.deepcopy(next(iter(non_meta.values())))
                elif non_meta:
                    decision = copy.deepcopy(non_meta)
        elif resolved:
            decision = answer

    if attributed:
        source: dict[str, Any] = {"conversation_id": cid, "event": "world_ask"}
        if person_id is not None:
            source["person"] = person_id
        if person_name is not None:
            source["person_name"] = person_name
        if role is not None:
            source["role"] = role
        is_default = False
        reason = raw.get("reason") or (
            f"Recorded answer from {person_name or person_id or 'client'} in conversation {cid} about {topic or 'change follow-up'}"
        )
        rationale = None
        risk = None
    else:
        source = {"type": "default"}
        is_default = True
        reason = raw.get("reason") or "Unattributed follow-up answer from discovery"
        rationale = "No recorded conversation citation was attached to this follow-up answer"
        risk = "Answer may be unsupported because no conversation reference was recorded"

    clarification: dict[str, Any] = {
        "topic": topic,
        "category": category,
        "stage": stage,
        "question": question,
        "answer": answer,
        "person_id": person_id,
        "person_name": person_name,
        "role": role,
        "conversation_id": cid,
        "resolved": resolved,
        "decision": decision,
        "details": copy.deepcopy(resolution) if resolution is not None else (answer if resolved else None),
        "source": source,
        "reason": reason,
        "is_default": is_default,
    }
    if resolution is not None:
        clarification["resolution"] = copy.deepcopy(resolution)
    if status is not None:
        clarification["status"] = status
    if is_default:
        clarification["rationale"] = rationale
        clarification["risk"] = risk
    return clarification


def _followup_record(clarification: dict[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = {
        "topic": clarification.get("topic"),
        "category": clarification.get("category"),
        "stage": clarification.get("stage"),
        "person_id": clarification.get("person_id"),
        "person_name": clarification.get("person_name"),
        "role": clarification.get("role"),
        "question": clarification.get("question"),
        "answer": clarification.get("answer"),
        "conversation_id": clarification.get("conversation_id"),
        "resolved": clarification.get("resolved"),
        "decision": clarification.get("decision"),
        "status": clarification.get("status"),
        "source": copy.deepcopy(clarification.get("source")),
        "is_default": clarification.get("is_default"),
    }
    if clarification.get("resolution") is not None:
        record["resolution"] = copy.deepcopy(clarification.get("resolution"))
    return record


def _coerce_boundary_value(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        for nested in (
            "exact_limit_requires_approval",
            "boundary_inclusive",
            "boundary",
            "inclusive",
            "requires_approval",
            "exact_requires_approval",
            "value",
        ):
            if nested in value:
                coerced = _coerce_boundary_value(value[nested])
                if coerced is not None:
                    return coerced
        return None
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = re.sub(r"[\s-]+", "_", value.strip().lower())
        if normalized in {
            "inclusive",
            "inclusive_of",
            "included",
            ">=",
            "gte",
            "greater_or_equal",
            "greater_than_or_equal",
            "at_least",
            "yes",
            "true",
        }:
            return True
        if normalized in {
            "exclusive",
            "exclusive_of",
            "excluded",
            ">",
            "gt",
            "strict",
            "strictly_above",
            "above",
            "exclusive_above",
            "no",
            "false",
        }:
            return False
        coerced = _coerce_bool(value)
        if coerced is not None:
            return coerced
    return None


def _infer_boundary_from_text(text: str) -> bool | None:
    value = str(text or "").strip()
    if not value:
        return None
    lower = value.lower()
    negative_patterns = (
        r"\b(?:does\s+not|doesn't|do\s+not|don't|need\s+not|needn't)\s+(?:require|need)\s+approval\b",
        r"\bapproval\s+is\s+not\s+(?:required|needed)\b",
        r"\bno\s+approval\b",
        r"\bnot\s+(?:required|needed)\b",
        r"\b(?:only|solely)\b[^.\n]{0,50}\b(?:above|over|more\s+than|greater\s+than|exceeding)\b",
        r"\b(?:above|over|more\s+than|greater\s+than|exceeding)\b[^.\n]{0,40}\b(?:only|approval\s+applies)\b",
        r"\bexclusive(?:ly)?\b",
        r"\bnot\s+inclusive\b",
        r"\bexactly\b[^.\n]{0,60}\b(?:does\s+not|doesn't|do\s+not|don't|is\s+not|isn't|need\s+not|not|no)\b[^.\n]{0,35}\b(?:require|requires|needed|approval|approved)\b",
    )
    if any(re.search(pattern, lower) for pattern in negative_patterns):
        return False
    positive_patterns = (
        r"\bexactly\b[^.\n]{0,60}\b(?:requires?|needs?|must\s+be\s+approved|is\s+required|does\s+require|triggers?)\b",
        r"\b(?:at\s+)?exactly\s+\$?\s*\d[\d,]*(?:\.\d+)?[^.\n]{0,45}\b(?:approval\s+is\s+required|requires?\s+approval|needs?\s+approval|must\s+be\s+approved|requires?|needs?)\b",
        r"\b(?:requires?|needs?)\s+approval\b",
        r"\bapproval\s+is\s+(?:required|needed)\b",
        r"\bmust\s+be\s+approved\b",
        r"\b(?:inclusive|inclusively)\b",
    )
    if any(re.search(pattern, lower) for pattern in positive_patterns):
        return True
    if lower.startswith("yes") and re.search(r"\b(?:approval|approve|required|limit|threshold|exactly)\b", lower):
        return True
    if lower.startswith("no") and re.search(r"\b(?:approval|approve|required|limit|threshold|exactly)\b", lower):
        return False
    return None


def _extract_boundary_inclusive(
    payload: dict[str, Any], answer_text: str, question_text: str = ""
) -> bool | None:
    # question_text is intentionally ignored: polarity must come from the
    # resolved payload or the answer itself, never from the question wording.
    view = _resolution_view(payload)
    keys = (
        "exact_limit_requires_approval",
        "exact_limit_approval_required",
        "requires_approval_at_limit",
        "boundary_inclusive",
        "approval_boundary_inclusive",
        "inclusive",
        "boundary",
        "exact_requires_approval",
        "boundary_requires_approval",
        "approval_boundary_exact",
        "approval_boundary",
    )
    for key in keys:
        if key in view:
            coerced = _coerce_boundary_value(view[key])
            if coerced is not None:
                return coerced
    if "value" in view:
        coerced = _coerce_boundary_value(view["value"])
        if coerced is not None:
            return coerced
    decision = view.get("decision")
    if isinstance(decision, str):
        inferred = _infer_boundary_from_text(decision)
        if inferred is not None:
            return inferred
    return _infer_boundary_from_text(answer_text)


def _infer_cap_exempt_from_text(text: str) -> bool | None:
    value = str(text or "").strip()
    if not value:
        return None
    lower = value.lower()
    if re.search(
        r"\bnot\s+exempt\b|\bnever\s+exempt\b|\bno,\s*(?:it\s+)?(?:still|remains|is)\b|"
        r"\bnot\s+exempted\b",
        lower,
    ):
        return False
    if re.search(
        r"\b(?:still|remains?|stays?)\s+(?:subject|capped|limited|under)\b|"
        r"\bsubject\s+to\s+(?:the\s+)?(?:original\s+)?cap\b|"
        r"\bnever\s+exceeds?\b|\bcannot\s+exceed\b|\bmust\s+not\s+exceed\b|"
        r"\bstill\s+appl(?:y|ies)\b|\bcapped\s+at\b|\bwithin\s+(?:the\s+)?cap\b|"
        r"\bcap\s+(?:applies|includes|covers|remains)\b|"
        r"\bcounts?\s+(?:toward|towards|against)\b|\bcounted\s+(?:toward|towards|against)\b|"
        r"\bincluded\s+in\b[^.\n]{0,30}\bcap\b",
        lower,
    ):
        return False
    if re.search(
        r"\bdoes\s+not\s+count\b|\bdoesn't\s+count\b|\bdo\s+not\s+count\b|"
        r"\bdon't\s+count\b|\bnot\s+counted\b",
        lower,
    ):
        return True
    if re.search(r"\bexempt(?:ed|ion)?\b", lower):
        return True
    if re.search(
        r"\b(?:can|may|is\s+allowed\s+to|does)\s+exceed\b|\babove\s+the\s+cap\b|"
        r"\bnot\s+(?:subject|capped|limited|included)\b[^.\n]{0,30}\bcap\b|"
        r"\bexceeds?\s+the\s+cap\b|\boutside\b[^.\n]{0,25}\bcap\b|"
        r"\bbeyond\b[^.\n]{0,25}\bcap\b|\bexcluded\s+from\b[^.\n]{0,25}\bcap\b|"
        r"\bunlimited\b|\bdisregarded\b",
        lower,
    ):
        return True
    return None


def _extract_cap_exempt(
    payload: dict[str, Any], answer_text: str, question_text: str = ""
) -> bool | None:
    # question_text is intentionally ignored: never infer from question wording.
    view = _resolution_view(payload)
    keys = (
        "credit_bonus_cap_exempt",
        "bonus_cap_exempt",
        "credit_bonus_exempt",
        "exempt_from_cap",
        "cap_exempt",
        "exempt",
        "is_exempt",
        "credit_bonus_cap",
    )
    for key in keys:
        if key in view:
            value = view[key]
            if isinstance(value, dict):
                for nested in (
                    "exempt",
                    "credit_bonus_cap_exempt",
                    "bonus_cap_exempt",
                    "exempt_from_cap",
                    "is_exempt",
                    "value",
                ):
                    if nested in value:
                        coerced = _coerce_bool(value[nested])
                        if coerced is not None:
                            return coerced
            coerced = _coerce_bool(value)
            if coerced is not None:
                return coerced
    for key in ("counts_toward_cap", "cap_applies"):
        if key in view:
            coerced = _coerce_bool(view[key])
            if coerced is not None:
                return not coerced
    treatment = view.get("treatment")
    if isinstance(treatment, str) and treatment.strip():
        normalized = re.sub(r"[\s-]+", "_", treatment.strip().lower())
        if normalized in {
            "exempt",
            "exempted",
            "exempt_from_cap",
            "outside_cap",
            "excluded_from_cap",
            "not_subject_to_cap",
            "not_counted",
            "not_counted_toward_cap",
            "disregarded",
            "unlimited",
        }:
            return True
        if normalized in {
            "counts_toward_cap",
            "counts",
            "counted_toward_cap",
            "subject_to_cap",
            "included_in_cap",
            "cap_applies",
            "within_cap",
            "capped",
            "not_exempt",
            "no_exemption",
            "part_of_cap",
        }:
            return False
    if "value" in view:
        coerced = _coerce_bool(view["value"])
        if coerced is not None:
            return coerced
    decision = view.get("decision")
    if isinstance(decision, str):
        inferred = _infer_cap_exempt_from_text(decision)
        if inferred is not None:
            return inferred
    return _infer_cap_exempt_from_text(answer_text)


def _topic_aliases(value: Any) -> set[str]:
    slug = _slug(value)
    aliases = {slug}
    changed = True
    while changed:
        changed = False
        for prefix in ("d_", "u_", "u_followup_", "followup_", "default_"):
            for item in list(aliases):
                if item.startswith(prefix) and len(item) > len(prefix):
                    stripped = item[len(prefix):]
                    if stripped not in aliases:
                        aliases.add(stripped)
                        changed = True
    return aliases


def _item_matches_topic_aliases(
    item: Any, aliases: set[str], questions: set[str] | None = None
) -> bool:
    if not aliases or not isinstance(item, dict):
        return False
    for key in ("id", "key", "topic"):
        value = item.get(key)
        if value is None:
            continue
        if _topic_aliases(value) & aliases:
            return True
    if questions:
        question = item.get("question")
        if isinstance(question, str) and question.strip().lower() in questions:
            return True
    return False


def _match_default(
    defaults: list[dict[str, Any]], topic: Any, category: Any, question: Any
) -> dict[str, Any] | None:
    topic_key = _slug(topic)
    question_text = str(question or "").strip().lower()
    for default in defaults:
        if not isinstance(default, dict):
            continue
        candidates = [default.get("key"), default.get("topic"), default.get("id"), default.get("category")]
        for candidate in candidates:
            candidate_key = _slug(candidate)
            if not topic_key or not candidate_key:
                continue
            if candidate_key == topic_key:
                return default
            if len(candidate_key) >= 4 and candidate_key in topic_key:
                return default
            if len(topic_key) >= 4 and topic_key in candidate_key:
                return default
        if question_text and str(default.get("question") or "").strip().lower() == question_text:
            return default
    return None


# ---------------------------------------------------------------------------
# Change mold
# ---------------------------------------------------------------------------


def build_change_mold(
    *,
    order: dict,
    previous_mold: dict | None,
    version: str,
    change_conversation_id: int,
    change_text: str,
    followup_answers: list[dict],
    unresolved_topics: list[dict],
    defaults: list[dict],
    now: str | None = None,
) -> dict:
    """Build the next mold version for a change order.

    The change text is parsed generically (approval threshold, return/refund
    window, late-return credit bonus).  Follow-up answers are applied where
    resolved and recorded as clarifications; unresolved topics and caller
    provided defaults are carried as explicitly marked defaults.
    """
    now_iso = _now(now)
    order = order if isinstance(order, dict) else {}
    order_id = order.get("order_id")
    run_id = order.get("run_id")
    change_cid_int = _as_int(change_conversation_id)
    change_cid = change_cid_int if change_cid_int is not None else change_conversation_id
    change_text = str(change_text or "")
    followup_answers = followup_answers or []
    unresolved_topics = unresolved_topics or []
    raw_defaults = defaults or []
    prev_snapshot = copy.deepcopy(previous_mold) if previous_mold is not None else None

    product_id = order.get("product_id") or (prev_snapshot or {}).get("product_id") or ""
    client_name = order.get("client_name") or (prev_snapshot or {}).get("client_name") or product_id

    if prev_snapshot is None:
        minimal_order = dict(order)
        minimal_order.setdefault("product_id", product_id)
        minimal_order.setdefault("order_id", order_id)
        minimal_order.setdefault("run_id", run_id)
        minimal_order.setdefault("client_name", client_name)
        minimal_order.setdefault("request_text", order.get("request_text") or "")
        current: dict[str, Any] = build_initial_mold(
            order=minimal_order,
            version=version,
            brief=None,
            brief_conversation_id=None,
            tools=None,
            tools_conversation_id=None,
            answers=[],
            rules=[],
            objectives=[],
            delivery_types=[],
            coverage={},
            defaults=raw_defaults,
            warnings=[],
            now=now_iso,
        )
        previous_defaults: list[dict[str, Any]] = []
        prev_uncertainties: list[dict[str, Any]] = []
        previous_history: list[dict[str, Any]] = []
        previous_clarifications: list[dict[str, Any]] = []
        prev_warnings: list[str] = []
    else:
        current = copy.deepcopy(prev_snapshot)
        previous_defaults = _normalize_defaults(current.get("defaults_and_assumptions") or [])
        prev_uncertainties = copy.deepcopy(current.get("outstanding_uncertainties") or [])
        previous_history = copy.deepcopy(current.get("change_history") or [])
        previous_clarifications = copy.deepcopy(current.get("clarifications") or [])
        prev_discovery = current.get("discovery") if isinstance(current.get("discovery"), dict) else {}
        prev_warnings = [str(w) for w in (prev_discovery.get("warnings") or [])]
        current.setdefault("client_name", client_name)
        current.setdefault("product_id", product_id)
        current.setdefault("mold_schema_version", MOLD_SCHEMA_VERSION)
        current.setdefault("status", "active")
        current.setdefault("created_at", now_iso)
        current.setdefault("source_request", {"text": order.get("request_text") or "", "source": {"event": "client_request"}})
        if not isinstance(current.get("business_objectives"), list) or not current.get("business_objectives"):
            current["business_objectives"] = [_default_objective()]
        if not isinstance(current.get("stakeholders"), list):
            current["stakeholders"] = []
        if not isinstance(current.get("delivery_types"), list) or not current.get("delivery_types"):
            current["delivery_types"] = [_default_delivery_type()]
        if not isinstance(current.get("input_schema"), dict):
            current["input_schema"] = {
                "delivery_types": [d.get("kind") for d in current["delivery_types"] if isinstance(d, dict)],
                "source": {"type": "derived", "from": "delivery_types"},
            }
        if not isinstance(current.get("output_schema"), dict):
            current["output_schema"] = {
                "statuses": ["handled", "deferred", "rejected"],
                "fields": ["status", "summary", "data"],
                "source": {"type": "harness_contract"},
            }
        if not isinstance(current.get("rule_precedence"), list):
            current["rule_precedence"] = _default_precedence_entries(current.get("rules") if isinstance(current.get("rules"), list) else [])
        if not isinstance(current.get("approval_workflows"), list):
            current["approval_workflows"] = []
        if not isinstance(current.get("financial_calculations"), list):
            current["financial_calculations"] = []
        if not isinstance(current.get("service_contracts"), list):
            current["service_contracts"] = []
        if not isinstance(current.get("error_handling_rules"), list):
            current["error_handling_rules"] = []
        if not isinstance(current.get("success_metrics"), list) or not current.get("success_metrics"):
            current["success_metrics"] = [_default_success_metric()]
        if not isinstance(current.get("outstanding_uncertainties"), list):
            current["outstanding_uncertainties"] = []
        if not isinstance(current.get("discovery"), dict):
            current["discovery"] = {
                "coverage": {},
                "questions_asked": 0,
                "rules_count": 0,
                "defaults_count": 0,
                "warnings": [],
                "model": None,
                "tokens": None,
                "cost_usd": None,
            }

    change_meta = {
        "order_id": order_id,
        "conversation_id": change_cid,
        "event": "change_order_received",
    }

    raw_prev_rules = current.get("rules") if isinstance(current.get("rules"), list) else []
    rules: list[dict[str, Any]] = [
        _normalize_rule(rule, index, preserve_extra=True)
        for index, rule in enumerate(raw_prev_rules)
        if isinstance(rule, dict)
    ]
    added_ids: set[str] = set()
    modified_ids: set[str] = set()
    original_statements: dict[str, str] = {}

    def apply_change_to_rule(
        rule: dict[str, Any],
        *,
        new_statement: Any = _UNSET,
        new_sf: Any = _UNSET,
        new_condition: Any = _UNSET,
        reason_suffix: str = "",
        clarification: dict[str, Any] | None = None,
    ) -> None:
        rid = str(rule.get("id"))
        is_added = rid in added_ids
        if not is_added:
            old_statement = str(rule.get("statement") or "")
            if rid not in original_statements:
                original_statements[rid] = old_statement
            rule["previous_statement"] = original_statements[rid]
        if new_statement is not _UNSET:
            rule["statement"] = new_statement
        if new_sf is not _UNSET:
            rule["structured_facts"] = new_sf
        if new_condition is not _UNSET:
            rule["condition"] = new_condition
        source = copy.deepcopy(rule.get("source")) if isinstance(rule.get("source"), dict) else {"type": "default"}
        source["change"] = copy.deepcopy(change_meta)
        if clarification is not None:
            cl = {
                "conversation_id": clarification.get("conversation_id"),
                "event": "world_ask",
                "topic": clarification.get("topic"),
            }
            if clarification.get("person_id") is not None:
                cl["person"] = clarification.get("person_id")
            existing_cl = source.get("clarifications")
            if not isinstance(existing_cl, list):
                existing_cl = []
            if not any(
                isinstance(item, dict)
                and item.get("conversation_id") == cl["conversation_id"]
                and item.get("topic") == cl["topic"]
                for item in existing_cl
            ):
                existing_cl.append(cl)
            source["clarifications"] = existing_cl
        rule["source"] = source
        if reason_suffix:
            base_reason = str(rule.get("reason") or "")
            if reason_suffix.strip() not in base_reason:
                rule["reason"] = (base_reason + " " + reason_suffix).strip()
        if is_added:
            rule["status"] = "added"
        elif rid in modified_ids:
            rule["status"] = "modified"
        else:
            modified_ids.add(rid)
            rule["status"] = "modified"
            rule["modified_by_order"] = order_id

    # --- Generic change parsing: approval threshold -----------------------
    parsed_feature_count = 0
    source_person_name = client_name or "client"

    def change_source() -> dict[str, Any]:
        return {
            "person": "change_order",
            "person_name": source_person_name,
            "conversation_id": change_cid,
            "event": "change_order_received",
            "change": copy.deepcopy(change_meta),
        }

    def add_new_change_rule(
        *,
        name: str,
        category: str,
        statement: str,
        structured_facts: dict[str, Any],
        condition: dict[str, Any] | None,
        action: str | None,
        applies_to: list[str],
        reason: str,
    ) -> dict[str, Any]:
        new_id = _next_rule_id(rules)
        new_rule: dict[str, Any] = {
            "id": new_id,
            "name": name,
            "category": category,
            "statement": statement,
            "condition": copy.deepcopy(condition) if condition is not None else None,
            "action": action,
            "applies_to": copy.deepcopy(applies_to),
            "structured_facts": structured_facts,
            "source": change_source(),
            "is_default": False,
            "reason": reason,
            "status": "added",
            "added_by_order": order_id,
        }
        rules.append(new_rule)
        added_ids.add(new_id)
        return new_rule

    def _strip_fact_metadata(facts: dict[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in facts.items()
            if key not in _RULE_FACT_METADATA_KEYS
        }

    new_limit_cents = _extract_approval_limit_cents(change_text)
    if new_limit_cents is not None:
        parsed_feature_count += 1
        pence_unit = bool(
            "$" not in change_text
            and re.search(r"\b(?:pence|pennies|cents?)\b", change_text, re.I)
        )
        new_label = (
            f"{new_limit_cents} pence"
            if pence_unit
            else f"${_format_dollars(new_limit_cents)}"
        )
        approval_matches = [
            rule
            for rule in rules
            if _matches_approval_limit_rule(rule) and str(rule.get("id")) not in added_ids
        ]
        if approval_matches:
            for rule in approval_matches:
                old_limit = _rule_limit_cents(rule)
                if old_limit is None:
                    old_limit = _extract_approval_limit_cents(str(rule.get("statement") or ""))
                structured_facts = _strip_fact_metadata(
                    copy.deepcopy(rule.get("structured_facts"))
                    if isinstance(rule.get("structured_facts"), dict)
                    else {}
                )
                amounts = structured_facts.get("amounts_cents")
                if isinstance(amounts, list):
                    new_amounts: list[Any] = []
                    replaced = False
                    for value in amounts:
                        int_value = _int_cents(value)
                        if old_limit is not None and int_value == old_limit and not replaced:
                            new_amounts.append(new_limit_cents)
                            replaced = True
                        elif old_limit is not None and int_value == old_limit + 1:
                            new_amounts.append(new_limit_cents + 1)
                        else:
                            new_amounts.append(value)
                    if not replaced:
                        new_amounts.append(new_limit_cents)
                    structured_facts["amounts_cents"] = new_amounts
                else:
                    structured_facts["amounts_cents"] = [new_limit_cents]
                structured_facts["approval_limit_cents"] = new_limit_cents
                counts = structured_facts.get("counts")
                if isinstance(counts, list) and old_limit is not None:
                    updated_counts: list[Any] = []
                    for value in counts:
                        int_value = _int_cents(value)
                        if int_value == old_limit:
                            updated_counts.append(new_limit_cents)
                        elif int_value == old_limit + 1:
                            updated_counts.append(new_limit_cents + 1)
                        else:
                            updated_counts.append(value)
                    structured_facts["counts"] = updated_counts
                if old_limit is not None:
                    structured_facts["previous_approval_limit_cents"] = old_limit
                if old_limit is None:
                    old_label = "the previous value"
                elif pence_unit:
                    old_label = f"{old_limit} pence"
                else:
                    old_label = f"${_format_dollars(old_limit)}"
                _append_change_note(
                    structured_facts,
                    f"Change order {order_id}: approval limit changed from {old_label} to {new_label}.",
                )
                old_statement = str(rule.get("statement") or "")
                updated_statement = old_statement
                if old_limit is not None:
                    if pence_unit:
                        updated_statement = re.sub(
                            rf"\b{int(old_limit)}\s+(?:pence|pennies|cents?)\b",
                            f"{int(new_limit_cents)} pence",
                            updated_statement,
                            flags=re.I,
                        )
                        updated_statement = re.sub(
                            rf"\b{int(old_limit) + 1}\s+(?:pence|pennies|cents?)\b",
                            f"{int(new_limit_cents) + 1} pence",
                            updated_statement,
                            flags=re.I,
                        )
                    else:
                        old_dollars = _format_dollars(old_limit)
                        new_dollars = _format_dollars(new_limit_cents)
                        updated_statement = re.sub(
                            rf"\${re.escape(str(old_dollars))}(?![0-9]|\.[0-9])",
                            f"${new_dollars}",
                            updated_statement,
                        )
                        updated_statement = re.sub(
                            rf"\${re.escape(str(_format_dollars(old_limit + 1)))}(?![0-9]|\.[0-9])",
                            f"${_format_dollars(new_limit_cents + 1)}",
                            updated_statement,
                        )
                if pence_unit:
                    updated_statement = re.sub(
                        r"\b(\d[\d,]*)\s*(?:pence|pennies)\b",
                        lambda match: (
                            f"{int(new_limit_cents) + 1} pence"
                            if old_limit is not None
                            and int(str(match.group(1)).replace(",", "")) == int(old_limit) + 1
                            else (
                                f"{int(new_limit_cents)} pence"
                                if old_limit is not None
                                and int(str(match.group(1)).replace(",", "")) == int(old_limit)
                                else match.group(0)
                            )
                        ),
                        updated_statement,
                    )
                new_statement = (
                    f"{updated_statement} [Changed by order {order_id}: approval limit is now {new_label}; "
                    "see also default assumptions for boundary if unconfirmed.]"
                )
                new_condition = {"field": "amount_cents", "operator": ">", "value": new_limit_cents}
                reason_suffix = (
                    f" Changed by order {order_id} (conversation {change_cid}): approval limit changed to {new_label}."
                )
                apply_change_to_rule(
                    rule,
                    new_statement=new_statement,
                    new_sf=structured_facts,
                    new_condition=new_condition,
                    reason_suffix=reason_suffix,
                )
        else:
            structured_facts = {
                "amounts_cents": [new_limit_cents],
                "approval_limit_cents": new_limit_cents,
            }
            _append_change_note(
                structured_facts,
                f"Change order {order_id}: introduced approval limit {new_label}.",
            )
            add_new_change_rule(
                name="Change approval limit",
                category="approvals",
                statement=(
                    f"Approval is required for amounts above {new_label} (introduced by change order {order_id}). "
                    "See also default assumptions for boundary if unconfirmed."
                ),
                structured_facts=structured_facts,
                condition={"field": "amount_cents", "operator": ">", "value": new_limit_cents},
                action="request_approval",
                applies_to=["amount"],
                reason=(
                    f"Introduced by change order {order_id} (conversation {change_cid}): approval limit is {new_label}."
                ),
            )

    # --- Generic change parsing: return/refund/cancellation window --------
    window_info = _parse_window_change(change_text)

    def old_window_value(rule: dict[str, Any], unit: str) -> int | float | None:
        structured_facts = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
        if unit == "days":
            keys = (
                "days",
                "return_window_days",
                "window_days",
                "refund_window_days",
                "late_return_days",
                "late_days",
                "holiday_days",
                "standard_days",
            )
        else:
            keys = (unit, f"window_{unit}", f"return_window_{unit}", f"standard_{unit}")
        for key in keys:
            if key in structured_facts:
                values = [value for value in _numeric_values(structured_facts.get(key)) if value > 0]
                if values:
                    return max(values)
        condition = rule.get("condition")
        if isinstance(condition, dict):
            field = str(condition.get("field", "")).lower()
            if "day" in field and unit == "days":
                value = _int_cents(condition.get("value"))
                if value is not None:
                    return value
            if "hour" in field and unit == "hours":
                value = _int_cents(condition.get("value"))
                if value is not None:
                    return value
            if "week" in field and unit == "weeks":
                value = _int_cents(condition.get("value"))
                if value is not None:
                    return value
            if "month" in field and unit == "months":
                value = _int_cents(condition.get("value"))
                if value is not None:
                    return value
        if structured_facts.get("window_value") is not None and (
            str(structured_facts.get("window_unit") or unit).lower() == unit
        ):
            values = [value for value in _numeric_values(structured_facts.get("window_value")) if value > 0]
            if values:
                return values[0]
        statement = str(rule.get("statement") or "")
        match = re.search(rf"(\d+(?:\.\d+)?)\s*{re.escape(unit)}\b", statement, re.I)
        if match:
            return _parse_number(match.group(1))
        return None

    if window_info is not None:
        parsed_feature_count += 1
        unit = str(window_info.get("new_unit") or "days")
        new_value = window_info.get("new_value")
        if new_value is None:
            new_value = window_info.get("new_days")
        window_matches = [
            rule
            for rule in rules
            if _matches_window_rule(rule) and str(rule.get("id")) not in added_ids
        ]

        def build_window_facts(
            rule: dict[str, Any] | None, *, include_previous: bool
        ) -> tuple[dict[str, Any], dict[str, Any] | None]:
            existing = (
                rule.get("structured_facts")
                if rule is not None and isinstance(rule.get("structured_facts"), dict)
                else {}
            )
            structured_facts = _strip_fact_metadata(copy.deepcopy(existing))
            old_value = old_window_value(rule, unit) if rule is not None else None
            if include_previous and rule is not None and old_value is not None:
                previous_key = "previous_days" if unit == "days" else f"previous_{unit}"
                if unit == "days" and "days" in existing:
                    structured_facts[previous_key] = copy.deepcopy(existing.get("days"))
                else:
                    structured_facts[previous_key] = old_value
            if unit == "days":
                for stale_key in (
                    "hours",
                    "weeks",
                    "months",
                    "window_hours",
                    "window_weeks",
                    "window_months",
                ):
                    structured_facts.pop(stale_key, None)
                structured_facts["days"] = new_value
                if window_info["mentions_holiday"] or window_info["delivery_window"] is not None:
                    structured_facts["holiday_days"] = new_value
                standard_days = (
                    window_info["standard_days"]
                    if window_info.get("standard_days") is not None
                    else old_value
                )
                if standard_days is not None:
                    structured_facts["standard_days"] = standard_days
            else:
                for stale_key in (
                    "days",
                    "window_days",
                    "return_window_days",
                    "refund_window_days",
                    "late_return_days",
                    "late_days",
                    "holiday_days",
                    "standard_days",
                ):
                    if stale_key in structured_facts and stale_key not in {
                        f"previous_{unit}",
                        f"previous_{unit[:-1]}",
                    }:
                        structured_facts.pop(stale_key, None)
                structured_facts[unit] = new_value
                structured_facts[f"window_{unit}"] = new_value
                if window_info.get("standard_value") is not None and window_info.get("standard_unit") == unit:
                    structured_facts[f"standard_{unit}"] = window_info["standard_value"]
            structured_facts["window_value"] = new_value
            structured_facts["window_unit"] = unit
            if window_info["delivery_window"] is not None:
                structured_facts["delivery_window"] = copy.deepcopy(window_info["delivery_window"])
            return structured_facts, old_value

        if window_matches:
            for rule in window_matches:
                structured_facts, old_value = build_window_facts(rule, include_previous=True)
                if unit == "days":
                    standard_days = structured_facts.get("standard_days")
                    standard_note = (
                        f"; other orders keep {standard_days} days"
                        if standard_days is not None
                        else ""
                    )
                    if window_info["delivery_window"] and "start" in window_info["delivery_window"]:
                        window_label = window_info.get("window_label") or (
                            f"from {window_info['delivery_window']['start']} to {window_info['delivery_window']['end']}"
                        )
                        statement_note = (
                            f" [Changed by order {order_id}: holiday orders delivered {window_label} get {new_value} days "
                            f"for a full refund{standard_note}. See also default assumptions for unconfirmed boundary dates.]"
                        )
                        note_summary = (
                            f"holiday orders delivered {window_label} get {new_value} days for a full refund{standard_note}"
                        )
                    else:
                        boundary_note = (
                            ". See also default assumptions for unconfirmed boundary dates."
                            if re.search(r"\b(?:return|refund|deliver|holiday)\b", str(window_info.get("raw") or ""), re.I)
                            else "."
                        )
                        statement_note = (
                            f" [Changed by order {order_id}: return/refund window is now {new_value} days "
                            f"for affected orders{standard_note}{boundary_note}]"
                        )
                        note_summary = f"return/refund window is now {new_value} days{standard_note}"
                else:
                    standard_value = structured_facts.get(f"standard_{unit}")
                    standard_note = (
                        f"; other cases keep {standard_value} {unit}"
                        if standard_value is not None
                        else ""
                    )
                    statement_note = (
                        f" [Changed by order {order_id}: window is now {new_value} {unit}"
                        f"{standard_note}.]"
                    )
                    note_summary = f"window is now {new_value} {unit}{standard_note}"
                _append_change_note(
                    structured_facts,
                    f"Change order {order_id}: {note_summary} (raw change text: {window_info.get('raw') or change_text[:200]}).",
                )
                old_statement = str(rule.get("statement") or "")
                new_statement = old_statement + statement_note
                new_condition: Any = _UNSET
                existing_condition = rule.get("condition")
                if isinstance(existing_condition, dict):
                    condition = copy.deepcopy(existing_condition)
                    field = str(condition.get("field", "")).lower()
                    cond_value = _int_cents(condition.get("value"))
                    time_field = any(
                        word in field for word in ("day", "hour", "week", "month", "window")
                    )
                    field_matches = (
                        time_field
                        or (old_value is not None and cond_value == _int_cents(old_value))
                    )
                    if field_matches:
                        if (
                            condition.get("operator") == "between"
                            or "min" in condition
                            or "max" in condition
                            or (unit == "days" and "day" not in field)
                            or (unit != "days" and unit not in field)
                        ):
                            condition = {
                                "field": _window_condition_field(unit),
                                "operator": "<=",
                                "value": new_value,
                            }
                        else:
                            condition["value"] = new_value
                            condition.setdefault("operator", "<=")
                    new_condition = condition
                elif unit == "days" and (
                    "return" in old_statement.lower() or "refund" in old_statement.lower()
                ):
                    new_condition = {"field": "days_since_delivery", "operator": "<=", "value": new_value}
                elif unit != "days":
                    new_condition = {
                        "field": _window_condition_field(unit),
                        "operator": "<=",
                        "value": new_value,
                    }
                reason_suffix = (
                    f" Changed by order {order_id} (conversation {change_cid}): {note_summary}."
                )
                apply_change_to_rule(
                    rule,
                    new_statement=new_statement,
                    new_sf=structured_facts,
                    new_condition=new_condition,
                    reason_suffix=reason_suffix,
                )
        else:
            structured_facts, _ = build_window_facts(None, include_previous=False)
            if unit == "days":
                standard_days = structured_facts.get("standard_days")
                standard_note = (
                    f"; other orders keep {standard_days} days"
                    if standard_days is not None
                    else ""
                )
                if window_info["delivery_window"] and "start" in window_info["delivery_window"]:
                    window_label = window_info.get("window_label") or (
                        f"from {window_info['delivery_window']['start']} to {window_info['delivery_window']['end']}"
                    )
                    added_statement = (
                        f"Holiday orders delivered {window_label} get {new_value} days for a full refund"
                        f"{standard_note} (introduced by change order {order_id})."
                    )
                    added_name = "Change holiday return window"
                else:
                    added_statement = (
                        f"Return/refund window is now {new_value} days for affected orders"
                        f"{standard_note} (introduced by change order {order_id})."
                    )
                    added_name = (
                        "Change cancellation window"
                        if re.search(r"\b(?:cancel|appointment|booking|reschedul|schedule)\b", str(window_info.get("raw") or ""), re.I)
                        else "Change return window"
                    )
                added_condition = {"field": "days_since_delivery", "operator": "<=", "value": new_value}
                if added_name == "Change cancellation window":
                    added_condition = {"field": _window_condition_field(unit), "operator": "<=", "value": new_value}
                added_category = "eligibility"
                added_action = None
                added_applies = ["return"]
            else:
                std = structured_facts.get(f"standard_{unit}")
                standard_note = f"; other cases keep {std} {unit}" if std is not None else ""
                added_statement = (
                    f"Window is now {new_value} {unit}{standard_note} (introduced by change order {order_id})."
                )
                added_name = (
                    "Change cancellation window"
                    if re.search(r"\b(?:cancel|appointment|booking|reschedul|schedule)\b", str(window_info.get("raw") or ""), re.I)
                    else "Change window"
                )
                added_condition = {"field": _window_condition_field(unit), "operator": "<=", "value": new_value}
                added_category = "eligibility"
                added_action = None
                added_applies = [unit[:-1]]
            _append_change_note(
                structured_facts,
                f"Change order {order_id}: introduced {new_value} {unit} window.",
            )
            add_new_change_rule(
                name=added_name,
                category=added_category,
                statement=added_statement,
                structured_facts=structured_facts,
                condition=added_condition,
                action=added_action,
                applies_to=added_applies,
                reason=(
                    f"Introduced by change order {order_id} (conversation {change_cid}): window is {new_value} {unit}."
                ),
            )

    # --- Generic change parsing: percentage changes -----------------------
    for percent_change in _parse_percent_changes(change_text):
        parsed_feature_count += 1
        percent = percent_change["percent"]
        kind = percent_change["kind"]
        clause = percent_change["clause"]
        direction = percent_change["direction"]
        if kind == "credit_bonus":
            bonus_matches = [
                rule
                for rule in rules
                if _matches_credit_bonus_rule(rule) and str(rule.get("id")) not in added_ids
            ]
            if bonus_matches:
                for rule in bonus_matches:
                    structured_facts = _strip_fact_metadata(
                        copy.deepcopy(rule.get("structured_facts"))
                        if isinstance(rule.get("structured_facts"), dict)
                        else {}
                    )
                    percentages = structured_facts.get("percentages")
                    if isinstance(percentages, list):
                        new_percentages = copy.deepcopy(percentages)
                        if percent not in new_percentages:
                            new_percentages.append(percent)
                    elif percentages is None:
                        new_percentages = [percent]
                    else:
                        new_percentages = [percentages] if percentages == percent else [percentages, percent]
                    structured_facts["percentages"] = new_percentages
                    structured_facts["credit_bonus_percent"] = percent
                    structured_facts["bonus_percent"] = percent
                    structured_facts.setdefault("bonus_applies_to", "store_credit")
                    if "after the label fee" in change_text.lower():
                        structured_facts["bonus_calculated_after_label_fee"] = True
                    _append_change_note(
                        structured_facts,
                        f"Change order {order_id}: store credit for late returns gets a {percent}% bonus after the label fee.",
                    )
                    old_statement = str(rule.get("statement") or "")
                    new_statement = (
                        f"{old_statement} [Changed by order {order_id}: store credit for late returns gets a "
                        f"{percent}% bonus on the credit amount, after the label fee; see clarifications and "
                        "default assumptions for cap interaction.]"
                    )
                    reason_suffix = (
                        f" Changed by order {order_id} (conversation {change_cid}): added {percent}% bonus on "
                        "store credit for late returns."
                    )
                    apply_change_to_rule(
                        rule,
                        new_statement=new_statement,
                        new_sf=structured_facts,
                        reason_suffix=reason_suffix,
                    )
            else:
                structured_facts = {
                    "percentages": [percent],
                    "credit_bonus_percent": percent,
                    "bonus_percent": percent,
                    "bonus_applies_to": "store_credit",
                }
                if "after the label fee" in change_text.lower():
                    structured_facts["bonus_calculated_after_label_fee"] = True
                _append_change_note(
                    structured_facts,
                    f"Change order {order_id}: introduced {percent}% bonus on store credit for late returns after label fee.",
                )
                add_new_change_rule(
                    name="Change credit bonus",
                    category="financial_rules",
                    statement=(
                        f"Store credit for late returns gets a {percent}% bonus on the credit amount, after the "
                        f"label fee (introduced by change order {order_id})."
                    ),
                    structured_facts=structured_facts,
                    condition=None,
                    action="calculate_credit_bonus",
                    applies_to=["credit"],
                    reason=(
                        f"Introduced by change order {order_id} (conversation {change_cid}): {percent}% credit "
                        "bonus for late returns."
                    ),
                )
        else:
            kind_tokens = set(_KIND_KEYWORDS.get(kind, set()))
            if kind == "percent":
                kind_tokens = set()
            matches = _match_rules_by_tokens(
                [rule for rule in rules if str(rule.get("id")) not in added_ids],
                percent_change["keywords"],
                kind_tokens,
                allowed_categories={"financial_rules", "general", "pricing", "billing"},
            )
            percent_key = f"{kind}_percent" if kind != "percent" else "percent"
            if matches:
                for rule in matches:
                    structured_facts = _strip_fact_metadata(
                        copy.deepcopy(rule.get("structured_facts"))
                        if isinstance(rule.get("structured_facts"), dict)
                        else {}
                    )
                    percentages = structured_facts.get("percentages")
                    if isinstance(percentages, list):
                        new_percentages = copy.deepcopy(percentages)
                        if percent not in new_percentages:
                            new_percentages.append(percent)
                    elif percentages is None:
                        new_percentages = [percent]
                    else:
                        new_percentages = [percentages] if percentages == percent else [percentages, percent]
                    structured_facts["percentages"] = new_percentages
                    structured_facts[percent_key] = percent
                    structured_facts["percentage_kind"] = kind
                    structured_facts["change_direction"] = direction
                    _append_change_note(structured_facts, f"Change order {order_id}: {clause}.")
                    old_statement = str(rule.get("statement") or "")
                    new_statement = f"{old_statement} [Changed by order {order_id}: {clause}.]"
                    reason_suffix = (
                        f" Changed by order {order_id} (conversation {change_cid}): {clause}."
                    )
                    apply_change_to_rule(
                        rule,
                        new_statement=new_statement,
                        new_sf=structured_facts,
                        reason_suffix=reason_suffix,
                    )
            else:
                structured_facts = {
                    "percentages": [percent],
                    percent_key: percent,
                    "percentage_kind": kind,
                    "change_direction": direction,
                }
                _append_change_note(structured_facts, f"Change order {order_id}: {clause}.")
                display_kind = kind.replace("_", " ")
                add_new_change_rule(
                    name=f"Change {display_kind} percentage",
                    category="financial_rules",
                    statement=f"{clause} (introduced by change order {order_id}).",
                    structured_facts=structured_facts,
                    condition=None,
                    action="apply_percentage_change",
                    applies_to=[display_kind],
                    reason=(
                        f"Introduced by change order {order_id} (conversation {change_cid}): {clause}."
                    ),
                )

    # --- Generic change parsing: numeric threshold/limit changes ----------
    for threshold_change in _parse_threshold_changes(change_text):
        parsed_feature_count += 1
        keywords = threshold_change["keywords"]
        threshold_kind_tokens = {
            "threshold",
            "thresholds",
            "limit",
            "limits",
            "minimum",
            "maximum",
            "cutoff",
            "cut-off",
            "point",
            "reorder",
            "stock",
            "units",
            "unit",
        }
        matches = _match_rules_by_tokens(
            [rule for rule in rules if str(rule.get("id")) not in added_ids],
            keywords,
            threshold_kind_tokens,
            allowed_categories=None,
            require_specific=True,
        )
        old_value = threshold_change.get("old_value")
        new_value = threshold_change.get("new_value")
        unit = threshold_change.get("unit")
        clause = threshold_change["clause"]
        subject_lower = str(threshold_change.get("subject") or "").lower()
        if matches:
            for rule in matches:
                structured_facts = _strip_fact_metadata(
                    copy.deepcopy(rule.get("structured_facts"))
                    if isinstance(rule.get("structured_facts"), dict)
                    else {}
                )
                updated = False
                for key, value in list(structured_facts.items()):
                    numeric = _int_cents(value)
                    key_lower = str(key).lower()
                    if (
                        old_value is not None
                        and numeric is not None
                        and numeric == _int_cents(old_value)
                        and any(
                            word in key_lower
                            for word in ("threshold", "limit", "reorder", "minimum", "maximum", "stock", "count")
                        )
                    ):
                        structured_facts[key] = new_value
                        updated = True
                if "reorder" in subject_lower or "reorder" in keywords:
                    structured_facts["reorder_threshold"] = new_value
                structured_facts["threshold_value"] = new_value
                if old_value is not None:
                    structured_facts["previous_threshold_value"] = old_value
                if unit:
                    structured_facts["threshold_unit"] = unit
                _append_change_note(structured_facts, f"Change order {order_id}: {clause}.")
                old_statement = str(rule.get("statement") or "")
                new_statement = f"{old_statement} [Changed by order {order_id}: {clause}.]"
                new_condition: Any = _UNSET
                existing_condition = rule.get("condition")
                if isinstance(existing_condition, dict):
                    condition = copy.deepcopy(existing_condition)
                    if old_value is not None and _int_cents(condition.get("value")) == _int_cents(old_value):
                        condition["value"] = new_value
                    new_condition = condition
                reason_suffix = (
                    f" Changed by order {order_id} (conversation {change_cid}): {clause}."
                )
                apply_change_to_rule(
                    rule,
                    new_statement=new_statement,
                    new_sf=structured_facts,
                    new_condition=new_condition,
                    reason_suffix=reason_suffix,
                )
        else:
            structured_facts: dict[str, Any] = {
                "threshold_value": new_value,
            }
            if old_value is not None:
                structured_facts["previous_threshold_value"] = old_value
            if unit:
                structured_facts["threshold_unit"] = unit
            if "reorder" in subject_lower or "reorder" in keywords:
                structured_facts["reorder_threshold"] = new_value
            _append_change_note(structured_facts, f"Change order {order_id}: {clause}.")
            subject_words = [
                token
                for token in _meaningful_tokens(str(threshold_change.get("subject") or "threshold"))
                if token not in {"changes", "change", "new", "now"}
            ]
            subject_name = " ".join(subject_words) if subject_words else "threshold"
            category = "approvals" if "approval" in subject_words else "eligibility"
            add_new_change_rule(
                name=f"Change {subject_name}",
                category=category,
                statement=f"{clause} (introduced by change order {order_id}).",
                structured_facts=structured_facts,
                condition=None,
                action=None,
                applies_to=[subject_words[-1]] if subject_words else ["threshold"],
                reason=(
                    f"Introduced by change order {order_id} (conversation {change_cid}): {clause}."
                ),
            )

    # --- Follow-up answers, clarifications and resolved updates ----------
    approval_targets = [rule for rule in rules if _matches_approval_limit_rule(rule)]
    if not approval_targets:
        approval_targets = [
            rule for rule in rules if str(rule.get("category", "")).lower() == "approvals"
        ]
    bonus_targets = [rule for rule in rules if _is_bonus_rule(rule)]
    top_level_overrides: dict[str, Any] = {}
    followups_norm: list[dict[str, Any]] = []
    clarifications_new: list[dict[str, Any]] = []
    applied_resolved_topics: list[tuple[Any, Any]] = []

    def target_rules_for_topic(topic_text: str, qa_text: str) -> list[dict[str, Any]]:
        text = f"{topic_text} {qa_text}".lower()
        if any(key in text for key in ("in_flight", "in-flight", "in flight", "pending")):
            return approval_targets
        if ("approval" in text or "limit" in text) and any(
            key in text for key in ("boundary", "exact", "inclusive", "threshold")
        ):
            return approval_targets
        if any(key in text for key in ("bonus", "late return", "store credit", "credit_bonus")) or (
            "credit" in text and any(key in text for key in ("cap", "exempt", "scope", "percent"))
        ):
            return bonus_targets
        return []

    def clean_fragment(value: Any) -> str:
        text_value = str(value or "").strip()
        return re.sub(r"[\s.!?;]+$", "", text_value)

    for raw_followup in followup_answers:
        if not isinstance(raw_followup, dict):
            continue
        clarification = _build_clarification(raw_followup, len(followups_norm))
        followups_norm.append(_followup_record(clarification))
        clarifications_new.append(clarification)
        if not clarification["resolved"]:
            continue

        resolution = raw_followup.get("resolution")
        payload = _resolution_payload(resolution)
        topic_text = f"{clarification.get('topic') or ''} {clarification.get('category') or ''}".lower()
        question_text = str(clarification.get("question") or "")
        answer_text = str(clarification.get("answer") or "")
        qa_text = f"{question_text} {answer_text}"
        who = clarification.get("person_name") or clarification.get("person_id") or "client"
        cid_label = clarification.get("conversation_id")
        if cid_label is None:
            cid_label = "unrecorded"
        payload_keys = set(payload.keys())

        is_in_flight = (
            "in_flight" in topic_text
            or "in-flight" in topic_text
            or "in flight" in topic_text
            or "in_flight_policy" in payload_keys
            or "pending_policy" in payload_keys
            or ("pending" in topic_text and any(w in topic_text for w in ("policy", "approval", "ticket", "existing")))
        )
        is_boundary = (
            not is_in_flight
            and (
                "approval_boundary" in topic_text
                or ("boundary" in topic_text and ("approval" in topic_text or "limit" in topic_text))
                or any(
                    key in payload_keys
                    for key in (
                        "boundary_inclusive",
                        "approval_boundary_inclusive",
                        "exact_limit_requires_approval",
                        "exact_requires_approval",
                        "boundary_requires_approval",
                        "approval_boundary_exact",
                        "approval_boundary",
                        "boundary",
                    )
                )
                or ("exactly" in qa_text.lower() and ("approval" in qa_text.lower() or "limit" in qa_text.lower()))
            )
        )
        is_cap = (
            not is_in_flight
            and not is_boundary
            and (
                "credit_bonus_cap" in topic_text
                or ("bonus" in topic_text and "cap" in topic_text)
                or any(
                    key in payload_keys
                    for key in (
                        "credit_bonus_cap_exempt",
                        "bonus_cap_exempt",
                        "credit_bonus_exempt",
                        "exempt_from_cap",
                        "cap_exempt",
                        "treatment",
                    )
                )
                or ("exempt" in qa_text.lower() and "bonus" in qa_text.lower())
                or ("bonus" in qa_text.lower() and "cap" in qa_text.lower())
            )
        )
        is_scope = (
            not is_in_flight
            and not is_boundary
            and not is_cap
            and (
                "bonus_scope" in topic_text
                or ("bonus" in topic_text and "scope" in topic_text)
                or "bonus_scope" in payload_keys
                or "scope" in payload_keys
            )
        )
        handled = False

        def merge_payload_into(sf: dict[str, Any]) -> None:
            for key, value in payload.items():
                if key in _CLARIFICATION_METADATA_KEYS:
                    continue
                if isinstance(value, (dict, list)) and key in {"details", "resolution"}:
                    continue
                sf[key] = copy.deepcopy(value)

        if is_boundary:
            handled = True
            inclusive = _extract_boundary_inclusive(payload, answer_text, question_text)
            if inclusive is not None:
                applied_resolved_topics.append(
                    (clarification.get("topic"), clarification.get("question"))
                )
                for rule in approval_targets:
                    structured_facts = _strip_fact_metadata(
                        copy.deepcopy(rule.get("structured_facts"))
                        if isinstance(rule.get("structured_facts"), dict)
                        else {}
                    )
                    merge_payload_into(structured_facts)
                    structured_facts["boundary_inclusive"] = inclusive
                    structured_facts["approval_boundary_inclusive"] = inclusive
                    condition = (
                        copy.deepcopy(rule.get("condition")) if isinstance(rule.get("condition"), dict) else None
                    )
                    limit = _rule_limit_cents(rule)
                    if limit is None and new_limit_cents is not None:
                        limit = new_limit_cents
                    if condition is None:
                        if limit is not None:
                            condition = {
                                "field": "amount_cents",
                                "operator": ">=" if inclusive else ">",
                                "value": limit,
                            }
                    else:
                        condition["operator"] = ">=" if inclusive else ">"
                        condition.setdefault("field", "amount_cents")
                        if condition.get("value") is None and limit is not None:
                            condition["value"] = limit
                    phrase = (
                        "an amount exactly equal to the approval limit requires approval"
                        if inclusive
                        else "an amount exactly equal to the approval limit does not require approval"
                    )
                    old_statement = str(rule.get("statement") or "")
                    if phrase in old_statement:
                        new_statement = old_statement
                    else:
                        new_statement = f"{old_statement} [Clarified by {who} (conversation {cid_label}): {phrase}.]"
                    apply_change_to_rule(
                        rule,
                        new_statement=new_statement,
                        new_sf=structured_facts,
                        new_condition=condition if condition is not None else _UNSET,
                        reason_suffix=f" Clarified by {who} (conversation {cid_label}): {phrase}.",
                        clarification=clarification,
                    )

        elif is_cap:
            handled = True
            exempt = _extract_cap_exempt(payload, answer_text, question_text)
            if exempt is not None:
                applied_resolved_topics.append(
                    (clarification.get("topic"), clarification.get("question"))
                )
                for rule in bonus_targets:
                    structured_facts = _strip_fact_metadata(
                        copy.deepcopy(rule.get("structured_facts"))
                        if isinstance(rule.get("structured_facts"), dict)
                        else {}
                    )
                    merge_payload_into(structured_facts)
                    structured_facts["credit_bonus_cap_exempt"] = exempt
                    structured_facts["bonus_cap_exempt"] = exempt
                    structured_facts["credit_bonus_exempt"] = exempt
                    structured_facts["exempt_from_cap"] = exempt
                    phrase = (
                        "the promotional credit bonus is exempt from the original cap on refunds and credits"
                        if exempt
                        else "the promotional credit bonus remains subject to the original cap on refunds and credits"
                    )
                    old_statement = str(rule.get("statement") or "")
                    if phrase in old_statement:
                        new_statement = old_statement
                    else:
                        new_statement = f"{old_statement} [Clarified by {who} (conversation {cid_label}): {phrase}.]"
                    apply_change_to_rule(
                        rule,
                        new_statement=new_statement,
                        new_sf=structured_facts,
                        reason_suffix=f" Clarified by {who} (conversation {cid_label}): {phrase}.",
                        clarification=clarification,
                    )

        elif is_scope:
            handled = True
            scope = (
                payload.get("bonus_scope")
                if payload.get("bonus_scope") is not None
                else payload.get("scope")
                if payload.get("scope") is not None
                else payload.get("value")
                if payload.get("value") is not None
                else payload.get("decision")
                if payload.get("decision") is not None
                else payload.get("details")
            )
            if scope is None:
                scope = answer_text or None
            if scope is not None:
                applied_resolved_topics.append(
                    (clarification.get("topic"), clarification.get("question"))
                )
                scope_display = clean_fragment(scope) if isinstance(scope, str) else copy.deepcopy(scope)
                for rule in bonus_targets:
                    structured_facts = _strip_fact_metadata(
                        copy.deepcopy(rule.get("structured_facts"))
                        if isinstance(rule.get("structured_facts"), dict)
                        else {}
                    )
                    merge_payload_into(structured_facts)
                    structured_facts["bonus_scope"] = copy.deepcopy(scope_display)
                    scope_phrase = clean_fragment(scope_display)
                    phrase = f"the credit bonus scope is {scope_phrase}"
                    old_statement = str(rule.get("statement") or "")
                    new_statement = (
                        old_statement
                        if phrase in old_statement
                        else f"{old_statement} [Clarified by {who} (conversation {cid_label}): {phrase}.]"
                    )
                    apply_change_to_rule(
                        rule,
                        new_statement=new_statement,
                        new_sf=structured_facts,
                        reason_suffix=f" Clarified by {who} (conversation {cid_label}): {phrase}.",
                        clarification=clarification,
                    )

        elif is_in_flight:
            handled = True
            policy_value = _extract_in_flight_policy(payload, answer_text)
            if policy_value is not None:
                applied_resolved_topics.append(
                    (clarification.get("topic"), clarification.get("question"))
                )
                if isinstance(policy_value, (dict, list)):
                    policy_value = json.dumps(policy_value, sort_keys=True)
                policy_value = clean_fragment(policy_value)
                if not policy_value:
                    policy_value = "in_flight_policy_unresolved"
                top_level_overrides["in_flight_policy"] = policy_value
                for rule in approval_targets:
                    structured_facts = _strip_fact_metadata(
                        copy.deepcopy(rule.get("structured_facts"))
                        if isinstance(rule.get("structured_facts"), dict)
                        else {}
                    )
                    merge_payload_into(structured_facts)
                    structured_facts["in_flight_policy"] = policy_value
                    phrase = f"in-flight policy: {policy_value}"
                    old_statement = str(rule.get("statement") or "")
                    new_statement = (
                        old_statement
                        if phrase in old_statement
                        else f"{old_statement} [Clarified by {who} (conversation {cid_label}): {phrase}.]"
                    )
                    apply_change_to_rule(
                        rule,
                        new_statement=new_statement,
                        new_sf=structured_facts,
                        reason_suffix=f" Clarified by {who} (conversation {cid_label}): {phrase}.",
                        clarification=clarification,
                    )

        if not handled and payload:
            # Unknown topic with a resolution payload: attach the payload to any
            # rule whose name/statement mentions the topic words, if there is a
            # clear single match.  The clarification itself is always kept.
            topic_words = [word for word in re.split(r"[^a-z0-9]+", topic_text) if len(word) >= 4]
            candidates = []
            if topic_words:
                for rule in rules:
                    text = f"{rule.get('id', '')} {rule.get('name', '')} {rule.get('statement', '')}".lower()
                    if all(word in text for word in topic_words):
                        candidates.append(rule)
            if len(candidates) == 1:
                rule = candidates[0]
                structured_facts = _strip_fact_metadata(
                    copy.deepcopy(rule.get("structured_facts"))
                    if isinstance(rule.get("structured_facts"), dict)
                    else {}
                )
                merge_payload_into(structured_facts)
                phrase = clean_fragment(
                    f"clarified {clarification.get('topic') or 'detail'}: {answer_text or clarification.get('decision')}"
                )
                old_statement = str(rule.get("statement") or "")
                new_statement = (
                    old_statement
                    if phrase in old_statement
                    else f"{old_statement} [Clarified by {who} (conversation {cid_label}): {phrase}.]"
                )
                apply_change_to_rule(
                    rule,
                    new_statement=new_statement,
                    new_sf=structured_facts,
                    reason_suffix=f" Clarified by {who} (conversation {cid_label}): {phrase}.",
                    clarification=clarification,
                )
                applied_resolved_topics.append(
                    (clarification.get("topic"), clarification.get("question"))
                )

    # --- Finalize rule statuses ------------------------------------------
    for rule in rules:
        rid = str(rule.get("id"))
        if rid in added_ids:
            rule["status"] = "added"
        elif rid in modified_ids:
            rule["status"] = "modified"
        else:
            rule["status"] = "preserved"
    modified_rule_ids = [
        str(rule["id"]) for rule in rules if str(rule["id"]) in modified_ids and str(rule["id"]) not in added_ids
    ]
    added_rule_ids = [str(rule["id"]) for rule in rules if str(rule["id"]) in added_ids]
    preserved_rule_ids = [
        str(rule["id"])
        for rule in rules
        if str(rule["id"]) not in modified_ids and str(rule["id"]) not in added_ids
    ]

    # --- Defaults, uncertainties and unresolved topics --------------------
    retired_aliases: set[str] = set()
    retired_questions: set[str] = set()
    for topic, question in applied_resolved_topics:
        if topic:
            retired_aliases.update(_topic_aliases(topic))
        if question:
            retired_questions.add(str(question).strip().lower())

    def is_retired_topic_item(item: Any) -> bool:
        return _item_matches_topic_aliases(item, retired_aliases, retired_questions)

    normalized_new_defaults = _normalize_defaults(raw_defaults)
    if parsed_feature_count == 0 and change_text.strip():
        unparsed_default = _normalize_default(
            {
                "id": "D-unparsed-change",
                "key": "unparsed_change",
                "category": "changes",
                "decision": (
                    f"Change order {order_id} did not match any structured rule feature; review the change text and apply it manually."
                ),
                "rationale": (
                    f"Change conversation {change_cid if change_cid is not None else 'unknown'} did not yield a parseable structured rule change."
                ),
                "risk": "Rules from the previous mold may not reflect the new change request.",
                "source": {"type": "default"},
                "is_default": True,
            },
            len(normalized_new_defaults),
        )
        if not any(
            isinstance(item, dict) and item.get("id") == "D-unparsed-change"
            for item in normalized_new_defaults
        ):
            normalized_new_defaults.append(unparsed_default)
    combined_defaults = [
        item
        for item in _merge_defaults(previous_defaults, normalized_new_defaults)
        if not is_retired_topic_item(item)
    ]
    current["defaults_and_assumptions"] = combined_defaults

    uncertainties: list[dict[str, Any]] = []
    for item in prev_uncertainties:
        if not isinstance(item, dict):
            continue
        if is_retired_topic_item(item):
            continue
        if "is_default" not in item:
            item["is_default"] = True
        if item.get("is_default") is True:
            if not item.get("rationale"):
                item["rationale"] = item.get("reason") or item.get("decision") or "Unconfirmed assumption recorded in an earlier mold version"
            if not item.get("risk"):
                item["risk"] = "Assumption may differ from client intent because it was not confirmed in a recorded answer"
            if not item.get("reason"):
                item["reason"] = item.get("rationale") or item.get("decision") or "Unconfirmed default"
        uncertainties.append(item)

    def upsert_uncertainty(entry: dict[str, Any]) -> None:
        entry_id = entry.get("id")
        entry_key = entry.get("key")
        for index, existing in enumerate(uncertainties):
            if not isinstance(existing, dict):
                continue
            if (entry_id and existing.get("id") == entry_id) or (entry_key and existing.get("key") == entry_key):
                merged = copy.deepcopy(entry)
                for key in ("topic", "question", "answer", "unresolved", "resolution_rule", "conversation_id"):
                    if key not in merged and existing.get(key) is not None:
                        merged[key] = copy.deepcopy(existing[key])
                if not merged.get("topic") and existing.get("topic"):
                    merged["topic"] = existing.get("topic")
                existing_source = existing.get("source") if isinstance(existing.get("source"), dict) else {}
                merged_source = merged.get("source") if isinstance(merged.get("source"), dict) else {}
                for key, value in existing_source.items():
                    merged_source.setdefault(key, copy.deepcopy(value))
                merged["source"] = merged_source
                uncertainties[index] = merged
                return
        uncertainties.append(entry)

    for default in combined_defaults:
        if _default_is_uncertain(default):
            upsert_uncertainty(_uncertainty_from_default(default))

    def add_unresolved_uncertainty(
        *,
        topic: Any,
        category: Any,
        question: Any,
        answer: Any = None,
        conversation_id: Any = None,
        person_id: Any = None,
        person_name: Any = None,
        role: Any = None,
        extra_id: Any = None,
        decision_override: Any = None,
        risk_override: Any = None,
        resolution_rule: Any = None,
    ) -> None:
        default = _match_default(combined_defaults, topic, category, question)
        cid = _as_int(conversation_id)
        source: dict[str, Any] = {"type": "default"}
        if cid is not None:
            source["conversation_id"] = cid
            source["event"] = "world_ask"
        if person_id is not None:
            source["person"] = person_id
        if person_name is not None:
            source["person_name"] = person_name
        if role is not None:
            source["role"] = role
        decision = (
            decision_override
            or (default.get("decision") if default else None)
            or resolution_rule
            or "Unresolved topic; apply the marked default assumption until the client confirms."
        )
        risk = (
            risk_override
            or (default.get("risk") if default else None)
            or "Topic was not resolved during the change conversation; behaviour depends on an unconfirmed default."
        )
        entry_id = (default.get("id") if default and default.get("id") else None) or extra_id or f"U-{_slug(topic or category or 'unresolved')}"
        existing_index = None
        for index, item in enumerate(uncertainties):
            if not isinstance(item, dict):
                continue
            if default and (
                (default.get("id") and item.get("id") == default.get("id"))
                or (default.get("key") and item.get("key") == default.get("key"))
            ):
                existing_index = index
                break
            if not default and extra_id and item.get("id") == extra_id:
                existing_index = index
                break
            if not default and item.get("id") == entry_id:
                existing_index = index
                break
        if existing_index is not None:
            item = uncertainties[existing_index]
            item["is_default"] = True
            item["unresolved"] = True
            if topic:
                item["topic"] = topic
            if question and not item.get("question"):
                item["question"] = question
            if answer is not None:
                item["answer"] = answer
            if resolution_rule is not None and not item.get("resolution_rule"):
                item["resolution_rule"] = copy.deepcopy(resolution_rule)
            item.setdefault("decision", decision)
            item.setdefault("risk", risk)
            if not item.get("rationale"):
                item["rationale"] = (
                    default.get("rationale") if default else "Unconfirmed follow-up topic"
                )
            if not item.get("reason"):
                item["reason"] = f"Follow-up topic {topic or category or 'unresolved'} was not resolved; explicit default recorded"
            if not isinstance(item.get("source"), dict):
                item["source"] = source
            elif cid is not None and not item["source"].get("conversation_id"):
                item["source"]["conversation_id"] = cid
                item["source"].setdefault("event", "world_ask")
            if not item.get("category"):
                item["category"] = category or (default.get("category") if default else "general") or "general"
            if cid is not None and not item.get("conversation_id"):
                item["conversation_id"] = cid
        else:
            entry: dict[str, Any] = {
                "id": entry_id,
                "category": category or (default.get("category") if default else "general") or "general",
                "decision": decision,
                "risk": risk,
                "source": source,
                "is_default": True,
                "rationale": (default.get("rationale") if default else None)
                or f"Follow-up topic {topic or category or 'unresolved'} was not answered or not resolved during the change conversation",
                "reason": f"Follow-up topic {topic or category or 'unresolved'} was not resolved; explicit default recorded",
                "unresolved": True,
            }
            if topic:
                entry["topic"] = topic
            elif default and default.get("key"):
                entry["topic"] = default.get("key")
            if question:
                entry["question"] = question
            if answer is not None:
                entry["answer"] = answer
            if resolution_rule is not None:
                entry["resolution_rule"] = copy.deepcopy(resolution_rule)
            if default and default.get("key"):
                entry["key"] = default.get("key")
            if cid is not None:
                entry["conversation_id"] = cid
            uncertainties.append(entry)

    def note_unresolved_on_rules(
        topic: Any, category: Any, question: Any, decision: Any, conversation_id: Any
    ) -> None:
        topic_text = f"{topic or ''} {category or ''}".lower()
        target_rules = target_rules_for_topic(topic_text, str(question or ""))
        if not target_rules:
            return
        cid = _as_int(conversation_id)
        note = {
            "topic": topic,
            "question": question,
            "decision": decision,
            "is_default": True,
        }
        if category:
            note["category"] = category
        if cid is not None:
            note["conversation_id"] = cid
        for rule in target_rules:
            structured_facts = (
                copy.deepcopy(rule.get("structured_facts"))
                if isinstance(rule.get("structured_facts"), dict)
                else {}
            )
            pending = structured_facts.get("unresolved_topics")
            if not isinstance(pending, list):
                pending = []
            if not any(
                isinstance(item, dict)
                and item.get("topic") == note.get("topic")
                and item.get("question") == note.get("question")
                for item in pending
            ):
                pending.append(note)
            structured_facts["unresolved_topics"] = pending
            rule["structured_facts"] = structured_facts

    unresolved_followups = [c for c in clarifications_new if not c.get("resolved")]
    for clarification in unresolved_followups:
        default = _match_default(
            combined_defaults,
            clarification.get("topic"),
            clarification.get("category"),
            clarification.get("question"),
        )
        decision = default.get("decision") if default else "Unresolved follow-up; apply the marked default assumption until the client confirms."
        add_unresolved_uncertainty(
            topic=clarification.get("topic"),
            category=clarification.get("category"),
            question=clarification.get("question"),
            answer=clarification.get("answer"),
            conversation_id=clarification.get("conversation_id"),
            person_id=clarification.get("person_id"),
            person_name=clarification.get("person_name"),
            role=clarification.get("role"),
            decision_override=decision,
            extra_id=f"U-followup-{_slug(clarification.get('topic') or clarification.get('category') or 'topic')}",
        )
        note_unresolved_on_rules(
            clarification.get("topic"),
            clarification.get("category"),
            clarification.get("question"),
            decision,
            clarification.get("conversation_id"),
        )

    for topic_item in unresolved_topics:
        if not isinstance(topic_item, dict):
            continue
        topic = topic_item.get("topic") or topic_item.get("key") or topic_item.get("category")
        category = topic_item.get("category") or "general"
        question = topic_item.get("question")
        if is_retired_topic_item(topic_item):
            continue
        default = _match_default(combined_defaults, topic, category, question)
        decision = (
            topic_item.get("decision")
            or (default.get("decision") if default else None)
            or topic_item.get("resolution_rule")
        )
        add_unresolved_uncertainty(
            topic=topic,
            category=category,
            question=question,
            conversation_id=topic_item.get("conversation_id"),
            person_id=topic_item.get("person_id"),
            person_name=topic_item.get("person_name"),
            role=topic_item.get("role"),
            extra_id=topic_item.get("id"),
            decision_override=topic_item.get("decision"),
            risk_override=topic_item.get("risk"),
            resolution_rule=topic_item.get("resolution_rule"),
        )
        note_unresolved_on_rules(
            topic,
            category,
            question,
            decision or "Marked default applies until clarified",
            topic_item.get("conversation_id"),
        )

    if prev_snapshot is None:
        add_unresolved_uncertainty(
            topic="previous_mold_unavailable",
            category="change",
            question="Where is the previous mold for this product?",
            extra_id="U-previous-mold-unavailable",
            decision_override=(
                f"Continue change order {order_id} from the change conversation and explicit defaults because the "
                "previous mold is unavailable."
            ),
            risk_override=(
                "Earlier rules, objectives and context may be missing from this version; the changed product may omit prior behaviour."
            ),
        )
        # Ensure the previous-mold-unavailable platform entry has stable text even
        # if a caller default matched accidentally.
        for item in uncertainties:
            if isinstance(item, dict) and item.get("id") == "U-previous-mold-unavailable":
                item["source"] = {"type": "default"}
                item["is_default"] = True
                item.setdefault("rationale", "The order reached change before a previous mold was recorded")
                item.setdefault("reason", f"Previous mold unavailable when processing change order {order_id}")
                item.setdefault("risk", "Earlier rules, objectives and context may be missing from this version; the changed product may omit prior behaviour.")
                item.setdefault("decision", f"Continue change order {order_id} from the change conversation and explicit defaults because the previous mold is unavailable.")

    # Dedupe uncertainties by id/key and drop any that were resolved by an
    # attributed follow-up answer in this change order.
    deduped_uncertainties: list[dict[str, Any]] = []
    for item in uncertainties:
        if not isinstance(item, dict) or is_retired_topic_item(item):
            continue
        match_index = None
        for idx, existing in enumerate(deduped_uncertainties):
            if not isinstance(existing, dict):
                continue
            if item.get("id") is not None and existing.get("id") == item.get("id"):
                match_index = idx
                break
            if item.get("key") is not None and existing.get("key") == item.get("key"):
                match_index = idx
                break
        if match_index is None:
            deduped_uncertainties.append(item)
        else:
            merged_item = copy.deepcopy(item)
            existing = deduped_uncertainties[match_index]
            for key, value in existing.items():
                if key not in merged_item or merged_item.get(key) is None:
                    merged_item[key] = copy.deepcopy(value)
            deduped_uncertainties[match_index] = merged_item
    uncertainties = deduped_uncertainties

    # --- Refresh derived rule views --------------------------------------
    current["rules"] = rules
    current["approval_workflows"] = _refresh_approval_workflows(current.get("approval_workflows"), rules)
    current["financial_calculations"] = _refresh_financial_calculations(current.get("financial_calculations"), rules)
    current["error_handling_rules"] = _refresh_error_handling_rules(current.get("error_handling_rules"), rules)
    current["outstanding_uncertainties"] = uncertainties

    # --- Clarifications ---------------------------------------------------
    clarifications = list(previous_clarifications)
    for item in clarifications_new:
        duplicate = any(
            isinstance(existing, dict)
            and existing.get("topic") == item.get("topic")
            and existing.get("question") == item.get("question")
            and existing.get("conversation_id") == item.get("conversation_id")
            for existing in clarifications
        )
        if not duplicate:
            clarifications.append(item)
    current["clarifications"] = clarifications

    # --- Change warnings and discovery -----------------------------------
    new_warnings: list[str] = []
    if prev_snapshot is None:
        new_warnings.append(
            f"Previous mold unavailable for change order {order_id}; constructed minimal change mold from defaults and change conversation"
        )
    unresolved_keys: set[tuple[str, str | None]] = set()
    for clarification in unresolved_followups:
        unresolved_keys.add(
            (
                str(clarification.get("topic") or clarification.get("category") or "followup"),
                clarification.get("question"),
            )
        )
    for topic_item in unresolved_topics:
        if not isinstance(topic_item, dict):
            continue
        unresolved_keys.add(
            (
                str(topic_item.get("topic") or topic_item.get("key") or topic_item.get("category") or "followup"),
                topic_item.get("question"),
            )
        )
    unresolved_count = len(unresolved_keys)
    if unresolved_count:
        new_warnings.append(
            f"{unresolved_count} change follow-up topic(s) were unresolved; explicit marked defaults recorded"
        )
    warnings_all: list[str] = []
    for warning in prev_warnings + new_warnings:
        text_warning = str(warning)
        if text_warning not in warnings_all:
            warnings_all.append(text_warning)

    base_discovery = (
        copy.deepcopy(previous_mold.get("discovery"))
        if previous_mold is not None and isinstance(previous_mold.get("discovery"), dict)
        else copy.deepcopy(current.get("discovery"))
        if isinstance(current.get("discovery"), dict)
        else {}
    )
    discovery = base_discovery
    discovery.setdefault("coverage", {})
    discovery.setdefault("questions_asked", 0)
    discovery["rules_count"] = len(rules)
    discovery["defaults_count"] = len(combined_defaults)
    discovery["followup_questions"] = len([fa for fa in followup_answers if isinstance(fa, dict)])
    followup_cids = sorted(
        {
            cid
            for item in followups_norm
            for cid in [_as_int(item.get("conversation_id"))]
            if cid is not None
        }
    )
    discovery["followup_conversations"] = followup_cids
    discovery["followups"] = followups_norm
    discovery["warnings"] = warnings_all
    for key in ("model", "tokens", "cost_usd"):
        discovery.setdefault(key, None)
    current["discovery"] = discovery

    # --- Source request, headers and history ------------------------------
    source_request = (
        copy.deepcopy(current.get("source_request"))
        if isinstance(current.get("source_request"), dict)
        else {"text": order.get("request_text") or "", "source": {"event": "client_request"}}
    )
    source_request["change_request"] = {
        "text": change_text,
        "order_id": order_id,
        "source": {"conversation_id": change_cid, "event": "change_order_received"},
    }
    current["source_request"] = source_request

    summary_text = " ".join(change_text.split())[:200] or f"Change order {order_id}"
    history_entry = {
        "version": str(version),
        "kind": "change",
        "order_id": order_id,
        "run_id": run_id,
        "created_at": now_iso,
        "summary": summary_text,
        "modified_rule_ids": modified_rule_ids,
        "added_rule_ids": added_rule_ids,
        "preserved_rule_ids": preserved_rule_ids,
        "source": {
            "conversation_id": change_cid,
            "event": "change_order_received",
            "followup_conversation_ids": followup_cids,
        },
    }
    current["change_history"] = previous_history + [history_entry]

    current["version"] = str(version)
    current["kind"] = "change"
    current["order_id"] = order_id
    current["run_id"] = run_id
    current["product_id"] = product_id
    if client_name:
        current["client_name"] = client_name
    current["mold_schema_version"] = current.get("mold_schema_version") or MOLD_SCHEMA_VERSION
    current["status"] = current.get("status") or "active"
    if prev_snapshot is None or not current.get("created_at"):
        current["created_at"] = now_iso
    current["updated_at"] = now_iso
    for key, value in top_level_overrides.items():
        current[key] = value
    current["rule_changes"] = diff_molds(prev_snapshot, current)

    refs = _collect_conversation_ids(current)
    if change_cid_int is not None:
        refs.add(change_cid_int)
    for raw_followup in followup_answers:
        if isinstance(raw_followup, dict):
            _collect_conversation_ids(raw_followup, refs)
    for topic_item in unresolved_topics:
        if isinstance(topic_item, dict):
            _collect_conversation_ids(topic_item, refs)
    for default in combined_defaults:
        _collect_conversation_ids(default, refs)
    current["conversation_refs"] = sorted(refs)
    return current


# ---------------------------------------------------------------------------
# Diffing and traceability validation
# ---------------------------------------------------------------------------


def diff_molds(previous_mold: dict | None, current_mold: dict) -> dict:
    """Compare two mold versions by rule id, statement and change status."""
    current_mold = current_mold if isinstance(current_mold, dict) else {}
    previous_version = previous_mold.get("version") if isinstance(previous_mold, dict) else None
    previous_rules = previous_mold.get("rules") if isinstance(previous_mold, dict) else []
    previous_rules = previous_rules if isinstance(previous_rules, list) else []
    current_rules = current_mold.get("rules") if isinstance(current_mold.get("rules"), list) else []

    previous_map: dict[str, dict[str, Any]] = {}
    previous_order: list[str] = []
    for rule in previous_rules:
        if not isinstance(rule, dict) or rule.get("id") is None:
            continue
        rid = str(rule["id"])
        previous_map[rid] = rule
        if rid not in previous_order:
            previous_order.append(rid)

    current_map: dict[str, dict[str, Any]] = {}
    current_order: list[str] = []
    for rule in current_rules:
        if not isinstance(rule, dict) or rule.get("id") is None:
            continue
        rid = str(rule["id"])
        current_map[rid] = rule
        if rid not in current_order:
            current_order.append(rid)

    modified: list[dict[str, Any]] = []
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    preserved: list[str] = []

    for rid in current_order:
        rule = current_map[rid]
        status = str(rule.get("status") or "")
        if rid not in previous_map:
            added.append({"id": rid, "statement": rule.get("statement") or ""})
            continue
        previous_rule = previous_map[rid]
        previous_statement = previous_rule.get("statement") or ""
        current_statement = rule.get("statement") or ""
        if status == "removed":
            removed.append({"id": rid, "statement": current_statement or previous_statement})
        elif current_statement != previous_statement or status == "modified":
            modified.append(
                {
                    "id": rid,
                    "previous_statement": rule.get("previous_statement")
                    if rule.get("previous_statement") is not None
                    else previous_statement,
                    "statement": current_statement,
                }
            )
        else:
            preserved.append(rid)

    for rid in previous_order:
        if rid not in current_map:
            previous_rule = previous_map[rid]
            removed.append({"id": rid, "statement": previous_rule.get("statement") or ""})

    return {
        "previous_version": previous_version,
        "version": current_mold.get("version"),
        "modified": modified,
        "added": added,
        "removed": removed,
        "preserved": preserved,
    }


_TRACE_COLLECTIONS = (
    "rule_precedence",
    "approval_workflows",
    "financial_calculations",
    "error_handling_rules",
    "success_metrics",
)


def _has_provenance_or_default(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    source = item.get("source")
    if isinstance(source, dict) and source:
        if _as_int(source.get("conversation_id")) is not None:
            return True
        if str(source.get("type") or "").strip():
            return True
        if str(source.get("event") or "").strip():
            return True
    if item.get("is_default") is True:
        return bool(str(item.get("rationale") or item.get("reason") or "").strip())
    return False


def _validate_known_conversation_ids(
    node: Any,
    path: str,
    known: set[int],
    problems: list[str],
    *,
    parent_default: bool = False,
) -> None:
    if isinstance(node, dict):
        owner_default = parent_default or node.get("is_default") is True
        source = node.get("source")
        if isinstance(source, dict):
            source_is_default = owner_default or str(source.get("type") or "").lower() == "default"
            cid = _as_int(source.get("conversation_id"))
            if cid is not None and not source_is_default and cid not in known:
                problems.append(
                    f"{path}.source conversation_id {cid} is not in known conversation ids"
                )
            change = source.get("change")
            if isinstance(change, dict):
                change_cid = _as_int(change.get("conversation_id"))
                if change_cid is not None and not source_is_default and change_cid not in known:
                    problems.append(
                        f"{path}.source.change conversation_id {change_cid} is not in known conversation ids"
                    )
        for key, value in node.items():
            if key == "source":
                continue
            child_path = f"{path}.{key}" if path else str(key)
            _validate_known_conversation_ids(
                value, child_path, known, problems, parent_default=owner_default
            )
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _validate_known_conversation_ids(
                item, f"{path}[{index}]", known, problems, parent_default=parent_default
            )


def validate_mold_traceability(
    mold: dict,
    known_conversation_ids: set[int] | None = None,
) -> list[str]:
    """Return a list of traceability problems; an empty list means valid."""
    problems: list[str] = []
    if not isinstance(mold, dict):
        return ["Mold must be a JSON object/dict"]
    try:
        json.dumps(mold, allow_nan=False)
    except (TypeError, ValueError) as exc:
        problems.append(f"Mold is not JSON-serializable: {exc}")

    for field in REQUIRED_MOLD_FIELDS:
        if field not in mold:
            problems.append(f"Missing required top-level field: {field}")

    if mold.get("kind") == "change":
        if not isinstance(mold.get("change_history"), list) or not mold.get("change_history"):
            problems.append("Change mold is missing change_history entries")
    elif "change_history" in mold:
        if not isinstance(mold.get("change_history"), list) or not mold.get("change_history"):
            problems.append("Mold change_history must be a non-empty list")

    rules = mold.get("rules")
    if not isinstance(rules, list):
        problems.append("rules must be a list")
    else:
        for index, rule in enumerate(rules):
            if not isinstance(rule, dict):
                problems.append(f"Rule at index {index} is not an object")
                continue
            rid = rule.get("id") or f"index {index}"
            if not rule.get("id"):
                problems.append(f"Rule at index {index} is missing a stable id")
            reason = rule.get("reason")
            has_reason = isinstance(reason, str) and bool(reason.strip())
            is_default = rule.get("is_default") is True
            source = rule.get("source") if isinstance(rule.get("source"), dict) else {}
            if is_default:
                rationale = rule.get("rationale")
                risk = rule.get("risk")
                if not (isinstance(rationale, str) and rationale.strip()):
                    problems.append(f"Default rule {rid} is missing a rationale")
                if not (isinstance(risk, str) and risk.strip()):
                    problems.append(f"Default rule {rid} is missing a risk")
                if not has_reason and not (isinstance(rationale, str) and rationale.strip()):
                    problems.append(f"Default rule {rid} is missing a reason")
            else:
                if not has_reason:
                    problems.append(f"Rule {rid} is missing a reason")
                if not _source_has_cid(rule.get("source")):
                    problems.append(
                        f"Rule {rid} is not marked default and has no numeric source.conversation_id"
                    )
                elif _as_int(source.get("conversation_id")) is None:
                    problems.append(
                        f"Rule {rid} is not marked default and has a null source.conversation_id"
                    )
            needs_change_provenance = (
                rule.get("status") == "modified"
                or rule.get("modified_by_order") is not None
            )
            if not is_default and needs_change_provenance:
                change = source.get("change") if isinstance(source, dict) else None
                if not isinstance(change, dict) or _as_int(change.get("conversation_id")) is None:
                    problems.append(
                        f"Rule {rid} source.change is missing a numeric conversation_id"
                    )

    for field in ("business_objectives", "delivery_types"):
        items = mold.get(field)
        if not isinstance(items, list):
            problems.append(f"{field} must be a list")
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                problems.append(f"{field}[{index}] is not an object")
                continue
            label = f"{field}[{index}]"
            if not (isinstance(item.get("reason"), str) and item.get("reason").strip()):
                problems.append(f"{label} is missing a reason")
            if item.get("is_default") is True:
                if not (isinstance(item.get("rationale"), str) and item.get("rationale").strip()):
                    problems.append(f"{label} default is missing rationale")
                if not (isinstance(item.get("risk"), str) and item.get("risk").strip()):
                    problems.append(f"{label} default is missing risk")
            elif not _source_has_cid(item.get("source")):
                problems.append(f"{label} is not marked default and has no recorded conversation source")

    defaults = mold.get("defaults_and_assumptions")
    if not isinstance(defaults, list):
        problems.append("defaults_and_assumptions must be a list")
    else:
        for index, item in enumerate(defaults):
            if not isinstance(item, dict):
                problems.append(f"defaults_and_assumptions[{index}] is not an object")
                continue
            label = f"defaults_and_assumptions[{index}]"
            if item.get("id"):
                label = f"default {item.get('id')}"
            if item.get("is_default") is not True:
                problems.append(f"{label} must have is_default True")
            if not (isinstance(item.get("rationale"), str) and item.get("rationale").strip()):
                problems.append(f"{label} is missing rationale")
            if not (isinstance(item.get("risk"), str) and item.get("risk").strip()):
                problems.append(f"{label} is missing risk")
            if not (isinstance(item.get("reason"), str) and item.get("reason").strip()):
                problems.append(f"{label} is missing reason")

    for field in _TRACE_COLLECTIONS:
        items = mold.get(field)
        if not isinstance(items, list):
            problems.append(f"{field} must be a list")
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                problems.append(f"{field}[{index}] is not an object")
                continue
            label = f"{field}[{index}]"
            if not (isinstance(item.get("reason"), str) and item.get("reason").strip()):
                problems.append(f"{label} is missing a reason")
            if item.get("is_default") is True:
                if not (isinstance(item.get("rationale"), str) and item.get("rationale").strip()):
                    problems.append(f"{label} default is missing rationale")
                if not (isinstance(item.get("risk"), str) and item.get("risk").strip()):
                    problems.append(f"{label} default is missing risk")
            elif not _source_has_cid(item.get("source")):
                problems.append(f"{label} is not marked default and has no numeric source.conversation_id")

    uncertainties = mold.get("outstanding_uncertainties")
    if not isinstance(uncertainties, list):
        problems.append("outstanding_uncertainties must be a list")
    else:
        for index, item in enumerate(uncertainties):
            if not isinstance(item, dict):
                problems.append(f"outstanding_uncertainties[{index}] is not an object")
                continue
            if item.get("is_default") is not True:
                if not _source_has_cid(item.get("source")):
                    problems.append(
                        f"outstanding_uncertainties[{index}] is not marked default and has no conversation source"
                    )
            if not (isinstance(item.get("rationale"), str) and item.get("rationale").strip()):
                problems.append(f"outstanding_uncertainties[{index}] is missing rationale")
            if not (isinstance(item.get("risk"), str) and item.get("risk").strip()):
                problems.append(f"outstanding_uncertainties[{index}] is missing risk")

    clarifications = mold.get("clarifications")
    if clarifications is not None:
        if not isinstance(clarifications, list):
            problems.append("clarifications must be a list")
        else:
            for index, item in enumerate(clarifications):
                if not isinstance(item, dict):
                    problems.append(f"clarifications[{index}] is not an object")
                    continue
                label = f"clarifications[{index}]"
                if not (isinstance(item.get("reason"), str) and item.get("reason").strip()):
                    problems.append(f"{label} is missing a reason")
                if item.get("is_default") is True:
                    if not (isinstance(item.get("rationale"), str) and item.get("rationale").strip()):
                        problems.append(f"{label} default is missing rationale")
                    if not (isinstance(item.get("risk"), str) and item.get("risk").strip()):
                        problems.append(f"{label} default is missing risk")
                elif not _source_has_cid(item.get("source")):
                    problems.append(f"{label} is not marked default and has no numeric source.conversation_id")

    source_request = mold.get("source_request")
    if "source_request" in mold:
        if not isinstance(source_request, dict):
            problems.append("source_request must be an object")
        elif not _has_provenance_or_default(source_request):
            problems.append("source_request is missing provenance or a default marker")

    input_schema = mold.get("input_schema")
    if "input_schema" in mold:
        if not isinstance(input_schema, dict):
            problems.append("input_schema must be an object")
        elif not _has_provenance_or_default(input_schema):
            problems.append("input_schema is missing provenance or a default marker")

    for field in ("service_contracts", "stakeholders"):
        if field not in mold:
            continue
        items = mold.get(field)
        if not isinstance(items, list):
            problems.append(f"{field} must be a list")
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                problems.append(f"{field}[{index}] is not an object")
                continue
            if not _has_provenance_or_default(item):
                problems.append(f"{field}[{index}] is missing provenance or a default marker")

    change_history = mold.get("change_history")
    if isinstance(change_history, list):
        for index, item in enumerate(change_history):
            if not isinstance(item, dict):
                problems.append(f"change_history[{index}] is not an object")
                continue
            if not _has_provenance_or_default(item):
                problems.append(f"change_history[{index}] is missing provenance or a default marker")

    conversation_refs = mold.get("conversation_refs")
    if not isinstance(conversation_refs, list):
        problems.append("conversation_refs must be a list")
    else:
        for cid in conversation_refs:
            if _as_int(cid) is None:
                problems.append("conversation_refs must contain integer conversation ids")
                break

    if known_conversation_ids is not None:
        known: set[int] = set()
        for value in known_conversation_ids:
            number = _as_int(value)
            if number is not None:
                known.add(number)
        _validate_known_conversation_ids(mold, "", known, problems)
    return problems


# ---------------------------------------------------------------------------
# File output
# ---------------------------------------------------------------------------


def write_mold_file(repo_path: Path, mold: dict) -> Path:
    """Write ``mold/v{version}.json`` with pretty sorted JSON."""
    path = Path(repo_path) / "mold" / f"v{mold['version']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(mold, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path
