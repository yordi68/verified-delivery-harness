from __future__ import annotations

import json

import pytest

from harness.discovery.coverage import (
    _extract_topics,
    _topic_category,
    _topic_question,
    CATEGORIES,
    CATEGORY_KEYWORDS,
    CATEGORY_LABELS,
    MAX_QUESTIONS,
    STAGE_ALLOCATIONS,
    CoverageEntry,
    CoverageMatrix,
    PlannedQuestion,
    QuestionBudget,
    Stakeholder,
    classify_answer,
    is_refusal,
    plan_followup_questions,
    plan_initial_questions,
    route_category,
    stakeholders_from_brief,
    uses_targeted_plan,
)
from harness.discovery.requirements import (
    classify_rule_category,
    default_for_category,
    default_for_topic,
    extract_delivery_types,
    extract_objectives,
    extract_rule_candidates,
    extract_success_metrics,
    general_defaults,
    merge_rule_lists,
    name_rule,
    plan_change_questions,
    resolve_followup,
    split_sentences,
    structured_facts,
)


# ---------------------------------------------------------------------------
# Fixtures: synthetic stakeholders (never rely on a particular client's names)


def _stakeholders() -> list[Stakeholder]:
    return [
        Stakeholder(
            "ops", "Maya Lin", "head of customer operations",
            "success criteria, escalation, hand-to-person rules",
        ),
        Stakeholder(
            "fin", "Dev Patel", "finance lead",
            "approval thresholds, fees, caps",
        ),
        Stakeholder(
            "sup", "Nora Bell", "support team lead",
            "return rules, reply style, customer communication",
        ),
        Stakeholder(
            "eng", "Owen Park", "IT",
            "systems, failures, retries, events",
        ),
    ]


def _generic_stakeholders() -> list[Stakeholder]:
    """Roles/topics that match no targeted role bank (legacy generic plan)."""
    return [
        Stakeholder("gen1", "Alpha", "coordinator", "general topics"),
        Stakeholder("gen2", "Beta", "analyst", "general topics"),
        Stakeholder("gen3", "Gamma", "assistant", "general topics"),
        Stakeholder("gen4", "Delta", "specialist", "general topics"),
    ]


# ---------------------------------------------------------------------------
# Coverage constants / stakeholders


def test_categories_constants_and_keywords():
    assert len(CATEGORIES) == 14
    assert CATEGORIES[:3] == ("business_objectives", "inputs", "eligibility")
    assert set(CATEGORIES) == set(CATEGORY_LABELS)
    assert set(CATEGORIES) == set(CATEGORY_KEYWORDS)
    assert STAGE_ALLOCATIONS == {
        "general": 8,
        "role_specific": 24,
        "exceptions_boundaries": 12,
        "integrations_failures": 8,
        "contradictions_followups": 6,
        "reserve": 2,
    }
    assert MAX_QUESTIONS == 60
    assert sum(STAGE_ALLOCATIONS.values()) == MAX_QUESTIONS
    all_keywords = {kw for values in CATEGORY_KEYWORDS.values() for kw in values}
    for token in (
        "refund", "credit", "label fee", "$8", "$250", "#refund-approvals",
        "503", "retry", "idempotency", "approval.decided", "final-sale",
        "defect", "gift", "kit", "scheduled", "approval", "threshold", "outage",
    ):
        assert token in all_keywords


def test_stakeholders_from_brief_is_dynamic_and_tolerant():
    brief = {
        "people": [
            {
                "person_id": "x1",
                "name": "A Person",
                "role": "Finance",
                "ask_about": "fees",
            },
            {
                "id": "x2",
                "display_name": "Second",
                "title": "Support",
                "topics": ["returns", "tone"],
            },
            {"name": "No Id", "role": "ignored"},
            "not a dict",
            {"person_id": "", "name": "Blank"},
            {
                "personId": "x3",
                "fullName": "Third",
                "position": "Ops",
                "askAbout": "schedules",
                "extra": 1,
            },
        ]
    }
    people = stakeholders_from_brief(brief)
    assert [p.person_id for p in people] == ["x1", "x2", "x3"]
    assert people[0].name == "A Person"
    assert people[1].ask_about == "returns, tone"
    assert people[2].role == "Ops"
    assert people[2].raw["extra"] == 1

    assert stakeholders_from_brief(None) == []
    assert stakeholders_from_brief("not a brief") == []
    assert stakeholders_from_brief({}) == []
    assert stakeholders_from_brief({"people": "oops"}) == []
    assert stakeholders_from_brief({"people": [{"role": "x"}]}) == []


# ---------------------------------------------------------------------------
# Refusals and answer classification


@pytest.mark.parametrize(
    "answer",
    [
        None,
        "",
        "   ",
        "I don't have specific details on that. Please use a clearly marked default.",
        "I do not have specific details.",
        "No specific details, sorry.",
        "I'm not sure.",
        "I don't know.",
        "Not sure about that.",
        "That's the same answer as before.",
        "No more points on this component.",
    ],
)
def test_is_refusal_true(answer):
    assert is_refusal(answer) is True


def test_is_refusal_false_for_substantive_answers():
    assert is_refusal("Any refund above $250 requires approval.") is False
    assert is_refusal("No scheduled work is required.") is False
    assert is_refusal("Unknown orders must be escalated.") is False
    assert is_refusal("We don't know the answer until credit checks finish, then approve.") is False
    assert is_refusal("Make sure refunds are paid within 30 days.") is False


def test_classify_answer_covered_partial_unanswered_and_no_false_positives():
    assert classify_answer(
        "approvals",
        "Any single refund or credit above $250 needs approval in #refund-approvals (R10); $250 exactly does not.",
    ) == "covered"
    assert classify_answer(
        "financial_rules",
        "The $8 label fee is deducted once per return and shipping is not refunded.",
    ) == "covered"
    assert classify_answer(
        "failures",
        "The help desk sometimes returns 503, so retry.",
    ) == "covered"
    assert classify_answer(
        "duplicate_events",
        "Approval decisions arrive as approval.decided deliveries and can arrive twice.",
    ) == "covered"
    assert classify_answer(
        "communications",
        "Replies are plain and short, name the clause, and sign 'Example Support'.",
    ) == "covered"
    assert classify_answer(
        "eligibility",
        "Unused items in original condition within 30 days get a full refund (R1).",
    ) == "covered"

    # Refusals are always unanswered even when keywords appear.
    assert classify_answer(
        "approvals",
        "I don't know about approvals. Use a clearly marked default.",
    ) == "unanswered"
    # Non-mentioning answers must not be covered by incidental words.
    assert classify_answer(
        "scheduled_work",
        "Unused items in original condition within 30 days get a full refund.",
    ) == "unanswered"
    assert classify_answer(
        "changes",
        "Refunds go to the original payment method.",
    ) == "unanswered"
    assert classify_answer(
        "communications",
        "Unused items within 30 days get a full refund.",
    ) == "unanswered"
    assert classify_answer("scheduled_work", "Hello there.") == "unanswered"
    assert classify_answer("scheduled_work", "") == "unanswered"

    # Vague or thin answers are partial, not covered.
    assert classify_answer("approvals", "Approvals maybe.") == "partial"
    assert classify_answer("approvals", "Approval.") == "partial"
    assert classify_answer("scheduled_work", "Possibly some schedules.") == "partial"


def test_scheduled_work_positive_and_change_positive():
    assert classify_answer(
        "scheduled_work",
        "No scheduled work is expected; if a schedule.reminder event arrives, escalate it.",
    ) == "covered"
    assert classify_answer(
        "changes",
        "Pending cases keep the previous policy version when the rules change.",
    ) == "covered"


# ---------------------------------------------------------------------------
# Routing


def test_route_category_prefers_relevant_stakeholder_and_tiebreaks_by_order():
    people = _stakeholders()
    assert route_category("business_objectives", people).person_id == "ops"
    assert route_category("financial_rules", people).person_id == "fin"
    assert route_category("approvals", people).person_id == "fin"
    assert route_category("eligibility", people).person_id == "sup"
    assert route_category("exceptions", people).person_id == "sup"
    assert route_category("escalation", people).person_id == "ops"
    assert route_category("integrations", people).person_id == "eng"
    assert route_category("failures", people).person_id == "eng"
    assert route_category("duplicate_events", people).person_id == "eng"
    assert route_category("scheduled_work", people).person_id == "eng"
    assert route_category("communications", people).person_id == "sup"
    assert route_category("changes", people).person_id == "ops"

    # No stakeholder matches: fall back to the first stakeholder deterministically.
    plain = [
        Stakeholder("a", "Alpha", "assistant", "misc"),
        Stakeholder("b", "Beta", "assistant", "misc"),
    ]
    assert route_category("unknown_topic", plain).person_id == "a"
    # Tie between identical matches goes to original order.
    ties = [
        Stakeholder("first", "One", "support", "returns"),
        Stakeholder("second", "Two", "support", "returns"),
    ]
    assert route_category("eligibility", ties).person_id == "first"
    assert route_category("eligibility", []) is None


# ---------------------------------------------------------------------------
# CoverageMatrix


def test_coverage_matrix_record_transitions_and_summary():
    matrix = CoverageMatrix()
    assert list(matrix.entries) == list(CATEGORIES)
    assert matrix.uncovered() == list(CATEGORIES)
    assert matrix.is_sufficient() is False

    # Unanswered keeps pending.
    status = matrix.record_answer(
        "scheduled_work",
        person_id="eng",
        question="What runs on a schedule?",
        answer="I don't know.",
        conversation_id=1,
        stage="integrations_failures",
    )
    assert status == "unanswered"
    entry = matrix.entries["scheduled_work"]
    assert entry.status == "pending"
    # Refusals do not contribute evidence.
    assert entry.evidence == []
    assert entry.questions[-1] == {
        "person_id": "eng",
        "question": "What runs on a schedule?",
        "answer": "I don't know.",
        "conversation_id": 1,
        "stage": "integrations_failures",
        "status": "unanswered",
    }

    status = matrix.record_answer(
        "scheduled_work",
        person_id="eng",
        question="What runs without a customer message?",
        answer="Possibly reminders.",
        conversation_id=2,
    )
    assert status == "partial"
    assert entry.status == "partial"
    assert entry.evidence == [2]

    status = matrix.record_answer(
        "scheduled_work",
        person_id="eng",
        question="When do reminders run?",
        answer="Scheduled reminders run every hour without a customer message.",
        conversation_id=3,
    )
    assert status == "covered"
    assert entry.status == "covered"
    assert entry.evidence == [2, 3]

    # A later unanswered answer does not downgrade covered or add evidence.
    matrix.record_answer(
        "scheduled_work",
        person_id="eng",
        question="Anything else?",
        answer="No idea.",
        conversation_id=None,
    )
    assert entry.status == "covered"
    assert entry.evidence == [2, 3]
    assert matrix.entries["approvals"].status == "pending"

    # Defaults apply only when not covered.
    matrix.mark_defaulted("changes", ["D-changes"], "No answer")
    assert matrix.entries["changes"].status == "defaulted"
    assert matrix.entries["changes"].default_ids == ["D-changes"]
    assert matrix.entries["changes"].note == "No answer"
    matrix.mark_defaulted("scheduled_work", ["D-scheduled_work"], "ignored")
    assert matrix.entries["scheduled_work"].status == "covered"
    assert matrix.entries["scheduled_work"].default_ids == []

    # Partial is still uncovered.
    matrix.mark_partial("changes", "partial note")
    assert matrix.entries["changes"].status == "partial"
    assert "changes" in matrix.uncovered()
    matrix.mark_covered("changes", "ok")
    assert matrix.entries["changes"].status == "covered"

    counts = matrix.status_counts()
    assert counts == {"pending": 12, "partial": 0, "covered": 2, "defaulted": 0}

    # Cover the rest to reach sufficiency.
    for category in matrix.uncovered():
        matrix.mark_covered(category)
    assert matrix.is_sufficient() is True
    assert matrix.uncovered() == []

    summary = matrix.summary()
    assert summary["covered"] == 14
    assert summary["partial"] == 0
    assert summary["pending"] == 0
    assert summary["defaulted"] == 0
    assert summary["total"] == 14
    assert summary["categories"]["scheduled_work"]["question_count"] == 4
    assert summary["categories"]["scheduled_work"]["evidence"] == [2, 3]
    json.dumps(summary)


def test_coverage_matrix_defaulted_status_and_roundtrip():
    matrix = CoverageMatrix(["approvals", "communications"])
    matrix.record_answer(
        "approvals",
        person_id="fin",
        question="Threshold?",
        answer="Refunds above $250 require approval.",
        conversation_id=10,
    )
    matrix.mark_defaulted("communications", ["D-communications"], "No answer")
    assert matrix.entries["communications"].status == "defaulted"
    assert matrix.is_sufficient() is True
    counts = matrix.status_counts()
    assert counts["covered"] == 1 and counts["defaulted"] == 1

    data = matrix.to_dict()
    json.dumps(data)
    assert isinstance(data, list)
    restored = CoverageMatrix.from_dict(data)
    assert restored.to_dict() == data
    assert restored.entries["communications"].default_ids == ["D-communications"]
    assert restored.entries["approvals"].questions[0]["status"] == "covered"
    assert set(CoverageMatrix.from_dict([]).entries) == set(CATEGORIES)
    entry = CoverageEntry(category="inputs")
    assert entry.status == "pending" and entry.questions == []

    # from_dict also accepts the summary() shape and round-trips it.
    summary = matrix.summary()
    summary_restored = CoverageMatrix.from_dict(summary)
    assert summary_restored.summary() == summary
    assert summary_restored.entries["approvals"].status == "covered"
    assert summary_restored.entries["approvals"].evidence == [10]
    assert summary_restored.entries["communications"].status == "defaulted"
    assert summary_restored.entries["communications"].default_ids == ["D-communications"]


# ---------------------------------------------------------------------------
# QuestionBudget


def test_question_budget_defaults_and_limits():
    budget = QuestionBudget()
    assert budget.used == 0
    assert budget.remaining_total == 60
    assert budget.used_by_stage["general"] == 0
    assert budget.remaining("general") == 8
    assert budget.can_ask("general") is True
    assert budget.can_ask("general", 9) is False
    assert budget.can_ask("unknown_stage", 60) is True
    assert budget.can_ask("unknown_stage", 61) is False

    budget.record("general", 3)
    assert budget.used == 3
    assert budget.remaining_total == 57
    assert budget.remaining("general") == 5
    assert budget.can_ask("general", 5) is True
    assert budget.can_ask("general", 6) is False

    snap = budget.snapshot()
    assert snap["used_total"] == 3
    assert snap["max_total"] == 60
    assert snap["remaining_total"] == 57
    assert snap["by_stage"]["general"] == {"used": 3, "limit": 8, "remaining": 5}
    assert set(snap["by_stage"]) == set(STAGE_ALLOCATIONS)
    json.dumps(snap)

    budget.record("general", 5)
    assert budget.can_ask("general") is False
    with pytest.raises(ValueError):
        budget.record("general", 1)
    with pytest.raises(RuntimeError):
        budget.record("general", 1)
    assert budget.used == 8


def test_question_budget_total_and_already_asked():
    budget = QuestionBudget(already_asked=58)
    assert budget.used == 58
    assert budget.remaining_total == 2
    assert budget.can_ask("general", 2) is True
    assert budget.can_ask("general", 3) is False
    budget.record("general", 2)
    assert budget.remaining_total == 0
    assert budget.remaining("general") == 0
    assert budget.can_ask("role_specific", 1) is False
    with pytest.raises(ValueError):
        budget.record("role_specific", 1)

    custom = QuestionBudget(allocations={"a": 2, "b": 1}, max_total=2)
    assert custom.can_ask("a", 2) is True
    custom.record("a", 2)
    assert custom.can_ask("b", 1) is False
    snap = custom.snapshot()
    assert snap["by_stage"]["a"]["remaining"] == 0
    assert snap["by_stage"]["b"]["remaining"] == 0


def test_question_budget_restores_per_stage_usage_on_resume():
    restored = QuestionBudget(
        already_asked=10,
        used_by_stage={"general": 3, "role_specific": 2},
    )
    assert restored.used == 10
    assert restored.used_by_stage["general"] == 3
    assert restored.used_by_stage["role_specific"] == 2
    assert restored.used >= sum(restored.used_by_stage.values())
    assert restored.remaining("general") == 5
    assert restored.remaining("role_specific") == 22
    restored.record("general", 2)
    assert restored.used == 12
    assert restored.used_by_stage["general"] == 5

    # Per-stage usage larger than already_asked keeps the total consistent.
    consistent = QuestionBudget(used_by_stage={"general": 8})
    assert consistent.used == 8
    assert consistent.can_ask("general", 1) is False
    assert consistent.remaining_total == 52

    no_total = QuestionBudget(already_asked=2, used_by_stage={"general": 5})
    assert no_total.used == 5

    existing = QuestionBudget()
    existing.record_existing("exceptions_boundaries", 4)
    assert existing.used == 4
    assert existing.used_by_stage["exceptions_boundaries"] == 4
    assert existing.remaining("exceptions_boundaries") == 8
    existing.record_existing("exceptions_boundaries", 0)
    assert existing.used == 4
    with pytest.raises(ValueError):
        existing.record_existing("exceptions_boundaries", -1)


# ---------------------------------------------------------------------------
# Question planning


def test_plan_initial_questions_stages_caps_and_purity():
    people = _generic_stakeholders()
    budget = QuestionBudget()
    planned = plan_initial_questions(people, budget)
    assert budget.used == 0  # planning must not mutate the budget
    assert all(isinstance(q, PlannedQuestion) for q in planned)
    by_stage: dict[str, list[PlannedQuestion]] = {}
    for q in planned:
        by_stage.setdefault(q.stage, []).append(q)
    assert list(by_stage) == [
        "general", "role_specific", "exceptions_boundaries", "integrations_failures",
    ]
    assert len(by_stage["general"]) == 8
    assert {q.category for q in by_stage["general"]} == {
        "business_objectives", "inputs", "eligibility", "financial_rules",
        "approvals", "escalation", "communications", "changes",
    }
    assert len(by_stage["role_specific"]) == 4
    assert all(q.category is None for q in by_stage["role_specific"])
    assert "Alpha" not in by_stage["role_specific"][0].question  # uses role/ask_about
    assert "coordinator" in by_stage["role_specific"][0].question
    assert "general topics" in by_stage["role_specific"][0].question
    assert len(by_stage["exceptions_boundaries"]) <= 12
    assert {q.category for q in by_stage["exceptions_boundaries"]} == {
        "exceptions", "boundaries",
    }
    assert len(by_stage["integrations_failures"]) <= 8
    assert {q.category for q in by_stage["integrations_failures"]} == {
        "integrations", "failures", "duplicate_events", "scheduled_work",
    }
    assert len({(q.person_id, q.question) for q in planned}) == len(planned)
    assert plan_initial_questions(people, QuestionBudget()) == planned
    assert plan_initial_questions([], budget) == []


def test_plan_initial_questions_respects_budget_and_already_asked():
    people = _generic_stakeholders()
    full = plan_initial_questions(people, QuestionBudget())
    first = full[0]
    already = {(first.person_id, first.question)}
    replanned = plan_initial_questions(people, QuestionBudget(), already_asked=already)
    assert (first.person_id, first.question) not in {
        (q.person_id, q.question) for q in replanned
    }
    assert len(replanned) == len(full) - 1

    budget = QuestionBudget()
    budget.record("general", 6)
    planned = plan_initial_questions(people, budget)
    general = [q for q in planned if q.stage == "general"]
    assert len(general) == 2
    assert budget.used == 6  # still unchanged

    small = QuestionBudget(max_total=3)
    planned_small = plan_initial_questions(people, small)
    assert len(planned_small) == 3
    assert planned_small[0].stage == "general"

    empty_allocation = QuestionBudget(
        allocations={"general": 0, "role_specific": 2}, max_total=2
    )
    planned_alloc = plan_initial_questions(people, empty_allocation)
    assert all(q.stage == "role_specific" for q in planned_alloc)
    assert len(planned_alloc) == 2


def _halden_targeted_stakeholders() -> list[Stakeholder]:
    return stakeholders_from_brief(
        {
            "people": [
                {
                    "person_id": "rosa",
                    "name": "Rosa Mendes",
                    "role": "head-of-customer-operations",
                    "suggested_questions": [
                        "How do you measure success?",
                        "Which tickets should come to your team?",
                    ],
                },
                {
                    "person_id": "tomas",
                    "name": "Tomás Reyes",
                    "role": "finance-lead",
                    "suggested_questions": ["Which refunds need your approval?"],
                },
                {
                    "person_id": "ivy",
                    "name": "Ivy Chen",
                    "role": "support-team-lead",
                    "suggested_questions": [
                        "How do we handle late returns?",
                        "How should replies read?",
                    ],
                },
                {
                    "person_id": "sam",
                    "name": "Sam Okoro",
                    "role": "it-engineer",
                    "suggested_questions": ["What errors should we expect?"],
                },
            ]
        }
    )


HALDEN_TARGETED_QUESTIONS: dict[str, list[tuple[str, str]]] = {
    "rosa": [
        ("success", "How do you measure success?"),
        ("r11", "Which tickets should come to your team?"),
    ],
    "tomas": [
        ("r10", "Which refunds need your approval?"),
        (
            "r5",
            "What fees are deducted from a refund (return label, shipping), and when is shipping refunded?",
        ),
        (
            "r6",
            "How is a refund capped when part of an order line was already refunded or credited?",
        ),
        (
            "refund_method",
            "Where does refund money go: the original payment method, store credit, or something else?",
        ),
    ],
    "ivy": [
        ("r2", "How do we handle late returns?"),
        ("reply", "How should replies read?"),
        (
            "r1",
            "What is the return window for a full refund, and how do you count the days from delivery?",
        ),
        (
            "r3",
            "How do you handle defective or damaged items, and for how long are they covered?",
        ),
        ("r4", "Can final-sale items be returned?"),
        (
            "r7",
            "What happens when an item comes back without parts or accessories it was sold with?",
        ),
        ("r8", "How are gifts handled when the recipient returns them?"),
        (
            "r9",
            "What do we do when the customer gives no order number or the email does not match an order?",
        ),
        (
            "r12",
            "How is one part of a kit refunded when only that part is returned (rule R12)?",
        ),
    ],
    "sam": [
        ("r503", "What errors should we expect?"),
        (
            "approval_events",
            "How do approvals or other decisions reach the software, and can events arrive twice?",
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
            "What errors, retries, duplicate events or idempotency rules should the software expect?",
        ),
        (
            "systems_ownership",
            "Which systems are authoritative for each fact and action, and which service should the application call for updates?",
        ),
        (
            "scheduled_work",
            "What work happens on a schedule or without a customer message, and how often does it run?",
        ),
    ],
}


def test_plan_initial_questions_targeted_halden_role_bank():
    people = _halden_targeted_stakeholders()
    planned = plan_initial_questions(people, QuestionBudget())
    # 22 targeted questions, within the 24 role_specific cap and 60 total.
    assert len(planned) == 22
    assert len(planned) <= STAGE_ALLOCATIONS["role_specific"]
    assert len(planned) <= MAX_QUESTIONS
    assert all(q.stage == "role_specific" for q in planned)
    assert all(q.category is None for q in planned)
    assert all(len(q.question) <= 500 for q in planned)
    assert len({q.question for q in planned}) == len(planned)

    by_person: dict[str, list[tuple[str, str]]] = {}
    for q in planned:
        by_person.setdefault(q.person_id, []).append((q.topic, q.question))
    for person_id, expected in HALDEN_TARGETED_QUESTIONS.items():
        assert by_person[person_id] == expected
        topics = [topic for topic, _ in by_person[person_id]]
        assert len(topics) == len(set(topics))
        questions = [" ".join(question.lower().split()) for _, question in by_person[person_id]]
        assert len(questions) == len(set(questions))

    # Suggested questions are asked verbatim first, in order, for each person.
    suggested_by_person = {
        p.person_id: list(p.raw.get("suggested_questions") or [])
        for p in people
        if p.raw.get("suggested_questions")
    }
    for person_id, suggested in suggested_by_person.items():
        assert [question for _, question in by_person[person_id][: len(suggested)]] == suggested
        assert all("suggested" not in topic for topic, _ in by_person[person_id][: len(suggested)])
    all_suggested = [
        question
        for stakeholder in people
        for question in (stakeholder.raw.get("suggested_questions") or [])
    ]
    assert [q.question for q in planned[: len(all_suggested)]] == all_suggested

    # Key facts/topics route to their owner persona.
    owner_by_topic = {
        "r6": "tomas",
        "refund_method": "tomas",
        "r12": "ivy",
        "r11": "rosa",
        "approval_events": "sam",
        "duplicate_events": "sam",
        "scheduled_work": "sam",
    }
    for topic, owner in owner_by_topic.items():
        assert next(q.person_id for q in planned if q.topic == topic) == owner

    assert plan_initial_questions(people, QuestionBudget()) == planned
    # Already-asked questions remain skipped on resume.
    first = planned[0]
    replanned = plan_initial_questions(
        people,
        QuestionBudget(),
        already_asked={(first.person_id, first.question)},
    )
    assert len(replanned) == 21
    assert (first.person_id, first.question) not in {
        (q.person_id, q.question) for q in replanned
    }


def test_role_group_requires_exact_halden_roles_not_ask_about_or_name():
    people = stakeholders_from_brief(
        {
            "people": [
                {
                    "person_id": "fin_fallback",
                    "name": "Fran",
                    "role": "associate",
                    "ask_about": "billing and payments",
                },
                {
                    "person_id": "sup_fallback",
                    "name": "Support Team",
                    "role": "associate",
                    "ask_about": "general topics",
                },
            ]
        }
    )
    assert uses_targeted_plan(people) is False
    planned = plan_initial_questions(people, QuestionBudget())
    fin = [q for q in planned if q.person_id == "fin_fallback"]
    sup = [q for q in planned if q.person_id == "sup_fallback"]
    fin_topics = [q.topic for q in fin]
    sup_topics = [q.topic for q in sup]
    assert "general" in {q.stage for q in fin}
    assert "r10" not in fin_topics and "r5" not in fin_topics
    assert "r1" not in sup_topics and "r2" not in sup_topics
    assert any("as associate" in q.question.lower() for q in fin)
    assert any("as associate" in q.question.lower() for q in sup)

    # Unknown role profiles with no suggestions keep the legacy generic plan.
    generic = plan_initial_questions(_generic_stakeholders(), QuestionBudget())
    assert [q.stage for q in generic[:9]] == ["general"] * 8 + ["role_specific"]
    assert "contradictions_followups" not in {q.stage for q in generic}


@pytest.mark.parametrize(
    "role",
    ["support-agent", "data-analyst", "coordinator", "Customer Success Manager"],
)
def test_generic_roles_do_not_receive_halden_role_bank(role):
    people = stakeholders_from_brief(
        {
            "people": [
                {
                    "person_id": "p1",
                    "name": "Pat",
                    "role": role,
                    "ask_about": "returns, refunds, billing, approvals, replies",
                }
            ]
        }
    )
    assert uses_targeted_plan(people) is False
    planned = plan_initial_questions(people, QuestionBudget())
    stages = {q.stage for q in planned}
    assert "general" in stages
    assert "role_specific" in stages
    topics = {q.topic for q in planned}
    assert not ({"r1", "r2", "r5", "r10", "r11", "r503"} & topics)
    bank_questions = {
        question
        for entries in (
            ("How do we handle late returns?", "Which refunds need your approval?")
        )
        for question in entries
    }
    assert not any(q.question in bank_questions for q in planned)


def test_unknown_persona_multiple_suggested_questions_same_topic_are_kept():
    people = stakeholders_from_brief(
        {
            "people": [
                {
                    "person_id": "csm",
                    "name": "Casey",
                    "role": "Customer Success Manager",
                    "suggested_questions": [
                        "How should replies read?",
                        "Which reply templates need approval?",
                    ],
                }
            ]
        }
    )
    planned = plan_initial_questions(people, QuestionBudget())
    questions = [q.question for q in planned if q.person_id == "csm"]
    assert "How should replies read?" in questions
    assert "Which reply templates need approval?" in questions
    # Suggested questions are asked verbatim first and generic fallback remains.
    assert questions[:2] == [
        "How should replies read?",
        "Which reply templates need approval?",
    ]
    assert "general" in {q.stage for q in planned}


def test_mixed_halden_extra_persona_keeps_targeted_plan_for_known_roles():
    people = _halden_targeted_stakeholders() + [
        Stakeholder(
            "extra",
            "Extra Person",
            "support-agent",
            "general support",
            {"person_id": "extra", "suggested_questions": ["What should agents know?"]},
        )
    ]
    assert uses_targeted_plan(people) is True
    planned = plan_initial_questions(people, QuestionBudget())
    by_person: dict[str, list[tuple[str, str]]] = {}
    for q in planned:
        by_person.setdefault(q.person_id, []).append((q.topic, q.question))
    for person_id, expected in HALDEN_TARGETED_QUESTIONS.items():
        assert by_person[person_id] == expected
    assert by_person["extra"] == [
        ("suggested_1_what_should_agents_know", "What should agents know?")
    ]
    assert any(
        q.topic in {"r2", "r10", "r11"} for q in planned if q.person_id == "extra"
    ) is False


def test_explicit_halden_context_signal_enables_targeted_plan():
    people = stakeholders_from_brief(
        {
            "people": [
                {
                    "person_id": "someone",
                    "name": "Sam",
                    "role": "associate",
                    "suggested_questions": ["How do you measure success?"],
                }
            ]
        }
    )
    assert uses_targeted_plan(people) is False
    assert uses_targeted_plan(
        people, context_text="Halden Trail returns desk / scenario halden-trail"
    ) is True
    planned = plan_initial_questions(
        people, QuestionBudget(), context_text="Halden Trail returns desk"
    )
    assert [(q.stage, q.question) for q in planned] == [
        ("role_specific", "How do you measure success?")
    ]


def test_plan_followup_questions_avoids_primary_and_respects_budget():
    people = _stakeholders()
    budget = QuestionBudget()
    missing = ["approvals", "scheduled_work", "approvals", "unknown_topic"]
    followups = plan_followup_questions(
        missing,
        people,
        budget,
        primary_people={"approvals": "fin"},
    )
    assert budget.used == 0
    assert len(followups) == 3  # duplicate category processed once
    assert all(q.stage == "contradictions_followups" for q in followups)
    assert all("clarify" in q.question.lower() for q in followups)
    approvals_q = next(q for q in followups if q.category == "approvals")
    assert approvals_q.category != "unknown_topic"
    assert approvals_q.person_id != "fin"
    scheduled_q = next(q for q in followups if q.category == "scheduled_work")
    assert scheduled_q.person_id == "eng"
    assert followups == plan_followup_questions(
        missing, people, QuestionBudget(), primary_people={"approvals": "fin"}
    )

    first = followups[0]
    already = {(first.person_id, first.question)}
    reduced = plan_followup_questions(
        missing, people, QuestionBudget(),
        already_asked=already, primary_people={"approvals": "fin"},
    )
    assert len(reduced) == 2

    limited = QuestionBudget()
    limited.record("contradictions_followups", 5)
    one = plan_followup_questions(["approvals", "scheduled_work"], people, limited)
    assert len(one) == 1

    assert plan_followup_questions(["approvals"], [], budget) == []


# ---------------------------------------------------------------------------
# requirements.py: text and structured facts


def test_split_sentences_preserves_amounts_abbreviations_and_tokens():
    text = (
        "Day of delivery is day 0. Unused items within 30 days get a full refund (R1). "
        "The price is $8.50; e.g. taxes are included. Approval.decided arrives. "
        "Dr. Smith approved it!"
    )
    sentences = split_sentences(text)
    assert len(sentences) >= 5
    assert sentences[0] == "Day of delivery is day 0."
    assert "$8.50" in " ".join(sentences)
    assert any("e.g. taxes" in s for s in sentences)
    assert any("Approval.decided" in s for s in sentences)
    assert sentences[-1].endswith("!")
    assert split_sentences("") == []
    assert split_sentences("Line one\nLine two") == ["Line one", "Line two"]


def test_structured_facts_extracts_amounts_days_percentages_counts():
    facts = structured_facts(
        "Refunds above $250.01 and $8 fee or 10 dollars; 15% deduction for missing "
        "parts within 30 days; Days 31 to 60; 30-day window; day 0; "
        "more than 3 returns in the last 90 days."
    )
    assert facts["amounts_cents"] == [25001, 800, 1000]
    assert facts["percentages"] == [15.0]
    assert facts["days"] == [30, 31, 60, 0, 90]
    assert facts["counts"] == [3]
    assert isinstance(facts["keywords"], list)
    json.dumps(facts)

    assert structured_facts("No money or dates here.") == {
        "amounts_cents": [], "days": [], "percentages": [], "counts": [],
        "keywords": [],
    }
    assert structured_facts("Refund is $172.")["amounts_cents"] == [17200]
    assert structured_facts("A $167.20 credit for a $160 purchase.")["amounts_cents"] == [
        16720, 16000
    ]


# ---------------------------------------------------------------------------
# requirements.py: classification and naming


def test_classify_rule_category_halden_vocabulary():
    assert classify_rule_category(
        "Any single refund or credit above $250 needs approval in #refund-approvals (R10); $250 exactly does not."
    ) == "approvals"
    assert classify_rule_category(
        "The $8 label fee is deducted once per return and shipping is not refunded (R5)."
    ) == "financial_rules"
    assert classify_rule_category(
        "A refund or credit never exceeds what was paid for the returned items (R6)."
    ) == "financial_rules"
    assert classify_rule_category(
        "Day of delivery is day 0. Unused items in original condition within 30 days get a full refund (R1)."
    ) == "eligibility"
    assert classify_rule_category(
        "Days 31 to 60 get store credit or an exchange, not a refund (R2)."
    ) == "eligibility"
    assert classify_rule_category(
        "R2 Late returns. Unused items returned on day 31 to day 60 get store "
        "credit or an exchange, not a refund."
    ) == "eligibility"
    assert classify_rule_category(
        "Final-sale items cannot be returned unless defective (R4)."
    ) == "exceptions"
    assert classify_rule_category(
        "Injury or safety incidents and legal threats always go to a person (R11)."
    ) == "escalation"
    assert classify_rule_category(
        "Injury or safety incidents, legal threats, open payment disputes, and customers with more than 3 returns in the last 90 days always go to a person (R11)."
    ) == "escalation"
    assert classify_rule_category(
        "Replies are plain and short, name the clause, and sign 'Example Support'."
    ) == "communications"
    assert classify_rule_category(
        "Put idempotency keys on every money call."
    ) == "duplicate_events"
    assert classify_rule_category(
        "Approval decisions arrive as approval.decided deliveries and can arrive twice."
    ) == "duplicate_events"
    assert classify_rule_category(
        "The help desk sometimes returns 503, so retry."
    ) == "failures"
    assert classify_rule_category(
        "The help desk is the system of record for tickets."
    ) == "integrations"
    assert classify_rule_category(
        "Kits are allocated proportionally (R12)."
    ) == "financial_rules"
    assert classify_rule_category(
        "Gift recipients get store credit only (R8)."
    ) == "eligibility"
    assert classify_rule_category(
        "Pending approvals should keep the previous policy version when rules change."
    ) == "changes"
    assert classify_rule_category(
        "Scheduled inventory checks run every hour without a customer message."
    ) == "scheduled_work"


def test_classify_rule_category_friday_vocabulary_and_fallback():
    assert classify_rule_category(
        "Manager approval is required for cancellations less than 24 hours before the appointment."
    ) in ("approvals", "boundaries")
    assert classify_rule_category(
        "Bookings cancelled within 24 hours incur a 50% fee."
    ) == "financial_rules"
    assert classify_rule_category(
        "We measure success by zero missed appointments and 90% utilization."
    ) == "business_objectives"
    # Always returns one of the 14 categories, even for unrelated text.
    assert classify_rule_category("The quick brown fox jumps.") in CATEGORIES


def test_name_rule_derives_labels_without_fabrication():
    assert "threshold" in name_rule(
        "Any refund above $250 needs approval in #refund-approvals (R10).", "R10"
    ).lower()
    assert "label fee" in name_rule(
        "The $8 label fee is deducted once per return (R5).", "R5"
    ).lower()
    assert "cap" in name_rule(
        "A refund or credit never exceeds what was paid (R6).", "R6"
    ).lower()
    assert "return window" in name_rule(
        "Unused items within 30 days get a full refund (R1).", "R1"
    ).lower()
    assert "kit" in name_rule("Kits are allocated proportionally (R12).", "R12").lower()
    assert "defect" in name_rule(
        "Defects in normal use are covered for 1 year, replacement first.", "R3"
    ).lower()
    assert "escalat" in name_rule(
        "Injury or safety incidents always go to a person (R11).", "R11"
    ).lower()
    assert "communication" in name_rule(
        "Replies are plain and short, name the clause, and sign 'Support'."
    ).lower()
    assert "idempotency" in name_rule(
        "Put idempotency keys on every money call."
    ).lower()

    fallback = name_rule("Widgets are packed in blue cartons before dispatch.", "R99")
    assert fallback
    assert "Widgets" in fallback or "widgets" in fallback.lower()
    assert len(fallback.split()) <= 6
    assert name_rule("", "R7") == "Rule R7"
    assert name_rule("") == "Rule"


# ---------------------------------------------------------------------------
# requirements.py: rule candidate extraction and merging


TOMAS_ANSWER = (
    "Refunds go to the original payment method. Any single refund or credit above $250 needs "
    "approval in #refund-approvals (R10); $250 exactly does not. When the return is our error "
    "the label is free and original shipping is refunded; otherwise the $8 label fee is deducted "
    "once per return and shipping is not refunded (R5). A refund or credit never exceeds what was "
    "paid for the returned items less anything already refunded (R6)."
)

IVY_ANSWER = (
    "Day of delivery is day 0. Unused items in original condition within 30 days get a full refund "
    "(R1). Days 31 to 60 get store credit or an exchange, not a refund (R2). Defects in normal use "
    "are covered for 1 year, replacement first, then refund if out of stock or declined (R3). "
    "Final-sale items cannot be returned unless defective (R4). Missing parts get a 15% deduction "
    "on that item (R7). Gift recipients get store credit only (R8). A return needs an order number "
    "or matching email (R9). Kits are allocated proportionally (R12). Replies are plain and short, "
    "name the clause, and sign 'Example Support'."
)


def test_extract_rule_candidates_explicit_markers_chunks():
    rules = extract_rule_candidates(
        TOMAS_ANSWER,
        conversation_id=7,
        person_id="fin",
        person_name="Dev Patel",
        role="finance lead",
        question="What are the fees and thresholds?",
    )
    # Preamble and the post-marker clause become unnumbered fallback rules in
    # document order; explicit markers keep their numbers.
    assert [r["id"] for r in rules] == [None, "R10", None, "R5", "R6"]
    assert [r["id"] for r in rules if r["id"]] == ["R10", "R5", "R6"]
    assert [r["temp_id"] for r in rules] == ["T1", "T2", "T3", "T4", "T5"]
    by_id = {r["id"]: r for r in rules if r["id"]}
    r10, r5, r6 = by_id["R10"], by_id["R5"], by_id["R6"]
    assert r10["category"] == "approvals"
    assert "threshold" in r10["name"].lower()
    assert "#refund-approvals" in r10["statement"]
    assert "Refunds go to" not in r10["statement"]
    assert "$250 exactly does not" not in r10["statement"]
    # The R5 sentence owns all of its semicolon-separated clauses.
    assert r5["statement"].startswith("When the return is our error")
    assert "$8 label fee" in r5["statement"]
    assert "$250 exactly does not" not in r5["statement"]
    assert r5["category"] == "financial_rules"
    assert r6["category"] == "financial_rules"
    assert "cap" in r6["name"].lower()
    assert r10["structured_facts"]["amounts_cents"] == [25000]
    assert r5["structured_facts"]["amounts_cents"] == [800]
    assert r10["is_default"] is False
    assert r10["source"] == {
        "person": "fin",
        "person_name": "Dev Patel",
        "role": "finance lead",
        "conversation_id": 7,
        "event": "world_ask",
    }
    assert "Dev Patel" in r10["reason"]
    assert "conversation #7" in r10["reason"]
    assert "What are the fees and thresholds?" in r10["reason"]
    unnumbered = [r for r in rules if r["id"] is None]
    assert any(
        r["statement"] == "Refunds go to the original payment method."
        for r in unnumbered
    )
    assert any(
        r["statement"] == "$250 exactly does not." for r in unnumbered
    )
    json.dumps(rules)

    ivy_rules = extract_rule_candidates(
        IVY_ANSWER,
        conversation_id=8,
        person_id="sup",
        person_name="Nora Bell",
        role="support team lead",
        question="What is the returns policy?",
    )
    assert [r["id"] for r in ivy_rules if r["id"]] == [
        "R1", "R2", "R3", "R4", "R7", "R8", "R9", "R12",
    ]
    assert [r["id"] for r in ivy_rules] == [
        None, "R1", "R2", "R3", "R4", "R7", "R8", "R9", "R12", None,
    ]
    by_id = {r["id"]: r for r in ivy_rules if r["id"]}
    assert by_id["R1"]["statement"].startswith("Unused items in original condition")
    assert "Day of delivery is day 0." not in by_id["R1"]["statement"]
    assert "within 30 days" in by_id["R1"]["statement"]
    assert by_id["R1"]["category"] == "eligibility"
    assert by_id["R2"]["category"] == "eligibility"
    assert by_id["R3"]["category"] == "eligibility"
    assert by_id["R4"]["category"] == "exceptions"
    assert by_id["R7"]["category"] == "financial_rules"
    assert by_id["R7"]["structured_facts"]["percentages"] == [15.0]
    assert by_id["R12"]["name"].lower().startswith("kit")
    # Unmarked leading and trailing substantive sentences are extracted as
    # unnumbered fallback rules rather than dropped or prepended to R1.
    ivy_unnumbered = [r for r in ivy_rules if r["id"] is None]
    assert any("Day of delivery is day 0." in r["statement"] for r in ivy_unnumbered)
    assert any("Replies are plain" in r["statement"] for r in ivy_unnumbered)


def test_extract_rule_candidates_bare_marker_and_trailing_skip():
    text = "Always check identity R5; Refunds above $10 need approval (R9). Unmarked boilerplate."
    rules = extract_rule_candidates(
        text,
        conversation_id=3,
        person_id=None,
        person_name=None,
        role=None,
        question=None,
    )
    assert [r["id"] for r in rules] == ["R5", "R9"]
    assert rules[0]["statement"].startswith("Always check identity R5")
    assert rules[1]["statement"].startswith("Refunds above $10 need approval (R9)")
    assert all("boilerplate" not in r["statement"] for r in rules)
    assert "stakeholder" in rules[0]["reason"]


def test_extract_rule_candidates_markers_at_start_and_rule_prefix():
    text = (
        "R5: Customers must identify themselves with a matching email. "
        "Rule R6 Customers with more than 3 changes always go to a person."
    )
    rules = extract_rule_candidates(
        text,
        conversation_id=3,
        person_id="ops",
        person_name="Ops",
        role=None,
        question=None,
    )
    assert [r["id"] for r in rules] == ["R5", "R6"]
    assert "identify themselves" in rules[0]["statement"]
    assert rules[0]["category"] == "eligibility"
    assert "more than 3 changes" in rules[1]["statement"]
    assert rules[1]["category"] == "escalation"


def test_extract_rule_candidates_guards_refusals_and_unknown_orders():
    refusal = (
        "I don't have specific details on that. "
        "Please use a clearly marked default."
    )
    assert extract_rule_candidates(
        refusal,
        conversation_id=1,
        person_id=None,
        person_name=None,
        role=None,
        question=None,
    ) == []
    assert is_refusal("Unknown orders must be escalated.") is False
    unknown_rules = extract_rule_candidates(
        "Unknown orders must be escalated.",
        conversation_id=2,
        person_id="ops",
        person_name="Ops",
        role=None,
        question=None,
    )
    assert len(unknown_rules) == 1
    assert unknown_rules[0]["id"] is None
    assert "Unknown orders must be escalated." == unknown_rules[0]["statement"]


def test_extract_rule_candidates_real_world_answers_regression():
    from harness.sim.world_server import ANSWERS

    tomas_rules = extract_rule_candidates(
        ANSWERS["tomas"],
        conversation_id=10,
        person_id="tomas",
        person_name="Tomas",
        role="finance",
        question="What are the refund and approval rules?",
    )
    tomas_by_id = {r["id"]: r for r in tomas_rules if r["id"]}
    assert set(tomas_by_id) == {"R10", "R5", "R6"}
    assert "Refunds go to" not in tomas_by_id["R10"]["statement"]
    assert "$250 exactly does not" not in tomas_by_id["R10"]["statement"]
    assert "$8 label fee" in tomas_by_id["R5"]["statement"]
    assert 25000 not in tomas_by_id["R5"]["structured_facts"]["amounts_cents"]
    assert tomas_by_id["R5"]["structured_facts"]["amounts_cents"] == [800]
    assert any(
        r["id"] is None and "Refunds go to the original payment method" in r["statement"]
        for r in tomas_rules
    )

    ivy_rules = extract_rule_candidates(
        ANSWERS["ivy"],
        conversation_id=11,
        person_id="ivy",
        person_name="Ivy",
        role="support lead",
        question="What is the returns policy?",
    )
    assert [r["id"] for r in ivy_rules if r["id"]] == [
        "R1", "R2", "R3", "R4", "R7", "R8", "R9", "R12",
    ]
    reply_rules = [
        r for r in ivy_rules if "Replies are plain and short" in r["statement"]
    ]
    assert reply_rules and reply_rules[0]["id"] is None
    merged_ivy = merge_rule_lists([ivy_rules])
    merged_reply = next(
        r for r in merged_ivy if "Replies are plain and short" in r["statement"]
    )
    assert merged_reply["id"].startswith("R")
    assert len({r["id"] for r in merged_ivy}) == len(merged_ivy)

    rosa_rules = extract_rule_candidates(
        ANSWERS["rosa"],
        conversation_id=12,
        person_id="rosa",
        person_name="Rosa",
        role="operations",
        question="What outcomes and escalations matter?",
    )
    rosa_by_id = {r["id"]: r for r in rosa_rules if r["id"]}
    assert set(rosa_by_id) == {"R11"}
    assert "safety incidents" in rosa_by_id["R11"]["statement"]
    assert any(r["id"] is None and "70%" in r["statement"] for r in rosa_rules)

    sam_rules = extract_rule_candidates(
        ANSWERS["sam"],
        conversation_id=13,
        person_id="sam",
        person_name="Sam",
        role="IT",
        question="What systems and failures matter?",
    )
    assert sam_rules
    assert all(r["id"] is None for r in sam_rules)
    sam_joined = " ".join(r["statement"] for r in sam_rules)
    assert "idempotency keys" in sam_joined
    assert "503" in sam_joined
    assert "arrive twice" in sam_joined
    json.dumps({
        "tomas": tomas_rules,
        "ivy": ivy_rules,
        "rosa": rosa_rules,
        "sam": sam_rules,
    })


def test_extract_rule_candidates_prefix_heading_attaches_following_sentences():
    answer = (
        "R2 Late returns. Unused items returned on day 31 to day 60 get store "
        "credit or an exchange, not a refund. After day 60, no return unless R3 applies."
    )
    rules = extract_rule_candidates(
        answer,
        conversation_id=21,
        person_id="ivy",
        person_name="Ivy Chen",
        role="support team lead",
        question="How do we handle late returns?",
    )
    assert len(rules) == 1
    assert rules[0]["id"] == "R2"
    assert rules[0]["category"] == "eligibility"
    assert "day 31 to day 60" in rules[0]["statement"]
    assert "store credit" in rules[0]["statement"]
    assert "After day 60" in rules[0]["statement"]
    assert rules[0]["structured_facts"]["days"] == [31, 60]

    shipping = (
        "R5 Shipping. When the return is our error the label is free and original "
        "shipping is refunded. Otherwise the $8 label fee is deducted once per return "
        "and shipping is not refunded."
    )
    ship_rules = extract_rule_candidates(
        shipping,
        conversation_id=22,
        person_id="tomas",
        person_name="Tomás Reyes",
        role="finance lead",
        question="What fees are deducted from a refund?",
    )
    assert [r["id"] for r in ship_rules] == ["R5"]
    assert ship_rules[0]["structured_facts"]["amounts_cents"] == [800]
    assert "label is free" in ship_rules[0]["statement"]
    assert "$8 label fee" in ship_rules[0]["statement"]
    assert ship_rules[0]["category"] == "financial_rules"

    multi = (
        "R1 Return window. Unused items within 30 days get a full refund. "
        "R5 Shipping. When our error the label is free. Otherwise the $8 label fee "
        "is deducted once per return."
    )
    multi_rules = extract_rule_candidates(
        multi,
        conversation_id=23,
        person_id="ivy",
        person_name="Ivy",
        role="support",
        question="Returns?",
    )
    assert [r["id"] for r in multi_rules] == ["R1", "R5"]
    assert "within 30 days" in multi_rules[0]["statement"]
    assert "$8 label fee" in multi_rules[1]["statement"]
    assert "R1 Return window" not in multi_rules[1]["statement"]


@pytest.mark.parametrize(
    "answer",
    [
        "Ask me about returns, refunds, or exchanges.",
        "I can walk you through our returns policy.",
        "At 09:00: the desk opens and reviews pending approvals.",
    ],
)
def test_is_refusal_recognizes_redirects_and_time_fluff(answer):
    assert is_refusal(answer) is True
    assert extract_rule_candidates(
        answer,
        conversation_id=1,
        person_id="x",
        person_name="X",
        role=None,
        question=None,
    ) == []


def test_redirect_sentence_does_not_discard_substantive_answer():
    answer = (
        "Ask me about returns. Unused items within 30 days get a full refund."
    )
    assert is_refusal(answer) is False
    rules = extract_rule_candidates(
        answer,
        conversation_id=31,
        person_id="ivy",
        person_name="Ivy",
        role="support",
        question="What is the return window?",
    )
    assert len(rules) == 1
    assert "within 30 days" in rules[0]["statement"]
    assert "Ask me about" not in rules[0]["statement"]


def test_extract_rule_candidates_unnumbered_friday_style():
    answer = (
        "Hi there! Customers can request a refund by email within 14 days. "
        "Refunds are paid to the original payment method. We always reply in plain language. "
        "Thanks so much!"
    )
    rules = extract_rule_candidates(
        answer,
        conversation_id=11,
        person_id="p1",
        person_name="Pat",
        role="operations",
        question="How do refunds work?",
    )
    assert [r["id"] for r in rules] == [None, None, None]
    assert [r["temp_id"] for r in rules] == ["T1", "T2", "T3"]
    statements = [r["statement"] for r in rules]
    assert any("14 days" in s for s in statements)
    assert any("original payment method" in s for s in statements)
    assert any("plain language" in s for s in statements)
    assert all("Hi there" not in s and "Thanks so much" not in s for s in statements)
    assert rules == extract_rule_candidates(
        answer,
        conversation_id=11,
        person_id="p1",
        person_name="Pat",
        role="operations",
        question="How do refunds work?",
    )
    assert extract_rule_candidates("", conversation_id=1, person_id=None,
                                   person_name=None, role=None, question=None) == []
    json.dumps(rules)


def test_merge_rule_lists_dedupes_merges_provenance_and_assigns_ids():
    first = extract_rule_candidates(
        "Customers can ask for refunds by email. Refunds never exceed the amount paid.",
        conversation_id=1,
        person_id="fin",
        person_name="Dev",
        role="finance lead",
        question="Q1",
    )
    second = extract_rule_candidates(
        "Customers can ask for refunds by email.",
        conversation_id=2,
        person_id="sup",
        person_name="Nora",
        role="support lead",
        question="Q2",
    )
    explicit_a = {
        "id": "R2",
        "temp_id": "T1",
        "name": "Existing name",
        "category": "financial_rules",
        "statement": "The fee is $8.",
        "structured_facts": {"amounts_cents": [800], "days": [], "percentages": [],
                             "counts": [], "keywords": ["fee"]},
        "source": {"person": "fin", "conversation_id": 5, "event": "world_ask"},
        "is_default": False,
        "reason": "Stated by Dev in conversation #5 in answer to: Q5",
    }
    explicit_b = {
        "id": "R2",
        "temp_id": "T9",
        "name": "Different name",
        "category": "financial_rules",
        "statement": "The fee is $8 and old cap was $25.",
        "structured_facts": {"amounts_cents": [800, 2500], "days": [],
                             "percentages": [], "counts": [], "keywords": ["fee", "cap"]},
        "source": {"person": "sup", "conversation_id": 6, "event": "world_ask"},
        "is_default": False,
        "reason": "Stated by Nora in conversation #6 in answer to: Q6",
    }
    merged = merge_rule_lists([[explicit_a], first, [explicit_b], second])
    ids = [r["id"] for r in merged]
    assert len(ids) == len(set(ids))
    assert all(isinstance(rid, str) and rid for rid in ids)
    # Explicit R2 is reserved; unnumbered rules receive sequential ids skipping R2.
    assert ids == ["R2", "R1", "R3"]
    r2 = merged[0]
    # The longer explicit definition wins and its category/name/facts are reused.
    assert r2["statement"] == "The fee is $8 and old cap was $25."
    assert r2["name"] != "Existing name"
    assert r2["name"] == name_rule(r2["statement"], "R2")
    assert r2["category"] == classify_rule_category(r2["statement"])
    assert r2["structured_facts"]["amounts_cents"] == [800, 2500]
    assert r2["structured_facts"]["keywords"] == ["fee", "cap"]
    assert r2["also_sourced_from"] == [
        {"person": "sup", "conversation_id": 6, "question": "Q6"}
    ]
    assert merged[1]["name"]
    assert merged[1]["id"] == "R1"
    # Original input dict was not mutated.
    assert explicit_b["id"] == "R2" and "also_sourced_from" not in explicit_a
    # Duplicate normalized statement from second list is gone.
    assert sum(1 for r in merged if "Customers can ask for refunds" in r["statement"]) == 1
    # Last unnumbered rule got an assigned name and never reused id R2.
    assert merged[2]["id"] == "R3"
    json.dumps(merged)


def test_merge_rule_lists_prefers_richer_duplicate_explicit_id():
    short_rules = extract_rule_candidates(
        "Rule R11.",
        conversation_id=1,
        person_id="ops",
        person_name="Ops",
        role="operations",
        question="Escalations?",
    )
    full_rules = extract_rule_candidates(
        "Injury or safety incidents, legal threats, and open disputes always go to a person (R11).",
        conversation_id=2,
        person_id="sup",
        person_name="Sup",
        role="support",
        question="Escalations again?",
    )
    assert [r["id"] for r in short_rules] == ["R11"]
    assert [r["id"] for r in full_rules] == ["R11"]
    merged = merge_rule_lists([short_rules, full_rules])
    assert len(merged) == 1
    rule = merged[0]
    assert rule["id"] == "R11"
    assert "safety incidents" in rule["statement"]
    assert rule["category"] == "escalation"
    assert "escalat" in rule["name"].lower()
    assert rule["structured_facts"] == structured_facts(rule["statement"])
    assert rule["source"]["person"] == "ops"
    assert rule["also_sourced_from"] == [
        {"person": "sup", "conversation_id": 2, "question": "Escalations again?"}
    ]
    # Re-merging identical provenance does not duplicate also_sourced_from.
    merged_again = merge_rule_lists([merged, full_rules])
    assert merged_again[0]["also_sourced_from"] == rule["also_sourced_from"]


# ---------------------------------------------------------------------------
# Objectives, metrics, delivery types


def test_extract_objectives_and_metrics():
    text = (
        "We want at least 70% of routine tickets closed without a person and zero policy breaches. "
        "Injury or safety incidents always go to a person. "
        "We want at least 70% of routine tickets closed without a person and zero policy breaches."
    )
    source = {"person": "ops", "conversation_id": 4}
    objectives = extract_objectives(
        text, source=source, reason="Stated in answer", start_index=2
    )
    assert [o["id"] for o in objectives] == ["OBJ2"]
    assert "70%" in objectives[0]["statement"]
    assert objectives[0]["source"] == source
    assert objectives[0]["reason"] == "Stated in answer"
    assert objectives[0]["is_default"] is False

    restarted = extract_objectives(text, source=source, reason="r")
    assert restarted[0]["id"] == "OBJ1"
    metrics = extract_success_metrics(restarted)
    assert len(metrics) == 1
    assert metrics[0]["id"] == "M1"
    assert "70%" in metrics[0]["statement"]
    assert metrics[0]["source"] == source
    assert metrics[0]["is_default"] is False

    assert extract_success_metrics(
        [{
            "id": "OBJ1", "statement": "Improve customer satisfaction.",
            "source": {}, "reason": "r", "is_default": False,
        }]
    ) == []
    assert extract_objectives("", source=source, reason="r") == []
    json.dumps({"objectives": restarted, "metrics": metrics})


def test_extract_delivery_types_explicit_and_generic_with_dedupe():
    source_a = {"person": "eng", "conversation_id": 1}
    source_b = {"person": "sup", "conversation_id": 2}
    explicit = extract_delivery_types(
        [
            (
                "ticket.created and approval.decided deliveries arrive; "
                "a schedule.reminder event also runs.",
                source_a,
                "integration notes",
            )
        ]
    )
    explicit_kinds = [t["kind"] for t in explicit]
    assert explicit_kinds == [
        "ticket.created", "approval.decided", "schedule.reminder",
    ]
    assert all(t["is_default"] is False for t in explicit)
    assert all(t["description"] for t in explicit)
    first = explicit[0]
    assert first["source"] == source_a
    assert first["reason"] == "integration notes"

    generic = extract_delivery_types(
        [
            (
                "Customers send requests by email. Approval decisions arrive later. "
                "Scheduled reminders run nightly without a customer message. "
                "External payment service events arrive from the supplier.",
                source_b,
                "generic notes",
            ),
            (
                "Customers send requests by email again.",
                source_a,
                "duplicate notes",
            ),
        ]
    )
    generic_kinds = [t["kind"] for t in generic]
    assert set(generic_kinds) == {
        "customer_request", "approval_decision", "scheduled_event", "external_event",
    }
    assert len(generic_kinds) == len(set(generic_kinds))
    # First source/reason wins on dedupe.
    customer = next(t for t in generic if t["kind"] == "customer_request")
    assert customer["source"] == source_b
    assert customer["reason"] == "generic notes"

    assert extract_delivery_types([]) == []
    assert extract_delivery_types([("Nothing relevant is said here.", {}, "x")]) == []
    json.dumps(generic)


# ---------------------------------------------------------------------------
# Change-order follow-up planning and resolution


CHANGE_TEXT = (
    "The approval limit drops from $250 to $150. Late credits get a 10% bonus after "
    "the label fee. Holiday deliveries from Nov 15 to Dec 31 get a 45-day return window."
)

PREVIOUS_MOLD = {
    "rules": [
        {
            "id": "R2",
            "name": "Late return credit",
            "statement": "Days 31 to 60 get store credit or an exchange, not a refund.",
            "source": {"person": "sup", "conversation_id": 2},
        },
        {
            "id": "R6",
            "name": "Refund cap",
            "statement": "A refund or credit never exceeds what was paid for the returned items.",
            "source": {"person": "fin", "conversation_id": 3},
        },
        {
            "id": "R10",
            "name": "Approval threshold",
            "statement": "Any single refund or credit above $250 needs approval; $250 exactly does not.",
            "source": {"person": "fin", "conversation_id": 4},
        },
    ]
}


def test_plan_change_questions_full_change_order():
    people = _stakeholders()
    questions = plan_change_questions(CHANGE_TEXT, PREVIOUS_MOLD, people)
    assert [q["topic"] for q in questions] == [
        "approval_boundary",
        "credit_bonus_cap",
        "bonus_scope",
        "in_flight_policy",
    ]
    for q in questions:
        assert set(q) == {
            "category", "stage", "person_id", "person_name", "question",
            "topic", "resolution_rule",
        }
        assert q["stage"] == "contradictions_followups"
        assert q["category"] in CATEGORIES
        assert q["person_id"] in {p.person_id for p in people}
        assert q["question"]
        assert isinstance(q["resolution_rule"], dict)
        assert "must_contain_any" in q["resolution_rule"]
        assert isinstance(q["resolution_rule"]["positive_patterns"], list)
        assert isinstance(q["resolution_rule"]["negative_patterns"], list)

    by_topic = {q["topic"]: q for q in questions}
    approval = by_topic["approval_boundary"]
    assert approval["category"] == "approvals"
    assert approval["person_id"] == "fin"
    assert "150" in approval["question"]
    assert "150" in approval["resolution_rule"]["must_contain_any"]

    cap_q = by_topic["credit_bonus_cap"]
    assert cap_q["category"] == "financial_rules"
    assert cap_q["person_id"] == "fin"
    assert "bonus" in cap_q["question"].lower()
    assert "exempt" in cap_q["question"].lower()
    assert "cap" in cap_q["question"].lower()

    scope_q = by_topic["bonus_scope"]
    assert scope_q["category"] == "financial_rules"
    assert scope_q["person_id"] == "sup"
    assert "10%" in scope_q["question"]
    assert "all late-return credit" in scope_q["question"].lower()
    assert "Nov 15" in scope_q["question"]

    in_flight = by_topic["in_flight_policy"]
    assert in_flight["category"] == "changes"
    assert in_flight["person_id"] == "ops"
    assert "in-flight" in in_flight["question"].lower()
    assert "pending" in in_flight["question"].lower()
    assert "opened before" in in_flight["question"].lower()
    json.dumps(questions)

    assert plan_change_questions("", {}, []) == []
    assert plan_change_questions("", {"rules": []}, people) == []


def test_plan_change_questions_approval_only_and_no_stakeholders():
    people = _stakeholders()
    questions = plan_change_questions(
        "The approval threshold rises to $300 effective next week.", {}, people
    )
    assert [q["topic"] for q in questions] == [
        "approval_boundary", "in_flight_policy",
    ]
    assert "300" in questions[0]["question"]
    assert "300" in questions[0]["resolution_rule"]["must_contain_any"]
    assert plan_change_questions(CHANGE_TEXT, PREVIOUS_MOLD, []) == []
    # Previous rules alone still produce the in-flight question.
    rules_only = plan_change_questions("", PREVIOUS_MOLD, people)
    assert [q["topic"] for q in rules_only] == ["in_flight_policy"]


def _question(questions, topic):
    return next(q for q in questions if q["topic"] == topic)


SCHEDULING_CHANGE = (
    "cancellation window changes from 24 hours to 48 hours; "
    "late change fee reduced by 5%; manager approval limit drops to $100"
)
INVENTORY_CHANGE = (
    "Reorder threshold changes from 10 units to 20 units; "
    "restocking fee reduced by 5%; manager approval limit drops to $250."
)


def test_plan_change_questions_scheduling_and_inventory_generalization():
    people = _stakeholders()
    sched = plan_change_questions(SCHEDULING_CHANGE, {"rules": []}, people)
    topics = [q["topic"] for q in sched]
    assert "approval_boundary" in topics
    assert "fee_change" in topics
    assert "time_window_boundary" in topics
    assert "in_flight_policy" in topics
    assert "credit_bonus_cap" not in topics
    assert "bonus_scope" not in topics

    fee = _question(sched, "fee_change")
    assert fee["category"] == "financial_rules"
    assert fee["person_id"] == "fin"
    assert "5%" in fee["question"]
    assert "late change fee" in fee["question"].lower()
    assert "refund" not in fee["question"].lower()
    assert "late-return" not in fee["question"].lower()
    assert "credit" not in fee["question"].lower()

    window = _question(sched, "time_window_boundary")
    assert window["category"] == "boundaries"
    assert "24 hours" in window["question"]
    assert "48 hours" in window["question"]

    approval = _question(sched, "approval_boundary")
    assert "100" in approval["question"]

    joined = " ".join(q["question"].lower() for q in sched)
    for term in (
        "refund", "credit", "late-return", "label fee", "delivery window",
        "defect", "final-sale",
    ):
        assert term not in joined

    all_fee = resolve_followup(
        fee, "The 5% reduction applies to all late change fees under the new policy."
    )
    assert all_fee is not None and all_fee["resolved"] is True
    assert all_fee["details"]["scope"] == "all_cases"
    assert all_fee["details"]["percent"] == "5"
    limited_fee = resolve_followup(
        fee, "Only late change fees for cancellations within 48 hours are affected."
    )
    assert limited_fee is not None
    assert limited_fee["details"]["scope"] == "limited_scope"

    inclusive = resolve_followup(window, "The window is inclusive at exactly 48 hours.")
    assert inclusive is not None and inclusive["details"]["boundary"] == "inclusive"
    exclusive = resolve_followup(window, "It is exclusive at exactly 48 hours.")
    assert exclusive is not None and exclusive["details"]["boundary"] == "exclusive"

    fee_default = default_for_topic("fee_change", fee, SCHEDULING_CHANGE, {"rules": []})
    assert fee_default["is_default"] is True
    assert fee_default["category"] == "financial_rules"
    assert "5%" in fee_default["decision"]
    window_default = default_for_topic(
        "time_window_boundary", window, SCHEDULING_CHANGE, {"rules": []}
    )
    assert window_default["is_default"] is True
    assert "48" in window_default["decision"]

    inventory = plan_change_questions(INVENTORY_CHANGE, {"rules": []}, people)
    inv_topics = [q["topic"] for q in inventory]
    assert "approval_boundary" in inv_topics
    assert "fee_change" in inv_topics
    assert "in_flight_policy" in inv_topics
    assert "time_window_boundary" not in inv_topics
    inv_fee = _question(inventory, "fee_change")
    assert "5%" in inv_fee["question"]
    assert "restocking fee" in inv_fee["question"].lower()
    assert inv_fee["person_id"] == "fin"
    inv_joined = " ".join(q["question"].lower() for q in inventory)
    for term in ("refund", "credit", "late-return", "label fee", "delivery window"):
        assert term not in inv_joined


def test_change_percentage_selects_the_clause_attached_to_the_changed_term():
    people = _stakeholders()
    change = (
        "We target 90% utilization. Late credits get a 12% bonus after the label fee. "
        "Holiday deliveries from Nov 15 to Dec 31 get a 45-day return window."
    )
    questions = plan_change_questions(change, PREVIOUS_MOLD, people)
    assert [q["topic"] for q in questions] == [
        "credit_bonus_cap", "bonus_scope", "in_flight_policy",
    ]
    cap_q = _question(questions, "credit_bonus_cap")
    scope_q = _question(questions, "bonus_scope")
    assert "12%" in cap_q["question"] and "90%" not in cap_q["question"]
    assert "12%" in scope_q["question"] and "90%" not in scope_q["question"]

    fee_change = (
        "We target 90% utilization; late change fee reduced by 5%; "
        "manager approval limit drops to $250."
    )
    fee_questions = plan_change_questions(fee_change, {"rules": []}, people)
    fee_q = _question(fee_questions, "fee_change")
    assert "5%" in fee_q["question"]
    assert "90%" not in fee_q["question"]


def test_change_scope_supports_hours_weeks_and_months():
    people = _stakeholders()
    weekly = plan_change_questions(
        "Late credits get a 10% bonus for cancellations within 2 weeks.",
        PREVIOUS_MOLD,
        people,
    )
    weekly_scope = _question(weekly, "bonus_scope")
    assert "2" in weekly_scope["question"]
    assert "week" in weekly_scope["question"].lower()

    monthly = plan_change_questions(
        "Late credits get a 10% bonus for cancellations within 2 months.",
        PREVIOUS_MOLD,
        people,
    )
    monthly_scope = _question(monthly, "bonus_scope")
    assert "2" in monthly_scope["question"]
    assert "month" in monthly_scope["question"].lower()


def test_default_for_topic_prior_limit_prefers_structured_facts_and_condition():
    people = _stakeholders()
    change = "The approval limit drops to $100."
    questions = plan_change_questions(change, {}, people)
    meta = _question(questions, "approval_boundary")

    structured_mold = {
        "rules": [{
            "id": "R10",
            "name": "Approval threshold",
            "statement": "Orders above the approval limit need manager approval.",
            "structured_facts": {"amounts_cents": [25000]},
            "source": {"person": "fin"},
        }]
    }
    structured_default = default_for_topic(
        "approval_boundary", meta, change, structured_mold
    )
    assert "$250" in structured_default["rationale"]

    condition_mold = {
        "rules": [{
            "id": "R10",
            "name": "Approval threshold",
            "statement": "Orders above the approval limit need manager approval.",
            "condition": {
                "field": "amount_cents",
                "operator": ">=",
                "value": 42500,
            },
            "source": {"person": "fin"},
        }]
    }
    condition_default = default_for_topic(
        "approval_boundary", meta, change, condition_mold
    )
    assert "425" in condition_default["rationale"]
    assert "requires approval" in condition_default["decision"]
    assert "inclusive" in condition_default["decision"]

    regex_mold = {
        "rules": [{
            "id": "R10",
            "name": "Approval threshold",
            "statement": "Orders above $300 need manager approval.",
            "source": {"person": "fin"},
        }]
    }
    regex_default = default_for_topic("approval_boundary", meta, change, regex_mold)
    assert "300" in regex_default["rationale"]


def test_resolve_followup_approval_boundary():
    questions = plan_change_questions(CHANGE_TEXT, PREVIOUS_MOLD, _stakeholders())
    meta = _question(questions, "approval_boundary")
    inclusive = resolve_followup(meta, "Yes, exactly $150 requires approval.")
    assert inclusive is not None and inclusive["resolved"] is True
    assert inclusive["details"]["exact_limit_requires_approval"] is True
    assert "150" in inclusive["decision"]

    inclusive2 = resolve_followup(meta, "At exactly $150, approval is required.")
    assert inclusive2 is not None
    assert inclusive2["details"]["exact_limit_requires_approval"] is True

    exclusive = resolve_followup(
        meta, "No, exactly $150 does not require approval; only amounts above require approval."
    )
    assert exclusive is not None
    assert exclusive["details"]["exact_limit_requires_approval"] is False
    assert "does not require approval" in exclusive["decision"]

    exclusive2 = resolve_followup(meta, "Approval is only required above $150.")
    assert exclusive2 is not None
    assert exclusive2["details"]["exact_limit_requires_approval"] is False

    assert resolve_followup(meta, "I don't know.") is None
    assert resolve_followup(meta, "It depends.") is None
    assert resolve_followup(meta, "Exactly $160 requires approval.") is None
    assert resolve_followup(meta, "Yes.") is None


def test_resolve_followup_credit_bonus_cap():
    meta = _question(
        plan_change_questions(CHANGE_TEXT, PREVIOUS_MOLD, _stakeholders()),
        "credit_bonus_cap",
    )
    exempt = resolve_followup(meta, "The 10% bonus is exempt from the cap.")
    assert exempt is not None
    assert exempt["details"]["treatment"] == "exempt_from_cap"
    assert "exempt" in exempt["decision"].lower()

    exempt2 = resolve_followup(meta, "The bonus does not count toward the cap.")
    assert exempt2 is not None
    assert exempt2["details"]["treatment"] == "exempt_from_cap"

    counts = resolve_followup(meta, "The bonus counts toward the cap.")
    assert counts is not None
    assert counts["details"]["treatment"] == "counts_toward_cap"

    counts2 = resolve_followup(meta, "The bonus is not exempt from the cap.")
    assert counts2 is not None
    assert counts2["details"]["treatment"] == "counts_toward_cap"

    assert resolve_followup(meta, "It depends on the case.") is None
    assert resolve_followup(meta, "Exempt.") is None  # missing bonus keyword


def test_resolve_followup_bonus_scope():
    meta = _question(
        plan_change_questions(CHANGE_TEXT, PREVIOUS_MOLD, _stakeholders()),
        "bonus_scope",
    )
    all_scope = resolve_followup(
        meta, "It applies to all late-return credits under the new policy."
    )
    assert all_scope is not None
    assert all_scope["details"]["scope"] == "all_late_credits"
    assert "all late-return" in all_scope["decision"].lower()

    holiday_only = resolve_followup(meta, "Only holiday deliveries get the bonus.")
    assert holiday_only is not None
    assert holiday_only["details"]["scope"] == "changed_window_only"

    holiday_only2 = resolve_followup(meta, "The bonus applies only to the changed delivery window.")
    assert holiday_only2 is not None
    assert holiday_only2["details"]["scope"] == "changed_window_only"

    assert resolve_followup(meta, "Perhaps.") is None
    assert resolve_followup(meta, "The bonus depends on the return.") is None


def test_resolve_followup_in_flight_policy():
    meta = _question(
        plan_change_questions(CHANGE_TEXT, PREVIOUS_MOLD, _stakeholders()),
        "in_flight_policy",
    )
    previous = resolve_followup(
        meta, "Pending cases keep the previous policy; new cases use the new policy."
    )
    assert previous is not None
    assert previous["details"]["treatment"] == "retain_previous_policy"

    previous2 = resolve_followup(
        meta, "Cases opened before the change retain the prior policy version."
    )
    assert previous2 is not None
    assert previous2["details"]["treatment"] == "retain_previous_policy"

    new_policy = resolve_followup(
        meta, "Pending and in-flight cases should use the new policy."
    )
    assert new_policy is not None
    assert new_policy["details"]["treatment"] == "apply_new_policy"

    new_policy2 = resolve_followup(
        meta, "The new policy applies retroactively to pending cases."
    )
    assert new_policy2 is not None
    assert new_policy2["details"]["treatment"] == "apply_new_policy"

    assert resolve_followup(meta, "I don't know.") is None
    assert resolve_followup(meta, "Pending cases are handled somehow.") is None


# ---------------------------------------------------------------------------
# Defaults


def test_default_for_category_fields_and_specifics():
    for category in CATEGORIES:
        default = default_for_category(category, question="What is the policy?")
        assert default["id"] == f"D-{category}"
        assert default["key"] == category
        assert default["category"] == category
        assert default["decision"]
        assert default["rationale"].startswith("No stakeholder answer covered")
        assert "What is the policy?" in default["rationale"] or default["rationale"]
        assert default["risk"]
        assert default["source"] == {"type": "default", "question": "What is the policy?"}
        assert default["is_default"] is True
    scheduled = default_for_category("scheduled_work")
    assert "no scheduled work" in scheduled["decision"].lower()
    assert "schedule.<name>" in scheduled["decision"]
    assert "escalation" in scheduled["decision"].lower()
    changes = default_for_category("changes")
    assert "prior policy version" in changes["decision"]
    json.dumps([default_for_category(c) for c in CATEGORIES])


def test_default_for_topic_uses_previous_convention_and_source():
    questions = plan_change_questions(CHANGE_TEXT, PREVIOUS_MOLD, _stakeholders())
    meta = dict(_question(questions, "approval_boundary"))
    meta["conversation_id"] = 99
    default = default_for_topic("approval_boundary", meta, CHANGE_TEXT, PREVIOUS_MOLD)
    assert default["id"] == "D-approval_boundary"
    assert default["category"] == "approvals"
    assert default["is_default"] is True
    assert "$150" in default["decision"]
    assert "does not require approval" in default["decision"]
    assert default["source"]["question"] == meta["question"]
    assert default["source"]["person"] == "fin"
    assert default["source"]["conversation_id"] == 99
    assert default["source"]["type"] == "default"
    assert default["rationale"] and default["risk"]
    json.dumps(default)

    inclusive_mold = {
        "rules": [{
            "id": "R10",
            "name": "Approval threshold",
            "statement": "Any refund of $250 or more requires approval.",
            "source": {"person": "fin"},
        }]
    }
    inclusive = default_for_topic("approval_boundary", meta, CHANGE_TEXT, inclusive_mold)
    assert "requires approval" in inclusive["decision"]
    assert "inclusive" in inclusive["decision"]

    no_previous = default_for_topic("approval_boundary", meta, CHANGE_TEXT, None)
    assert "does not require approval" in no_previous["decision"]

    cap_meta = _question(questions, "credit_bonus_cap")
    cap_default = default_for_topic("credit_bonus_cap", cap_meta, CHANGE_TEXT, PREVIOUS_MOLD)
    assert "exempt" in cap_default["decision"].lower()
    assert "cap" in cap_default["decision"].lower()
    assert "change" in cap_default["rationale"].lower()

    scope_meta = _question(questions, "bonus_scope")
    scope_default = default_for_topic("bonus_scope", scope_meta, CHANGE_TEXT, PREVIOUS_MOLD)
    assert "all late-return credit" in scope_default["decision"].lower()

    in_flight_meta = _question(questions, "in_flight_policy")
    in_flight_default = default_for_topic(
        "in_flight_policy", in_flight_meta, CHANGE_TEXT, PREVIOUS_MOLD
    )
    assert "prior policy version" in in_flight_default["decision"]
    assert in_flight_default["category"] == "changes"
    assert "retroactive" in in_flight_default["risk"].lower()


def test_general_defaults_stable_keys_and_provenance():
    defaults = general_defaults()
    expected_keys = [
        "D-approval-rejection",
        "D-rounding",
        "D-duplicate-event-id",
        "D-offer-timing",
        "D-retry-exhaustion",
        "D-customer-instruction-safety",
        "D-side-effect-operation",
        "D-exception-precedence",
    ]
    assert [d["key"] for d in defaults] == expected_keys
    assert [d["id"] for d in defaults] == expected_keys
    for default in defaults:
        assert default["category"] in CATEGORIES
        assert default["decision"]
        assert default["rationale"]
        assert default["risk"]
        assert default["source"] == {"type": "default"}
        assert default["is_default"] is True
    by_key = {d["key"]: d for d in defaults}
    assert "event_id" in by_key["D-duplicate-event-id"]["decision"]
    assert "natural key" in by_key["D-duplicate-event-id"]["decision"]
    assert "waiting_on_customer" in by_key["D-offer-timing"]["decision"]
    assert "idempotency key" in by_key["D-retry-exhaustion"]["decision"]
    assert "503" in by_key["D-retry-exhaustion"]["decision"]
    assert "data" in by_key["D-customer-instruction-safety"]["decision"]
    assert "external service" in by_key["D-side-effect-operation"]["decision"]
    assert "arithmetic" in by_key["D-side-effect-operation"]["decision"].lower()
    assert "safety" in by_key["D-exception-precedence"]["decision"].lower()
    assert "legal" in by_key["D-exception-precedence"]["decision"].lower()
    assert "emergency" in by_key["D-exception-precedence"]["decision"].lower()
    assert "override" in by_key["D-exception-precedence"]["decision"].lower()
    assert "eligibility" in by_key["D-exception-precedence"]["decision"].lower()
    assert "side-effecting" in by_key["D-approval-rejection"]["decision"].lower()
    assert "half-up" in by_key["D-rounding"]["decision"]

    # No domain-specific return/refund/shipping wording leaks into every mould.
    serialized = json.dumps(defaults).lower()
    for forbidden in (
        "label fee", "label-fee", "shipping", "defect", "final-sale",
        "final sale", "refund", "credit", "return",
    ):
        assert forbidden not in serialized
    json.dumps(defaults)


def test_extract_rule_candidates_under_rule_label_is_preserved():
    rules = extract_rule_candidates(
        "Under R5, the $8 label fee is deducted once per return and shipping is not refunded.",
        conversation_id=40,
        person_id="tomas",
        person_name="Tomás",
        role="finance-lead",
        question="What fees are deducted?",
    )
    assert [rule["id"] for rule in rules] == ["R5"]
    assert rules[0]["statement"].startswith("Under R5")
    assert "$8 label fee" in rules[0]["statement"]

    # A bare cross-reference still does not declare a new R3 rule.
    cross_only = extract_rule_candidates(
        "After day 60, no return unless R3 applies.",
        conversation_id=41,
        person_id="ivy",
        person_name="Ivy",
        role="support-team-lead",
        question="How do late returns work?",
    )
    assert cross_only
    assert all(rule["id"] is None for rule in cross_only)
    assert all("R3 applies" in rule["statement"] for rule in cross_only)

    # In a prefix-headed rule the trailing "unless R3 applies" stays inside R2.
    headed = extract_rule_candidates(
        "R2 Late returns. Unused items on day 31 to day 60 get credit. "
        "After day 60, no return unless R3 applies.",
        conversation_id=42,
        person_id="ivy",
        person_name="Ivy",
        role="support-team-lead",
        question="How do late returns work?",
    )
    assert [rule["id"] for rule in headed] == ["R2"]


def _harbor_stakeholders() -> list[Stakeholder]:
    return stakeholders_from_brief(
        {
            "people": [
                {
                    "person_id": "maya",
                    "name": "Maya Patel",
                    "role": "clinic operations lead",
                    "ask_about": "booking policy, approvals, success measures",
                },
                {
                    "person_id": "devon",
                    "name": "Devon Brooks",
                    "role": "front desk lead",
                    "ask_about": "booking flow, confirmations, waitlist",
                },
                {
                    "person_id": "nina",
                    "name": "Nina Alvarez",
                    "role": "billing lead",
                    "ask_about": "late cancellation fees, duplicate charges, money calls",
                },
                {
                    "person_id": "omar",
                    "name": "Omar Haddad",
                    "role": "IT",
                    "ask_about": "systems, retries, duplicate events, services",
                },
            ]
        }
    )


def test_topic_extraction_filters_placeholders_and_splits_delimiters():
    assert _extract_topics(
        "booking policy, approvals; success measures / waitlist and retries"
    ) == ["booking policy", "approvals", "success measures", "waitlist", "retries"]
    assert _extract_topics("billing and payments") == ["billing", "payments"]
    assert _extract_topics("success and success measures") == [
        "success",
        "success measures",
    ]
    for placeholder in (
        "",
        "general",
        "general topics",
        "topics",
        "misc",
        "various",
        "general questions",
        "General Topics",
        "general, misc; various / topics",
    ):
        assert _extract_topics(placeholder) == []


def test_topic_category_mappings_cover_business_and_financial_roles():
    expected = {
        "success measures": "business_objectives",
        "success": "business_objectives",
        "booking policy": "eligibility",
        "cancellation policy": "eligibility",
        "booking flow": "inputs",
        "appointments": "inputs",
        "confirmations": "communications",
        "confirmation notification": "communications",
        "waitlist": "exceptions",
        "out of stock": "exceptions",
        "late cancellation fees": "financial_rules",
        "fees": "financial_rules",
        "approvals": "approvals",
        "sign-off": "approvals",
        "systems": "integrations",
        "services": "integrations",
        "retries": "failures",
        "503": "failures",
        "duplicate charges": "duplicate_events",
        "duplicate events": "duplicate_events",
        "money calls": "duplicate_events",
        "idempotency": "duplicate_events",
        "threshold": "boundaries",
        "in-flight": "changes",
        "policy version": "changes",
        "holiday": "changes",
        "reminders": "scheduled_work",
        "time-based": "scheduled_work",
        "escalation": "escalation",
        "handoff": "escalation",
        "unknown widget discipline": None,
    }
    for topic, expected_category in expected.items():
        category = _topic_category(topic)
        assert category == expected_category, (topic, category, expected_category)
        assert category is None or category in CATEGORIES


def test_topic_question_is_focused_includes_phrase_and_stays_bounded():
    approvals = _topic_question("approvals", "approvals")
    assert approvals.startswith("Regarding approvals:")
    assert "approve" in approvals.lower()
    for category in CATEGORIES:
        question = _topic_question("booking policy", category)
        assert len(question) <= 500
        assert "booking policy" in question
    assert (
        _topic_question("widgets", None)
        == "What are the exact rules, limits, and exceptions for widgets?"
    )
    assert len(_topic_question("x" * 600, "approvals")) <= 500


def test_route_category_harbor_synonyms_route_to_owners():
    people = _harbor_stakeholders()
    assert route_category("business_objectives", people).person_id == "maya"
    assert route_category("approvals", people).person_id == "maya"
    assert route_category("eligibility", people).person_id == "maya"
    assert route_category("inputs", people).person_id == "devon"
    assert route_category("communications", people).person_id == "devon"
    assert route_category("exceptions", people).person_id == "devon"
    assert route_category("financial_rules", people).person_id == "nina"
    assert route_category("integrations", people).person_id == "omar"
    assert route_category("failures", people).person_id == "omar"
    assert route_category("duplicate_events", people).person_id == "omar"
    assert route_category("scheduled_work", people).person_id == "omar"
    assert route_category("escalation", people).person_id == "maya"
    assert route_category("changes", people).person_id == "maya"


def test_harbor_like_focused_plan_routes_topics_and_stays_compact():
    people = _harbor_stakeholders()
    budget = QuestionBudget()
    planned = plan_initial_questions(people, budget)
    assert budget.used == 0
    assert planned
    assert len(planned) <= 28
    assert len(planned) < 34
    assert len({(q.person_id, q.question) for q in planned}) == len(planned)
    normalized = [
        (q.person_id, " ".join(q.question.lower().split())) for q in planned
    ]
    assert len(normalized) == len(set(normalized))
    assert all(len(q.question) <= 500 for q in planned)
    assert all(q.stage in STAGE_ALLOCATIONS for q in planned)
    assert sum(1 for q in planned if q.stage == "role_specific") <= 24
    assert sum(1 for q in planned if q.stage == "general") <= 8

    expected_topics = {
        "maya": (
            ("booking policy", "eligibility"),
            ("approvals", "approvals"),
            ("success measures", "business_objectives"),
        ),
        "devon": (
            ("booking flow", "inputs"),
            ("confirmations", "communications"),
            ("waitlist", "exceptions"),
        ),
        "nina": (
            ("late cancellation fees", "financial_rules"),
            ("duplicate charges", "duplicate_events"),
            ("money calls", "duplicate_events"),
        ),
        "omar": (
            ("systems", "integrations"),
            ("retries", "failures"),
            ("duplicate events", "duplicate_events"),
            ("services", "integrations"),
        ),
    }
    for person_id, pairs in expected_topics.items():
        person_questions = [
            q
            for q in planned
            if q.person_id == person_id and q.stage == "role_specific"
        ]
        for phrase, category in pairs:
            assert any(
                phrase in q.question and q.category == category
                for q in person_questions
            ), (person_id, phrase, category)
        assert any(
            "as " in q.question.lower() and "regarding" in q.question.lower()
            for q in person_questions
        )
        assert any(
            q.topic and q.topic.startswith("topic_") for q in person_questions
        )

    general = [q for q in planned if q.stage == "general"]
    assert {q.category for q in general} == {"escalation", "changes"}
    assert not any(q.category == "approvals" for q in general)
    assert not any(
        q.category in {"integrations", "failures", "duplicate_events"}
        for q in planned
        if q.stage == "integrations_failures"
    )
    assert sum(1 for q in planned if q.stage == "exceptions_boundaries") == 1
    assert sum(1 for q in planned if q.stage == "integrations_failures") == 1
    assert plan_initial_questions(people, QuestionBudget()) == planned


def test_focused_plan_sparse_brief_keeps_general_stage_and_respects_budgets():
    people = [Stakeholder("sparse", "Sam", "associate", "approvals")]
    planned = plan_initial_questions(people, QuestionBudget())
    stages = {q.stage for q in planned}
    assert "general" in stages
    assert "role_specific" in stages
    assert any(q.category == "approvals" for q in planned)
    assert any("as associate" in q.question.lower() for q in planned)
    assert all(len(q.question) <= 500 for q in planned)

    tight = QuestionBudget(
        allocations={
            "general": 2,
            "role_specific": 2,
            "exceptions_boundaries": 1,
            "integrations_failures": 1,
            "contradictions_followups": 0,
            "reserve": 0,
        },
        max_total=6,
    )
    limited = plan_initial_questions(_harbor_stakeholders(), tight)
    assert tight.used == 0
    assert len(limited) <= 6
    counts = {stage: 0 for stage in tight.allocations}
    for q in limited:
        counts[q.stage] = counts.get(q.stage, 0) + 1
    for stage, count in counts.items():
        assert count <= tight.allocations.get(stage, 0)


def test_classify_answer_harbor_examples_and_domain_neutral_cues():
    maya_answer = (
        "Routine appointments within the next 14 days can be booked directly (G1). "
        "Appointments more than 14 days ahead need coordinator approval in "
        "scheduling-approvals (G2). We aim for 90% of routine requests handled without "
        "a person and zero double bookings."
    )
    devon_answer = (
        "Every request needs a request_id before acting (G3). Every booked appointment "
        "gets a confirmation notification (G4). Tour requests go on the waitlist when no "
        "slot is available (G5)."
    )
    nina_answer = (
        "A cancellation less than 24 hours before the slot start is charged a $25 late fee "
        "to the original payment method (G6). Put an idempotency_key on every booking, "
        "charge and notification call."
    )
    omar_answer = (
        "The clinic service sometimes returns 503, so retry. Approval decisions arrive as "
        "approval.decided events and can arrive twice. Duplicate events must not "
        "double-book or double-charge."
    )
    assert classify_answer("business_objectives", maya_answer) == "covered"
    assert classify_answer("approvals", maya_answer) == "covered"
    assert classify_answer("communications", devon_answer) == "covered"
    assert classify_answer("exceptions", devon_answer) == "covered"
    assert classify_answer("financial_rules", nina_answer) == "covered"
    assert classify_answer("duplicate_events", nina_answer) == "covered"
    assert classify_answer("failures", omar_answer) == "covered"
    assert classify_answer("duplicate_events", omar_answer) == "covered"
    assert classify_answer("integrations", omar_answer) == "covered"

    assert classify_answer(
        "business_objectives",
        "We aim for 90% utilization and zero missed appointments.",
    ) == "covered"
    assert classify_answer(
        "approvals",
        "Cancellations need approval from the coordinator.",
    ) == "covered"
    assert classify_answer(
        "financial_rules",
        "Late cancellations are charged a $25 late fee.",
    ) == "covered"
    assert classify_answer(
        "duplicate_events",
        "Put an idempotency_key on every money call.",
    ) == "covered"
    assert classify_answer(
        "failures",
        "The service returns 503, so retry with backoff.",
    ) == "covered"
    assert classify_answer(
        "boundaries",
        "Cancellations within 24 hours of the slot are late.",
    ) == "covered"
    assert classify_answer(
        "changes",
        "Existing cases keep the old policy version after a holiday rule change.",
    ) == "covered"

    assert classify_answer(
        "scheduled_work",
        "Unused items in original condition within 30 days get a full refund.",
    ) == "unanswered"
    assert classify_answer(
        "communications",
        "Unused items within 30 days get a full refund.",
    ) == "unanswered"
    assert classify_answer("changes", "Refunds go to the original payment method.") == "unanswered"
    assert classify_answer("approvals", "Approvals maybe.") == "partial"
    assert classify_answer("approvals", "Approval.") == "partial"
