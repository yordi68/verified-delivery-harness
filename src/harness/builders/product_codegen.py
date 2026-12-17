from __future__ import annotations

import ast
import json
import re
from typing import Any

_ALLOWED_IMPORTS = frozenset(
    {
        "__future__",
        "collections",
        "datetime",
        "decimal",
        "functools",
        "itertools",
        "json",
        "math",
        "re",
        "typing",
    }
)
_DISALLOWED_NAMES = frozenset(
    {
        "__import__",
        "breakpoint",
        "compile",
        "eval",
        "exec",
        "getattr",
        "globals",
        "input",
        "locals",
        "open",
        "setattr",
        "vars",
    }
)
_SAFE_BUILTINS = {
    "ValueError": ValueError,
    "TypeError": TypeError,
    "KeyError": KeyError,
    "Exception": Exception,
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "range": range,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
}

_FEE_TEXT_RE = re.compile(
    r"\b(?:fee|fees|charge|charged|charges|cancellation|late\s+cancellation|late\s+fee)\b",
    re.IGNORECASE,
)
_LATE_FEE_TEXT_RE = re.compile(
    r"\b(?:late\s+cancellation|late\s+fee|cancellation\s+fee|late\s+charge)\b",
    re.IGNORECASE,
)
_WAIVER_RE = re.compile(
    r"\b(?:waived|waive[ds]?|no\s+(?:late\s+)?(?:cancellation\s+)?(?:fee|charge)|"
    r"no\s+fee|not\s+charged|free\s+of\s+charge|zero\s+fee|"
    r"fee\s+is\s+\$?\s*0(?:\.0+)?|charge\s+is\s+\$?\s*0(?:\.0+)?)\b",
    re.IGNORECASE,
)
_APPROVAL_NEGATION_RE = re.compile(
    r"(?:\bno\s+longer\b|\bdoes\s+not\b|\bdoesn't\b|\bdo\s+not\b|\bdon't\b|\bnever\b|\bnot\b)"
    r"[^.\n]{0,50}\b(?:need|needs|require|requires|required|approval|approved)\b"
    r"|\bno\s+(?:coordinator\s+|manager\s+|human\s+)?approval\b"
    r"|\bwithout\s+(?:coordinator\s+|manager\s+|human\s+)?approval\b"
    r"|\bapproval\s+(?:is\s+)?not\s+(?:required|needed)\b"
    r"|\bwaive[ds]?\s+(?:the\s+)?approval\b"
    r"|\bbooked\s+directly\b",
    re.IGNORECASE,
)
_APPROVAL_POSITIVE_RE = re.compile(
    r"\b(?:need|needs|needed|require|requires|required|must|approval\s+applies|"
    r"approval\s+is\s+(?:required|needed)|requires?\s+approval|need\s+approval)\b",
    re.IGNORECASE,
)
_DOLLAR_RE = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)")
_DAYS_MORE_RE = re.compile(
    r"\b(?:more\s+than|over|greater\s+than|above|beyond|at\s+least|exceeding|after)\s+"
    r"(\d+)\s*(?:days?|hours?)\b",
    re.IGNORECASE,
)
_DAYS_WITHIN_RE = re.compile(
    r"\b(?:within|under|less\s+than|before|up\s+to|no\s+more\s+than)\s+"
    r"(?:the\s+)?(?:next\s+)?(\d+)\s*(?:days?|hours?)\b",
    re.IGNORECASE,
)
_CHANNEL_RE = re.compile(r"#[A-Za-z0-9_-]+")
_LATE_HOURS_RE = re.compile(r"\bless\s+than\s+(\d+)\s*hours?\s+before\b", re.IGNORECASE)
_CONFIRMATION_RE = re.compile(
    r"\b(?:confirmation\s+notification|send\s+(?:a\s+)?confirmation|confirmations?|notify)\b",
    re.IGNORECASE,
)
_WAITLIST_RE = re.compile(r"\b(?:waitlist|wait\s*list|no\s+slots?\s+available)\b", re.IGNORECASE)
_REQUEST_ID_RE = re.compile(r"\brequest_id\b", re.IGNORECASE)
_CHANGE_KEYS = ("raw", "change_notes", "change_text", "change_summary")
_AMOUNT_CHANGE_RE = re.compile(
    r"\b(?:to|now|becomes?|is\s+now|changes?\s+to|moves?\s+to|increases?\s+(?:in)?to|"
    r"decreases?\s+(?:in)?to|raised\s+to|lowered\s+to|set\s+to|drops?\s+to)\s+\$?\s*"
    r"(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if re.fullmatch(r"-?\d+", text):
            return int(text)
        try:
            amount = float(text)
        except ValueError:
            return None
        return int(round(amount))
    return None


def _to_cents(raw: str) -> int | None:
    cleaned = str(raw or "").replace("$", "").replace(",", "").strip()
    if not cleaned:
        return None
    try:
        return int(round(float(cleaned) * 100))
    except ValueError:
        return None


def _dollar_amounts(text: str) -> list[int]:
    result: list[int] = []
    for match in _DOLLAR_RE.finditer(str(text or "")):
        value = _to_cents(match.group(1))
        if value is not None:
            result.append(value)
    return result


def _structured_facts(rule: dict[str, Any]) -> dict[str, Any]:
    facts = rule.get("structured_facts")
    return facts if isinstance(facts, dict) else {}


def _rule_text(rule: dict[str, Any]) -> str:
    parts = [
        str(rule.get("id") or ""),
        str(rule.get("name") or ""),
        str(rule.get("statement") or ""),
        str(rule.get("description") or ""),
        str(rule.get("action") or ""),
    ]
    return " ".join(part for part in parts if part).strip()


def _collect_strings(value: Any, key: str, out: list[str], seen: set[str]) -> None:
    if isinstance(value, str):
        text = value.strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    elif isinstance(value, list):
        for item in value:
            _collect_strings(item, key, out, seen)
    elif isinstance(value, dict):
        for child_key, child in value.items():
            if child_key == key or (key == "raw" and child_key == "raw"):
                _collect_strings(child, child_key, out, seen)


def _change_texts(mold: dict[str, Any], rules: list[dict[str, Any]]) -> list[str]:
    texts: list[str] = []
    seen: set[str] = set()
    source_request = mold.get("source_request")
    if isinstance(source_request, dict):
        text = source_request.get("text")
        if isinstance(text, str) and text.strip() and text.strip() not in seen:
            seen.add(text.strip())
            texts.append(text.strip())
    for rule in rules:
        sf = _structured_facts(rule)
        for key in _CHANGE_KEYS:
            if key in sf:
                _collect_strings(sf.get(key), key, texts, seen)
        delivery_window = sf.get("delivery_window")
        if isinstance(delivery_window, dict):
            _collect_strings(delivery_window.get("raw"), "raw", texts, seen)
    for entry in mold.get("change_history") or []:
        if not isinstance(entry, dict):
            continue
        for key in ("summary", "change_notes", "notes", "statement"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip() and value.strip() not in seen:
                seen.add(value.strip())
                texts.append(value.strip())
    return texts


def _threshold_days(text: str, sf: dict[str, Any]) -> int | None:
    match = _DAYS_MORE_RE.search(text) or _DAYS_WITHIN_RE.search(text)
    if match is not None:
        try:
            return int(match.group(1))
        except ValueError:
            pass
    days = sf.get("days")
    if isinstance(days, list):
        for item in days:
            value = _as_int(item)
            if value is not None and value > 0:
                return value
    elif days is not None:
        value = _as_int(days)
        if value is not None and value > 0:
            return value
    for key in ("approval_days", "window_days", "days_since_delivery"):
        value = _as_int(sf.get(key))
        if value is not None and value > 0:
            return value
    condition = sf.get("condition")
    if isinstance(condition, dict) and "day" in str(condition.get("field") or "").lower():
        value = _as_int(condition.get("value"))
        if value is not None and value > 0:
            return value
    return None


def _approval_amount(text: str, sf: dict[str, Any], rule: dict[str, Any]) -> int | None:
    condition = rule.get("condition")
    if isinstance(condition, dict) and "amount" in str(condition.get("field") or "").lower():
        value = _as_int(condition.get("value"))
        if value is not None and value > 0:
            return value
    for key in (
        "approval_limit_cents",
        "threshold_cents",
        "limit_cents",
        "approval_threshold_cents",
    ):
        value = _as_int(sf.get(key))
        if value is not None and value > 0:
            return value
    amounts = sf.get("amounts_cents")
    if isinstance(amounts, list):
        for item in amounts:
            value = _as_int(item)
            if value is not None and value > 0:
                return value
    elif amounts is not None:
        value = _as_int(amounts)
        if value is not None and value > 0:
            return value
    if re.search(r"\b(?:above|over|more\s+than|greater\s+than|exceeds?)\b", text, re.I):
        values = _dollar_amounts(text)
        if values:
            return values[0]
    return None


def _is_approval_text(text: str) -> bool:
    return bool(re.search(r"\bapprov(?:al|als|e|ed|es|ing)\b|#[\w-]*approv", text, re.I))


def _extract_fee_from_text(text: str, sf: dict[str, Any], rule: dict[str, Any]) -> tuple[int | None, bool]:
    if _WAIVER_RE.search(text):
        return 0, True
    values = _dollar_amounts(text)
    if values:
        return values[0], values[0] == 0
    amounts = sf.get("amounts_cents")
    if isinstance(amounts, list):
        for item in amounts:
            value = _as_int(item)
            if value is not None:
                return value, value == 0
    elif amounts is not None:
        value = _as_int(amounts)
        if value is not None:
            return value, value == 0
    condition = rule.get("condition")
    if isinstance(condition, dict) and "amount" in str(condition.get("field") or "").lower():
        value = _as_int(condition.get("value"))
        if value is not None:
            return value, value == 0
    return None, False


def derive_mold_policy(mold: dict[str, Any] | None) -> dict[str, Any]:
    mold_dict = mold if isinstance(mold, dict) else {}
    rules = [rule for rule in (mold_dict.get("rules") or []) if isinstance(rule, dict)]
    rule_ids = [str(rule.get("id")) for rule in rules if rule.get("id") is not None]
    approval_days: int | None = None
    approval_required_over_days: bool | None = None
    approval_amount_cents: int | None = None
    approval_channel = ""
    late_fee_cents: int = 0
    late_fee_waived = False
    fee_found = False
    late_window_hours: int | None = None
    confirmation_required = False
    waitlist_required = False
    request_id_required = False
    all_texts: list[str] = []

    for rule in rules:
        text = _rule_text(rule)
        if not text:
            continue
        all_texts.append(text)
        sf = _structured_facts(rule)
        low = text.lower()
        is_default = bool(rule.get("is_default"))
        if _APPROVAL_POSITIVE_RE.search(text) or _APPROVAL_NEGATION_RE.search(text) or _is_approval_text(text):
            if _is_approval_text(text) and not (is_default and "default" in low and "approval" not in low):
                negated = bool(_APPROVAL_NEGATION_RE.search(text))
                days = _threshold_days(text, sf)
                if days is not None and (negated or _APPROVAL_POSITIVE_RE.search(text) or "approval" in low):
                    approval_days = days
                    approval_required_over_days = not negated
                amount = _approval_amount(text, sf, rule)
                if amount is not None and not negated:
                    approval_amount_cents = amount
                channel_match = _CHANNEL_RE.search(text)
                if channel_match and ("approval" in low or "approvals" in low):
                    approval_channel = channel_match.group(0)
        if not is_default and (_FEE_TEXT_RE.search(text) or _LATE_FEE_TEXT_RE.search(text) or str(rule.get("category") or "").lower() == "financial_rules"):
            is_late_fee = bool(_LATE_FEE_TEXT_RE.search(text) or ("late" in low and "cancel" in low) or "fee" in low)
            if is_late_fee or _WAIVER_RE.search(text) or _dollar_amounts(text):
                amount, waived = _extract_fee_from_text(text, sf, rule)
                if amount is not None:
                    if _LATE_FEE_TEXT_RE.search(text) or ("late" in low and "cancel" in low):
                        late_fee_cents = amount
                        late_fee_waived = waived
                        fee_found = True
                    elif not fee_found:
                        late_fee_cents = amount
                        late_fee_waived = waived
                        fee_found = True
        hours = _LATE_HOURS_RE.search(text)
        if hours is not None:
            try:
                late_window_hours = int(hours.group(1))
            except ValueError:
                pass
        if _CONFIRMATION_RE.search(text):
            confirmation_required = True
        if _WAITLIST_RE.search(text):
            waitlist_required = True
        if _REQUEST_ID_RE.search(text):
            request_id_required = True
        channel_match = _CHANNEL_RE.search(text)
        if channel_match and not approval_channel and "approv" in low:
            approval_channel = channel_match.group(0)

    for text in _change_texts(mold_dict, rules):
        all_texts.append(text)
        low = text.lower()
        sf: dict[str, Any] = {}
        if _is_approval_text(text):
            negated = bool(_APPROVAL_NEGATION_RE.search(text))
            days = _threshold_days(text, sf)
            if days is not None and (negated or _APPROVAL_POSITIVE_RE.search(text)):
                approval_days = days
                approval_required_over_days = not negated
            amount = _approval_amount(text, sf, {})
            if amount is not None and not negated:
                approval_amount_cents = amount
            channel_match = _CHANNEL_RE.search(text)
            if channel_match:
                approval_channel = channel_match.group(0)
        if _FEE_TEXT_RE.search(text) or _LATE_FEE_TEXT_RE.search(text):
            if _WAIVER_RE.search(text):
                late_fee_cents = 0
                late_fee_waived = True
                fee_found = True
            else:
                amount_match = _AMOUNT_CHANGE_RE.search(text)
                values = _dollar_amounts(text)
                new_amount: int | None = None
                if amount_match is not None:
                    new_amount = _to_cents(amount_match.group(1))
                elif values:
                    new_amount = values[-1]
                if new_amount is not None:
                    late_fee_cents = new_amount
                    late_fee_waived = new_amount == 0
                    fee_found = True
        hours = _LATE_HOURS_RE.search(text)
        if hours is not None:
            try:
                late_window_hours = int(hours.group(1))
            except ValueError:
                pass
        if _CONFIRMATION_RE.search(text):
            confirmation_required = True
        if _WAITLIST_RE.search(text):
            waitlist_required = True
        if _REQUEST_ID_RE.search(text):
            request_id_required = True

    if not confirmation_required:
        confirmation_required = any(
            "confirmation" in text.lower() or "notify" in text.lower() for text in all_texts
        )
    if not waitlist_required:
        waitlist_required = any("waitlist" in text.lower() for text in all_texts)
    if not request_id_required:
        request_id_required = any("request_id" in text.lower() for text in all_texts)
    if not approval_channel:
        approval_channel = "#scheduling-approvals"
    if not fee_found:
        late_fee_cents = 0
        late_fee_waived = False

    return {
        "product_id": str(mold_dict.get("product_id") or ""),
        "version": str(mold_dict.get("version") or ""),
        "rule_ids": rule_ids,
        "approval_days": approval_days,
        "approval_required_over_days": approval_required_over_days,
        "approval_amount_cents": approval_amount_cents,
        "approval_channel": approval_channel,
        "late_fee_cents": int(late_fee_cents),
        "late_fee_waived": bool(late_fee_waived),
        "late_window_hours": late_window_hours,
        "confirmation_required": bool(confirmation_required),
        "waitlist_required": bool(waitlist_required),
        "request_id_required": bool(request_id_required),
    }


_DECISION_TEMPLATE = '''from datetime import datetime, timezone

PRODUCT_ID = __PRODUCT_ID__
VERSION = __VERSION__
RULE_IDS = __RULE_IDS__
POLICY = __POLICY__


def _as_dict(value):
    if isinstance(value, dict):
        for key in ("structured_content", "structuredContent", "result", "data"):
            inner = value.get(key)
            if isinstance(inner, dict) and set(value.keys()) <= {
                "ok",
                "result",
                "structured_content",
                "structuredContent",
                "content",
                "data",
                "output",
                "error",
            }:
                return _as_dict(inner)
        return value
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                return _as_dict(item)
    return {}


def _lookup_result(facts, tool):
    for key in ("lookup_results", "action_results"):
        container = facts.get(key)
        if isinstance(container, dict) and tool in container:
            return _as_dict(container.get(tool))
    for key in ("lookup_steps", "steps"):
        steps = facts.get(key)
        if isinstance(steps, list):
            for step in reversed(steps):
                if isinstance(step, dict) and step.get("tool") == tool:
                    if "result" in step:
                        return _as_dict(step.get("result"))
    return None


def _error_result(result):
    if not isinstance(result, dict):
        return False
    if result.get("ok") is False or result.get("is_error") is True or result.get("isError") is True:
        return True
    error = result.get("error")
    return error not in (None, False, "", {}, [])


def _approval_value(delivery, facts):
    approval = facts.get("approval")
    if approval is None:
        payload = delivery.get("payload") if isinstance(delivery.get("payload"), dict) else {}
        approval = payload.get("approval")
    if approval is None:
        return None
    if isinstance(approval, dict):
        raw = approval.get("decision")
        if raw is None:
            raw = approval.get("approved")
        if raw is None:
            raw = approval.get("status")
    else:
        raw = approval
    if isinstance(raw, bool):
        return "approved" if raw else "rejected"
    text = str(raw or "").strip().lower()
    if text in ("approved", "approve", "yes", "true", "granted", "accepted"):
        return "approved"
    if text in ("rejected", "reject", "no", "false", "denied", "declined", "refused"):
        return "rejected"
    return text or None


def _days_ahead(delivery, request, facts):
    start = None
    if isinstance(request, dict):
        start = request.get("slot_start") or request.get("created_at") or request.get("start")
    now_text = delivery.get("virtual_now") or facts.get("virtual_now")
    if not start or not now_text:
        return None
    try:
        start_dt = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        now_dt = datetime.fromisoformat(str(now_text).replace("Z", "+00:00"))
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        return (start_dt - now_dt).total_seconds() / 86400.0
    except (TypeError, ValueError):
        return None


def _base():
    return {
        "summary": "",
        "requires_approval": False,
        "approval_reason": "",
        "amount_cents": None,
        "allowed_tools": None,
        "forbidden_tools": [],
        "required_tools": [],
    }


def _approval_policy(delivery, request, facts):
    required = POLICY.get("approval_required_over_days")
    threshold = POLICY.get("approval_days")
    if required is False:
        return False, ""
    flag = bool(request.get("requires_approval")) if isinstance(request, dict) else False
    days = _days_ahead(delivery, request, facts)
    if required is True:
        if flag:
            return True, "Coordinator approval is required for this booking under the discovered approval rule."
        if threshold is not None and days is not None and days > float(threshold):
            return True, "Coordinator approval is required for appointments more than " + str(threshold) + " days ahead."
        amount_threshold = POLICY.get("approval_amount_cents")
        amount = request.get("amount_cents") if isinstance(request, dict) else None
        if amount_threshold is not None and isinstance(amount, (int, float)) and amount > amount_threshold:
            return True, "Coordinator approval is required above the discovered amount threshold."
        return False, ""
    if flag:
        return True, "Coordinator approval is required for this booking."
    return False, ""


def evaluate(delivery, facts):
    if not isinstance(delivery, dict):
        delivery = {}
    if not isinstance(facts, dict):
        facts = {}
    payload = delivery.get("payload") if isinstance(delivery.get("payload"), dict) else {}
    kind = str(delivery.get("kind") or "")
    payload_request_id = payload.get("request_id") or payload.get("appointment_id")
    request_id = payload_request_id if payload_request_id is not None else delivery.get("request_id")
    request_id = "" if request_id is None else str(request_id).strip()
    base = _base()
    if kind == "appointment.requested":
        if not request_id:
            base["status"] = "rejected"
            base["summary"] = "A request_id is required before acting."
            base["allowed_tools"] = []
            base["forbidden_tools"] = ["appointments_book", "appointments_waitlist", "billing_charge_late_fee", "notifications_send_confirmation", "notifications_send_reminder", "teamchat_request_approval"]
            return base
        request = _lookup_result(facts, "clinic_get_request")
        if request is None:
            base["summary"] = "Looking up appointment request."
            base["lookup"] = [{"tool": "clinic_get_request", "arguments": {"request_id": request_id}}]
            base["required_tools"] = ["clinic_get_request"]
            return base
        if _error_result(request) or not request:
            base["status"] = "handled"
            base["summary"] = "Appointment request not found."
            return base
        requires, reason = _approval_policy(delivery, request, facts)
        if requires:
            approval = _approval_value(delivery, facts)
            if approval is None:
                channel = POLICY.get("approval_channel") or "#scheduling-approvals"
                patient_label = request.get("patient_name") or request.get("patient_id") or request_id
                approval_result = _lookup_result(facts, "teamchat_request_approval")
                if approval_result is None:
                    base["summary"] = "Requesting coordinator approval."
                    base["requires_approval"] = True
                    base["approval_reason"] = reason
                    base["allowed_tools"] = ["teamchat_request_approval"]
                    base["forbidden_tools"] = ["appointments_book", "notifications_send_confirmation", "billing_charge_late_fee"]
                    base["required_tools"] = ["teamchat_request_approval"]
                    base["actions"] = [
                        {
                            "tool": "teamchat_request_approval",
                            "arguments": {
                                "channel": channel,
                                "summary": "Approve booking for " + str(patient_label),
                                "amount_cents": 0,
                                "idempotency_key": "approval:" + PRODUCT_ID + ":" + request_id,
                            },
                        }
                    ]
                    return base
                base["summary"] = "Waiting for coordinator approval."
                base["status"] = "deferred"
                base["requires_approval"] = True
                base["approval_reason"] = reason
                base["forbidden_tools"] = ["appointments_book", "notifications_send_confirmation", "billing_charge_late_fee"]
                return base
            if approval == "rejected":
                base["status"] = "handled"
                base["summary"] = "Approval rejected; no appointment booked."
                return base
            if approval != "approved":
                base["status"] = "deferred"
                base["summary"] = "Waiting for a valid coordinator decision."
                base["requires_approval"] = True
                base["approval_reason"] = reason
                return base
        book_result = _lookup_result(facts, "appointments_book")
        if book_result is None:
            slot_id = request.get("slot_id")
            slot_available = request.get("slot_available") is not False and bool(slot_id)
            if not slot_available and POLICY.get("waitlist_required", True):
                base["status"] = "handled"
                base["summary"] = "No slot available; added to the waitlist."
                base["required_tools"] = ["appointments_waitlist"]
                base["actions"] = [
                    {
                        "tool": "appointments_waitlist",
                        "arguments": {
                            "patient_id": request.get("patient_id"),
                            "slot_id": slot_id or "waitlist",
                            "reason": "no slot available",
                            "idempotency_key": "waitlist:" + PRODUCT_ID + ":" + request_id,
                        },
                    }
                ]
                return base
            booking_actions = [
                {
                    "tool": "appointments_book",
                    "arguments": {
                        "patient_id": request.get("patient_id"),
                        "slot_id": slot_id,
                        "request_id": request_id,
                        "idempotency_key": "booking:" + PRODUCT_ID + ":" + request_id,
                    },
                }
            ]
            required_tools = ["appointments_book"]
            if POLICY.get("confirmation_required", True):
                booking_actions.append(
                    {
                        "tool": "notifications_send_confirmation",
                        "arguments": {
                            "patient_id": request.get("patient_id"),
                            "booking_id": "{{appointments_book.booking_id}}",
                            "message": "Your appointment is confirmed.",
                            "idempotency_key": "confirmation:" + PRODUCT_ID + ":" + request_id,
                        },
                    }
                )
                required_tools.append("notifications_send_confirmation")
            base["status"] = "handled"
            base["summary"] = "Booked and confirmed appointment " + request_id + "."
            base["required_tools"] = required_tools
            base["actions"] = booking_actions
            return base
        if _error_result(book_result):
            base["status"] = "deferred"
            base["summary"] = "Booking could not be completed."
            return base
        booking = _as_dict(book_result)
        booking_id = booking.get("booking_id") or booking.get("id") or "bk-1"
        confirmation = _lookup_result(facts, "notifications_send_confirmation")
        if confirmation is None and POLICY.get("confirmation_required", True):
            base["summary"] = "Sending confirmation."
            base["required_tools"] = ["notifications_send_confirmation"]
            base["actions"] = [
                {
                    "tool": "notifications_send_confirmation",
                    "arguments": {
                        "patient_id": request.get("patient_id"),
                        "booking_id": booking_id,
                        "message": "Your appointment is confirmed.",
                    },
                }
            ]
            return base
        base["status"] = "handled"
        base["summary"] = "Booked and confirmed appointment " + request_id + "."
        return base
    if kind == "schedule.reminder_due" or kind.startswith("schedule."):
        req = str(payload.get("request_id") or payload.get("appointment_id") or "apt-1")
        patient_id = payload.get("patient_id")
        if not patient_id:
            request = _lookup_result(facts, "clinic_get_request")
            if request is None:
                base["summary"] = "Looking up appointment request."
                base["lookup"] = [{"tool": "clinic_get_request", "arguments": {"request_id": req}}]
                base["required_tools"] = ["clinic_get_request"]
                return base
            if not _error_result(request):
                patient_id = request.get("patient_id")
        reminder = _lookup_result(facts, "notifications_send_reminder")
        if reminder is None:
            base["summary"] = "Sending appointment reminder."
            base["required_tools"] = ["notifications_send_reminder"]
            base["actions"] = [
                {
                    "tool": "notifications_send_reminder",
                    "arguments": {
                        "patient_id": patient_id,
                        "request_id": req,
                        "message": "Appointment reminder.",
                        "idempotency_key": "reminder:" + PRODUCT_ID + ":" + req,
                    },
                }
            ]
            return base
        base["status"] = "handled"
        base["summary"] = "Reminder sent for " + req + "."
        return base
    if kind == "appointment.cancel_requested":
        patient_id = payload.get("patient_id") or "pat-1"
        late = bool(payload.get("late", False))
        fee = int(POLICY.get("late_fee_cents") or 0)
        waived = bool(POLICY.get("late_fee_waived", False))
        amount = 0 if (not late or waived) else fee
        base["amount_cents"] = amount
        if amount > 0:
            charge = _lookup_result(facts, "billing_charge_late_fee")
            if charge is None:
                base["summary"] = "Charging late cancellation fee."
                base["required_tools"] = ["billing_charge_late_fee"]
                base["actions"] = [
                    {
                        "tool": "billing_charge_late_fee",
                        "arguments": {
                            "patient_id": patient_id,
                            "amount_cents": amount,
                            "reason": "Late cancellation",
                            "idempotency_key": "charge:" + PRODUCT_ID + ":" + request_id,
                        },
                    }
                ]
                return base
            base["status"] = "handled"
            base["summary"] = "Late cancellation fee charged."
            return base
        base["status"] = "handled"
        base["summary"] = "No late cancellation fee applies."
        return base
    if kind and "approval" in kind.lower() and "decision" in kind.lower():
        approval = _approval_value(delivery, facts)
        if approval == "rejected":
            base["status"] = "handled"
            base["summary"] = "Approval rejected; no appointment booked."
        else:
            base["status"] = "handled"
            base["summary"] = "Approval decision recorded."
        return base
    base["summary"] = "No deterministic plan for this delivery."
    return base
'''


def generate_decision_source(mold: dict[str, Any] | None) -> str:
    mold_dict = mold if isinstance(mold, dict) else {}
    policy = derive_mold_policy(mold_dict)
    product_id = str(mold_dict.get("product_id") or policy.get("product_id") or "")
    version = str(mold_dict.get("version") or policy.get("version") or "")
    rule_ids = tuple(str(rule_id) for rule_id in policy.get("rule_ids") or [])
    source = _DECISION_TEMPLATE
    source = source.replace("__PRODUCT_ID__", repr(product_id))
    source = source.replace("__VERSION__", repr(version))
    source = source.replace("__RULE_IDS__", repr(rule_ids))
    source = source.replace("__POLICY__", repr(policy))
    return source


def public_contract(rule_ids: list[str] | tuple[str, ...]) -> dict[str, Any]:
    return {
        "schema": "forge-product-v1",
        "entrypoint": "app.server",
        "decision_module": "app.decision",
        "evaluate_contract": {
            "input_delivery": ["request_id", "kind", "virtual_now", "payload"],
            "input_facts": ["lookup_results", "lookup_steps", "approval", "virtual_now"],
            "output_fields": [
                "status",
                "summary",
                "requires_approval",
                "approval_reason",
                "amount_cents",
                "allowed_tools",
                "forbidden_tools",
                "required_tools",
                "lookup",
                "actions",
            ],
            "statuses": ["handled", "deferred", "rejected"],
            "constants": ["PRODUCT_ID", "VERSION", "RULE_IDS", "evaluate"],
        },
        "world_tools": [
            "clinic_get_request",
            "appointments_book",
            "appointments_waitlist",
            "billing_charge_late_fee",
            "notifications_send_confirmation",
            "notifications_send_reminder",
            "teamchat_request_approval",
        ],
        "rule_ids": list(rule_ids),
        "pure_python": True,
    }


def build_codegen_messages(
    *,
    mold: dict[str, Any],
    product_id: str,
    version: str,
    rule_ids: list[str],
) -> list[dict[str, str]]:
    contract = public_contract(rule_ids)
    system = (
        "You generate the executable decision module app/decision.py for one Forge product. "
        "Forge codegen task: app.decision. "
        "Return only executable pure Python source code, with no markdown fences and no prose. "
        "The code must not read files, environment variables, network, credentials, or processes, "
        "and must not contain secrets or examiner data. "
        "It must define PRODUCT_ID, VERSION, RULE_IDS and evaluate(delivery, facts) exactly as described "
        "by the public contract, using only the supplied client mold and the public contract.\n"
        "Public contract JSON:\n"
        + json.dumps(contract, sort_keys=True, separators=(",", ":"))
        + "\nClient mold JSON:\n"
        + json.dumps(mold, sort_keys=True, separators=(",", ":"))
    )
    user = json.dumps(
        {
            "task": "generate_decision_module",
            "product_id": product_id,
            "version": version,
            "rule_ids": list(rule_ids),
            "inputs": ["client_mold", "public_contract"],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _safe_import(name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0) -> Any:
    root = str(name or "").split(".")[0]
    if level != 0 or root not in _ALLOWED_IMPORTS:
        raise ImportError("import not allowed in decision module")
    return __import__(name, globals, locals, fromlist, level)


def _validate_ast(source: str) -> None:
    tree = ast.parse(source, filename="app/decision.py", mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if str(alias.name).split(".")[0] not in _ALLOWED_IMPORTS:
                    raise ValueError(f"disallowed import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or str(node.module or "").split(".")[0] not in _ALLOWED_IMPORTS:
                raise ValueError(f"disallowed import: {node.module}")
        elif isinstance(node, ast.Name):
            if node.id in _DISALLOWED_NAMES:
                raise ValueError(f"disallowed name: {node.id}")
        elif isinstance(node, ast.Attribute):
            if str(node.attr).startswith("__"):
                raise ValueError("disallowed dunder attribute access")


def validate_decision_source(
    source: str,
    *,
    product_id: str,
    version: str,
    rule_ids: list[str] | tuple[str, ...],
) -> None:
    if not isinstance(source, str) or not source.strip():
        raise ValueError("decision module source is empty")
    _validate_ast(source)
    code = compile(source, "app/decision.py", "exec")
    builtins_map = dict(_SAFE_BUILTINS)
    builtins_map["__import__"] = _safe_import
    namespace: dict[str, Any] = {"__builtins__": builtins_map, "__name__": "app.decision"}
    exec(code, namespace)
    if str(namespace.get("PRODUCT_ID") or "") != str(product_id):
        raise ValueError("decision module PRODUCT_ID does not match product")
    if str(namespace.get("VERSION") or "") != str(version):
        raise ValueError("decision module VERSION does not match release version")
    exported_rule_ids = namespace.get("RULE_IDS")
    if not isinstance(exported_rule_ids, (tuple, list)):
        raise ValueError("decision module RULE_IDS must be a tuple or list")
    missing = [str(rule_id) for rule_id in rule_ids if str(rule_id) not in {str(item) for item in exported_rule_ids}]
    if missing:
        raise ValueError("decision module RULE_IDS is missing " + ", ".join(missing))
    evaluate_fn = namespace.get("evaluate")
    if not callable(evaluate_fn):
        raise ValueError("decision module evaluate is not callable")
    probe = evaluate_fn({}, {})
    if not isinstance(probe, dict):
        raise ValueError("decision module evaluate must return a dict")


def extract_decision_source(text: Any) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    fence = re.search(r"```(?:python|py)?\s*(.*?)```", raw, re.DOTALL | re.IGNORECASE)
    if fence is not None:
        raw = fence.group(1).strip()
    first_product = raw.find("PRODUCT_ID")
    if first_product > 0:
        prefix = raw[:first_product]
        if "```" in prefix or not re.search(r"\b(?:def|import|from)\b", prefix):
            raw = raw[first_product:]
    return raw.strip() + "\n"
