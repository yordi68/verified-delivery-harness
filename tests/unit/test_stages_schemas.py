from __future__ import annotations

import pytest
from pydantic import ValidationError

from harness.orchestration.stages import ALLOWED_TRANSITIONS, ORDER_STATES, InvalidTransition, ensure_transition
from harness.mcp.schemas import DeliverInput, DeliverOutput, OrderStatusOutput, SubmitOrderInput
from harness.runtime.idempotency import business_idempotency_key


def test_order_states_cover_contract():
    assert set(ORDER_STATES) == {"queued", "discovering", "building", "testing", "deploying", "live", "failed"}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("queued", "discovering"),
        ("discovering", "building"),
        ("building", "testing"),
        ("testing", "deploying"),
        ("deploying", "live"),
        ("queued", "failed"),
        ("discovering", "failed"),
        ("building", "failed"),
        ("testing", "failed"),
        ("deploying", "failed"),
    ],
)
def test_legal_transitions(old, new):
    ensure_transition(old, new)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("queued", "live"),
        ("building", "live"),
        ("live", "failed"),
        ("live", "building"),
        ("failed", "queued"),
        ("testing", "building"),
    ],
)
def test_illegal_transitions_raise(old, new):
    assert new not in ALLOWED_TRANSITIONS[old]
    with pytest.raises(InvalidTransition):
        ensure_transition(old, new)


WORLD = {
    "mcp_url": "http://127.0.0.1:9310/mcp",
    "factory_token": "f",
    "app_token": "a",
    "expires_at": "2026-12-20T00:00:00Z",
}


def test_submit_order_schema_accepts_documented_payload():
    parsed = SubmitOrderInput.model_validate(
        {
            "order_id": "o1",
            "run_id": "r1",
            "kind": "new_product",
            "client_name": "Halden Trail",
            "request_text": "Build a refund desk",
            "world": WORLD,
            "virtual_now": "2026-12-14T08:00:00Z",
            "model_gateway": {"openai_base_url": "http://x", "api_key": "k"},
            "unexpected_extra": "ignored",
        }
    )
    assert parsed.kind == "new_product"
    assert parsed.world.mcp_url.endswith("/mcp")


def test_submit_change_requires_product_id():
    with pytest.raises(ValidationError):
        SubmitOrderInput.model_validate(
            {"order_id": "o2", "run_id": "r1", "kind": "change", "world": WORLD, "request_text": "Change"}
        )


def test_submit_order_requires_world_tokens():
    with pytest.raises(ValidationError):
        SubmitOrderInput.model_validate(
            {"order_id": "o3", "run_id": "r1", "kind": "new_product", "world": {"mcp_url": "http://x"}}
        )


def test_submit_order_rejects_unknown_kind():
    with pytest.raises(ValidationError):
        SubmitOrderInput.model_validate(
            {"order_id": "o4", "run_id": "r1", "kind": "rebuild", "world": WORLD}
        )


def test_deliver_input_accepts_any_payload():
    parsed = DeliverInput.model_validate(
        {"product_id": "p", "request_id": "req-1", "kind": "ticket.created", "payload": [1, 2, 3]}
    )
    assert parsed.payload == [1, 2, 3]


def test_order_status_output_schema_matches_contract():
    queued = OrderStatusOutput.model_validate({"state": "queued"})
    assert queued.stage is None
    assert queued.note is None
    assert queued.release is None
    live = OrderStatusOutput.model_validate({"state": "live", "release": "1.0.0"})
    assert live.release == "1.0.0"
    with pytest.raises(ValidationError):
        OrderStatusOutput.model_validate({"state": "live", "release": {"version": "1.0.0"}})


def test_deliver_output_schema_matches_contract():
    rejected = DeliverOutput.model_validate({"request_id": "req-1", "status": "rejected"})
    assert rejected.served_by_version is None
    assert rejected.summary is None
    handled = DeliverOutput.model_validate(
        {"request_id": "req-2", "status": "handled", "served_by_version": "1.0.0", "summary": "ok"}
    )
    assert handled.served_by_version == "1.0.0"
    assert handled.summary == "ok"
    with pytest.raises(ValidationError):
        DeliverOutput.model_validate(
            {"request_id": "req-3", "status": "handled", "summary": "x" * 2001}
        )


def test_business_idempotency_key_is_stable_and_distinct():
    kwargs = dict(run_id="run1", product_id="p1", case_id="case-9", line_id="line-2", operation="refund", operation_id="op-1")
    first = business_idempotency_key(**kwargs)
    second = business_idempotency_key(**kwargs)
    assert first == second == "run1:p1:case-9:line-2:refund:op-1"
    assert business_idempotency_key(**{**kwargs, "line_id": "line-3"}) != first
    with pytest.raises(ValueError):
        business_idempotency_key(**{**kwargs, "operation": ""})
