from __future__ import annotations

import asyncio
import json
import time

import pytest

from harness.sim.contract_check import ContractCheckError, FrontDoorClient, LocalWorld
from harness.sim.fake_model_gateway import FakeGatewayProcess
from harness.storage.database import Database
from tests.helpers import HarnessProcess, TEST_SECRET, free_port


async def _wait_for_state(client: FrontDoorClient, order_id: str, targets: set[str], timeout: float = 25.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = await client.call_tool("order_status", {"order_id": order_id}, timeout=5.0)
        if last["state"] in targets:
            return last
        await asyncio.sleep(0.1)
    raise AssertionError(f"order {order_id} never reached {targets}; last={last}")


def _world_payload(world: LocalWorld) -> dict:
    return {
        "mcp_url": world.mcp_url,
        "factory_token": world.factory_token,
        "app_token": world.app_token,
        "expires_at": "2026-12-20T00:00:00Z",
    }


async def test_state_and_deliveries_survive_process_restart(tmp_path):
    work = tmp_path / "work"
    async with LocalWorld() as world, FakeGatewayProcess() as gateway:
        payload = {
            "order_id": "persist-new",
            "run_id": "run-persist",
            "kind": "new_product",
            "product_id": "persist-prod",
            "client_name": "Halden Trail",
            "request_text": "Persistent refund desk",
            "world": _world_payload(world),
            "virtual_now": "2026-12-14T08:00:00Z",
        }
        gateway_env = gateway.openai_env()
        server1 = HarnessProcess(work, extra_env=gateway_env)
        server1.start()
        try:
            async with FrontDoorClient(server1.mcp_url, TEST_SECRET) as client:
                accepted = await client.call_tool("submit_order", payload, timeout=10)
                assert accepted == {
                    "accepted": True,
                    "product_id": "persist-prod",
                    "message": accepted["message"],
                }
                status = await _wait_for_state(client, "persist-new", {"live", "failed"})
                assert status["state"] == "live", status
                release = status["release"]
                assert release == "1.0.0"

                deliver_args = {
                    "product_id": "persist-prod",
                    "request_id": "persist-req-1",
                    "kind": "ticket.created",
                    "virtual_now": "2026-12-14T09:05:00Z",
                    "payload": {"message": "first delivery"},
                }
                first = await client.call_tool("deliver", deliver_args, timeout=15)
                assert first["status"] == "handled"
                assert first["served_by_version"] == "1.0.0"

                # Same request_id with different payload still returns the first result.
                altered = {**deliver_args, "payload": {"message": "altered payload"}}
                again = await client.call_tool("deliver", altered, timeout=15)
                assert again == first

            deliveries_path = work / "deliveries" / "run-persist" / "deliveries.jsonl"
            assert len(deliveries_path.read_text(encoding="utf-8").splitlines()) == 1
        finally:
            server1.stop()

        # Restart the harness on a new port against the same workspace/database.
        server2 = HarnessProcess(work, extra_env=gateway_env)
        server2.start()
        try:
            async with FrontDoorClient(server2.mcp_url, TEST_SECRET) as client:
                status = await client.call_tool("order_status", {"order_id": "persist-new"}, timeout=5)
                assert status["state"] == "live"
                assert status["release"] == release

                duplicate = await client.call_tool("deliver", deliver_args, timeout=15)
                assert duplicate == first
                assert len(deliveries_path.read_text(encoding="utf-8").splitlines()) == 1

                # A new delivery works after restart: the active release process is reconciled.
                fresh_args = {**deliver_args, "request_id": "persist-req-2"}
                fresh = await client.call_tool("deliver", fresh_args, timeout=15)
                assert fresh["status"] == "handled"
                assert fresh["served_by_version"] == "1.0.0"
                assert fresh["request_id"] == "persist-req-2"

                # Duplicate order after restart is still one order and one release, with the same answer.
                dup_order = await client.call_tool("submit_order", payload, timeout=10)
                assert dup_order == accepted
                assert dup_order["accepted"] is True
                assert dup_order["product_id"] == "persist-prod"

            state = world.read_state()
            assert len([r for r in state["releases"] if r["order_id"] == "persist-new"]) == 1
            assert len(deliveries_path.read_text(encoding="utf-8").splitlines()) == 2
        finally:
            server2.stop()

    db = Database(work / "harness.db")
    await db.initialize()
    try:
        assert await db.count_orders() == 1
        deliveries = await db.list_deliveries()
        assert [d["request_id"] for d in deliveries] == ["persist-req-1", "persist-req-2"]
    finally:
        await db.close()


async def test_interrupted_order_resumes_from_persisted_state(tmp_path):
    work = tmp_path / "work"
    async with LocalWorld() as world, FakeGatewayProcess() as gateway:
        db = Database(work / "harness.db")
        await db.initialize()
        try:
            order, created = await db.submit_order_atomic(
                order_id="resume-1",
                run_id="run-resume",
                kind="new_product",
                product_id="resume-prod",
                client_name="Halden Trail",
                request_text="Resume this order after a crash",
                world=_world_payload(world),
                model_gateway=None,
                virtual_now="2026-12-14T08:00:00Z",
            )
            assert created is True
            # Simulate a process that died after transitioning into 'building'.
            await db.update_order("resume-1", state="building", stage="implementation", note="interrupted")
        finally:
            await db.close()

        server = HarnessProcess(work, extra_env=gateway.openai_env())
        server.start()
        try:
            async with FrontDoorClient(server.mcp_url, TEST_SECRET) as client:
                status = await _wait_for_state(client, "resume-1", {"live", "failed"})
                assert status["state"] == "live", status
                assert status["release"] == "1.0.0"

                delivered = await client.call_tool(
                    "deliver",
                    {
                        "product_id": "resume-prod",
                        "request_id": "resume-req-1",
                        "kind": "ticket.created",
                        "virtual_now": "2026-12-14T09:05:00Z",
                        "payload": {"message": "after resume"},
                    },
                    timeout=15,
                )
                assert delivered["status"] == "handled"
                assert delivered["served_by_version"] == "1.0.0"

            state = world.read_state()
            releases = [r for r in state["releases"] if r["order_id"] == "resume-1"]
            assert len(releases) == 1
            assert releases[0]["release"]["version"] == "1.0.0"
        finally:
            server.stop()

    db = Database(work / "harness.db")
    await db.initialize()
    try:
        stages = [row["stage"] for row in await db.list_stage_runs("run-resume")]
        # Discovery was already finished before the simulated crash.
        assert stages == ["build", "test", "deploy"]
    finally:
        await db.close()


async def test_concurrent_duplicate_submit_orders_create_one_order(tmp_path):
    work = tmp_path / "work"
    async with LocalWorld() as world, FakeGatewayProcess() as gateway:
        payload = {
            "order_id": "concurrent-1",
            "run_id": "run-concurrent",
            "kind": "new_product",
            "product_id": "concurrent-prod",
            "client_name": "Halden Trail",
            "request_text": "Submitted twice at the same time",
            "world": _world_payload(world),
            "virtual_now": "2026-12-14T08:00:00Z",
        }
        server = HarnessProcess(work, extra_env=gateway.openai_env())
        server.start()
        try:
            async with FrontDoorClient(server.mcp_url, TEST_SECRET) as c1, FrontDoorClient(
                server.mcp_url, TEST_SECRET
            ) as c2:
                first, second = await asyncio.gather(
                    c1.call_tool("submit_order", payload, timeout=10),
                    c2.call_tool("submit_order", payload, timeout=10),
                )
                assert first["accepted"] is True and second["accepted"] is True
                assert first == second
                assert first["product_id"] == second["product_id"] == "concurrent-prod"
                status = await _wait_for_state(c1, "concurrent-1", {"live", "failed"})
                assert status["state"] == "live", status

            state = world.read_state()
            assert len([r for r in state["releases"] if r["order_id"] == "concurrent-1"]) == 1
        finally:
            server.stop()

    db = Database(work / "harness.db")
    await db.initialize()
    try:
        assert await db.count_orders() == 1
    finally:
        await db.close()


async def test_unreachable_world_marks_order_failed_at_discovery(tmp_path):
    work = tmp_path / "work"
    dead_port = free_port()
    payload = {
        "order_id": "fail-order",
        "run_id": "run-fail",
        "kind": "new_product",
        "product_id": "fail-prod",
        "client_name": "Halden Trail",
        "request_text": "World is unreachable",
        "world": {
            "mcp_url": f"http://127.0.0.1:{dead_port}/mcp",
            "factory_token": "some-factory-token",
            "app_token": "some-app-token",
            "expires_at": "2026-12-20T00:00:00Z",
        },
        "virtual_now": "2026-12-14T08:00:00Z",
    }
    async with FakeGatewayProcess() as gateway:
        server = HarnessProcess(
            work,
            extra_env={
                "WORLD_RETRIES": "1",
                "WORLD_CALL_TIMEOUT_SECONDS": "1",
                "WORKER_POLL_SECONDS": "0.1",
                **gateway.openai_env(),
            },
        )
        server.start()
        try:
            async with FrontDoorClient(server.mcp_url, TEST_SECRET) as client:
                accepted = await client.call_tool("submit_order", payload, timeout=10)
                assert accepted["accepted"] is True
                status = await _wait_for_state(client, "fail-order", {"live", "failed"}, timeout=20)
                assert status["state"] == "failed", status
                assert status["stage"] == "failed"
                assert status["note"]

                with pytest.raises(ContractCheckError):
                    await client.call_tool("order_status", {"order_id": "nope"}, timeout=5)

                with pytest.raises(ContractCheckError):
                    await client.call_tool(
                        "submit_order",
                        {
                            **payload,
                            "order_id": "bad-change",
                            "kind": "change",
                            "product_id": "does-not-exist",
                        },
                        timeout=10,
                    )
        finally:
            server.stop()

    stages_path = work / "ledger" / "run-fail" / "stages.jsonl"
    stages = [json.loads(line) for line in stages_path.read_text(encoding="utf-8").splitlines()]
    assert stages[-1]["outcome"] == "failed"
    # An unreachable world fails discovery before codegen can build an empty mold.
    assert stages[-1]["stage"] == "discover"
