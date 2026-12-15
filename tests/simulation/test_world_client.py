from __future__ import annotations

import pytest

from harness.integrations.world import WorldClient, WorldClientError, WorldToolError
from harness.sim.contract_check import LocalWorld


async def test_world_tools_and_dynamic_discovery():
    async with LocalWorld() as world:
        client = WorldClient(world.mcp_url, world.factory_token, timeout_seconds=10)
        tools = await client.list_tools()
        names = {tool["name"] for tool in tools}
        assert {
            "world_brief",
            "world_ask",
            "world_clock",
            "practice_reset",
            "mark_build_complete",
            "report_change_live",
        } <= names
        # Scenario services are discoverable dynamically, as the brief promises.
        assert {"helpdesk_get_ticket", "payments_refund", "teamchat_request_approval"} <= names
        assert all("inputSchema" in tool or "input_schema" in tool for tool in tools)

        brief = await client.world_brief()
        assert brief["client_name"] == "Halden Trail"
        assert {p["person_id"] for p in brief["people"]} == {"rosa", "tomas", "ivy", "sam"}

        answer = await client.world_ask("rosa", "What does success look like?")
        assert answer["person_id"] == "rosa"
        assert "70%" in answer["answer"]

        clock = await client.world_clock()
        assert clock["phase"] == "build" and clock["virtual_now"]

        assert (await client.practice_reset())["ok"] is True

        release = {
            "product_id": "halden-trail",
            "version": "1.0.0",
            "repo_url": "file:///tmp/repo",
            "commit_sha": "a" * 40,
            "notes": "test release",
        }
        assert (await client.mark_build_complete("order-1", release))["ok"] is True
        clock = await client.world_clock()
        assert clock["phase"] == "shift"

        assert (await client.report_change_live("order-change", "2.0.0", "b" * 40))["ok"] is True
        state = world.read_state()
        assert len(state["releases"]) == 1
        assert state["releases"][0]["release"]["commit_sha"] == "a" * 40
        assert state["changes_live"][0]["version"] == "2.0.0"

        # Missing required release fields are rejected by the world.
        with pytest.raises(WorldToolError):
            await client.mark_build_complete("order-2", {"product_id": "p", "version": "1"})


async def test_world_question_budget():
    async with LocalWorld() as world:
        client = WorldClient(world.mcp_url, world.factory_token, timeout_seconds=10)
        for index in range(60):
            await client.world_ask("ivy", f"question {index}")
        with pytest.raises(WorldToolError):
            await client.world_ask("ivy", "one too many")
        assert len(world.read_state()["questions"]) == 60


async def test_practice_and_live_service_copies_are_separate_and_idempotent():
    async with LocalWorld() as world:
        factory = WorldClient(world.mcp_url, world.factory_token, timeout_seconds=10)
        app = WorldClient(world.mcp_url, world.app_token, timeout_seconds=10)

        first = await factory.call_tool(
            "payments_refund",
            {"order_id": "o-1", "amount_cents": 17200, "idempotency_key": "k-1", "reason": "R1"},
        )
        duplicate = await factory.call_tool(
            "payments_refund",
            {"order_id": "o-1", "amount_cents": 17200, "idempotency_key": "k-1", "reason": "R1"},
        )
        assert first == duplicate
        assert first["refund_id"] == "rf-1"

        live_refund = await app.call_tool(
            "payments_refund",
            {"order_id": "o-1", "amount_cents": 17200, "idempotency_key": "k-live"},
        )
        assert live_refund["refund_id"] == "rf-1"  # separate live store

        approval = await app.call_tool(
            "teamchat_request_approval",
            {
                "channel": "#refund-approvals",
                "summary": "Refund $412",
                "amount_cents": 41200,
                "idempotency_key": "approval-1",
            },
        )
        assert approval["approval_id"] == "ap-1" and approval["status"] == "pending"

        state = world.read_state()
        assert len(state["practice"]["refunds"]) == 1
        assert len(state["live"]["refunds"]) == 1
        assert len(state["live"]["approvals"]) == 1

        # Practice reset clears only the practice copy.
        await factory.practice_reset()
        state = world.read_state()
        assert state["practice"]["refunds"] == {}
        assert len(state["live"]["refunds"]) == 1


async def test_world_rejects_bad_token_and_wrong_role():
    async with LocalWorld() as world:
        bad = WorldClient(world.mcp_url, "not-a-valid-token", timeout_seconds=5)
        with pytest.raises(WorldClientError):
            await bad.world_brief()

        app = WorldClient(world.mcp_url, world.app_token, timeout_seconds=10)
        # App token may read the clock, but cannot call factory-only tools.
        assert (await app.world_clock())["phase"] == "build"
        with pytest.raises(WorldToolError):
            await app.practice_reset()
        with pytest.raises(WorldToolError):
            await app.mark_build_complete(
                "o", {"product_id": "p", "version": "1", "repo_url": "file:///r", "commit_sha": "a" * 40}
            )
