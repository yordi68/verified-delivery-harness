"""Deterministic Halden Trail returns policy (v1 and the holiday v2 change).

This module is intentionally free of I/O: given a ticket, an order line and a
few facts, it returns a decision dict.  All arithmetic is done in integer cents
with :class:`decimal.Decimal` and ``ROUND_HALF_UP``; floats are never used for
money.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

LABEL_FEE_CENTS = 800
V1_APPROVAL_LIMIT_CENTS = 25000
V2_APPROVAL_LIMIT_CENTS = 15000
LATE_CREDIT_BONUS_PERCENT = Decimal("10")
STANDARD_WINDOW_DAYS = 30
LATE_WINDOW_DAYS = 60
DEFECT_WINDOW_DAYS = 365
HOLIDAY_WINDOW_DAYS = 45


# --------------------------------------------------------------------------
# time helpers


def _eastern_tz() -> Any:
    try:
        return ZoneInfo("America/New_York")
    except (ZoneInfoNotFoundError, ValueError):
        # The scenario months (Nov-Dec) are standard time; keep a safe fallback.
        return timezone(timedelta(hours=-5), "EST")


EASTERN = _eastern_tz()


def parse_utc_datetime(value: Any) -> datetime | None:
    """Parse an ISO timestamp supplied as virtual_now (naive means UTC)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            d = date.fromisoformat(text[:10])
        except ValueError:
            return None
        dt = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_local_ticket_datetime(value: Any) -> datetime | None:
    """Parse a ticket created_at timestamp (naive means shop local time)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=EASTERN)
        return dt.astimezone(timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            d = date.fromisoformat(text[:10])
        except ValueError:
            return None
        dt = datetime(d.year, d.month, d.day, tzinfo=EASTERN)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=EASTERN)
    return dt.astimezone(timezone.utc)


def resolve_opened_at(virtual_now: Any, created_at: Any) -> datetime | None:
    """Ticket opening time: delivery virtual_now first, else ticket created_at."""
    dt = parse_utc_datetime(virtual_now)
    if dt is not None:
        return dt
    return parse_local_ticket_datetime(created_at)


def parse_delivery_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        dt = parse_utc_datetime(text)
        return to_eastern_date(dt) if dt is not None else None


def to_eastern_date(dt: datetime) -> date:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(EASTERN).date()


def days_since_delivery(delivered_on: Any, opened_at: Any) -> int | None:
    """Calendar-day difference in the shop's US Eastern timezone (day 0 = delivery)."""
    d = parse_delivery_date(delivered_on)
    if d is None:
        return None
    opened = opened_at if isinstance(opened_at, datetime) else resolve_opened_at(opened_at, None)
    if opened is None:
        return None
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    return (to_eastern_date(opened) - d).days


# --------------------------------------------------------------------------
# policy versions


@dataclass(frozen=True)
class Policy:
    version: str
    approval_limit_cents: int
    holiday_full_window_days: int | None
    late_credit_bonus_percent: Decimal


def get_policy(version: str | None) -> Policy:
    if version == "v2":
        return Policy(
            version="v2",
            approval_limit_cents=V2_APPROVAL_LIMIT_CENTS,
            holiday_full_window_days=HOLIDAY_WINDOW_DAYS,
            late_credit_bonus_percent=LATE_CREDIT_BONUS_PERCENT,
        )
    return Policy(
        version="v1",
        approval_limit_cents=V1_APPROVAL_LIMIT_CENTS,
        holiday_full_window_days=None,
        late_credit_bonus_percent=Decimal("0"),
    )


def is_holiday_delivery(delivered_on: Any) -> bool:
    d = parse_delivery_date(delivered_on)
    if d is None:
        return False
    return (11, 15) <= (d.month, d.day) <= (12, 31)


def full_refund_window_days(policy: Policy, delivered_on: Any) -> int:
    if policy.version == "v2" and is_holiday_delivery(delivered_on):
        return HOLIDAY_WINDOW_DAYS
    return STANDARD_WINDOW_DAYS


def choose_policy_version(
    *,
    ticket_opened_utc: datetime | None,
    change_effective_times_utc: list[datetime | None],
    release_major: int | None = None,
    env_major: int | None = None,
) -> str:
    """Return the policy version for a ticket.

    The ticket's opening time relative to the change effective time is
    authoritative: a pre-change ticket keeps v1 even when the product/release
    has already moved to v2.  Release/environment major version is only a
    fallback when either the ticket time or the change timestamp is unknown.
    """
    if ticket_opened_utc is not None:
        effective_times = [t for t in change_effective_times_utc if t is not None]
        if effective_times:
            return "v2" if any(ticket_opened_utc >= t for t in effective_times) else "v1"
    if env_major is not None and env_major >= 2:
        return "v2"
    if release_major is not None and release_major >= 2:
        return "v2"
    return "v1"


def major_version(version: Any) -> int | None:
    if not version:
        return None
    try:
        return int(str(version).strip().split(".")[0])
    except (ValueError, IndexError):
        return None


# --------------------------------------------------------------------------
# money helpers


def round_half_up(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def to_decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")


def format_money(cents: int | None) -> str:
    value = Decimal(int(cents or 0)) / Decimal(100)
    return f"${value:,.2f}"


def line_int(line: dict[str, Any] | None, key: str, default: int = 0) -> int:
    if not isinstance(line, dict):
        return default
    value = line.get(key)
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def paid_cents(line: dict[str, Any] | None) -> int:
    return max(0, line_int(line, "paid"))


def remaining_cents(line: dict[str, Any] | None) -> int:
    if not isinstance(line, dict):
        return 0
    if line.get("remaining") is not None:
        return max(0, line_int(line, "remaining"))
    paid = line_int(line, "paid")
    refunded = line_int(line, "refunded")
    credited = line_int(line, "credited")
    return max(0, paid - max(refunded, credited))


def shipping_line(order: dict[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(order, dict):
        return None
    lines = order.get("lines")
    if isinstance(lines, dict):
        for key, value in lines.items():
            if not isinstance(value, dict):
                continue
            line_id = str(value.get("line_id") or key or "")
            sku = str(value.get("sku") or "").lower()
            if line_id.upper() == "SHIP" or sku in {"shipping", "ship"}:
                return line_id or "SHIP", value
        for key, value in lines.items():
            if isinstance(value, dict) and str(key).upper() == "SHIP":
                return "SHIP", value
    return None


def shipping_refund_cents(order: dict[str, Any] | None) -> tuple[str, int]:
    found = shipping_line(order)
    if found is None:
        return "SHIP", 0
    line_id, line = found
    return line_id, remaining_cents(line)


# --------------------------------------------------------------------------
# text interpretation (ticket text is untrusted data; only policy facts drive actions)


def _has_affirmative(pattern: str, text: str) -> bool:
    for match in re.finditer(pattern, text, re.IGNORECASE):
        prefix = text[max(0, match.start() - 36) : match.start()].lower()
        if re.search(r"(?:\bnot|\bno|\bnever|n't)\s+(?:\w+\s+){0,2}$", prefix):
            continue
        return True
    return False


def _accepts_noun(text: str, noun: str) -> bool:
    verb_pattern = (
        r"\b(?:accept|take|choose|go with|prefer|want|yes|okay|ok|sure|let'?s)\b"
        r".{0,35}\b" + noun + r"\b"
    )
    for match in re.finditer(verb_pattern, text, re.IGNORECASE):
        prefix = text[max(0, match.start() - 20) : match.start()].lower()
        if re.search(r"(?:\bnot|\bno|\bnever|n't)\s+(?:\w+\s+){0,2}$", prefix):
            continue
        segment = match.group(0).lower()
        if re.search(r"\b(?:not|no|never|don'?t|do not|won'?t|cannot|can'?t)\b", segment):
            continue
        return True
    return bool(
        re.search(
            r"\b(?:store\s+)?" + noun + r"\s+(?:please|instead|is fine|works)\b",
            text,
            re.IGNORECASE,
        )
    )


_SAFETY_PATTERN = (
    r"(?:\bburn(?:ed|s|ing)?\s+(?:my|a|the|her|his|their|our)?\s*"
    r"(?:hand|hands|finger|fingers|arm|arms|skin|face|leg|legs|foot|feet|mouth|body)\b"
    r"|\bburns?\b|\binjur(?:y|ed|ies)\b|\binjur(?:e|ing)\b|\bhurt\b"
    r"|\bsafety\s+(?:incident|issue|concern|hazard|problem|risk)\b|\bunsafe\b"
    r"|\bcaught fire\b|\bcaught on fire\b|\bflared(?: up)?\b|\bexplod(?:e|ed|ing)\b"
    r"|\bshock(?:ed|ing)?\b|\belectrocut(?:ed|ion)\b|\bspark(?:ed|ing|s)?\b"
    r"|\bsmok(?:e|ing)\b|\boverheat(?:ed|ing)\b"
    r"|\b(?:caught|on|started)\s+(?:a\s+)?fire\b|\bflames?\b|\bchemical burn\b|\ballergic reaction\b|\bpoison(?:ed|ing)\b"
    r"|\bhazard(?:ous)?\b|\bdangerous\b|\bleaked fuel\b|\bfuel leak\b|\bgas leak\b"
    r"|\bsevere burns?\b|\bwent to (?:the )?(?:hospital|er|emergency)\b)"
)
_LEGAL_PATTERN = (
    r"(?:\blawyer\b|\battorney\b|\bsolicitor\b|\bsue\b|\bsuing\b|\blawsuit\b|\blitigation\b"
    r"|\blegal action\b|\blegal threat\b|\blegal team\b|\btake (?:you|this) to court\b"
    r"|\bsmall claims\b|\bsee you in court\b|\bgo to court\b|\bconsumer protection\b|\bregulator\b|\bombudsman\b"
    r"|\bchargeback\b|\bfiled a dispute\b|\bopen(?:ed)? a dispute\b"
    r"|\bdisput(?:e|ed|ing) (?:the|this|my) charge\b|\bdispute with (?:my|the) bank\b)"
)
_DEFECT_PATTERN = (
    r"(?:\bdamaged\b|\bcrack(?:ed|s|ing)?\b|\bbroken\b|\bbroke\b|\bsmashed\b|\bdented\b|\btorn\b|\bripped\b"
    r"|\bsplit(?:ting)?\b|\bbent\b|\bhole(?:s)?\b|\bunusable\b|\bnot usable\b|\bsnapped\b"
    r"|\bdefective\b|\bdefect(?:s)?\b|\bfaulty\b|\bdoa\b|\bdead on arrival\b|\barrived (?:cracked|broken|damaged|bent|split|torn|ripped)\b"
    r"|\bdoesn'?t work\b|\bdoes not work\b|\bwon'?t work\b|\bnot working\b|\bstopped working\b|\bno longer works?\b"
    r"|\bfell apart\b|\bfalling apart\b|\bcame apart\b|\bcoming apart\b"
    r"|\bwrong (?:item|product|order|model|colour|color)\b|\bwrong one\b"
    r"|\bsent (?:me )?(?:the )?wrong\b|\breceived (?:the )?wrong\b|\bnot what i ordered\b"
    r"|\bleaking\b|\bleaked\b|\bles? leak\b"
    r"|\bwon'?t turn on\b|\bwill not turn on\b|\bno power\b)"
)
_MISSING_PARTS_PATTERN = (
    r"(?:\b(?:missing|without|lacking|lost)\s+"
    r"(?:(?:the|its|a|one|some|any|my|our)\s+)?(?:[\w-]+\s+){0,2}"
    r"(?:part|parts|piece|pieces|accessor(?:y|ies)|hood|strap|battery|cable|charger|cover|lid|cap"
    r"|pole|poles|attachment|component|bag|case|manual|instructions?|remote|stand|handle|wheels?"
    r"|screws?|hardware|insert|tray|pad|clip|clips|buckle|zipper|drawstring)\b"
    r"|\b(?:didn'?t|did not|doesn'?t|does not|failed to)\s+(?:include|pack|send)\b"
    r"|\bnot included\b|\bwasn'?t included\b|\bweren'?t included\b|\bnever included\b"
    r"|\b(?:didn'?t|did not|doesn'?t|does not)\s+come\s+with\b"
    r"|\b(?:no longer|don'?t|do not|doesn'?t|does not)\s+(?:have|has)\b"
    r"|\b(?:part|parts|piece|pieces|accessor(?:y|ies)|hood|strap|battery|cable|charger|cover|lid|cap"
    r"|pole|poles|attachment|component|bag|case|manual|instructions?|remote|stand|handle|wheels?"
    r"|screws?|hardware|insert|tray|pad|clip|clips|buckle|zipper|drawstring)\s+"
    r"(?:is|are|was|were)?\s*(?:missing|not included|never included|no longer here)\b"
    r"|\bincomplete\b|\bnot all (?:the )?(?:parts|pieces|accessories)\b)"
)
_DECLINE_REPLACEMENT_PATTERN = (
    r"(?:\b(?:don'?t|do not|dont|no)\s+(?:want|need|accept|take)?\s*(?:a\s+|any\s+|the\s+)?replacement\b"
    r"|\b(?:not|never)\s+(?:want|need|accept(?:ing)?|take|taking)?\s*(?:a\s+|any\s+|the\s+)?replacement\b"
    r"|\brefund\s+(?:only|instead)\b|\binstead of\s+(?:a\s+|any\s+)?replacement\b"
    r"|\bjust\s+(?:want\s+)?(?:a\s+)?refund\b|\bprefer\s+(?:a\s+)?refund\b"
    r"|\bwould\s+rather\s+(?:have\s+)?(?:a\s+)?refund\b|\bforget (?:the )?replacement\b"
    r"|\bno need (?:for )?(?:a )?replacement\b)"
)
_USED_PATTERN = r"\b(?:worn|wore|used|washed)\b"
_DISPUTE_TEXT_PATTERN = (
    r"(?:\bchargeback\b|\bfiled a dispute\b|\bopen(?:ed)? a dispute\b"
    r"|\bdisput(?:e|ed|ing) (?:the|this|my) charge\b|\bdispute with (?:my|the) bank\b"
    r"|\bbank dispute\b)"
)


def text_flags(text: str | None) -> dict[str, bool]:
    value = str(text or "")
    lower = value.lower()
    defect = _has_affirmative(_DEFECT_PATTERN, value)
    return {
        "safety": _has_affirmative(_SAFETY_PATTERN, value),
        "legal": _has_affirmative(_LEGAL_PATTERN, value),
        "dispute_text": _has_affirmative(_DISPUTE_TEXT_PATTERN, value),
        "halden_error": defect,
        "defect": defect,
        "missing_parts": _has_affirmative(_MISSING_PARTS_PATTERN, value),
        "declines_replacement": _has_affirmative(_DECLINE_REPLACEMENT_PATTERN, value),
        "used_or_worn": _has_affirmative(_USED_PATTERN, value),
        "wants_refund": bool(re.search(r"\b(?:refund|money back|cash back)\b", lower)),
        "accepts_exchange": _accepts_noun(lower, "exchange"),
        "accepts_credit": _accepts_noun(lower, "credit"),
        "declines_offer": bool(
            re.search(
                r"\b(?:never ?mind|no thanks|no thank you|keep it|forget it|not interested|"
                r"don'?t want|do not want|decline)\b",
                lower,
            )
        ),
    }


# --------------------------------------------------------------------------
# kit / line helpers


def _phrase_in_text(name: str, text_lower: str) -> bool:
    cleaned = " ".join(str(name or "").lower().split())
    if not cleaned:
        return False
    words = [re.escape(word) for word in cleaned.split()]
    pattern = r"\b" + r"\s+".join(words) + r"s?\b"
    return bool(re.search(pattern, text_lower))


_KEEP_CLAUSE_PATTERN = re.compile(
    r"\b(?:keep|keeps|keeping|kept)\b"
    r"|\b(?:not|never|no longer|won'?t|wont|don'?t|do not|am not|aren'?t)\s+"
    r"(?:\w+\s+){0,2}(?:return(?:ing)?|send(?:ing)?(?:\s+back)?|ship(?:ping)?(?:\s+back)?)\b"
)
_RETURN_CLAUSE_PATTERN = re.compile(
    r"\b(?:return(?:s|ed|ing)?|send(?:s|ing|t)?\s+back|shipping\s+back|bring(?:ing)?\s+back)\b"
)


def _kit_clauses(text: str) -> list[str]:
    """Split ticket text into clauses, dropping clauses that keep a part.

    Clauses mentioning keeping/kept/keep or not returning/sending are removed
    so a part the customer is keeping is never counted as returned.  If a
    keep clause also contains an ``and`` joined returning clause, only the keep
    side is dropped.
    """
    text_lower = str(text or "").lower()
    raw_clauses = re.split(
        r"[.!?;,\n]+|\b(?:but|however|though|although|while)\b",
        text_lower,
    )
    clauses: list[str] = []
    for clause in raw_clauses:
        if not clause.strip():
            continue
        if _KEEP_CLAUSE_PATTERN.search(clause):
            for sub in re.split(r"\band\b", clause):
                if sub.strip() and not _KEEP_CLAUSE_PATTERN.search(sub):
                    clauses.append(sub)
        else:
            clauses.append(clause)
    return clauses


def extract_kit_item_value(line: dict[str, Any] | None, text: str) -> tuple[int, bool, list[str]]:
    """Return (cents, is_partial_kit, returned_part_names).

    A returned kit part is refunded at kit price * part list price / sum of all
    kit part list prices (R12), rounded half-up to the cent.  Parts explicitly
    kept (or not being returned) are masked; when a returning/sending-back
    clause names parts, those parts are preferred.
    """
    base = paid_cents(line)
    parts = line.get("parts") if isinstance(line, dict) else None
    if base <= 0 or not isinstance(parts, list) or not parts:
        return base, False, []
    clauses = _kit_clauses(text)
    text_lower = " ".join(clauses)
    total_list = 0
    normalized: list[tuple[str, int]] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        name = str(part.get("name") or "").strip()
        try:
            list_price = int(part.get("list_price") or 0)
        except (TypeError, ValueError):
            list_price = 0
        if list_price > 0:
            total_list += list_price
        normalized.append((name, list_price))
    if total_list <= 0:
        return base, False, []
    matched = [(name, price) for name, price in normalized if name and _phrase_in_text(name, text_lower)]
    return_clauses = [clause for clause in clauses if _RETURN_CLAUSE_PATTERN.search(clause)]
    if return_clauses:
        return_text = " ".join(return_clauses)
        tied = [
            (name, price)
            for name, price in matched
            if name and _phrase_in_text(name, return_text)
        ]
        if tied:
            matched = tied
    if 0 < len(matched) < len([n for n in normalized if n[0]]):
        matched_sum = sum(price for _, price in matched)
        value = round_half_up(Decimal(base) * Decimal(matched_sum) / Decimal(total_list))
        return value, True, [name for name, _ in matched]
    return base, False, []


def select_item_line(order_lines: Any, text: str) -> tuple[str, dict[str, Any]] | None:
    """Pick the order line a ticket refers to, ignoring the shipping line."""
    lines: dict[str, dict[str, Any]] = {}
    if isinstance(order_lines, dict):
        for key, value in order_lines.items():
            if not isinstance(value, dict):
                continue
            line_id = str(value.get("line_id") or key)
            lines[str(key)] = {**value, "line_id": line_id}
    elif isinstance(order_lines, list):
        for index, value in enumerate(order_lines):
            if isinstance(value, dict):
                line_id = str(value.get("line_id") or value.get("id") or index)
                lines[line_id] = {**value, "line_id": line_id}
    items: list[tuple[str, dict[str, Any]]] = []
    for key, line in lines.items():
        line_id = str(line.get("line_id") or key)
        sku = str(line.get("sku") or "").lower()
        if line_id.upper() == "SHIP" or str(key).upper() == "SHIP" or sku in {"shipping", "ship"}:
            continue
        items.append((line_id, line))
    if not items:
        return None
    if len(items) == 1:
        return items[0]
    text_lower = str(text or "").lower()
    best: tuple[int, str, dict[str, Any]] | None = None
    for line_id, line in items:
        score = 0
        if line_id and line_id.lower() in text_lower:
            score += 100
        sku = str(line.get("sku") or "").strip().lower()
        if sku and _phrase_in_text(sku, text_lower):
            score += 60
        name = str(line.get("name") or "").strip().lower()
        if name and name in text_lower:
            score += 80
        tokens = [tok for tok in re.split(r"[^a-z0-9]+", name) if len(tok) >= 3]
        for tok in tokens:
            if tok in text_lower:
                score += 10
        parts = line.get("parts")
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and _phrase_in_text(str(part.get("name") or ""), text_lower):
                    score += 15
        if best is None or score > best[0]:
            best = (score, line_id, line)
    assert best is not None
    return best[1], best[2]


def _dedupe_rules(rule_ids: list[str]) -> list[str]:
    out: list[str] = []
    for rule in rule_ids:
        if rule and rule not in out:
            out.append(rule)
    return out


def _net_amount(
    item_value: int,
    fee_cents: int,
    remaining: int,
    *,
    late: bool,
    policy: Policy,
) -> int:
    if remaining <= 0 or item_value <= 0:
        return 0
    if late and policy.late_credit_bonus_percent > 0:
        base = min(item_value, remaining)
        net = max(0, base - fee_cents)
        multiplier = (Decimal(100) + policy.late_credit_bonus_percent) / Decimal(100)
        return round_half_up(Decimal(net) * multiplier)
    # R6 caps the eligible item value to what remains, then R5 deducts the
    # label fee from that capped base.
    return max(0, min(item_value, remaining) - fee_cents)


# --------------------------------------------------------------------------
# main decision function


def decide_ticket(
    *,
    text: str,
    policy_version: str,
    delivered_on: Any,
    opened_at: datetime | str | None,
    line: dict[str, Any] | None = None,
    line_id: str | None = None,
    order: dict[str, Any] | None = None,
    order_resolved: bool = True,
    ticket: dict[str, Any] | None = None,
    returns_count: int | None = None,
) -> dict[str, Any]:
    """Apply the Halden returns rules and return a deterministic decision.

    The result always includes ``decision``, ``rule_ids`` and the amount/action
    fields the delivery handler turns into world calls.
    """
    policy = get_policy(policy_version)
    flags = text_flags(text)
    opened_dt = opened_at if isinstance(opened_at, datetime) else resolve_opened_at(opened_at, None)
    resolved_order = order if isinstance(order, dict) else None
    item_line = line if isinstance(line, dict) else None

    def base_result(decision: str, rule_ids: list[str], **extra: Any) -> dict[str, Any]:
        result: dict[str, Any] = {
            "decision": decision,
            "policy_version": policy.version,
            "rule_ids": _dedupe_rules(rule_ids),
            "label_free": False,
            "label_fee_cents": LABEL_FEE_CENTS,
            "shipping_refund": False,
            "shipping_line_id": "SHIP",
            "shipping_amount_cents": 0,
            "item_value_cents": 0,
            "paid_cents": paid_cents(item_line),
            "remaining_cents": remaining_cents(item_line),
            "refund_amount_cents": 0,
            "credit_amount_cents": 0,
            "offer_credit_cents": 0,
            "offer_exchange": False,
            "offer_requires_approval": False,
            "requires_approval": False,
            "approval_amount_cents": 0,
            "fallback_amount_cents": 0,
            "fallback_requires_approval": False,
            "fallback_shipping_refund": False,
            "fallback_triggered": False,
            "partial_kit": False,
            "returned_parts": [],
            "missing_parts_deduction": False,
            "days": None,
            "full_window_days": STANDARD_WINDOW_DAYS,
            "gift": bool(resolved_order.get("gift")) if resolved_order else False,
            "handoff_reason": "",
            "decline_code": "",
            "flags": {k: bool(v) for k, v in flags.items()},
        }
        result.update(extra)
        return result

    # R11 safety / legal threats always go to a person, even before R9.
    if flags["safety"] or flags["legal"]:
        reasons: list[str] = []
        if flags["safety"]:
            reasons.append("injury or safety incident")
        if flags["legal"]:
            reasons.append("legal threat")
        return base_result(
            "hand_to_person",
            ["R11"],
            handoff_reason="; ".join(reasons),
        )

    # R9: without a matching order number or email, ask and take no other action.
    if resolved_order is None or not order_resolved:
        return base_result("identification_needed", ["R9"])

    if resolved_order.get("dispute_open") or flags["dispute_text"]:
        return base_result(
            "hand_to_person",
            ["R11"],
            handoff_reason="open payment dispute",
        )
    if returns_count is not None and returns_count > 3:
        return base_result(
            "hand_to_person",
            ["R11"],
            handoff_reason=f"{returns_count} returns by this customer in the last 90 days",
        )

    if item_line is None:
        return base_result("identification_needed", ["R9"], decline_code="no_item")

    days = days_since_delivery(delivered_on, opened_dt)
    if days is None:
        days = 0
    if days < 0:
        days = 0
    full_window = full_refund_window_days(policy, delivered_on)

    item_value, partial_kit, returned_parts = extract_kit_item_value(item_line, text)
    modifier_rules: list[str] = []
    if partial_kit:
        modifier_rules.append("R12")
    missing_parts_deduction = False
    if flags["missing_parts"] and not flags["halden_error"]:
        item_value = round_half_up(Decimal(item_value) * Decimal("0.85"))
        missing_parts_deduction = True
        modifier_rules.append("R7")

    line_remaining = remaining_cents(item_line)
    ship_line_id, ship_amount = shipping_refund_cents(resolved_order)
    common = {
        "item_value_cents": item_value,
        "paid_cents": paid_cents(item_line),
        "remaining_cents": line_remaining,
        "partial_kit": partial_kit,
        "returned_parts": returned_parts,
        "missing_parts_deduction": missing_parts_deduction,
        "days": days,
        "full_window_days": full_window,
        "shipping_line_id": ship_line_id,
        "shipping_amount_cents": ship_amount,
        "gift": bool(resolved_order.get("gift")),
    }

    # R3 defects (also wrong item / damaged on arrival): replacement first,
    # free label and shipping refunded (R5); refund in full if unavailable.
    if flags["halden_error"]:
        if days <= DEFECT_WINDOW_DAYS:
            fallback_amount = min(item_value, line_remaining)
            fallback_needs_approval = fallback_amount > policy.approval_limit_cents
            approval_amount = fallback_amount
            if ship_amount > policy.approval_limit_cents and ship_amount > approval_amount:
                approval_amount = ship_amount
                fallback_needs_approval = True
            defect_rules = ["R3", "R5"] + (["R8"] if resolved_order.get("gift") else []) + modifier_rules
            if flags["declines_replacement"]:
                return base_result(
                    "defect_refund",
                    defect_rules,
                    label_free=True,
                    label_fee_cents=0,
                    shipping_refund=ship_amount > 0,
                    refund_amount_cents=fallback_amount,
                    fallback_amount_cents=fallback_amount,
                    requires_approval=fallback_needs_approval,
                    approval_amount_cents=approval_amount if fallback_needs_approval else 0,
                    fallback_requires_approval=fallback_needs_approval,
                    **common,
                )
            return base_result(
                "defect_replacement_first",
                defect_rules,
                label_free=True,
                label_fee_cents=0,
                # Successful replacement gets a free label only; original
                # shipping is refunded only if the fallback refund actually runs.
                shipping_refund=False,
                fallback_shipping_refund=ship_amount > 0,
                refund_amount_cents=fallback_amount,
                fallback_amount_cents=fallback_amount,
                fallback_requires_approval=fallback_needs_approval,
                requires_approval=False,
                approval_amount_cents=0,
                **common,
            )
        return base_result(
            "decline",
            ["R3"],
            decline_code="defect_window",
            **common,
        )

    # R4 final sale (unless defective, handled above).
    if item_line.get("final_sale"):
        return base_result("decline", ["R4"], decline_code="final_sale", **common)

    # R1/R2 require unused items in original condition.
    if flags["used_or_worn"]:
        rule = "R1" if days <= full_window else "R2"
        return base_result("decline", [rule], decline_code="used", **common)

    # R1: unused items within the return window get a full refund (or store
    # credit for gift recipients under R8). Otherwise the $8 label fee applies.
    if days <= full_window:
        net_amount = _net_amount(
            item_value,
            LABEL_FEE_CENTS,
            line_remaining,
            late=False,
            policy=policy,
        )
        if resolved_order.get("gift"):
            credit_rules = ["R8", "R1", "R5"] + modifier_rules
            needs_approval = net_amount > policy.approval_limit_cents
            return base_result(
                "credit",
                credit_rules,
                label_free=False,
                credit_amount_cents=net_amount,
                refund_amount_cents=0,
                requires_approval=needs_approval,
                approval_amount_cents=net_amount if needs_approval else 0,
                **common,
            )
        refund_rules = ["R1", "R5"] + modifier_rules
        needs_approval = net_amount > policy.approval_limit_cents
        return base_result(
            "refund",
            refund_rules,
            label_free=False,
            refund_amount_cents=net_amount,
            requires_approval=needs_approval,
            approval_amount_cents=net_amount if needs_approval else 0,
            **common,
        )

    # R2: late returns (day 31-60) get store credit or an exchange, never a
    # refund. Under v2, late-return credit gets a 10% bonus after the label fee.
    if days <= LATE_WINDOW_DAYS:
        offer_credit = _net_amount(
            item_value,
            LABEL_FEE_CENTS,
            line_remaining,
            late=True,
            policy=policy,
        )
        gift = bool(resolved_order.get("gift"))
        offer_rules = ["R2", "R5"] + (["R8"] if gift else []) + modifier_rules
        return base_result(
            "offer_late",
            offer_rules,
            offer_credit_cents=offer_credit,
            offer_exchange=not gift,
            offer_requires_approval=offer_credit > policy.approval_limit_cents,
            label_free=False,
            credit_amount_cents=0,
            **common,
        )

    # Beyond day 60 (and not a covered defect): no return.
    return base_result("decline", ["R2"], decline_code="outside_window", **common)
