from __future__ import annotations

import httpx
import pytest

from harness.integrations.world import WorldClient, WorldToolError
from harness.runtime.world_tools import WorldBusinessError, WorldTools
from harness.sim.generic_world import GenericWorldProcess


async def test_generic_world_health_and_initial_state():
    async with GenericWorldProcess() as world:
        response = httpx.get(world.health_url, timeout=2.0)
        assert response.status_code == 200
        assert response.json()["status"] == "ok"

        assert world.world_payload() == {
            "mcp_url": world.mcp_url,
            "factory_token": world.factory_token,
            "app_token": world.app_token,
            "expires_at": "2026-12-20T00:00:00Z",
        }

        state = world.read_state()
        assert state["scenario"] == "harbor-clinic"
        assert state["client_name"] == "Harbor Clinic"
        assert state["phase"] == "build"
        assert state["virtual_now"] == "2026-12-17T08:00:00Z"
        assert state["questions"] == []
        assert state["releases"] == []
        assert state["changes_live"] == []

        for role in ("practice", "live"):
            store = state[role]
            for key in ("requests", "bookings", "waitlist", "charges", "notifications", "approvals", "sequences"):
                assert key in store
            assert set(store["requests"]) == {"apt-1", "apt-2", "apt-3"}
            assert store["requests"]["apt-1"]["patient_name"] == "Avery Stone"
            assert store["requests"]["apt-1"]["requires_approval"] is False
            assert store["requests"]["apt-2"]["requires_approval"] is True
            assert store["requests"]["apt-3"]["slot_start"] == "2026-12-19T14:00:00Z"
            assert store["bookings"] == {}
            assert store["waitlist"] == {}
            assert store["charges"] == {}
            assert store["notifications"] == {}
            assert store["approvals"] == {}


async def test_generic_world_brief_questions_and_clock():
    async with GenericWorldProcess() as world:
        tools = WorldTools(world.mcp_url, world.factory_token, timeout_seconds=10)

        brief = await tools.call_tool("world_brief", {})
        assert brief["client_name"] == "Harbor Clinic"
        assert "300 appointment requests" in brief["request_text"]
        assert "Halden" not in brief["request_text"]
        assert "refund" not in brief["request_text"].lower()
        assert [person["person_id"] for person in brief["people"]] == ["maya", "devon", "nina", "omar"]
        assert brief["people"][0]["name"] == "Maya Patel"
        assert brief["services"] == ["clinic", "appointments", "notifications", "billing", "teamchat"]

        answer = await tools.call_tool(
            "world_ask", {"person_id": "maya", "question": "How do bookings work?"}
        )
        assert answer["person_id"] == "maya"
        assert answer["question"] == "How do bookings work?"
        assert "14 days" in answer["answer"]
        assert "G1" in answer["answer"]

        late_fee = await tools.call_tool(
            "world_ask", {"person_id": "nina", "question": "What is the late fee?"}
        )
        assert "$25" in late_fee["answer"]
        assert "G6" in late_fee["answer"]

        generic = await tools.call_tool(
            "world_ask", {"person_id": "unknown", "question": "Anything?"}
        )
        assert "specific details" in generic["answer"]

        state = world.read_state()
        assert state["questions"] == [
            {"person_id": "maya", "question": "How do bookings work?"},
            {"person_id": "nina", "question": "What is the late fee?"},
            {"person_id": "unknown", "question": "Anything?"},
        ]

        clock = await tools.call_tool("world_clock", {})
        assert clock == {"virtual_now": "2026-12-17T08:00:00Z", "phase": "build"}


async def test_generic_world_release_flow_and_factory_only_tools():
    async with GenericWorldProcess() as world:
        factory = WorldTools(world.mcp_url, world.factory_token, timeout_seconds=10)
        app = WorldTools(world.mcp_url, world.app_token, timeout_seconds=10)

        assert (await factory.call_tool("practice_reset", {}))["ok"] is True
        with pytest.raises(WorldBusinessError):
            await app.call_tool("practice_reset", {})

        with pytest.raises(WorldBusinessError):
            await factory.call_tool(
                "mark_build_complete",
                {"order_id": "order-bad", "release": {"product_id": "p", "version": "1.0.0"}},
            )

        release = {
            "product_id": "harbor-clinic",
            "version": "1.0.0",
            "repo_url": "file:///tmp/repo",
            "commit_sha": "a" * 40,
        }
        marked = await factory.call_tool(
            "mark_build_complete", {"order_id": "order-1", "release": release}
        )
        assert marked["ok"] is True
        assert marked["phase"] == "shift"

        clock = await app.call_tool("world_clock", {})
        assert clock == {"virtual_now": "2026-12-17T09:00:00Z", "phase": "shift"}

        changed = await factory.call_tool(
            "report_change_live",
            {"order_id": "order-change", "version": "2.0.0", "commit_sha": "b" * 40},
        )
        assert changed["ok"] is True
        with pytest.raises(WorldBusinessError):
            await app.call_tool(
                "report_change_live",
                {"order_id": "order-change", "version": "2.0.0", "commit_sha": "b" * 40},
            )

        state = world.read_state()
        assert state["releases"] == [{"order_id": "order-1", "release": release}]
        assert state["changes_live"] == [
            {"order_id": "order-change", "version": "2.0.0", "commit_sha": "b" * 40}
        ]


async def test_generic_world_service_tools_and_idempotency():
    async with GenericWorldProcess() as world:
        factory = WorldClient(world.mcp_url, world.factory_token, timeout_seconds=10)
        app = WorldClient(world.mcp_url, world.app_token, timeout_seconds=10)

        names = {tool["name"] for tool in await factory.list_tools()}
        assert {
            "world_brief",
            "world_ask",
            "world_clock",
            "practice_reset",
            "mark_build_complete",
            "report_change_live",
            "clinic_get_request",
            "appointments_book",
            "appointments_waitlist",
            "billing_charge_late_fee",
            "notifications_send_confirmation",
            "notifications_send_reminder",
            "teamchat_request_approval",
        } <= names

        request = await factory.call_tool("clinic_get_request", {"request_id": "apt-1"})
        assert request["request_id"] == "apt-1"
        assert request["patient_id"] == "pat-1"
        assert request["patient_name"] == "Avery Stone"
        assert request["slot_id"] == "slot-1"
        assert request["status"] == "open"
        with pytest.raises(WorldToolError):
            await factory.call_tool("clinic_get_request", {"request_id": "missing"})

        book_args = {
            "patient_id": "pat-1",
            "slot_id": "slot-1",
            "idempotency_key": "book-key-1",
            "request_id": "apt-1",
        }
        first = await app.call_tool("appointments_book", book_args)
        duplicate = await app.call_tool("appointments_book", book_args)
        assert first == duplicate
        assert first["ok"] is True
        assert first["booking_id"] == "bk-1"
        assert first["request_id"] == "apt-1"

        second = await app.call_tool(
            "appointments_book",
            {
                "patient_id": "pat-3",
                "slot_id": "slot-3",
                "idempotency_key": "book-key-2",
                "request_id": "apt-3",
            },
        )
        assert second["booking_id"] == "bk-2"

        practice_booking = await factory.call_tool("appointments_book", book_args)
        assert practice_booking["booking_id"] == "bk-1"

        wait_args = {
            "patient_id": "pat-2",
            "slot_id": "slot-2",
            "idempotency_key": "wait-key-1",
            "reason": "no slot available",
        }
        wait = await app.call_tool("appointments_waitlist", wait_args)
        assert wait["waitlist_id"] == "wl-1"
        assert await app.call_tool("appointments_waitlist", wait_args) == wait

        charge_args = {
            "patient_id": "pat-1",
            "amount_cents": 2500,
            "idempotency_key": "charge-key-1",
            "reason": "G6 late cancellation",
        }
        charge = await app.call_tool("billing_charge_late_fee", charge_args)
        assert charge["charge_id"] == "ch-1"
        assert charge["amount_cents"] == 2500
        assert await app.call_tool("billing_charge_late_fee", charge_args) == charge

        confirmation_args = {
            "patient_id": "pat-1",
            "booking_id": "bk-1",
            "idempotency_key": "notify-key-1",
            "message": "Appointment confirmed",
        }
        confirmation = await app.call_tool("notifications_send_confirmation", confirmation_args)
        assert confirmation["notification_id"] == "nt-1"
        assert await app.call_tool("notifications_send_confirmation", confirmation_args) == confirmation

        reminder_args = {
            "patient_id": "pat-1",
            "request_id": "apt-1",
            "idempotency_key": "notify-key-2",
            "message": "Reminder",
        }
        reminder = await app.call_tool("notifications_send_reminder", reminder_args)
        assert reminder["notification_id"] == "nt-r-1"
        assert await app.call_tool("notifications_send_reminder", reminder_args) == reminder

        approval_args = {
            "channel": "#scheduling-approvals",
            "summary": "Booking more than 14 days ahead",
            "amount_cents": 0,
            "idempotency_key": "approval-key-1",
        }
        approval = await app.call_tool("teamchat_request_approval", approval_args)
        assert approval["approval_id"] == "ap-1"
        assert approval["status"] == "pending"
        assert await app.call_tool("teamchat_request_approval", approval_args) == approval

        state = world.read_state()
        assert len(state["live"]["bookings"]) == 2
        assert len(state["practice"]["bookings"]) == 1
        assert state["live"]["bookings"]["book-key-1"] == first
        assert len(state["live"]["waitlist"]) == 1
        assert len(state["live"]["charges"]) == 1
        assert state["live"]["notifications"]["notify-key-1"] == confirmation
        assert state["live"]["notifications"]["notify-key-2"] == reminder
        assert len(state["live"]["approvals"]) == 1
        assert state["live"]["approvals"]["approval-key-1"] == approval

        await factory.practice_reset()
        state = world.read_state()
        assert state["practice"]["bookings"] == {}
        assert set(state["practice"]["requests"]) == {"apt-1", "apt-2", "apt-3"}
        assert len(state["live"]["bookings"]) == 2
        assert len(state["live"]["charges"]) == 1
