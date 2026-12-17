from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import time
import uuid

import httpx

from harness.mcp.authentication import build_webhook_headers
from harness.sim.contract_check import FrontDoorClient
from harness.sim.fake_model_gateway import FakeGatewayProcess
from harness.sim.generic_world import GenericWorldProcess
from harness.storage.database import Database
from tests.helpers import TEST_SECRET, HarnessProcess

WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"harbor-clinic-webhook-key-4321").decode("ascii")
CHANGE_TEXT = (
    "Holiday schedule change: appointments more than 14 days ahead no longer need coordinator "
    "approval, and the late cancellation fee is waived during the holiday period. "
    "Everything else stays the same."
)


async def _wait_for_state(client: FrontDoorClient, order_id: str, targets: set[str], timeout: float = 45.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = await client.call_tool("order_status", {"order_id": order_id}, timeout=5.0)
        if last["state"] in targets:
            return last
        await asyncio.sleep(0.1)
    raise AssertionError(f"order {order_id} never reached {targets}; last={last}")


async def _wait_for_world(world: GenericWorldProcess, predicate, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    state = world.read_state()
    while time.monotonic() < deadline:
        state = world.read_state()
        if predicate(state):
            return state
        await asyncio.sleep(0.1)
    raise AssertionError(f"world state condition not met; state={json.dumps(state)[:2000]}")


async def test_nonhalden_order_rehearsal_delivery_approval_and_change(tmp_path):
    work = tmp_path / "work"
    suffix = uuid.uuid4().hex[:8]
    run_id = f"run-harbor-{suffix}"
    new_order_id = f"harbor-new-{suffix}"
    change_order_id = f"harbor-change-{suffix}"

    async with GenericWorldProcess() as world, FakeGatewayProcess() as gateway:
        world_payload = {**world.world_payload(), "webhook_secret": WEBHOOK_SECRET}
        server = HarnessProcess(work, extra_env=gateway.openai_env())
        server.extra_env["HARNESS_PUBLIC_URL"] = server.base_url
        server.start()
        try:
            async with FrontDoorClient(server.mcp_url, TEST_SECRET) as client:
                accepted = await client.call_tool(
                    "submit_order",
                    {
                        "order_id": new_order_id,
                        "run_id": run_id,
                        "kind": "new_product",
                        "client_name": "Harbor Clinic",
                        "request_text": (
                            "Harbor Clinic needs software that reads each appointment request, "
                            "checks the slot, books routine appointments, asks for coordinator "
                            "approval when needed, sends confirmations, and handles late "
                            "cancellations and reminders."
                        ),
                        "world": world_payload,
                        "virtual_now": "2026-12-17T08:00:00Z",
                    },
                    timeout=10,
                )
                assert accepted["accepted"] is True
                product_id = accepted["product_id"]
                assert isinstance(product_id, str) and product_id

                status_v1 = await _wait_for_state(client, new_order_id, {"live", "failed"})
                assert status_v1["state"] == "live", f"{status_v1}\nserver logs:\n{server.logs()}"
                assert status_v1["release"] == "1.0.0"

                world_state_v1 = world.read_state()
                releases_v1 = [
                    entry["release"]
                    for entry in world_state_v1["releases"]
                    if entry.get("order_id") == new_order_id
                ]
                assert len(releases_v1) == 1
                release_v1 = releases_v1[0]
                assert release_v1["version"] == "1.0.0"
                assert release_v1["product_id"] == product_id
                assert release_v1["repo_url"].startswith("https://")
                assert release_v1["commit_sha"]

                apt1_args = {
                    "product_id": product_id,
                    "request_id": "req-apt-1",
                    "kind": "appointment.requested",
                    "virtual_now": "2026-12-17T09:05:00Z",
                    "payload": {"request_id": "apt-1"},
                }
                first = await client.call_tool("deliver", apt1_args, timeout=60)
                assert first["request_id"] == "req-apt-1"
                assert first["status"] == "handled", first
                assert first["served_by_version"] == "1.0.0"
                assert isinstance(first.get("summary"), str)
                assert not first["summary"].startswith("Placeholder app")

                live = world.read_state()["live"]
                assert len(live["bookings"]) == 1
                booking_one = next(iter(live["bookings"].values()))
                assert booking_one["patient_id"] == "pat-1"
                assert booking_one["slot_id"] == "slot-1"
                assert booking_one["request_id"] == "apt-1"
                assert len(live["notifications"]) == 1
                confirmation_one = next(iter(live["notifications"].values()))
                assert confirmation_one["patient_id"] == "pat-1"
                assert confirmation_one["booking_id"] == booking_one["booking_id"]
                assert live["approvals"] == {}
                assert live["charges"] == {}

                calls_before_duplicate = gateway.read_state()["call_count"]
                duplicate = await client.call_tool("deliver", apt1_args, timeout=60)
                assert duplicate == first
                assert len(world.read_state()["live"]["bookings"]) == 1
                assert gateway.read_state()["call_count"] == calls_before_duplicate

                deferred = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-apt-2",
                        "kind": "appointment.requested",
                        "virtual_now": "2026-12-17T10:00:00Z",
                        "payload": {"request_id": "apt-2"},
                    },
                    timeout=60,
                )
                assert deferred["status"] == "deferred", deferred
                assert deferred["served_by_version"] == "1.0.0"
                live = world.read_state()["live"]
                assert len(live["bookings"]) == 1
                assert all(item.get("request_id") != "apt-2" for item in live["bookings"].values())
                assert len(live["approvals"]) == 1
                approval = next(iter(live["approvals"].values()))
                assert approval["status"] == "pending"
                approval_id = approval["approval_id"]
                assert approval_id == "ap-1"

                webhook_body = json.dumps(
                    {
                        "type": "approval.decided",
                        "data": {
                            "approval_id": approval_id,
                            "decision": "approved",
                            "event_id": "evt-appr-1",
                            "by": "Maya Patel",
                            "subject": "apt-2",
                        },
                    }
                ).encode("utf-8")
                webhook_id = f"msg-appr-{suffix}"
                headers = build_webhook_headers(
                    WEBHOOK_SECRET, webhook_body, webhook_id=webhook_id
                )
                headers["content-type"] = "application/json"
                webhook_url = f"{server.base_url}/hooks/{product_id}"

                async with httpx.AsyncClient(timeout=30.0) as http:
                    webhook_response = await http.post(
                        webhook_url, content=webhook_body, headers=headers
                    )
                assert webhook_response.status_code == 200, webhook_response.text
                webhook_result = webhook_response.json()
                assert webhook_result["ok"] is True
                assert webhook_result["status"] == "handled", webhook_result
                assert webhook_result["approval_id"] == approval_id

                world_state_after_approval = await _wait_for_world(
                    world,
                    lambda state: len(state["live"]["bookings"]) == 2
                    and len(state["live"]["notifications"]) == 2,
                )
                live = world_state_after_approval["live"]
                assert len(live["bookings"]) == 2
                assert {item["request_id"] for item in live["bookings"].values()} == {
                    "apt-1",
                    "apt-2",
                }
                booking_two = next(
                    item for item in live["bookings"].values() if item["request_id"] == "apt-2"
                )
                assert booking_two["patient_id"] == "pat-2"
                assert booking_two["slot_id"] == "slot-2"
                assert len(live["notifications"]) == 2
                confirmation_two = next(
                    item
                    for item in live["notifications"].values()
                    if item.get("booking_id") == booking_two["booking_id"]
                )
                assert confirmation_two["patient_id"] == "pat-2"

                calls_after_approval = gateway.read_state()["call_count"]
                async with httpx.AsyncClient(timeout=30.0) as http:
                    duplicate_webhook_response = await http.post(
                        webhook_url, content=webhook_body, headers=headers
                    )
                assert duplicate_webhook_response.status_code == 200, duplicate_webhook_response.text
                duplicate_webhook = duplicate_webhook_response.json()
                assert duplicate_webhook["ok"] is True
                assert duplicate_webhook["status"] == "handled"
                assert duplicate_webhook["approval_id"] == approval_id
                assert len(world.read_state()["live"]["bookings"]) == 2
                assert gateway.read_state()["call_count"] == calls_after_approval

                reminder = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-rem-1",
                        "kind": "schedule.reminder_due",
                        "virtual_now": "2026-12-17T11:00:00Z",
                        "payload": {"request_id": "apt-1"},
                    },
                    timeout=60,
                )
                assert reminder["status"] == "handled", reminder
                assert reminder["served_by_version"] == "1.0.0"
                notifications = list(world.read_state()["live"]["notifications"].values())
                reminders = [item for item in notifications if item.get("request_id") == "apt-1"]
                assert len(reminders) == 1
                assert reminders[0]["patient_id"] == "pat-1"

                cancel_v1 = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-cancel-v1",
                        "kind": "appointment.cancel_requested",
                        "virtual_now": "2026-12-17T11:30:00Z",
                        "payload": {"patient_id": "pat-9", "late": True},
                    },
                    timeout=60,
                )
                assert cancel_v1["status"] == "handled", cancel_v1
                assert cancel_v1["served_by_version"] == "1.0.0"
                charges = world.read_state()["live"]["charges"]
                assert len(charges) == 1
                charge_one = next(iter(charges.values()))
                assert charge_one["patient_id"] == "pat-9"
                assert charge_one["amount_cents"] == 2500

                accepted_change = await client.call_tool(
                    "submit_order",
                    {
                        "order_id": change_order_id,
                        "run_id": run_id,
                        "kind": "change",
                        "product_id": product_id,
                        "client_name": "Harbor Clinic",
                        "request_text": CHANGE_TEXT,
                        "world": world_payload,
                        "virtual_now": "2026-12-17T12:00:00Z",
                    },
                    timeout=10,
                )
                assert accepted_change["accepted"] is True
                assert accepted_change["product_id"] == product_id

                status_v2 = await _wait_for_state(client, change_order_id, {"live", "failed"})
                assert status_v2["state"] == "live", f"{status_v2}\nserver logs:\n{server.logs()}"
                assert status_v2["release"] == "2.0.0"
                world_state_v2 = world.read_state()
                changes_live = [
                    item
                    for item in world_state_v2["changes_live"]
                    if item.get("order_id") == change_order_id
                ]
                assert len(changes_live) == 1
                assert changes_live[0]["version"] == "2.0.0"
                change_commit = changes_live[0]["commit_sha"]
                assert change_commit
                assert change_commit != release_v1["commit_sha"]

                cancel_v2 = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-cancel-v2",
                        "kind": "appointment.cancel_requested",
                        "virtual_now": "2026-12-17T12:30:00Z",
                        "payload": {"patient_id": "pat-10", "late": True},
                    },
                    timeout=60,
                )
                assert cancel_v2["status"] == "handled", cancel_v2
                assert cancel_v2["served_by_version"] == "2.0.0"
                charges_v2 = world.read_state()["live"]["charges"]
                assert len(charges_v2) == 1
                assert all(item.get("patient_id") != "pat-10" for item in charges_v2.values())

                apt2_v2 = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-apt-2-v2",
                        "kind": "appointment.requested",
                        "virtual_now": "2026-12-17T13:00:00Z",
                        "payload": {"request_id": "apt-2"},
                    },
                    timeout=60,
                )
                assert apt2_v2["status"] == "handled", apt2_v2
                assert apt2_v2["served_by_version"] == "2.0.0"
                live_v2 = world.read_state()["live"]
                assert len(live_v2["bookings"]) == 3
                assert any(
                    item["patient_id"] == "pat-2"
                    and item["slot_id"] == "slot-2"
                    and item["booking_id"] != booking_two["booking_id"]
                    for item in live_v2["bookings"].values()
                )
                assert len(live_v2["notifications"]) == 4
        finally:
            server.stop()

        db = Database(work / "harness.db")
        await db.initialize()
        try:
            mold_rows = await db.list_molds(product_id)
            deliveries = await db.list_deliveries(product_id)
            stage_runs = await db.list_stage_runs(run_id)
            model_calls = await db._fetchall("SELECT * FROM model_calls")
        finally:
            await db.close()

        assert [row["version"] for row in mold_rows] == ["1.0.0", "2.0.0"]
        assert model_calls
        for row in model_calls:
            assert row["model"] == "fake-model"
            assert row["input_tokens"] > 0
            assert row["output_tokens"] > 0
            assert row["cost_usd"] > 0

        deliveries_by_request = {row["request_id"]: row for row in deliveries}
        assert set(deliveries_by_request) == {
            "req-apt-1",
            "req-apt-2",
            "req-rem-1",
            "req-cancel-v1",
            "req-cancel-v2",
            "req-apt-2-v2",
        }
        assert deliveries_by_request["req-apt-1"]["status"] == "handled"
        assert deliveries_by_request["req-apt-1"]["served_by_version"] == "1.0.0"
        assert deliveries_by_request["req-apt-2"]["status"] == "deferred"
        assert deliveries_by_request["req-rem-1"]["status"] == "handled"
        assert deliveries_by_request["req-cancel-v1"]["status"] == "handled"
        assert deliveries_by_request["req-cancel-v2"]["status"] == "handled"
        assert deliveries_by_request["req-cancel-v2"]["served_by_version"] == "2.0.0"
        assert deliveries_by_request["req-apt-2-v2"]["status"] == "handled"
        assert deliveries_by_request["req-apt-2-v2"]["served_by_version"] == "2.0.0"

        assert (work / "conversations" / run_id).is_dir()
        conversation_files = list((work / "conversations" / run_id).glob("*.jsonl"))
        assert len(conversation_files) == 2
        assert all(path.read_text(encoding="utf-8").strip() for path in conversation_files)

        assert len(stage_runs) == 8
        assert [row["stage"] for row in stage_runs] == [
            "discover",
            "build",
            "test",
            "deploy",
            "discover",
            "build",
            "test",
            "deploy",
        ]
        assert all(row["outcome"] in {"succeeded", "succeeded_with_warnings"} for row in stage_runs)

        repo = work / "products" / product_id
        log = subprocess.run(
            ["git", "-C", str(repo), "log", "--format=%H"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        assert release_v1["commit_sha"] in log
        assert change_commit in log
        assert (repo / "mold" / "v1.0.0.json").exists()
        assert (repo / "mold" / "v2.0.0.json").exists()
        assert (repo / "product.json").is_file()
        assert (repo / "app" / "decision.py").is_file()
        assert (repo / "app" / "server.py").is_file()
        assert (repo / "issues" / "issue-1.md").is_file()
        assert (repo / "issues" / "issue-2.md").is_file()
        for sha, expected_issue, expected_version in (
            (release_v1["commit_sha"], "Issue: #1", "Mold: 1.0.0"),
            (change_commit, "Issue: #2", "Mold: 2.0.0"),
        ):
            message = subprocess.run(
                ["git", "-C", str(repo), "show", "-s", "--format=%B", sha],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            assert expected_issue in message
            assert expected_version in message
            assert f"Run: {run_id}" in message
        v1_checkout = work / "releases" / product_id / f"v1.0.0-{release_v1['commit_sha']}"
        v2_checkout = work / "releases" / product_id / f"v2.0.0-{change_commit}"
        assert v1_checkout.is_dir()
        assert v2_checkout.is_dir()
        assert json.loads((v1_checkout / "product.json").read_text(encoding="utf-8"))["version"] == "1.0.0"
        assert json.loads((v2_checkout / "product.json").read_text(encoding="utf-8"))["version"] == "2.0.0"
        assert "VERSION = '1.0.0'" in (v1_checkout / "app" / "decision.py").read_text(encoding="utf-8")
        assert "VERSION = '2.0.0'" in (v2_checkout / "app" / "decision.py").read_text(encoding="utf-8")
        assert (v1_checkout / "issues" / "issue-1.md").is_file()
        assert (v2_checkout / "issues" / "issue-2.md").is_file()
        build_rows = [row for row in stage_runs if row["stage"] == "build"]
        assert len(build_rows) == 2
        by_commit = {row["commit_sha"]: row for row in build_rows}
        for sha, expected_issue in ((release_v1["commit_sha"], "#1"), (change_commit, "#2")):
            row = by_commit[sha]
            assert row["issue_id"] == expected_issue
            assert row["model"] == "fake-model"
            assert row["input_tokens"] > 0
            assert row["output_tokens"] > 0
            assert row["cost_usd"] > 0
            assert row["duration_ms"] >= 0
            assert row["outcome"] == "succeeded"
            details = json.loads(row["details_json"])
            assert details["issue_id"] == expected_issue
            assert details["codegen"]["source"] == "model"
            assert details["codegen"]["model"] == "fake-model"
            assert details["manifest"]["schema"] == "forge-product-v1"
            assert details["manifest"]["entrypoint"] == "app.server"
            assert details["manifest"]["decision_module"] == "app.decision"
            assert details["entrypoint"] == "app.server"
            assert details["decision_module"] == "app.decision"
            assert len(details["decision_hash"]) == 64
            assert details["commit_sha"] == sha
        async_db = Database(work / "harness.db")
        await async_db.initialize()
        try:
            issue_rows = await async_db._fetchall(
                "SELECT * FROM issues WHERE product_id = ? ORDER BY id", (product_id,)
            )
            build_model_calls = await async_db._fetchall(
                "SELECT * FROM model_calls WHERE stage = 'build'"
            )
        finally:
            await async_db.close()
        assert [row["issue_ref"] for row in issue_rows] == ["#1", "#2"]
        assert len(build_model_calls) == 2
        assert all(row["model"] == "fake-model" for row in build_model_calls)
        assert all(row["outcome"] == "succeeded" for row in build_model_calls)

        gateway_state = gateway.read_state()
        assert gateway_state["call_count"] > 0
        assert len(gateway_state["calls"]) == gateway_state["call_count"]
        assert gateway_state["total_cost_usd"] > 0
        assert any(call.get("kind") == "codegen" for call in gateway_state["calls"])
        assert all(call.get("kind") in {"", "codegen"} for call in gateway_state["calls"])


async def test_nonhalden_rejected_approval_books_nothing(tmp_path):
    work = tmp_path / "work"
    suffix = uuid.uuid4().hex[:8]
    run_id = f"run-harbor-reject-{suffix}"
    order_id = f"harbor-reject-{suffix}"

    async with GenericWorldProcess() as world, FakeGatewayProcess() as gateway:
        world_payload = {**world.world_payload(), "webhook_secret": WEBHOOK_SECRET}
        server = HarnessProcess(work, extra_env=gateway.openai_env())
        server.start()
        try:
            async with FrontDoorClient(server.mcp_url, TEST_SECRET) as client:
                accepted = await client.call_tool(
                    "submit_order",
                    {
                        "order_id": order_id,
                        "run_id": run_id,
                        "kind": "new_product",
                        "client_name": "Harbor Clinic",
                        "request_text": (
                            "Harbor Clinic needs software that reads each appointment request, "
                            "checks the slot, books routine appointments, asks for coordinator "
                            "approval when needed, sends confirmations, and handles late "
                            "cancellations and reminders."
                        ),
                        "world": world_payload,
                        "virtual_now": "2026-12-17T08:00:00Z",
                    },
                    timeout=10,
                )
                assert accepted["accepted"] is True
                product_id = accepted["product_id"]
                status = await _wait_for_state(client, order_id, {"live", "failed"})
                assert status["state"] == "live", f"{status}\nserver logs:\n{server.logs()}"
                assert status["release"] == "1.0.0"

                deferred = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-apt-2",
                        "kind": "appointment.requested",
                        "virtual_now": "2026-12-17T10:00:00Z",
                        "payload": {"request_id": "apt-2"},
                    },
                    timeout=60,
                )
                assert deferred["status"] == "deferred", deferred
                live = world.read_state()["live"]
                assert len(live["approvals"]) == 1
                approval = next(iter(live["approvals"].values()))
                approval_id = approval["approval_id"]

                rejected = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-appr-rejected-1",
                        "kind": "approval.decided",
                        "virtual_now": "2026-12-17T10:30:00Z",
                        "payload": {
                            "approval_id": approval_id,
                            "decision": "rejected",
                            "event_id": "evt-rej-1",
                            "by": "Maya Patel",
                            "subject": "apt-2",
                        },
                    },
                    timeout=60,
                )
                assert rejected["status"] == "handled", rejected
                assert rejected["served_by_version"] == "1.0.0"
                assert "rejected" in rejected["summary"].lower()
                live_after = world.read_state()["live"]
                assert live_after["bookings"] == {}
                assert live_after["notifications"] == {}
                assert len(live_after["approvals"]) == 1
        finally:
            server.stop()
