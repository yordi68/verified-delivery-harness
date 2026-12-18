from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import time
import uuid

from harness.discovery.coverage import CATEGORIES
from harness.discovery.mold import validate_mold_traceability
from harness.sim.contract_check import HALDEN_CHANGE_TEXT, FrontDoorClient, LocalWorld
from harness.sim.fake_model_gateway import FakeGatewayProcess
from harness.sim.world_server import DEFAULT_CLIENT_NAME, DEFAULT_REQUEST_TEXT
from harness.storage.database import Database
from tests.helpers import TEST_SECRET, HarnessProcess


def _world_payload(world: LocalWorld) -> dict:
    return {
        "mcp_url": world.mcp_url,
        "factory_token": world.factory_token,
        "app_token": world.app_token,
        "expires_at": "2026-12-20T00:00:00Z",
    }


async def _wait_for_state(client: FrontDoorClient, order_id: str, targets: set[str], timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = await client.call_tool("order_status", {"order_id": order_id}, timeout=5.0)
        if last["state"] in targets:
            return last
        await asyncio.sleep(0.1)
    raise AssertionError(f"order {order_id} never reached {targets}; last={last}")


def _jsonl_records(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _iter_scannable_files(work):
    for subdir in ("ledger", "conversations", "deliveries", "logs", "products"):
        base = work / subdir
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.is_file() and ".git" not in path.parts and not path.name.startswith("server-"):
                yield path


async def test_discovery_flow_new_product_and_change_order(tmp_path):
    work = tmp_path / "work"
    suffix = uuid.uuid4().hex[:8]
    run_id = f"run-discovery-{suffix}"
    new_order_id = f"discovery-new-{suffix}"
    change_order_id = f"discovery-change-{suffix}"

    async with LocalWorld() as world, FakeGatewayProcess() as gateway:
        world_info = _world_payload(world)
        server = HarnessProcess(work, extra_env=gateway.openai_env())
        server.start()
        try:
            async with FrontDoorClient(server.mcp_url, TEST_SECRET) as client:
                accepted = await client.call_tool(
                    "submit_order",
                    {
                        "order_id": new_order_id,
                        "run_id": run_id,
                        "kind": "new_product",
                        "client_name": DEFAULT_CLIENT_NAME,
                        "request_text": DEFAULT_REQUEST_TEXT,
                        "world": world_info,
                        "virtual_now": "2026-12-14T08:00:00Z",
                    },
                    timeout=10,
                )
                assert accepted["accepted"] is True
                product_id = accepted["product_id"]
                assert isinstance(product_id, str) and product_id
                status_v1 = await _wait_for_state(client, new_order_id, {"live", "failed"})
                assert status_v1["state"] == "live", status_v1
                assert status_v1["release"] == "1.0.0"
                world_state_v1 = world.read_state()
                releases_v1 = [
                    r["release"] for r in world_state_v1["releases"] if r.get("order_id") == new_order_id
                ]
                assert len(releases_v1) == 1
                release_v1 = releases_v1[0]
                assert release_v1["version"] == "1.0.0"

                accepted_change = await client.call_tool(
                    "submit_order",
                    {
                        "order_id": change_order_id,
                        "run_id": run_id,
                        "kind": "change",
                        "product_id": product_id,
                        "client_name": DEFAULT_CLIENT_NAME,
                        "request_text": HALDEN_CHANGE_TEXT,
                        "world": world_info,
                        "virtual_now": "2026-12-14T12:00:00Z",
                    },
                    timeout=10,
                )
                assert accepted_change["accepted"] is True
                assert accepted_change["product_id"] == product_id
                status_v2 = await _wait_for_state(client, change_order_id, {"live", "failed"})
                assert status_v2["state"] == "live", status_v2
                assert status_v2["release"] == "2.0.0"
                world_state_v2 = world.read_state()
                changes_v2 = [
                    c for c in world_state_v2["changes_live"] if c.get("order_id") == change_order_id
                ]
                assert len(changes_v2) == 1
                release_v2 = {
                    "version": changes_v2[0]["version"],
                    "commit_sha": changes_v2[0]["commit_sha"],
                }
                assert release_v2["version"] == "2.0.0"
                assert release_v2["commit_sha"] != release_v1["commit_sha"]
        finally:
            server.stop()

        # Read persisted state after the server has stopped.
        db = Database(work / "harness.db")
        await db.initialize()
        try:
            mold_rows = await db.list_molds(product_id)
            conversations = await db.list_conversations()
        finally:
            await db.close()

        assert [row["version"] for row in mold_rows] == ["1.0.0", "2.0.0"]
        mold_by_version = {row["version"]: row["content"] for row in mold_rows}
        v1 = mold_by_version["1.0.0"]
        v2 = mold_by_version["2.0.0"]

        conversations_dir = work / "conversations" / run_id
        new_records = _jsonl_records(conversations_dir / f"{new_order_id}.jsonl")
        change_records = _jsonl_records(conversations_dir / f"{change_order_id}.jsonl")
        assert new_records[0]["event"] == "world_brief"
        assert change_records[0]["event"] == "change_order_received"
        change_cid = change_records[0]["conversation_id"]
        assert type(change_cid) is int

        jsonl_by_cid = {}
        for record in new_records + change_records:
            cid = record.get("conversation_id")
            assert type(cid) is int
            assert cid not in jsonl_by_cid
            jsonl_by_cid[cid] = record
        db_conversations_by_id = {row["id"]: row for row in conversations}
        assert set(db_conversations_by_id) == set(jsonl_by_cid)
        for cid, row in db_conversations_by_id.items():
            record = jsonl_by_cid[cid]
            if record["event"] == "world_ask":
                assert row["person_id"] == record["person_id"]
                assert row["question"] == record["question"]
                assert row["answer"] == record["answer"]

        # Stage details expose the discovery contract.
        stages = _jsonl_records(work / "ledger" / run_id / "stages.jsonl")
        discover_entries = [entry for entry in stages if entry["stage"] == "discover"]
        assert len(discover_entries) == 2
        details_v1, details_v2 = (entry["details"] for entry in discover_entries)
        for details, expected_mode, expected_version, mold_row in (
            (details_v1, "discovery", "1.0.0", mold_rows[0]),
            (details_v2, "change", "2.0.0", mold_rows[1]),
        ):
            assert details["mode"] == expected_mode
            assert details["mold_version"] == expected_version
            assert details["mold_id"] == mold_row["id"]
            assert details["questions_asked"] > 0
            assert details["rule_count"] == len(mold_row["content"]["rules"])
            assert details["default_count"] == len(mold_row["content"]["defaults_and_assumptions"])
            assert isinstance(details["coverage"], dict)
            assert isinstance(details["conversation_ids"], list)
            assert isinstance(details["warnings"], list)

        # --- v1 new-product mold ---
        assert validate_mold_traceability(v1) == []
        assert validate_mold_traceability(v2) == []
        assert validate_mold_traceability(v1, set(db_conversations_by_id)) == []
        assert validate_mold_traceability(v2, set(db_conversations_by_id)) == []
        assert v1["version"] == "1.0.0"
        assert v1["kind"] == "new_product"
        assert v1["product_id"] == product_id
        assert v1["order_id"] == new_order_id

        statements = [rule["statement"].lower() for rule in v1["rules"]]
        assert any("$250" in statement and "approv" in statement for statement in statements)
        assert any(
            "$250" in statement and "exactly" in statement and "does not" in statement
            for statement in statements
        )
        assert any("$8" in statement and "label fee" in statement for statement in statements)
        assert any("15%" in statement and "missing parts" in statement for statement in statements)
        assert any("gift" in statement and "store credit" in statement for statement in statements)
        assert any("kit" in statement and "proportionally" in statement for statement in statements)

        v1_rules_by_id = {rule["id"]: rule for rule in v1["rules"]}
        assert {"R1", "R2", "R5", "R6", "R10"} <= set(v1_rules_by_id)
        for rule in v1["rules"]:
            source = rule.get("source")
            assert isinstance(source, dict)
            if rule.get("is_default") is not True:
                assert type(source.get("conversation_id")) is int
                cid = source["conversation_id"]
                assert cid in db_conversations_by_id
                assert cid in jsonl_by_cid
                record = jsonl_by_cid[cid]
                assert record["event"] == "world_ask"
                assert record["person_id"] == db_conversations_by_id[cid]["person_id"]
                assert record["question"] == db_conversations_by_id[cid]["question"]
                assert record["answer"] == db_conversations_by_id[cid]["answer"]
                assert record["person_id"] and record["question"] and record["answer"]
                if source.get("person") is not None:
                    assert source["person"] == record["person_id"]
            else:
                assert isinstance(rule.get("rationale"), str) and rule["rationale"].strip()
                assert isinstance(rule.get("risk"), str) and rule["risk"].strip()

        assert v1["defaults_and_assumptions"]
        for default in v1["defaults_and_assumptions"]:
            assert default.get("is_default") is True
            assert isinstance(default.get("rationale"), str) and default["rationale"].strip()
            assert isinstance(default.get("risk"), str) and default["risk"].strip()
            assert isinstance(default.get("reason"), str) and default["reason"].strip()
            source = default.get("source") if isinstance(default.get("source"), dict) else {}
            cid = source.get("conversation_id")
            if cid is not None:
                assert type(cid) is int
                assert cid in db_conversations_by_id
                assert cid in jsonl_by_cid

        categories = v1["discovery"]["coverage"]["categories"]
        assert set(categories) == set(CATEGORIES)
        assert len(categories) == 14
        assert all(entry["status"] in {"covered", "defaulted"} for entry in categories.values())

        # --- v2 change mold ---
        assert v2["version"] == "2.0.0"
        assert v2["kind"] == "change"
        assert v2["product_id"] == product_id
        assert v2["order_id"] == change_order_id
        rule_changes = v2["rule_changes"]
        modified_ids = [item["id"] for item in rule_changes["modified"]]
        assert len(modified_ids) == 3
        assert set(modified_ids) == {"R1", "R2", "R10"}
        assert {"R5", "R6"} <= set(rule_changes["preserved"])

        v2_rules_by_id = {rule["id"]: rule for rule in v2["rules"]}
        for rid in ("R5", "R6"):
            assert v2_rules_by_id[rid]["statement"] == v1_rules_by_id[rid]["statement"]
            assert v2_rules_by_id[rid]["source"] == v1_rules_by_id[rid]["source"]
            assert v2_rules_by_id[rid]["status"] == "preserved"
            assert "change" not in v2_rules_by_id[rid]["source"]
            assert v2_rules_by_id[rid].get("is_default") is False
        for rid in ("R1", "R2", "R10"):
            assert v2_rules_by_id[rid]["statement"] != v1_rules_by_id[rid]["statement"]
            assert v2_rules_by_id[rid].get("status") == "modified"
            change_source = v2_rules_by_id[rid]["source"].get("change")
            assert isinstance(change_source, dict)
            assert type(change_source.get("conversation_id")) is int
            assert change_source["conversation_id"] == change_cid
            assert change_source.get("order_id") == change_order_id
            assert change_source.get("event") == "change_order_received"
        assert "45 days" in v2_rules_by_id["R1"]["statement"]
        assert "10%" in v2_rules_by_id["R2"]["statement"]
        assert "$150" in v2_rules_by_id["R10"]["statement"]

        history = v2["change_history"]
        assert isinstance(history, list) and len(history) >= 2
        assert history[0]["kind"] == "new_product"
        assert history[0]["order_id"] == new_order_id
        assert history[0]["source"]["conversation_id"] == new_records[0]["conversation_id"]
        latest_change = history[-1]
        assert latest_change["kind"] == "change"
        assert latest_change["version"] == "2.0.0"
        assert latest_change["order_id"] == change_order_id
        assert latest_change["source"]["event"] == "change_order_received"
        assert latest_change["source"]["conversation_id"] == change_cid
        assert set(latest_change["modified_rule_ids"]) == {"R1", "R2", "R10"}
        assert {"R5", "R6"} <= set(latest_change["preserved_rule_ids"])
        change_request = v2["source_request"]["change_request"]
        assert change_request["order_id"] == change_order_id
        assert change_request["text"] == HALDEN_CHANGE_TEXT
        assert change_request["source"]["conversation_id"] == change_cid
        assert change_request["source"]["event"] == "change_order_received"

        assert v2["defaults_and_assumptions"]
        for default in v2["defaults_and_assumptions"]:
            assert default.get("is_default") is True
            assert isinstance(default.get("rationale"), str) and default["rationale"].strip()
            assert isinstance(default.get("risk"), str) and default["risk"].strip()
            assert isinstance(default.get("reason"), str) and default["reason"].strip()
            source = default.get("source") if isinstance(default.get("source"), dict) else {}
            cid = source.get("conversation_id")
            if cid is not None:
                assert type(cid) is int
                assert cid in db_conversations_by_id
                assert cid in jsonl_by_cid
        default_topics = {
            default.get("topic") or default.get("key")
            for default in v2["defaults_and_assumptions"]
            if isinstance(default, dict)
        }
        assert {"approval_boundary", "credit_bonus_cap", "in_flight_policy"} <= default_topics
        for topic in ("approval_boundary", "credit_bonus_cap", "in_flight_policy"):
            matching = [
                default
                for default in v2["defaults_and_assumptions"]
                if default.get("topic") == topic or default.get("key") == topic
            ]
            assert matching
            for default in matching:
                assert default.get("is_default") is True
                assert isinstance(default.get("rationale"), str) and default["rationale"].strip()
                assert isinstance(default.get("risk"), str) and default["risk"].strip()

        refs = v2["conversation_refs"]
        assert isinstance(refs, list) and refs
        for cid in refs:
            assert type(cid) is int
            assert cid in db_conversations_by_id
            assert cid in jsonl_by_cid
        assert change_cid in refs
        followup_cids = {
            record["conversation_id"]
            for record in change_records
            if record["event"] == "world_ask"
        }
        assert followup_cids
        assert followup_cids <= set(refs)
        assert set(v1["conversation_refs"]) <= set(refs)

        # --- Product repository matches SQLite and contains release commits ---
        repo = work / "products" / product_id
        for version in ("1.0.0", "2.0.0"):
            committed_path = repo / "mold" / f"v{version}.json"
            assert committed_path.exists()
            committed = json.loads(committed_path.read_text(encoding="utf-8"))
            assert committed == mold_by_version[version]
        log = subprocess.run(
            ["git", "-C", str(repo), "log", "--format=%H%x00%s"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip().splitlines()
        commits = dict(line.split("\x00", 1) for line in log)
        for release in (release_v1, release_v2):
            assert release["commit_sha"] in commits
            assert commits[release["commit_sha"]] == (
                f"feat: release {release['version']} from mold {release['version']}"
            )

        # --- No secret or world token leaked into evidence, molds or product repo ---
        secret_key = base64.b64decode(server.secret.removeprefix("whsec_")).decode("ascii")
        sensitive = [
            server.secret,
            server.secret.removeprefix("whsec_"),
            secret_key,
            world.factory_token,
            world.app_token,
        ]
        scanned = 0
        for path in _iter_scannable_files(work):
            text = path.read_text(encoding="utf-8", errors="ignore")
            for value in sensitive:
                assert value not in text, f"secret leaked into {path}"
            scanned += 1
        assert scanned >= 5

        # --- World questions: bounded and matched by recorded world_ask events ---
        questions = world.read_state()["questions"]
        assert 0 < len(questions) <= 60
        world_ask_records = [
            record for record in new_records + change_records if record["event"] == "world_ask"
        ]
        assert len(world_ask_records) == len(questions)
        assert [(record["person_id"], record["question"]) for record in world_ask_records] == [
            (question["person_id"], question["question"]) for question in questions
        ]
