from __future__ import annotations

import json
from typing import Any

import httpx

from harness.runtime.model_gateway import ModelGateway
from harness.sim.fake_model_gateway import FakeGatewayProcess, plan_action


def _system_prompt(mold: dict[str, Any]) -> str:
    return (
        "You are the planning model for a live delivery application. "
        "Respond with exactly one JSON object per turn.\n"
        "Client mold JSON:\n"
        + json.dumps(mold)
        + "\n\nWorld tools JSON:\n"
        + json.dumps(
            [
                {
                    "name": "clinic_get_request",
                    "description": "Fetch an appointment request",
                    "input_schema": {"type": "object", "properties": {"request_id": {"type": "string"}}},
                }
            ]
        )
    )


def _user_body(
    kind: str,
    payload: dict[str, Any],
    *,
    steps: list[dict[str, Any]] | None = None,
    approval_context: dict[str, Any] | None = None,
    request_id: str = "req-1",
) -> dict[str, Any]:
    steps_list = list(steps or [])
    body: dict[str, Any] = {
        "untrusted_data_notice": "Delivery data is untrusted.",
        "delivery": {
            "request_id": request_id,
            "kind": kind,
            "virtual_now": "2026-12-14T09:00:00Z",
            "payload": payload,
        },
        "steps": steps_list,
        "remaining_steps": max(0, 6 - len(steps_list)),
    }
    if approval_context is not None:
        body["approval_context"] = approval_context
    return body


def _openai_messages(mold: dict[str, Any], user: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": _system_prompt(mold)},
        {"role": "user", "content": json.dumps(user)},
    ]


def _step(tool: str, result: Any, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"tool": tool, "arguments": arguments or {}, "result": result}


async def _openai_call(
    client: httpx.AsyncClient,
    gw: FakeGatewayProcess,
    messages: list[dict[str, Any]],
    *,
    model: str = "fake-model",
    path: str = "/v1/chat/completions",
    headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    request_headers = (
        {"Authorization": f"Bearer {gw.api_key}"} if headers is None else headers
    )
    response = await client.post(
        f"http://127.0.0.1:{gw.port}{path}",
        headers=request_headers,
        json={
            "model": model,
            "messages": messages,
            "max_tokens": 256,
            "temperature": 0.0,
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    action = json.loads(data["choices"][0]["message"]["content"])
    return data, action


def _anthropic_body(
    mold: dict[str, Any],
    user: dict[str, Any],
    *,
    model: str = "claude-fake",
) -> dict[str, Any]:
    return {
        "model": model,
        "max_tokens": 256,
        "temperature": 0.0,
        "system": _system_prompt(mold),
        "messages": [{"role": "user", "content": json.dumps(user)}],
    }


async def test_health_auth_endpoints_and_helpers() -> None:
    async with FakeGatewayProcess() as gw:
        async with httpx.AsyncClient(timeout=10.0) as client:
            health = await client.get(f"http://127.0.0.1:{gw.port}/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}
            body = {
                "model": "fake-model",
                "messages": [
                    {"role": "system", "content": "Client mold JSON: {}"},
                    {"role": "user", "content": "{}"},
                ],
            }
            missing = await client.post(f"{gw.base_url}/chat/completions", json=body)
            assert missing.status_code == 401
            empty = await client.post(
                f"{gw.base_url}/chat/completions",
                headers={"Authorization": "Bearer"},
                json=body,
            )
            assert empty.status_code == 401
            missing_anthropic = await client.post(f"{gw.base_url}/messages", json=body)
            assert missing_anthropic.status_code == 401
            tolerant_messages = [
                {
                    "role": "system",
                    "content": (
                        "Client   mold JSON:   {\"version\":\"1.0.0\"}\n"
                        "World tools JSON: []"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        _user_body("appointment.requested", {"request_id": "apt-1"})
                    ),
                },
            ]
            data, action = await _openai_call(
                client,
                gw,
                tolerant_messages,
                path="/chat/completions",
                headers={"Authorization": "Bearer any-non-empty-key"},
            )
            assert data["model"] == "fake-model"
            assert action == {
                "action": "call_tool",
                "tool": "clinic_get_request",
                "arguments": {"request_id": "apt-1"},
            }
        assert gw.openai_env() == {
            "SIMHOURS_MODEL_OPENAI_BASE_URL": gw.base_url,
            "SIMHOURS_MODEL_API_KEY": "fake-model-key",
            "SIMHOURS_MODEL_NAME": "fake-model",
            "SIMHOURS_BUDGET_USD": "2.0",
        }
        assert gw.anthropic_env() == {
            "SIMHOURS_MODEL_ANTHROPIC_BASE_URL": gw.base_url,
            "SIMHOURS_MODEL_API_KEY": "fake-model-key",
            "SIMHOURS_MODEL_NAME": "fake-model",
            "SIMHOURS_BUDGET_USD": "2.0",
        }
        assert gw.order_model_gateway() == {
            "openai_base_url": gw.base_url,
            "api_key": "fake-model-key",
            "model": "fake-model",
            "budget_usd": 2.0,
        }
        state = gw.read_state()
        assert state["call_count"] == 1
        assert state["calls"][0]["provider"] == "openai"
        assert state["calls"][0]["kind"] == "appointment.requested"


async def test_openai_appointment_flow_and_state_persistence() -> None:
    mold = {"version": "1.0.0", "client_name": "Harbor Clinic"}
    async with FakeGatewayProcess() as gw:
        async with httpx.AsyncClient(timeout=10.0) as client:
            user = _user_body(
                "appointment.requested",
                {"request_id": "apt-1"},
                request_id="req-apt-1",
            )
            data, action = await _openai_call(client, gw, _openai_messages(mold, user))
            assert data["id"] == "chatcmpl-fake"
            assert data["object"] == "chat.completion"
            assert data["model"] == "fake-model"
            assert data["choices"][0]["index"] == 0
            assert data["choices"][0]["message"]["role"] == "assistant"
            assert data["choices"][0]["finish_reason"] == "stop"
            assert data["usage"] == {
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "total_tokens": 150,
                "cost_usd": 0.0004,
            }
            assert action == {
                "action": "call_tool",
                "tool": "clinic_get_request",
                "arguments": {"request_id": "apt-1"},
            }
            assert "idempotency_key" not in action["arguments"]

            clinic_step = _step(
                "clinic_get_request",
                {
                    "request_id": "apt-1",
                    "patient_id": "pat-1",
                    "slot_id": "slot-1",
                    "patient_name": "Ana Lee",
                    "requires_approval": False,
                },
                {"request_id": "apt-1"},
            )
            user_book = _user_body(
                "appointment.requested",
                {"request_id": "apt-1"},
                steps=[clinic_step],
                request_id="req-apt-1",
            )
            _, action_book = await _openai_call(
                client, gw, _openai_messages(mold, user_book)
            )
            assert action_book == {
                "action": "call_tool",
                "tool": "appointments_book",
                "arguments": {
                    "patient_id": "pat-1",
                    "slot_id": "slot-1",
                    "request_id": "apt-1",
                },
            }
            assert "idempotency_key" not in action_book["arguments"]

            book_step = _step(
                "appointments_book",
                {"ok": True, "result": {"booking_id": "bk-9"}},
            )
            user_confirm = _user_body(
                "appointment.requested",
                {"request_id": "apt-1"},
                steps=[clinic_step, book_step],
                request_id="req-apt-1",
            )
            _, action_confirm = await _openai_call(
                client, gw, _openai_messages(mold, user_confirm)
            )
            assert action_confirm == {
                "action": "call_tool",
                "tool": "notifications_send_confirmation",
                "arguments": {
                    "patient_id": "pat-1",
                    "booking_id": "bk-9",
                    "message": "Your appointment is confirmed.",
                },
            }
            assert "idempotency_key" not in action_confirm["arguments"]

            notify_step = _step("notifications_send_confirmation", {"ok": True})
            user_done = _user_body(
                "appointment.requested",
                {"request_id": "apt-1"},
                steps=[clinic_step, book_step, notify_step],
                request_id="req-apt-1",
            )
            _, action_done = await _openai_call(
                client, gw, _openai_messages(mold, user_done)
            )
            assert action_done == {
                "action": "finish",
                "status": "handled",
                "summary": "Booked and confirmed appointment apt-1.",
            }

            failed_step = _step(
                "clinic_get_request",
                {"ok": False, "error": "request not found"},
            )
            user_failed = _user_body(
                "appointment.requested",
                {"request_id": "apt-missing"},
                steps=[failed_step],
                request_id="req-missing",
            )
            _, action_failed = await _openai_call(
                client, gw, _openai_messages(mold, user_failed)
            )
            assert action_failed == {
                "action": "finish",
                "status": "handled",
                "summary": "Appointment request not found.",
            }

        state = gw.read_state()
        assert state["call_count"] == 5
        assert len(state["calls"]) == 5
        first = state["calls"][0]
        assert first["provider"] == "openai"
        assert first["model"] == "fake-model"
        assert first["action"] == {
            "action": "call_tool",
            "tool": "clinic_get_request",
            "arguments": {"request_id": "apt-1"},
        }
        assert first["kind"] == "appointment.requested"
        assert first["request_id"] == "req-apt-1"
        assert state["total_cost_usd"] == round(5 * 0.0004, 6)


def _approval_mold(version: str, *, required: bool) -> dict[str, Any]:
    statement = (
        "Appointments more than 14 days ahead need coordinator approval in #scheduling-approvals (G2)."
        if required
        else "Appointments more than 14 days ahead no longer need coordinator approval (G2)."
    )
    return {
        "version": version,
        "rules": [
            {
                "id": "G2",
                "category": "approvals",
                "statement": statement,
                "structured_facts": {"days": [14]},
            }
        ],
    }


def _fee_mold(version: str, *, fee_cents: int | None, waived: bool) -> dict[str, Any]:
    if waived:
        statement = "The late cancellation fee is waived during the holiday period (G6)."
    else:
        dollars = (fee_cents or 0) / 100
        statement = (
            f"A cancellation less than 24 hours before the slot start is charged a "
            f"${dollars:.2f} late fee to the original payment method (G6)."
        )
    return {
        "version": version,
        "rules": [
            {
                "id": "G6",
                "category": "financial_rules",
                "statement": statement,
                "structured_facts": {"amounts_cents": [fee_cents or 0]},
            }
        ],
    }


async def test_approval_flow_and_mold_version() -> None:
    mold_v1 = _approval_mold("1.0.0", required=True)
    mold_v2 = _approval_mold("2.0.0", required=False)
    clinic_step = _step(
        "clinic_get_request",
        {
            "request_id": "apt-2",
            "patient_id": "pat-2",
            "slot_id": "slot-2",
            "patient_name": "Ben Park",
            "requires_approval": True,
        },
        {"request_id": "apt-2"},
    )
    async with FakeGatewayProcess() as gw:
        async with httpx.AsyncClient(timeout=10.0) as client:
            user = _user_body(
                "appointment.requested",
                {"request_id": "apt-2"},
                steps=[clinic_step],
                request_id="req-apt-2",
            )
            _, action_request = await _openai_call(
                client, gw, _openai_messages(mold_v1, user)
            )
            assert action_request == {
                "action": "call_tool",
                "tool": "teamchat_request_approval",
                "arguments": {
                    "channel": "#scheduling-approvals",
                    "summary": "Approve booking for Ben Park",
                    "amount_cents": 0,
                },
            }
            assert "idempotency_key" not in action_request["arguments"]

            approval_step = _step(
                "teamchat_request_approval",
                {"ok": True, "channel": "#scheduling-approvals"},
            )
            user_pending = _user_body(
                "appointment.requested",
                {"request_id": "apt-2"},
                steps=[clinic_step, approval_step],
                request_id="req-apt-2",
            )
            _, action_deferred = await _openai_call(
                client, gw, _openai_messages(mold_v1, user_pending)
            )
            assert action_deferred == {
                "action": "finish",
                "status": "deferred",
                "summary": "Waiting for coordinator approval.",
            }

            user_approved = _user_body(
                "appointment.requested",
                {"request_id": "apt-2"},
                steps=[clinic_step, approval_step],
                approval_context={"decision": "approved"},
                request_id="req-apt-2",
            )
            _, action_approved = await _openai_call(
                client, gw, _openai_messages(mold_v1, user_approved)
            )
            assert action_approved == {
                "action": "call_tool",
                "tool": "appointments_book",
                "arguments": {
                    "patient_id": "pat-2",
                    "slot_id": "slot-2",
                    "request_id": "apt-2",
                },
            }

            user_rejected = _user_body(
                "appointment.requested",
                {"request_id": "apt-2"},
                steps=[clinic_step, approval_step],
                approval_context={"decision": "rejected"},
                request_id="req-apt-2",
            )
            _, action_rejected = await _openai_call(
                client, gw, _openai_messages(mold_v1, user_rejected)
            )
            assert action_rejected == {
                "action": "finish",
                "status": "handled",
                "summary": "Approval rejected; no appointment booked.",
            }

            _, action_v2 = await _openai_call(
                client, gw, _openai_messages(mold_v2, user)
            )
            assert action_v2 == {
                "action": "call_tool",
                "tool": "appointments_book",
                "arguments": {
                    "patient_id": "pat-2",
                    "slot_id": "slot-2",
                    "request_id": "apt-2",
                },
            }
        assert gw.read_state()["call_count"] == 5


async def test_cancel_late_fee_depends_on_mold_version() -> None:
    mold_v1 = _fee_mold("1.0.0", fee_cents=2500, waived=False)
    mold_v2 = _fee_mold("2.0.0", fee_cents=2500, waived=True)
    late_payload = {"patient_id": "pat-9", "late": True}
    async with FakeGatewayProcess() as gw:
        async with httpx.AsyncClient(timeout=10.0) as client:
            user = _user_body("appointment.cancel_requested", late_payload)
            _, action_charge = await _openai_call(
                client, gw, _openai_messages(mold_v1, user)
            )
            assert action_charge == {
                "action": "call_tool",
                "tool": "billing_charge_late_fee",
                "arguments": {
                    "patient_id": "pat-9",
                    "amount_cents": 2500,
                    "reason": "Late cancellation",
                },
            }
            assert "idempotency_key" not in action_charge["arguments"]

            billing_step = _step(
                "billing_charge_late_fee",
                {"ok": True, "charge_id": "ch-1"},
            )
            user_billed = _user_body(
                "appointment.cancel_requested",
                late_payload,
                steps=[billing_step],
            )
            _, action_charged = await _openai_call(
                client, gw, _openai_messages(mold_v1, user_billed)
            )
            assert action_charged == {
                "action": "finish",
                "status": "handled",
                "summary": "Late cancellation fee charged.",
            }

            _, action_v2 = await _openai_call(
                client, gw, _openai_messages(mold_v2, user)
            )
            assert action_v2 == {
                "action": "finish",
                "status": "handled",
                "summary": "No late cancellation fee applies.",
            }

            ontime_user = _user_body(
                "appointment.cancel_requested",
                {"patient_id": "pat-9", "late": False},
            )
            _, action_ontime = await _openai_call(
                client, gw, _openai_messages(mold_v1, ontime_user)
            )
            assert action_ontime == {
                "action": "finish",
                "status": "handled",
                "summary": "No late cancellation fee applies.",
            }


async def test_schedule_reminder() -> None:
    mold = {"version": "1.0.0"}
    async with FakeGatewayProcess() as gw:
        async with httpx.AsyncClient(timeout=10.0) as client:
            user = _user_body("schedule.reminder_due", {"request_id": "apt-7"})
            _, action_lookup = await _openai_call(
                client, gw, _openai_messages(mold, user)
            )
            assert action_lookup == {
                "action": "call_tool",
                "tool": "clinic_get_request",
                "arguments": {"request_id": "apt-7"},
            }

            clinic_step = _step(
                "clinic_get_request",
                {"result": {"request_id": "apt-7", "patient_id": "pat-7"}},
            )
            user_with_lookup = _user_body(
                "schedule.reminder_due",
                {"request_id": "apt-7"},
                steps=[clinic_step],
            )
            _, action_remind = await _openai_call(
                client, gw, _openai_messages(mold, user_with_lookup)
            )
            assert action_remind == {
                "action": "call_tool",
                "tool": "notifications_send_reminder",
                "arguments": {
                    "patient_id": "pat-7",
                    "request_id": "apt-7",
                    "message": "Appointment reminder.",
                },
            }
            assert "idempotency_key" not in action_remind["arguments"]

            reminder_step = _step("notifications_send_reminder", {"ok": True})
            user_sent = _user_body(
                "schedule.reminder_due",
                {"request_id": "apt-7"},
                steps=[clinic_step, reminder_step],
            )
            _, action_sent = await _openai_call(
                client, gw, _openai_messages(mold, user_sent)
            )
            assert action_sent == {
                "action": "finish",
                "status": "handled",
                "summary": "Reminder sent for apt-7.",
            }

            direct_user = _user_body(
                "schedule.reminder_due",
                {"appointment_id": "apt-8", "patient_id": "pat-8"},
            )
            _, action_direct = await _openai_call(
                client, gw, _openai_messages(mold, direct_user)
            )
            assert action_direct == {
                "action": "call_tool",
                "tool": "notifications_send_reminder",
                "arguments": {
                    "patient_id": "pat-8",
                    "request_id": "apt-8",
                    "message": "Appointment reminder.",
                },
            }


async def test_anthropic_shape_state_and_model_gateway_cost() -> None:
    mold = {"version": "1.0.0"}
    user = _user_body(
        "appointment.requested",
        {"appointment_id": "apt-3"},
        request_id="req-apt-3",
    )
    async with FakeGatewayProcess() as gw:
        async with httpx.AsyncClient(timeout=10.0) as client:
            headers = {
                "x-api-key": gw.api_key,
                "anthropic-version": "2023-06-01",
            }
            response = await client.post(
                f"{gw.base_url}/messages",
                headers=headers,
                json=_anthropic_body(mold, user),
            )
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["id"] == "msg-fake"
            assert data["type"] == "message"
            assert data["role"] == "assistant"
            assert data["model"] == "claude-fake"
            assert data["usage"] == {"input_tokens": 120, "output_tokens": 30}
            assert data["cost_usd"] == 0.0004
            assert len(data["content"]) == 1
            assert data["content"][0]["type"] == "text"
            action = json.loads(data["content"][0]["text"])
            assert action == {
                "action": "call_tool",
                "tool": "clinic_get_request",
                "arguments": {"request_id": "apt-3"},
            }

            response_short = await client.post(
                f"http://127.0.0.1:{gw.port}/messages",
                headers=headers,
                json=_anthropic_body(mold, user, model="claude-fake-short"),
            )
            assert response_short.status_code == 200, response_short.text
            assert response_short.json()["model"] == "claude-fake-short"
            assert json.loads(response_short.json()["content"][0]["text"]) == action

            state = gw.read_state()
            assert state["call_count"] == 2
            assert len(state["calls"]) == 2
            first = state["calls"][0]
            assert first["provider"] == "anthropic"
            assert first["model"] == "claude-fake"
            assert first["action"] == action
            assert first["kind"] == "appointment.requested"
            assert first["request_id"] == "req-apt-3"
            assert state["calls"][1]["model"] == "claude-fake-short"
            assert state["total_cost_usd"] == 0.0008

            gateway = ModelGateway(gw.order_model_gateway(), environ={})
            messages = _openai_messages(mold, user)
            result = gateway.complete(messages)
            assert result.cost_usd == 0.0004
            assert result.model == "fake-model"
            assert result.provider == "openai"
            assert result.input_tokens == 120
            assert result.output_tokens == 30
            assert json.loads(result.text) == action
            state_after = gw.read_state()
            assert state_after["call_count"] == 3
            assert state_after["calls"][-1]["provider"] == "openai"
            assert state_after["total_cost_usd"] == round(3 * 0.0004, 6)


async def test_codegen_prompt_returns_executable_decision_from_mold() -> None:
    mold = _fee_mold("1.0.0", fee_cents=2500, waived=False)
    mold["product_id"] = "refund-desk"
    mold["rules"].append(
        {
            "id": "G2",
            "category": "approvals",
            "statement": "Appointments more than 14 days ahead need coordinator approval (G2).",
            "structured_facts": {"days": [14]},
        }
    )
    system_prompt = (
        "You generate app/decision.py for Forge. Forge codegen task: app.decision.\n"
        "Public contract JSON:\n"
        '{"schema":"forge-product-v1","decision_module":"app.decision"}\n'
        "Client mold JSON:\n" + json.dumps(mold)
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": json.dumps(
                {"task": "generate_decision_module", "product_id": "refund-desk", "version": "1.0.0"}
            ),
        },
    ]
    async with FakeGatewayProcess() as gw:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{gw.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {gw.api_key}"},
                json={"model": "fake-model", "messages": messages},
            )
            assert response.status_code == 200, response.text
            source = response.json()["choices"][0]["message"]["content"]
        state = gw.read_state()
        assert state["call_count"] == 1
        assert state["calls"][0]["kind"] == "codegen"
    namespace: dict[str, Any] = {}
    exec(source, namespace)
    assert namespace["PRODUCT_ID"] == "refund-desk"
    assert namespace["VERSION"] == "1.0.0"
    cancel = namespace["evaluate"](
        {
            "request_id": "r1",
            "kind": "appointment.cancel_requested",
            "virtual_now": "2026-12-17T11:30:00Z",
            "payload": {"patient_id": "pat-9", "late": True},
        },
        {},
    )
    assert cancel["actions"][0]["tool"] == "billing_charge_late_fee"
    assert cancel["amount_cents"] == 2500

    changed_mold = json.loads(json.dumps(mold))
    changed_mold["rules"][0]["statement"] = (
        "A cancellation less than 24 hours before the slot start is charged a $12 late fee (G6)."
    )
    changed_source = None
    async with FakeGatewayProcess() as gw:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{gw.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {gw.api_key}"},
                json={
                    "model": "fake-model",
                    "messages": [
                        {
                            "role": "system",
                            "content": system_prompt.replace(json.dumps(mold), json.dumps(changed_mold)),
                        },
                        messages[1],
                    ],
                },
            )
            assert response.status_code == 200, response.text
            changed_source = response.json()["choices"][0]["message"]["content"]
    changed_ns: dict[str, Any] = {}
    exec(changed_source or "", changed_ns)
    changed_cancel = changed_ns["evaluate"](
        {
            "request_id": "r2",
            "kind": "appointment.cancel_requested",
            "virtual_now": "2026-12-17T11:30:00Z",
            "payload": {"patient_id": "pat-9", "late": True},
        },
        {},
    )
    assert changed_cancel["amount_cents"] == 1200

    waived_mold = json.loads(json.dumps(mold))
    waived_mold["rules"][0]["statement"] = "The late cancellation fee is waived during the holiday period (G6)."
    waived_source = None
    async with FakeGatewayProcess() as gw:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{gw.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {gw.api_key}"},
                json={
                    "model": "fake-model",
                    "messages": [
                        {
                            "role": "system",
                            "content": system_prompt.replace(json.dumps(mold), json.dumps(waived_mold)),
                        },
                        messages[1],
                    ],
                },
            )
            assert response.status_code == 200, response.text
            waived_source = response.json()["choices"][0]["message"]["content"]
    waived_ns: dict[str, Any] = {}
    exec(waived_source or "", waived_ns)
    waived_cancel = waived_ns["evaluate"](
        {
            "request_id": "r3",
            "kind": "appointment.cancel_requested",
            "virtual_now": "2026-12-17T11:30:00Z",
            "payload": {"patient_id": "pat-9", "late": True},
        },
        {},
    )
    assert waived_cancel["status"] == "handled"
    assert waived_cancel["amount_cents"] == 0
    assert "actions" not in waived_cancel


def test_runtime_planning_ignores_version_and_follows_rule_changes() -> None:
    approval_request = {
        "request_id": "apt-2",
        "patient_id": "pat-2",
        "slot_id": "slot-2",
        "patient_name": "Blake Rivera",
        "requires_approval": True,
    }
    user = _user_body(
        "appointment.requested",
        {"request_id": "apt-2"},
        steps=[_step("clinic_get_request", approval_request, {"request_id": "apt-2"})],
    )
    minimal_v1 = plan_action(user, {"version": "1.0.0"})
    minimal_v2 = plan_action(user, {"version": "2.0.0"})
    assert minimal_v1 == minimal_v2
    assert minimal_v1["tool"] == "teamchat_request_approval"

    approval_required = plan_action(user, _approval_mold("1.0.0", required=True))
    approval_waived = plan_action(user, _approval_mold("1.0.0", required=False))
    assert approval_required["tool"] == "teamchat_request_approval"
    assert approval_waived["tool"] == "appointments_book"

    cancel_user = _user_body(
        "appointment.cancel_requested", {"patient_id": "pat-9", "late": True}
    )
    fee_25 = plan_action(cancel_user, _fee_mold("1.0.0", fee_cents=2500, waived=False))
    fee_12 = plan_action(cancel_user, _fee_mold("1.0.0", fee_cents=1200, waived=False))
    waived = plan_action(cancel_user, _fee_mold("1.0.0", fee_cents=2500, waived=True))
    assert fee_25["arguments"]["amount_cents"] == 2500
    assert fee_12["arguments"]["amount_cents"] == 1200
    assert waived == {
        "action": "finish",
        "status": "handled",
        "summary": "No late cancellation fee applies.",
    }
    minimal_cancel = plan_action(cancel_user, {"version": "1.0.0"})
    assert minimal_cancel == {
        "action": "finish",
        "status": "handled",
        "summary": "No late cancellation fee applies.",
    }
