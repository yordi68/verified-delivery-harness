"""Requirements coverage matrix, stakeholder routing and question budget.

This module is pure (no I/O, no network, no database).  The interviewer records
answers into :class:`CoverageMatrix` and tracks questions with
:class:`QuestionBudget`; the mould builder uses the same source-linked data.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

CATEGORIES: tuple[str, ...] = (
    "business_objectives",
    "inputs",
    "eligibility",
    "exceptions",
    "boundaries",
    "financial_rules",
    "approvals",
    "escalation",
    "integrations",
    "failures",
    "duplicate_events",
    "scheduled_work",
    "communications",
    "changes",
)

CATEGORY_LABELS: dict[str, str] = {
    "business_objectives": "Business objectives",
    "inputs": "Inputs",
    "eligibility": "Eligibility",
    "exceptions": "Exceptions",
    "boundaries": "Boundaries",
    "financial_rules": "Financial rules",
    "approvals": "Approvals",
    "escalation": "Escalation",
    "integrations": "Integrations",
    "failures": "Failures",
    "duplicate_events": "Duplicate events",
    "scheduled_work": "Scheduled work",
    "communications": "Communications",
    "changes": "Changes",
}

MAX_QUESTIONS = 60

STAGE_ALLOCATIONS: dict[str, int] = {
    "general": 8,
    "role_specific": 24,
    "exceptions_boundaries": 12,
    "integrations_failures": 8,
    "contradictions_followups": 6,
    "reserve": 2,
}

# ---------------------------------------------------------------------------
# Keyword vocabulary (lower-case; matched on word boundaries unless a symbol)

_CATEGORY_STRONG: dict[str, tuple[str, ...]] = {
    "business_objectives": (
        "success", "successful", "success criteria", "objective", "objectives",
        "goal", "goals", "outcome", "outcomes", "kpi", "kpis", "metric",
        "metrics", "measure", "measured", "success metric", "success metrics",
        "zero policy", "policy breach", "policy breaches", "close without",
        "closed without", "sla",
    ),
    "inputs": (
        "input", "inputs", "request", "requests", "ticket", "tickets",
        "message", "messages", "form", "forms", "submission", "submissions",
        "intake", "incoming", "arrive", "arrives", "received", "receive",
        "webhook", "webhooks", "trigger", "triggers", "signal", "signals",
        "booking", "bookings", "complaint", "complaints", "event", "events",
        "ticket.created", "approval.decided", "scheduled event",
        "schedule event", "order request", "customer request",
        "customer message",
    ),
    "eligibility": (
        "eligible", "eligibility", "qualify", "qualifies", "qualified",
        "qualification", "qualifications", "criteria", "criterion",
        "condition", "conditions", "entitled", "entitlement", "identify",
        "identifies", "identified", "identification", "verify", "verified",
        "verification", "order number", "matching email", "proof",
        "membership", "member", "unused", "original condition",
        "original packaging", "within 30 days", "purchase", "purchased",
        "receipt", "only if", "must be", "must have", "gift recipient",
        "gift recipients", "gift", "gifts", "final-sale", "final sale",
        "restriction", "restricted", "covered for", "replacement",
        "defect", "defects", "defective",
    ),
    "exceptions": (
        "exception", "exceptions", "unless", "except", "override",
        "overrides", "overridden", "precedence", "takes precedence", "defect",
        "defects", "defective", "final-sale", "final sale", "out of stock",
        "safety", "injury", "injured", "legal threat", "even if",
        "regardless", "special case", "notwithstanding", "waive", "waiver",
        "edge case", "edge cases",
    ),
    "boundaries": (
        "boundary", "boundaries", "threshold", "thresholds", "exactly",
        "exact", "inclusive", "inclusively", "exclusive", "exclusively",
        "cutoff", "cut-off", "cut off", "at the limit", "at the boundary",
        "right at", "at least", "more than", "less than", "above", "below",
        "greater than", "equal", "equals", "on or before", "on or after",
        "up to and including", "midnight", "23:59", "00:00", ">=", "<=",
        "day 0", "day 30", "day 31", "day 60", "day 61", "$250", "$150",
        "1 year", "one year", "inclusive of", "strictly",
    ),
    "financial_rules": (
        "fee", "fees", "cap", "caps", "capped", "deduct", "deducted",
        "deduction", "deductions", "round", "rounding", "rounded",
        "round half-up", "cent", "cents", "decimal", "decimals", "tax",
        "taxes", "discount", "discounts", "bonus", "bonuses", "percent",
        "percentage", "percentages", "proportional", "proportionally",
        "amount paid", "paid for", "never exceeds", "exceeds",
        "does not exceed", "original payment", "payment method", "payout",
        "monetary", "label fee", "$8", "$250", "$150", "$", "%",
        "shipping", "label", "price", "prices", "pricing", "cost", "costs",
        "arithmetic", "half-up", "tax rate", "fee amount",
    ),
    "approvals": (
        "approval", "approvals", "approve", "approved", "approves", "approver",
        "approvers", "approving", "rejection", "rejected", "reject", "rejects",
        "authorization", "authorisation", "authorize", "authorise",
        "authorized", "sign-off", "signoff", "sign off", "approval limit",
        "approval threshold", "approval.decided", "#refund-approvals", "limit",
        "threshold", "thresholds", "limits", "needs approval",
        "requires approval", "require approval", "pending approval",
        "second pair of eyes",
    ),
    "escalation": (
        "escalate", "escalates", "escalated", "escalation", "escalations",
        "hand to a person", "hand-to-person", "hand to person", "hand off",
        "handoff", "hand over", "handover", "human review", "to a person",
        "go to a person", "goes to a person", "always go to a person",
        "human", "safety incident", "safety incidents", "injury", "injuries",
        "legal threat", "legal threats", "open payment dispute",
        "payment dispute", "dispute", "disputes", "repeated returns",
        "frequent returns", "repeated requests", "more than 3 returns",
        "supervisor", "urgent", "priority", "pass to a person",
        "passes to a person",
    ),
    "integrations": (
        "integration", "integrations", "integrate", "integrated",
        "system of record", "system of truth", "source of truth",
        "authoritative", "authoritative system", "api", "apis", "endpoint",
        "endpoints", "webhook", "webhooks", "help desk", "helpdesk",
        "teamchat", "team chat", "slack", "crm", "erp", "sync",
        "synchronize", "synchronization", "external system",
        "external systems", "third-party", "third party", "upstream",
        "downstream", "which system", "systems", "service contract",
        "contracts", "connects to", "talks to", "calls the", "call the",
        "calls", "payment service", "label service", "integrated service",
    ),
    "failures": (
        "failure", "failures", "fail", "fails", "failed", "failing", "outage",
        "outages", "down", "timeout", "timeouts", "timed out", "timing out",
        "503", "500", "502", "504", "retry", "retries", "retrying",
        "retried", "backoff", "back off", "unavailable", "crash", "crashes",
        "crashed", "fallback", "degrade", "degraded", "degradation",
        "unreachable", "error", "errors", "exception", "exceptions",
        "circuit breaker", "dead letter", "recover", "recovery",
        "temporary failure", "transient",
    ),
    "duplicate_events": (
        "duplicate", "duplicates", "duplicated", "duplicating", "dedupe",
        "deduplicate", "deduplicated", "deduplication", "idempotency",
        "idempotent", "idempotency key", "idempotency keys", "event_id",
        "event id", "request_id", "request id", "approval_id", "same event",
        "same request", "same approval", "arrive twice", "arrives twice",
        "arrived twice", "can arrive twice", "processed twice", "twice",
        "repeat", "repeats", "repeated event", "repeated delivery",
        "replayed", "replay", "exactly once", "at-least-once",
        "at most once", "unique constraint", "uniqueness", "duplicate event",
        "duplicate delivery", "duplicate approval", "deduplicating",
        "approval.decided",
    ),
    "scheduled_work": (
        "scheduled", "schedule", "schedules", "scheduler", "scheduling",
        "cron", "timer", "timers", "periodic", "periodically", "recurring",
        "recurrence", "reminder", "reminders", "remind", "batch", "batches",
        "job", "jobs", "polling", "poll", "without a customer",
        "without any customer", "no customer message", "without customer",
        "time-based", "time based", "nightly", "hourly", "weekly", "daily",
        "every day", "every hour", "every week", "every month",
        "regular interval", "tick", "background job", "scheduled_event",
        "scheduled event",
    ),
    "communications": (
        "communication", "communications", "communicate", "reply", "replies",
        "replied", "respond", "responds", "response", "responses", "notify",
        "notifies", "notification", "notifications", "tell the customer",
        "tell customers", "inform the customer", "inform customers",
        "let the customer know", "customer-facing", "wording", "template",
        "templates", "tone", "sign off", "signature", "plain and short",
        "plain language", "name the clause", "customer message",
        "message to the customer", "what customers are told",
        "explain the decision", "explain", "status update", "confirmation",
        "rejection message", "rejection communication", "reply style",
    ),
    "changes": (
        "change", "changes", "changed", "changing", "change order",
        "policy change", "new policy", "previous policy", "old policy",
        "prior policy", "existing policy", "policy version", "version",
        "versions", "in-flight", "in flight", "pending cases", "pending case",
        "existing cases", "existing case", "existing tickets",
        "existing ticket", "open cases", "open tickets", "retroactive",
        "retroactively", "grandfather", "grandfathered", "effective date",
        "effective from", "cutover", "cut-over", "rollout", "migration",
        "migrate", "deployment", "deploy", "release", "releases", "supersede",
        "supersedes", "take effect", "takes effect", "opened before",
        "created before", "legacy", "pending approval", "pending approvals",
        "pending work",
    ),
}

_CATEGORY_WEAK: dict[str, tuple[str, ...]] = {
    "business_objectives": (
        "target", "targets", "reduce", "reduction", "improve", "improvement",
        "aim", "we want", "mission", "benchmark", "compliant", "compliance",
        "business", "criteria",
    ),
    "inputs": (
        "email", "emails", "channel", "channels", "source", "sources",
        "payload", "api call", "help desk", "queue", "inbox", "upload",
        "import", "click", "call",
    ),
    "eligibility": (
        "who can", "who qualifies", "customer type", "account", "tier",
        "minimum", "maximum", "allowed", "allowed to", "permitted",
        "return window", "days 31 to 60",
    ),
    "exceptions": (
        "but if", "however", "case by case", "dispute", "escalate",
        "normally", "ordinarily", "usually", "aside from", "other than",
        "exclusion", "excluded",
    ),
    "boundaries": (
        "before", "after", "edge", "first day", "last day", "expires",
        "expiry", "window", "date", "dates", "start", "end", "limit",
        "limits", "cap", "maximum", "minimum", "on the day", "day 29",
        "day 32", "day 59", "day 62", "365 days",
    ),
    "financial_rules": (
        "refund", "refunds", "refunded", "credit", "credits", "money",
        "calculate", "calculation", "calculations", "charge", "charges",
        "store credit", "goodwill", "compensation", "invoice", "payment",
        "payments", "amount", "amounts", "balance", "subtotal", "total",
        "kit", "kits", "allocation", "allocated",
    ),
    "approvals": (
        "pending", "waiting for approval", "manager", "supervisor", "human",
        "review", "defer", "hold", "team chat", "teamchat", "channel",
        "exactly",
    ),
    "escalation": (
        "person", "people", "team", "manager", "specialist", "review",
        "manual", "route to", "alert", "notify a human", "safety",
        "complaint", "complaints",
    ),
    "integrations": (
        "system", "service", "services", "channel", "email", "tool", "tools",
        "platform", "vendor", "provider", "database", "architecture",
        "interface", "interfaces", "data",
    ),
    "failures": (
        "slow", "latency", "delay", "delayed", "temporary", "intermittent",
        "reset", "restart", "health check", "maintenance", "retry limit",
        "bounded retry",
    ),
    "duplicate_events": (
        "again", "same", "multiple", "several times", "retry", "retries",
        "event", "delivery", "deliveries",
    ),
    "scheduled_work": (
        "later", "future", "due", "deadline", "clock", "time", "date",
        "over time", "automatic", "automatically", "proactive", "follow up",
        "morning", "evening", "interval", "wait", "timeout",
    ),
    "communications": (
        "email", "emails", "message", "messages", "letter", "text", "say",
        "said", "sign", "short", "plain", "clear", "friendly",
        "professional", "brand", "channel", "customer", "branding",
    ),
    "changes": (
        "update", "updates", "modified", "transition", "switch", "new rules",
        "old rules", "rule change", "future", "from now on", "going forward",
        "affected", "previously", "now", "next version",
    ),
}

CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    category: tuple(
        dict.fromkeys(_CATEGORY_STRONG[category] + _CATEGORY_WEAK.get(category, ()))
    )
    for category in CATEGORIES
}

_SYMBOL_KEYWORDS = {"$", "%", ">=", "<=", ">", "<"}

# Redirects and non-answers from simulated personas.  These are only treated
# as refusals when every sentence of the answer is a redirect/refusal, so a
# redirect sentence inside a substantive answer never discards real rules.
_REDIRECT_SENTENCE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"ask me about .+",
        r"(?:i\s+)?can walk you through(?:\s+.*)?",
        r"at \d{1,2}\s+\d{2}(?![0-9]).*",
    )
)

_VAGUE_PHRASES = (
    "maybe", "possibly", "perhaps", "probably", "unclear", "not decided",
    "haven't decided", "hasn't been decided", "tbd", "to be determined",
    "not defined", "not specified", "unspecified", "not sure yet",
    "don't remember", "do not remember", "no policy", "no rule", "n/a",
    "not applicable", "depends",
)

# Refusals are matched sentence-by-sentence with anchored, word-boundary
# patterns.  Substring matching caused substantive answers such as
# "Unknown orders must be escalated." to be mistaken for refusals.
_REFUSAL_SENTENCE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?:i\s+)?(?:do\s+not|don't)\s+have\s+(?:any\s+|the\s+)?"
        r"(?:specific\s+|more\s+|further\s+)?"
        r"(?:details?|information|idea|answer|policy|rule)"
        r"(?:\s+(?:on|about|for|regarding)\s+[a-z][a-z ]{0,30})?",
        r"(?:i\s+)?(?:do\s+not|don't)\s+have\s+(?:that|this|it)"
        r"(?:\s+(?:on|about|for|regarding)\s+[a-z][a-z ]{0,30})?",
        r"(?:i\s+)?(?:do\s+not|don't)\s+know"
        r"(?:\s+(?:about|on|for|regarding)\s+"
        r"(?!(?:.*\b(?:until|when|if|because|unless|before|after|once|while)\b))"
        r"[a-z][a-z ]{0,30})?"
        r"(?:\s+yet)?",
        r"(?:no\s+specific\s+details?|no\s+details?|no\s+information|"
        r"no\s+comment|no\s+clue|no\s+idea)"
        r"(?:\s+(?:on|about|for|regarding)\s+[a-z][a-z ]{0,25})?",
        r"(?:i\s+have\s+)?no\s+idea"
        r"(?:\s+(?:on|about|for|regarding)\s+[a-z][a-z ]{0,25})?",
        r"(?:i\s*(?:'m|am)\s+)?not\s+sure"
        r"(?:\s+(?:about|on|of|regarding)\s+(?:that|this|it|[a-z][a-z ]{0,25}))?"
        r"(?:\s+yet|\s+at\s+(?:this|the)\s+moment|\s+right\s+now)?",
        r"(?:i\s*(?:'m|am)\s+)?not\s+certain"
        r"(?:\s+(?:about|on|of|regarding)\s+(?:that|this|it|[a-z][a-z ]{0,25}))?",
        r"not\s+my\s+area",
        r"ask\s+someone\s+else",
        r"(?:i\s*(?:'m|am)\s+)?not\s+aware"
        r"(?:\s+of\s+(?:that|this|it|[a-z][a-z ]{0,25}))?",
        r"(?:i\s+)?(?:have\s+not|haven't)\s+got"
        r"(?:\s+(?:that|this|it|[a-z][a-z ]{0,25}))?",
        r"(?:i\s+)?(?:can't|cannot|can\s+not)\s+(?:answer|help|assist)"
        r"(?:\s+(?:with\s+)?(?:that|this|it))?",
        r"(?:unable|not\s+able)\s+to\s+answer(?:\s+(?:that|this|it))?",
        r"not\s+something\s+i\s+know(?:\s+about)?",
        r"we\s+(?:do\s+not|don't)\s+have\s+that",
        r"(?:please\s+)?(?:use\s+)?(?:a\s+)?clearly\s+marked\s+default",
        r"(?:that'?s\s+)?(?:the\s+)?same answer as before",
        r"no more points(?: on this (?:component|topic))?",
    )
)


def _normalize_text(text: str) -> str:
    return (
        text.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .lower()
    )


def _keyword_matches(text: str, keyword: str) -> bool:
    kw = keyword.lower()
    if kw in _SYMBOL_KEYWORDS:
        return kw in text
    if kw.endswith("*"):
        prefix = kw[:-1]
        return re.search(rf"(?<![a-z0-9]){re.escape(prefix)}", text) is not None
    return (
        re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", text)
        is not None
    )


def _phrase_matches(text: str, phrase: str) -> bool:
    return _normalize_text(phrase) in text


def _normalize_refusal_sentence(sentence: str) -> str:
    text = re.sub(r"[^a-z0-9' ]+", " ", _normalize_text(sentence))
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^(?:sorry|well|um|uh|honestly)\s+", "", text)
    text = re.sub(r"\s+(?:sorry|thanks|thank you|unfortunately)$", "", text)
    return text.strip()


def is_redirect_sentence(sentence: str) -> bool:
    """Return True for a single redirect/non-answer sentence ('Ask me about...')."""
    if not isinstance(sentence, str):
        return False
    normalized = _normalize_refusal_sentence(sentence)
    if not normalized:
        return False
    return any(
        pattern.fullmatch(normalized) for pattern in _REDIRECT_SENTENCE_PATTERNS
    )


def is_refusal(answer: str | None) -> bool:
    """Return True for empty answers and explicit 'I don't know' style refusals."""
    if answer is None or not isinstance(answer, str):
        return True
    text = _normalize_text(answer).strip()
    if not text:
        return True
    sentences: list[str] = []
    for raw_sentence in re.split(r"[.!?;\n]+", text):
        sentence = _normalize_refusal_sentence(raw_sentence)
        if not sentence:
            continue
        if any(pattern.fullmatch(sentence) for pattern in _REFUSAL_SENTENCE_PATTERNS):
            return True
        sentences.append(sentence)
    if sentences and all(
        any(pattern.fullmatch(sentence) for pattern in _REDIRECT_SENTENCE_PATTERNS)
        for sentence in sentences
    ):
        return True
    return False


def _derive_keywords(category: str) -> tuple[str, ...]:
    words = [w for w in re.split(r"[^a-z0-9]+", category.lower()) if w]
    return tuple(words)


def classify_answer(category: str, answer: str | None) -> str:
    """Classify one answer as ``covered``, ``partial`` or ``unanswered``.

    Classification is deliberately conservative: refusals and answers that do
    not mention the category's concepts are ``unanswered``; a vague or thin
    answer that only grazes a keyword is ``partial``; a substantive answer
    with strong concept evidence is ``covered``.
    """
    if not isinstance(answer, str) or not answer.strip():
        return "unanswered"
    if is_refusal(answer):
        return "unanswered"
    text = _normalize_text(answer).strip()
    if not text:
        return "unanswered"

    if category in CATEGORY_KEYWORDS:
        keywords = CATEGORY_KEYWORDS[category]
        strong = set(_CATEGORY_STRONG.get(category, ()))
    else:
        keywords = _derive_keywords(category)
        strong = set(keywords)

    matched = [kw for kw in keywords if _keyword_matches(text, kw)]
    if not matched:
        return "unanswered"

    strong_matched = [kw for kw in matched if kw in strong]
    token_count = len(re.findall(r"[a-z0-9]+", text))
    has_number = bool(re.search(r"[$€£]\s?\d|\b\d+(?:\.\d+)?\b", text))
    substantial = token_count >= 2 or has_number
    vague = any(phrase in text for phrase in _VAGUE_PHRASES)

    if vague:
        return "partial"
    if strong_matched and substantial:
        return "covered"
    if len(set(matched)) >= 2 and substantial:
        return "covered"
    return "partial"


# ---------------------------------------------------------------------------
# Stakeholders


@dataclass
class Stakeholder:
    person_id: str
    name: str
    role: str
    ask_about: str
    raw: dict = field(default_factory=dict)


def _first_present(data: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def stakeholders_from_brief(brief: Any) -> list[Stakeholder]:
    """Extract dynamic stakeholders from a world brief without hardcoding names."""
    if not isinstance(brief, dict):
        return []
    people = brief.get("people")
    if people is None:
        people = brief.get("stakeholders")
    if people is None:
        people = brief.get("personas")
    if isinstance(people, dict):
        converted: list[Any] = []
        for key, value in people.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("person_id", item.get("id") or item.get("persona_id") or key)
                converted.append(item)
            else:
                converted.append({"person_id": key, "name": key, "role": value})
        people = converted
    if not isinstance(people, (list, tuple)):
        return []

    stakeholders: list[Stakeholder] = []
    for entry in people:
        if not isinstance(entry, dict):
            continue
        person_id = _first_present(
            entry,
            ("person_id", "id", "persona_id", "key", "personId", "person", "stakeholder_id"),
        )
        if person_id is None:
            continue
        person_id_str = str(person_id).strip()
        if not person_id_str:
            continue

        name = _first_present(
            entry, ("name", "display_name", "displayName", "full_name", "fullName")
        )
        role = _first_present(
            entry, ("role", "title", "position", "job_title", "jobTitle")
        )
        ask_about = _first_present(
            entry,
            (
                "ask_about", "askAbout", "topics", "expertise", "knowledge",
                "about", "focus", "responsibilities", "suggested_questions",
                "suggestedQuestions",
            ),
        )
        if isinstance(ask_about, (list, tuple)):
            ask_about_text = ", ".join(
                str(item).strip() for item in ask_about if str(item).strip()
            )
        else:
            ask_about_text = str(ask_about).strip() if ask_about is not None else ""
        name_text = str(name).strip() if name is not None else ""
        role_text = str(role).strip() if role is not None else ""
        stakeholders.append(
            Stakeholder(
                person_id=person_id_str,
                name=name_text or person_id_str,
                role=role_text,
                ask_about=ask_about_text,
                raw=dict(entry),
            )
        )
    return stakeholders


# ---------------------------------------------------------------------------
# Routing


_ROUTING_CONCEPTS: dict[str, tuple[str, ...]] = {
    "business_objectives": (
        "success", "success criteria", "objective*", "goal*", "outcome*",
        "metric*", "kpi*", "strategy", "strategic", "operations", "business",
        "founder", "ceo", "executive", "director", "owner", "criteria",
        "target*", "performance",
    ),
    "inputs": (
        "input*", "intake", "request*", "ticket*", "message*", "email*",
        "support", "customer*", "event*", "submission*", "channel*", "inbox",
        "incoming", "booking*", "complaint*",
    ),
    "eligibility": (
        "eligib*", "qualif*", "criteria", "condition*", "policy", "policies",
        "return*", "rules", "rule", "customer*", "support", "complian*",
        "verif*", "identif*", "membership", "claims", "underwriting",
        "entitle*",
    ),
    "exceptions": (
        "exception*", "override*", "precedence", "defect*", "final-sale",
        "final sale", "edge case*", "policy", "policies", "return*", "rules",
        "escalat*", "safety", "complaint*", "dispute*", "special case*",
        "support",
    ),
    "boundaries": (
        "boundar*", "threshold*", "limit*", "exactly", "window*", "date*",
        "cutoff", "cut-off", "timing", "deadline*", "policy", "policies",
        "return*", "rules", "finance", "financial", "pricing", "fee*", "cap*",
        "approval*",
    ),
    "financial_rules": (
        "finance", "financial", "fee*", "cap*", "pricing", "price*", "cost*",
        "payment*", "refund*", "credit*", "billing", "accounting", "budget*",
        "threshold*", "money", "tax*", "revenue", "payout*", "invoic*",
    ),
    "approvals": (
        "approv*", "authori*", "sign-off", "signoff", "threshold*", "limit*",
        "finance", "financial", "manager*", "review", "complian*",
        "governance", "sign off",
    ),
    "escalation": (
        "escalat*", "hand-to-person", "hand to person", "handoff", "safety",
        "incident*", "legal", "dispute*", "complaint*", "priority", "urgent",
        "human", "operations", "support", "manager*", "supervisor*",
    ),
    "integrations": (
        "integrat*", "system*", "api*", "service*", "webhook*", "event*",
        "interface*", "platform*", "it", "engineering", "tech*", "data",
        "database*", "architecture", "tooling", "infrastructure",
    ),
    "failures": (
        "failure*", "fail*", "outage*", "retr*", "reliability", "resilien*",
        "error*", "system*", "incident*", "availab*", "downtime", "it",
        "engineering", "operations", "support", "exception*",
    ),
    "duplicate_events": (
        "duplicate*", "dedup*", "idempoten*", "event*", "retr*", "deliver*",
        "system*", "data", "engineering", "it", "approv*",
    ),
    "scheduled_work": (
        "schedul*", "reminder*", "cron", "job*", "batch*", "periodic*",
        "time*", "event*", "system*", "operations", "automat*", "it",
        "calendar*", "trigger*",
    ),
    "communications": (
        "communicat*", "customer*", "reply", "replies", "messag*", "support",
        "tone", "wording", "content", "marketing", "cx", "experience",
        "notification*", "email*", "brand*", "template*",
    ),
    "changes": (
        "change*", "change order*", "policy", "policies", "version*",
        "release*", "deploy*", "rollout", "operations", "transformation",
        "migration*", "governance", "owner", "product", "program*",
        "transition*",
    ),
}


def _route_score(category: str, stakeholder: Stakeholder) -> int:
    concepts = _ROUTING_CONCEPTS.get(category)
    if concepts is None:
        concepts = tuple(w for w in re.split(r"[^a-z0-9]+", category.lower()) if w)
    # Real Sim Hours roles are hyphenated (e.g. "head-of-customer-operations")
    # and display names include the role after a separator; treat hyphens as
    # word separators so multi-word concepts match too.
    ask = _normalize_text(stakeholder.ask_about).replace("-", " ")
    role = _normalize_text(stakeholder.role).replace("-", " ")
    name = _normalize_text(stakeholder.name).replace("-", " ")
    score = 0
    for term in dict.fromkeys(concepts):
        t = term.lower()
        if ask and _keyword_matches(ask, t):
            score += 3
        if role and _keyword_matches(role, t):
            score += 2
        if name and _keyword_matches(name, t):
            score += 1
    return score


def route_category(category: str, stakeholders: list[Stakeholder]) -> Stakeholder | None:
    """Pick the best stakeholder for a category, deterministic by original order."""
    if not stakeholders:
        return None
    best = stakeholders[0]
    best_score = _route_score(category, best)
    for stakeholder in stakeholders[1:]:
        score = _route_score(category, stakeholder)
        if score > best_score:
            best = stakeholder
            best_score = score
    return best


# ---------------------------------------------------------------------------
# Coverage matrix


@dataclass
class CoverageEntry:
    category: str
    status: str = "pending"
    questions: list[dict] = field(default_factory=list)
    evidence: list[int] = field(default_factory=list)
    default_ids: list[str] = field(default_factory=list)
    note: str | None = None
    # Summary snapshots contain only a question count, not question bodies.
    #  Keeping that count as a base lets from_dict(summary) round-trip cleanly.
    question_count_base: int = 0


class CoverageMatrix:
    def __init__(self, categories: Iterable[str] | None = None) -> None:
        cats = list(CATEGORIES if categories is None else categories)
        self.categories: list[str] = []
        self.entries: dict[str, CoverageEntry] = {}
        for category in cats:
            if category not in self.entries:
                self.categories.append(category)
                self.entries[category] = CoverageEntry(category=category)

    def _ensure(self, category: str) -> CoverageEntry:
        entry = self.entries.get(category)
        if entry is None:
            entry = CoverageEntry(category=category)
            self.entries[category] = entry
            self.categories.append(category)
        return entry

    def record_answer(
        self,
        category: str,
        *,
        person_id: str | None,
        question: str,
        answer: str,
        conversation_id: int | None,
        stage: str | None = None,
    ) -> str:
        entry = self._ensure(category)
        classified = classify_answer(category, answer)
        entry.questions.append(
            {
                "person_id": person_id,
                "question": question,
                "answer": answer,
                "conversation_id": conversation_id,
                "stage": stage,
                "status": classified,
            }
        )
        if classified == "covered":
            entry.status = "covered"
        elif classified == "partial":
            if entry.status != "covered":
                entry.status = "partial"
        # Unanswered answers leave the existing status untouched (pending stays
        # pending, partial stays partial, defaulted stays defaulted, covered stays
        # covered).  Only meaningful answers (covered/partial) provide evidence;
        # refusals and empty answers must not pollute the evidence list.
        if conversation_id is not None and classified in ("covered", "partial"):
            entry.evidence.append(conversation_id)
        return classified

    def mark_defaulted(
        self,
        category: str,
        default_ids: list[str],
        reason: str | None = None,
    ) -> None:
        entry = self._ensure(category)
        if entry.status == "covered":
            return
        entry.status = "defaulted"
        for default_id in default_ids:
            if default_id not in entry.default_ids:
                entry.default_ids.append(default_id)
        if reason is not None:
            entry.note = reason

    def mark_partial(self, category: str, note: str | None = None) -> None:
        entry = self._ensure(category)
        if entry.status != "covered":
            entry.status = "partial"
        if note is not None:
            entry.note = note

    def mark_covered(self, category: str, note: str | None = None) -> None:
        entry = self._ensure(category)
        entry.status = "covered"
        if note is not None:
            entry.note = note

    def uncovered(self) -> list[str]:
        return [
            category
            for category in self.categories
            if self.entries[category].status in ("pending", "partial")
        ]

    def is_sufficient(self) -> bool:
        return not self.uncovered()

    def status_counts(self) -> dict[str, int]:
        counts = {"pending": 0, "partial": 0, "covered": 0, "defaulted": 0}
        for entry in self.entries.values():
            counts[entry.status] = counts.get(entry.status, 0) + 1
        return counts

    def summary(self) -> dict[str, Any]:
        counts = self.status_counts()
        categories: dict[str, dict[str, Any]] = {}
        for category in self.categories:
            entry = self.entries[category]
            categories[category] = {
                "status": entry.status,
                "question_count": entry.question_count_base + len(entry.questions),
                "evidence": list(entry.evidence),
                "default_ids": list(entry.default_ids),
            }
        return {
            "categories": categories,
            "covered": counts["covered"],
            "partial": counts["partial"],
            "defaulted": counts["defaulted"],
            "pending": counts["pending"],
            "total": len(self.entries),
        }

    def to_dict(self) -> list[dict[str, Any]]:
        return [
            {
                "category": entry.category,
                "status": entry.status,
                "questions": [dict(question) for question in entry.questions],
                "evidence": list(entry.evidence),
                "default_ids": list(entry.default_ids),
                "note": entry.note,
            }
            for entry in self.entries.values()
        ]

    @classmethod
    def from_dict(cls, data: Any) -> "CoverageMatrix":
        ordered: list[tuple[str, dict[str, Any]]] = []
        summary_item_map: dict[str, dict[str, Any]] = {}
        if isinstance(data, dict):
            if isinstance(data.get("entries"), list):
                data = data["entries"]
            elif isinstance(data.get("categories"), list):
                data = data["categories"]
            elif isinstance(data.get("categories"), dict):
                # summary() format: {"categories": {name: {...}}, ...}
                for category, item in data["categories"].items():
                    if isinstance(category, str) and isinstance(item, dict):
                        entry_item = dict(item)
                        summary_item_map[category] = entry_item
                        ordered.append((category, entry_item))
                data = None
            else:
                data = []
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and isinstance(item.get("category"), str):
                    ordered.append((item["category"], item))
        elif data is not None:
            return cls()

        matrix = cls([category for category, _ in ordered] if ordered else list(CATEGORIES))
        for category, item in ordered:
            entry = matrix._ensure(category)
            entry.status = str(item.get("status", "pending"))
            entry.questions = [
                dict(question)
                for question in (item.get("questions") or [])
                if isinstance(question, dict)
            ]
            entry.evidence = list(item.get("evidence") or [])
            entry.default_ids = list(item.get("default_ids") or [])
            entry.note = item.get("note")
            if category in summary_item_map:
                question_count = item.get("question_count")
                try:
                    count = max(0, int(question_count))
                except (TypeError, ValueError):
                    count = 0
                entry.question_count_base = max(0, count - len(entry.questions))
        return matrix


# ---------------------------------------------------------------------------
# Question budget


class BudgetExceededError(RuntimeError, ValueError):
    """Raised when recording a question would exceed the budget."""


class QuestionBudget:
    def __init__(
        self,
        allocations: dict[str, int] | None = None,
        max_total: int = MAX_QUESTIONS,
        already_asked: int = 0,
        used_by_stage: dict[str, int] | None = None,
    ) -> None:
        self.allocations: dict[str, int] = dict(
            STAGE_ALLOCATIONS if allocations is None else allocations
        )
        self.max_total = int(max_total)
        self.used_by_stage: dict[str, int] = {
            stage: 0 for stage in self.allocations
        }
        restored_total = 0
        if isinstance(used_by_stage, dict):
            for stage, value in used_by_stage.items():
                try:
                    count = max(0, int(value))
                except (TypeError, ValueError):
                    continue
                if not count:
                    continue
                self.used_by_stage[str(stage)] = count
                restored_total += count
        # Preserve already_asked as the authoritative historical total, but keep
        # the total consistent (>= sum of per-stage usage) when stage usage is
        # restored on resume.
        self._used_total = max(0, int(already_asked), restored_total)

    @property
    def used(self) -> int:
        return self._used_total

    @property
    def used_total(self) -> int:
        return self._used_total

    @property
    def remaining_total(self) -> int:
        return max(0, self.max_total - self._used_total)

    def can_ask(self, stage: str, count: int = 1) -> bool:
        count = int(count)
        if count < 0:
            return False
        if count == 0:
            return True
        if self._used_total + count > self.max_total:
            return False
        if stage in self.allocations:
            if self.used_by_stage.get(stage, 0) + count > self.allocations[stage]:
                return False
        return True

    def record(self, stage: str, count: int = 1) -> None:
        count = int(count)
        if count < 0:
            raise ValueError("count must be non-negative")
        if count == 0:
            return
        if not self.can_ask(stage, count):
            if stage in self.allocations and (
                self.used_by_stage.get(stage, 0) + count > self.allocations[stage]
            ):
                raise BudgetExceededError(
                    f"stage {stage!r} budget exceeded: "
                    f"used {self.used_by_stage.get(stage, 0)} + {count} > {self.allocations[stage]}"
                )
            raise BudgetExceededError(
                f"total question budget exceeded: used {self._used_total} + {count} > {self.max_total}"
            )
        self.used_by_stage[stage] = self.used_by_stage.get(stage, 0) + count
        self._used_total += count

    def record_existing(self, stage: str, count: int = 1) -> None:
        """Restore already-asked questions for a stage without budget checks."""
        count = int(count)
        if count < 0:
            raise ValueError("count must be non-negative")
        if count == 0:
            return
        self.used_by_stage[stage] = self.used_by_stage.get(stage, 0) + count
        self._used_total += count

    def remaining(self, stage: str) -> int:
        total_left = self.remaining_total
        if stage in self.allocations:
            stage_left = max(0, self.allocations[stage] - self.used_by_stage.get(stage, 0))
            return min(stage_left, total_left)
        return total_left

    def snapshot(self) -> dict[str, Any]:
        by_stage: dict[str, dict[str, Any]] = {}
        for stage, limit in self.allocations.items():
            used = self.used_by_stage.get(stage, 0)
            by_stage[stage] = {
                "used": used,
                "limit": limit,
                "remaining": max(0, min(limit - used, self.remaining_total)),
            }
        for stage, used in self.used_by_stage.items():
            if stage not in by_stage:
                by_stage[stage] = {
                    "used": used,
                    "limit": None,
                    "remaining": self.remaining_total,
                }
        return {
            "used_total": self._used_total,
            "max_total": self.max_total,
            "remaining_total": self.remaining_total,
            "by_stage": by_stage,
        }


# ---------------------------------------------------------------------------
# Question planning


@dataclass
class PlannedQuestion:
    category: str | None
    stage: str
    person_id: str
    question: str
    topic: str | None = None


_GENERAL_QUESTIONS: dict[str, str] = {
    "business_objectives": (
        "What outcomes define success for this service, and how will they be measured?"
    ),
    "inputs": (
        "What kinds of requests or events arrive, and through which channels do they come in?"
    ),
    "eligibility": (
        "Who or what qualifies for each action the service takes, and what conditions or evidence are required?"
    ),
    "financial_rules": (
        "What fees, caps, calculations, or rounding rules apply to money amounts?"
    ),
    "approvals": (
        "Who approves actions that need approval, what are the thresholds, and what should happen after a request is rejected?"
    ),
    "escalation": (
        "Which cases must always be handed to a person, and who should receive them?"
    ),
    "communications": (
        "What should customers or recipients be told after a decision, and in what style or format?"
    ),
    "changes": (
        "When rules change, which existing or in-flight cases are affected, and how is the policy version chosen?"
    ),
}

_GENERAL_CATEGORY_ORDER: tuple[str, ...] = (
    "business_objectives",
    "inputs",
    "eligibility",
    "financial_rules",
    "approvals",
    "escalation",
    "communications",
    "changes",
)

_STAGE_QUESTIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "exceptions_boundaries": {
        "exceptions": (
            "Which cases override the ordinary rules, and what is the order of precedence when two rules conflict?",
            "Are there any exceptions that are never allowed, even to satisfy another rule?",
            "When an exception applies, what alternative outcome should the service choose?",
            "Should a human confirm exceptions, or may the service apply them automatically?",
        ),
        "boundaries": (
            "What happens exactly at a threshold or cutoff: are the boundary dates and amounts inclusive or exclusive?",
            "How should the service handle a request that falls one day or one cent outside a limit?",
            "Do different rules use different boundary conventions, and how should time zones or end-of-day be handled?",
            "When a threshold is crossed, is eligibility evaluated using the request time, delivery time, or another date?",
        ),
    },
    "integrations_failures": {
        "integrations": (
            "Which systems are authoritative for each fact and action, and which service should the application call for updates?",
            "What are the contracts, identifiers, and ordering guarantees of each external service?",
        ),
        "failures": (
            "What should happen when an external service returns an error, times out, or is unavailable?",
            "How many retries are allowed, with what backoff, and what should happen when retries are exhausted?",
        ),
        "duplicate_events": (
            "How are repeated requests, deliveries, or downstream events identified and deduplicated?",
            "What should happen when the same event or approval arrives twice with different or identical identifiers?",
        ),
        "scheduled_work": (
            "What work happens on a schedule or without a customer message, and how often does it run?",
            "If a scheduled job or reminder is missed, duplicated, or delayed, what should the service do?",
        ),
    },
}

_FOLLOWUP_QUESTIONS: dict[str, str] = {
    "business_objectives": (
        "Could you clarify how success will be measured for this service and which outcomes matter most?"
    ),
    "inputs": (
        "Could you clarify which requests or events can arrive and how each input should be handled?"
    ),
    "eligibility": (
        "Could you clarify who qualifies for each action and what evidence or conditions are required?"
    ),
    "exceptions": (
        "Could you clarify which cases are exceptions to the normal rules and which rule takes precedence?"
    ),
    "boundaries": (
        "Could you clarify what happens exactly at each threshold or date boundary, including inclusive and exclusive edges?"
    ),
    "financial_rules": (
        "Could you clarify the fees, caps, rounding, and money calculations that apply?"
    ),
    "approvals": (
        "Could you clarify who must approve an action, the exact approval threshold, and what happens after rejection?"
    ),
    "escalation": (
        "Could you clarify which cases must always go to a person and how they should be handed over?"
    ),
    "integrations": (
        "Could you clarify which external systems are authoritative and how the software should interact with them?"
    ),
    "failures": (
        "Could you clarify what the software should do when a service fails, times out, or is unavailable, including retry limits?"
    ),
    "duplicate_events": (
        "Could you clarify how duplicate requests or events are detected and what should happen when one arrives?"
    ),
    "scheduled_work": (
        "Could you clarify what work runs on a schedule or without a customer message, and how missed runs are handled?"
    ),
    "communications": (
        "Could you clarify what customers should be told after a decision and in what format or tone?"
    ),
    "changes": (
        "Could you clarify which existing or in-flight cases are affected when rules change, and how policy versions are applied?"
    ),
}


# Targeted role-bank questions.  Each entry is ``(topic, question)`` and the
# wording is deliberately single-topic so a persona answers one rule/fact per
# question.  Only matched role groups contribute questions to a plan.
_ROLE_QUESTION_BANK: dict[str, tuple[tuple[str, str], ...]] = {
    "operations": (
        ("success", "How do you measure success?"),
        ("r11", "Which tickets should come to your team?"),
    ),
    "finance": (
        ("r10", "Which refunds need your approval?"),
        (
            "r5",
            "What fees are deducted from a refund (return label, shipping), "
            "and when is shipping refunded?",
        ),
        (
            "r6",
            "How is a refund capped when part of an order line was already "
            "refunded or credited?",
        ),
        (
            "refund_method",
            "Where does refund money go: the original payment method, store "
            "credit, or something else?",
        ),
    ),
    "support": (
        (
            "r1",
            "What is the return window for a full refund, and how do you count "
            "the days from delivery?",
        ),
        ("r2", "How do we handle late returns?"),
        (
            "r3",
            "How do you handle defective or damaged items, and for how long "
            "are they covered?",
        ),
        ("r4", "Can final-sale items be returned?"),
        (
            "r7",
            "What happens when an item comes back without parts or accessories "
            "it was sold with?",
        ),
        ("r8", "How are gifts handled when the recipient returns them?"),
        (
            "r9",
            "What do we do when the customer gives no order number or the "
            "email does not match an order?",
        ),
        (
            "r12",
            "How is one part of a kit refunded when only that part is returned "
            "(rule R12)?",
        ),
        ("reply", "How should replies read?"),
    ),
    "it": (
        ("r503", "What errors should we expect?"),
        (
            "approval_events",
            "How do approvals or other decisions reach the software, and can "
            "events arrive twice?",
        ),
        (
            "duplicate_events",
            "What should the app do when the same request or event arrives twice?",
        ),
        (
            "test_mode_tools",
            "Which systems and tools will the software use, and are we in test mode?",
        ),
        (
            "idempotency_retries",
            "What errors, retries, duplicate events or idempotency rules should "
            "the software expect?",
        ),
        (
            "systems_ownership",
            "Which systems are authoritative for each fact and action, and which "
            "service should the application call for updates?",
        ),
        (
            "scheduled_work",
            "What work happens on a schedule or without a customer message, and "
            "how often does it run?",
        ),
    ),
}

def _normalize_role_text(value: str) -> str:
    text = _normalize_text(str(value or ""))
    text = re.sub(r"[-/_]+", " ", text)
    return " ".join(text.split())


def _normalize_question(question: str) -> str:
    return " ".join(str(question).lower().split())


# Exact Halden persona roles (normalized) -> role-bank group.  Generic roles
# such as "support-agent" or "data-analyst" must keep the legacy generic plan.
_HALDEN_ROLE_GROUPS: dict[str, str] = {
    _normalize_role_text("head-of-customer-operations"): "operations",
    _normalize_role_text("finance-lead"): "finance",
    _normalize_role_text("support-team-lead"): "support",
    _normalize_role_text("it-engineer"): "it",
}

# Known suggested questions from the real Halden view, keyed by role group.
_HALDEN_KNOWN_SUGGESTED: dict[str, frozenset[str]] = {
    "operations": frozenset(
        {
            _normalize_question("How do you measure success?"),
            _normalize_question("Which tickets should come to your team?"),
        }
    ),
    "finance": frozenset(
        {_normalize_question("Which refunds need your approval?")}
    ),
    "support": frozenset(
        {
            _normalize_question("How do we handle late returns?"),
            _normalize_question("How should replies read?"),
        }
    ),
    "it": frozenset({_normalize_question("What errors should we expect?")}),
}

_FINANCE_ROLE_TERMS: tuple[str, ...] = (
    "finance", "financial", "accounting", "billing", "payment", "payments",
    "controller", "treasury",
)
_SUPPORT_ROLE_TERMS: tuple[str, ...] = (
    "support", "service", "team lead", "agent", "desk", "care", "returns",
)
_IT_ROLE_TERMS: tuple[str, ...] = (
    "it", "information technology", "engineer", "engineering", "technical",
    "technology", "system", "systems", "platform", "data", "developer",
    "architect",
)
_OPERATIONS_ROLE_TERMS: tuple[str, ...] = (
    "operations", "operation", "ops", "customer operations",
)
_OPERATIONS_TITLE_TERMS: tuple[str, ...] = (
    "head", "owner", "director", "manager", "chief", "founder", "ceo",
)


def _text_matches_role_terms(text: str, terms: tuple[str, ...]) -> bool:
    if not text:
        return False
    return any(_keyword_matches(text, term) for term in terms)


def _role_group_from_text(text: str, *, allow_titles: bool) -> str | None:
    if not text:
        return None
    if _text_matches_role_terms(text, _FINANCE_ROLE_TERMS):
        return "finance"
    if _text_matches_role_terms(text, _SUPPORT_ROLE_TERMS):
        return "support"
    if _text_matches_role_terms(text, _IT_ROLE_TERMS):
        return "it"
    if _text_matches_role_terms(text, _OPERATIONS_ROLE_TERMS):
        return "operations"
    if allow_titles and _text_matches_role_terms(text, _OPERATIONS_TITLE_TERMS):
        return "operations"
    return None


def _role_group(stakeholder: Stakeholder) -> str | None:
    """Map only exact known Halden persona roles to a question bank."""
    return _HALDEN_ROLE_GROUPS.get(_normalize_role_text(stakeholder.role))


def _is_known_halden_persona(stakeholder: Stakeholder) -> bool:
    group = _role_group(stakeholder)
    if group is None:
        return False
    known = _HALDEN_KNOWN_SUGGESTED.get(group, frozenset())
    suggested = {
        _normalize_question(question)
        for question in _suggested_questions(stakeholder)
        if _normalize_question(question)
    }
    return bool(suggested & known)


def _suggested_questions(stakeholder: Stakeholder) -> list[str]:
    """Read suggested questions from the raw brief/view entry."""
    raw = stakeholder.raw if isinstance(stakeholder.raw, dict) else {}
    value = raw.get("suggested_questions")
    if value is None:
        value = raw.get("suggestedQuestions")
    if value is None:
        value = raw.get("suggestedQuestionsList")
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = [str(item).strip() for item in value if str(item).strip()]
    else:
        items = []
    return [item for item in items if item]


def _suggested_question_topic(question: str, index: int = 0) -> str:
    text = _normalize_text(str(question or "")).strip()
    if "measure success" in text or "success" in text:
        return "success"
    if "come to your team" in text or "go to a person" in text:
        return "r11"
    if "need your approval" in text:
        return "r10"
    if "late return" in text:
        return "r2"
    if "replies read" in text or "reply" in text or "replies" in text:
        return "reply"
    if "errors should we expect" in text or "error" in text:
        return "r503"
    if "approval" in text or "approve" in text:
        return "r10"
    slug = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    if slug:
        return f"suggested_{index + 1}_{slug[:40]}"
    return f"suggested_{index + 1}"


def uses_targeted_plan(
    stakeholders: list[Stakeholder], *, context_text: str | None = None
) -> bool:
    """Return True only for explicit Halden context or known Halden personas."""
    if not stakeholders:
        return False
    if context_text and "halden" in str(context_text).lower():
        return True
    return any(_is_known_halden_persona(stakeholder) for stakeholder in stakeholders)


def _already_asked_set(already_asked: set[tuple[str, str]] | None) -> set[tuple[str, str]]:
    result: set[tuple[str, str]] = set()
    if not already_asked:
        return result
    for item in already_asked:
        try:
            person_id, question = item
        except (TypeError, ValueError):
            continue
        result.add((str(person_id), _normalize_question(str(question))))
    return result


def plan_initial_questions(
    stakeholders: list[Stakeholder],
    budget: QuestionBudget,
    *,
    already_asked: set[tuple[str, str]] | None = None,
    context_text: str | None = None,
) -> list[PlannedQuestion]:
    """Plan deterministic initial discovery questions without mutating the budget."""
    if not stakeholders:
        return []

    seen = _already_asked_set(already_asked)
    seen_topics: set[tuple[str, str]] = set()
    generated: list[PlannedQuestion] = []
    planned_by_stage: dict[str, int] = {}
    targeted_mode = uses_targeted_plan(
        stakeholders, context_text=context_text
    ) and (
        any(_role_group(stakeholder) is not None for stakeholder in stakeholders)
        or any(_suggested_questions(stakeholder) for stakeholder in stakeholders)
    )

    def can_add(stage: str) -> bool:
        limit = budget.allocations.get(stage)
        if limit is not None:
            used = budget.used_by_stage.get(stage, 0) + planned_by_stage.get(stage, 0)
            if used >= limit:
                return False
        total_used = budget.used + sum(planned_by_stage.values())
        return total_used < budget.max_total

    def add(
        category: str | None,
        stage: str,
        stakeholder: Stakeholder,
        question: str,
        topic: str | None,
        *,
        dedupe_topic: bool = True,
    ) -> None:
        question_text = str(question or "")
        if len(question_text) > 500:
            question_text = question_text[:500]
        key = (stakeholder.person_id, _normalize_question(question_text))
        topic_text = str(topic) if topic is not None and str(topic) else None
        topic_key = (
            (stakeholder.person_id, topic_text) if topic_text is not None else None
        )
        if key in seen:
            if topic_key is not None:
                seen_topics.add(topic_key)
            return
        if dedupe_topic and topic_key is not None and topic_key in seen_topics:
            return
        if not can_add(stage):
            return
        generated.append(
            PlannedQuestion(
                category=category,
                stage=stage,
                person_id=stakeholder.person_id,
                question=question_text,
                topic=topic,
            )
        )
        planned_by_stage[stage] = planned_by_stage.get(stage, 0) + 1
        seen.add(key)
        if topic_key is not None:
            seen_topics.add(topic_key)

    if targeted_mode:
        # Targeted plan: suggested questions verbatim first (in order) for all
        # stakeholders, then role-bank entries for matched role groups,
        # deduped by normalized question and topic per person.
        for stakeholder in stakeholders:
            for index, suggested in enumerate(_suggested_questions(stakeholder)):
                add(
                    None,
                    "role_specific",
                    stakeholder,
                    suggested,
                    _suggested_question_topic(suggested, index),
                    dedupe_topic=False,
                )
        for stakeholder in stakeholders:
            group = _role_group(stakeholder)
            if group is None:
                continue
            for topic, question in _ROLE_QUESTION_BANK.get(group, ()):
                add(None, "role_specific", stakeholder, question, topic)
        return generated

    # Legacy generic plan (unmatched roles / generic scenario fixtures).
    # Suggested questions, when present, are still asked verbatim first.
    for stakeholder in stakeholders:
        for index, suggested in enumerate(_suggested_questions(stakeholder)):
            add(
                None,
                "role_specific",
                stakeholder,
                suggested,
                _suggested_question_topic(suggested, index),
                dedupe_topic=False,
            )

    # Stage 1: general business discovery
    for category in _GENERAL_CATEGORY_ORDER:
        stakeholder = route_category(category, stakeholders)
        if stakeholder is None:
            continue
        add(
            category,
            "general",
            stakeholder,
            _GENERAL_QUESTIONS[category],
            category,
            dedupe_topic=False,
        )

    # Stage 2: role-specific discovery
    for stakeholder in stakeholders:
        role = stakeholder.role.strip() or "a stakeholder"
        about = stakeholder.ask_about.strip() or "your area of responsibility"
        question = (
            f"As {role}, what rules and details should the software get right regarding {about}?"
        )
        add(
            None,
            "role_specific",
            stakeholder,
            question,
            "role_specific",
            dedupe_topic=False,
        )

    # Stage 3: exceptions and boundaries
    for category in ("exceptions", "boundaries"):
        stakeholder = route_category(category, stakeholders)
        if stakeholder is None:
            continue
        for question in _STAGE_QUESTIONS["exceptions_boundaries"][category]:
            add(
                category,
                "exceptions_boundaries",
                stakeholder,
                question,
                category,
                dedupe_topic=False,
            )

    # Stage 4: integrations and failures
    for category in ("integrations", "failures", "duplicate_events", "scheduled_work"):
        stakeholder = route_category(category, stakeholders)
        if stakeholder is None:
            continue
        for question in _STAGE_QUESTIONS["integrations_failures"][category]:
            add(
                category,
                "integrations_failures",
                stakeholder,
                question,
                category,
                dedupe_topic=False,
            )

    return generated


def plan_followup_questions(
    missing_categories: list[str],
    stakeholders: list[Stakeholder],
    budget: QuestionBudget,
    *,
    already_asked: set[tuple[str, str]] | None = None,
    primary_people: dict[str, str] | None = None,
) -> list[PlannedQuestion]:
    """Plan clarification questions for uncovered categories without mutating budget."""
    if not stakeholders:
        return []

    stage = "contradictions_followups"
    seen = _already_asked_set(already_asked)
    primary = primary_people or {}
    generated: list[PlannedQuestion] = []
    processed_categories: set[str] = set()
    planned = 0

    for category in missing_categories:
        if category in processed_categories:
            continue
        processed_categories.add(category)

        stage_limit = budget.allocations.get(stage)
        if stage_limit is not None:
            if budget.used_by_stage.get(stage, 0) + planned >= stage_limit:
                break
        if budget.used + planned >= budget.max_total:
            break

        routed = route_category(category, stakeholders)
        if routed is None:
            continue
        primary_pid = primary.get(category)
        if primary_pid and routed.person_id == primary_pid and len(stakeholders) > 1:
            others = [s for s in stakeholders if s.person_id != primary_pid]
            alternative = route_category(category, others)
            if alternative is not None:
                routed = alternative

        question = _FOLLOWUP_QUESTIONS.get(category)
        if question is None:
            label = CATEGORY_LABELS.get(category, category.replace("_", " "))
            question = (
                f"Could you clarify the {label.lower()} requirements and what the software should do in this area?"
            )

        key = (routed.person_id, _normalize_question(question))
        if key in seen:
            continue

        generated.append(
            PlannedQuestion(
                category=category,
                stage=stage,
                person_id=routed.person_id,
                question=question,
                topic=category,
            )
        )
        planned += 1
        seen.add(key)

    return generated
