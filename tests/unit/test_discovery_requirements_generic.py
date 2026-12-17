from __future__ import annotations

from harness.discovery.requirements import (
    classify_rule_category,
    extract_delivery_types,
    extract_objectives,
    extract_rule_candidates,
    merge_rule_lists,
)
from harness.sim.generic_world import ANSWERS, PEOPLE, REQUEST_TEXT


def _extract(text: str, person_id: str | None = "ops", question: str = "What are the rules?"):
    return extract_rule_candidates(
        text,
        conversation_id=7,
        person_id=person_id,
        person_name="Person",
        role="operations",
        question=question,
    )


def test_extract_rule_candidates_generic_letter_markers_and_ids():
    text = (
        "G1: Routine appointments within 14 days can be booked directly. "
        "(G2) Appointments more than 14 days ahead need coordinator approval. "
        "C2: A late cancellation is charged a $25 fee; the fee is waived if the clinic cancels. "
        "P3: Tour requests go on the waitlist when no slot is available. "
        "(s1) The clinic service sometimes returns 503, so retry."
    )
    rules = _extract(text)
    assert [r["id"] for r in rules] == ["G1", "G2", "C2", None, "P3", "S1"]
    assert [r["temp_id"] for r in rules] == ["T1", "T2", "T3", "T4", "T5", "T6"]
    assert any(r["id"] is None and "fee is waived" in r["statement"] for r in rules)
    assert all(r["name"] for r in rules)


def test_extract_rule_candidates_marker_only_trailing_and_prefix_markers():
    marker_only = _extract("G4:\nEvery booked appointment gets a confirmation notification.")
    assert [r["id"] for r in marker_only] == ["G4"]
    assert "confirmation notification" in marker_only[0]["statement"]

    trailing = _extract("Every booked appointment gets a confirmation notification (G4).")
    assert [r["id"] for r in trailing] == ["G4"]

    prefix = _extract(
        "P3 Tour requests go on the waitlist when no slot is available. "
        "The waitlist is reviewed daily."
    )
    assert [r["id"] for r in prefix] == ["P3"]
    assert "reviewed daily" in prefix[0]["statement"]


def test_extract_rule_candidates_mixed_r_and_g_markers():
    text = (
        "R1: Unused items within 30 days get a full refund. "
        "G2: Late cancellations are charged a $25 fee. "
        "(R3) Final-sale items cannot be returned unless defective."
    )
    rules = _extract(text)
    assert [r["id"] for r in rules] == ["R1", "G2", "R3"]
    assert all(r["id"] == r["id"].upper() for r in rules)


def test_extract_rule_candidates_generic_cross_references_are_not_markers():
    unless_rules = _extract("After day 60, no return unless G3 applies.")
    assert [r["id"] for r in unless_rules] == [None]
    assert all("G3 applies" in r["statement"] for r in unless_rules)

    see_rules = _extract("See G2 for approval routing.")
    assert [r["id"] for r in see_rules] == [None]

    under_rules = _extract(
        "Under G5, tour requests go on the waitlist when no slot is available."
    )
    assert [r["id"] for r in under_rules] == ["G5"]
    assert under_rules[0]["statement"].startswith("Under G5")

    mixed = _extract(
        "Routine appointments can be booked directly (G1). "
        "After day 60, no return unless G3 applies."
    )
    assert [r["id"] for r in mixed] == ["G1", None]
    assert "unless G3 applies" in mixed[1]["statement"]


def test_extract_rule_candidates_ignores_identifiers_that_resemble_markers():
    rules = _extract(
        "Put an idempotency_key on every booking call. "
        "HTTP2 and xG1 are not markers. "
        "A request_id is required."
    )
    assert all(r["id"] is None for r in rules)
    assert any("idempotency_key" in r["statement"] for r in rules)


def test_harbor_rule_classification():
    assert classify_rule_category(
        "Routine appointments within the next 14 days can be booked directly (G1)."
    ) in ("eligibility", "boundaries")
    assert classify_rule_category(
        "Appointments more than 14 days ahead need coordinator approval in "
        "#scheduling-approvals (G2)."
    ) in ("approvals", "boundaries")
    assert classify_rule_category(
        "We aim for 90% of routine requests handled without a person and zero double bookings."
    ) == "business_objectives"
    assert classify_rule_category(
        "A cancellation less than 24 hours before the slot start is charged a $25 late fee "
        "to the original payment method (G6)."
    ) in ("financial_rules", "boundaries")
    assert classify_rule_category(
        "Put an idempotency_key on every booking, charge and notification call."
    ) == "duplicate_events"
    assert classify_rule_category(
        "Every request needs a request_id before acting (G3)."
    ) in ("duplicate_events", "inputs")
    assert classify_rule_category(
        "Every booked appointment gets a confirmation notification (G4)."
    ) == "communications"
    assert classify_rule_category(
        "Tour requests go on the waitlist when no slot is available (G5)."
    ) in ("exceptions", "inputs")
    assert classify_rule_category(
        "The clinic service sometimes returns 503, so retry."
    ) == "failures"
    assert classify_rule_category(
        "Approval decisions arrive as approval.decided events and can arrive twice."
    ) == "duplicate_events"
    assert classify_rule_category(
        "Duplicate events must not double-book or double-charge."
    ) == "duplicate_events"


def test_harbor_answers_extract_generic_rule_ids_and_names():
    people = {person["person_id"]: person for person in PEOPLE}
    rule_lists = []
    all_rules = []
    for person_id, answer in ANSWERS.items():
        person = people[person_id]
        rules = extract_rule_candidates(
            answer,
            conversation_id=11,
            person_id=person_id,
            person_name=person["name"],
            role=person["role"],
            question="What are the rules?",
        )
        rule_lists.append(rules)
        all_rules.extend(rules)
    assert [r["id"] for r in all_rules if r["id"]] == [
        "G1", "G2", "G3", "G4", "G5", "G6",
    ]
    assert all(isinstance(r["name"], str) and r["name"].strip() for r in all_rules)
    assert all(isinstance(r["category"], str) and r["category"] for r in all_rules)

    merged = merge_rule_lists(rule_lists)
    merged_ids = [r["id"] for r in merged]
    assert len(merged_ids) == len(set(merged_ids))
    assert {"G1", "G2", "G3", "G4", "G5", "G6"}.issubset(set(merged_ids))
    assert all(merged_id.startswith(("G", "R")) for merged_id in merged_ids)
    idempotency_rule = next(
        r for r in merged if "idempotency_key" in r["statement"]
    )
    assert idempotency_rule["name"] == "Idempotency"


def test_merge_rule_lists_preserves_g_ids_and_allocates_r_ids():
    first = _extract(
        "Routine appointments within 14 days can be booked directly (G1). "
        "Unused items within 30 days get a full refund (R1). "
        "Every request needs a request_id."
    )
    second = _extract(
        "Routine appointments within the next 14 days can be booked directly by staff (G1). "
        "Appointments more than 14 days ahead need coordinator approval (G2)."
    )
    merged = merge_rule_lists([first, second])
    ids = [r["id"] for r in merged]
    assert ids == ["G1", "R1", "R2", "G2"]
    assert len(ids) == len(set(ids))
    assert "within the next 14 days" in merged[0]["statement"]


def test_extract_delivery_types_harbor_texts():
    request_source = {"conversation_id": 10, "event": "world_brief"}
    omar_source = {"person": "omar", "conversation_id": 14, "event": "world_ask"}
    deliveries = extract_delivery_types(
        [
            (REQUEST_TEXT, request_source, "Client request"),
            (ANSWERS["maya"], {"person": "maya"}, "maya"),
            (ANSWERS["devon"], {"person": "devon"}, "devon"),
            (ANSWERS["nina"], {"person": "nina"}, "nina"),
            (ANSWERS["omar"], omar_source, "omar"),
        ]
    )
    kinds = [d["kind"] for d in deliveries]
    assert len(kinds) == len(set(kinds))
    assert set(kinds) == {"customer_request", "scheduled_event", "approval.decided"}
    customer = next(d for d in deliveries if d["kind"] == "customer_request")
    assert customer["source"] == request_source
    assert customer["reason"] == "Client request"
    approval = next(d for d in deliveries if d["kind"] == "approval.decided")
    assert approval["source"] == omar_source
    assert approval["reason"] == "omar"


def test_extract_delivery_types_generic_appointment_requests_and_explicit_schedule():
    generic = extract_delivery_types(
        [
            (
                "Patients send appointment requests and requests for bookings every day.",
                {"person": "ops"},
                "ops notes",
            )
        ]
    )
    assert [d["kind"] for d in generic] == ["customer_request"]

    explicit = extract_delivery_types(
        [
            (
                "A schedule.reminder_due event arrives. Reminders run daily.",
                {"person": "eng"},
                "integration notes",
            )
        ]
    )
    kinds = [d["kind"] for d in explicit]
    assert kinds == ["schedule.reminder_due"]
    assert explicit[0]["source"] == {"person": "eng"}
    assert explicit[0]["reason"] == "integration notes"


def test_extract_objectives_harbor_success_answer():
    objectives = extract_objectives(
        ANSWERS["maya"],
        source={"person": "maya", "conversation_id": 3},
        reason="Stated by Maya",
    )
    assert len(objectives) == 1
    assert objectives[0]["id"] == "OBJ1"
    assert "90%" in objectives[0]["statement"]
    assert "zero double bookings" in objectives[0]["statement"]
    assert objectives[0]["is_default"] is False
