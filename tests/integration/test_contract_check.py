from __future__ import annotations

import base64
import json

import pytest

from harness.discovery.coverage import CATEGORIES
from harness.discovery.mold import validate_mold_traceability
from harness.sim.contract_check import LocalWorld, run_contract_check
from harness.sim.fake_model_gateway import FakeGatewayProcess
from harness.storage.database import Database
from tests.helpers import HarnessProcess


def _assert_world_ask_record(record):
    assert isinstance(record.get("person_id"), str) and record["person_id"].strip()
    assert isinstance(record.get("question"), str) and record["question"].strip()
    assert isinstance(record.get("answer"), str) and record["answer"].strip()
    assert type(record.get("conversation_id")) is int


def _scan_files(root, subdirs):
    for subdir in subdirs:
        base = root / subdir
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.is_file() and ".git" not in path.parts:
                yield path


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_contract_check_end_to_end(tmp_path, mode):
    work = tmp_path / f"work-{mode}"
    server = HarnessProcess(work)
    prefix = f"ct-{mode}"
    async with LocalWorld() as world, FakeGatewayProcess() as gateway:
        server.extra_env = gateway.openai_env()
        server.start()
        try:
            report = await run_contract_check(
                server.mcp_url,
                server.secret,
                world=world,
                mode=mode,
                order_prefix=prefix,
                lifecycle_timeout=30,
                delivery_timeout=20,
            )
            if not report.ok:
                details = "\n".join(f"{c.name}: {c.detail}" for c in report.failures)
                raise AssertionError(f"contract check failed:\n{details}\nserver logs:\n{server.logs()}")

            names = {check.name for check in report.checks}
            assert {
                "auth_missing",
                "auth_bearer_only_rejected",
                "auth_bad_signature",
                "auth_stale_timestamp",
                "auth_tampered_body",
                "auth_replay_webhook_id",
                "describe",
                "submit_order",
                "submit_order_duplicate",
                "order_status_live",
                "mark_build_complete",
                "deliver",
                "deliver_duplicate",
                "deliver_distinct_request",
                "deliver_rejected_no_release",
                "submit_change_order",
                "deliver_during_change",
                "change_order_live",
                "report_change_live",
                "deliver_after_change",
                "order_status_unknown",
            } <= names
            assert report.metrics["describe_ms"] <= 5000
            assert report.metrics["submit_order_ms"] <= 10000
            assert report.metrics["deliver_ms"] <= 20000
            assert report.release_v1["version"] == "1.0.0"
            assert report.release_v2["version"] == "2.0.0"
            assert report.release_v1["commit_sha"] != report.release_v2["commit_sha"]

            # --- Evidence files ---
            run_id = report.run_id
            stages_path = work / "ledger" / run_id / "stages.jsonl"
            stages = [json.loads(line) for line in stages_path.read_text(encoding="utf-8").splitlines()]
            assert [entry["stage"] for entry in stages] == [
                "discover",
                "build",
                "test",
                "deploy",
                "discover",
                "build",
                "test",
                "deploy",
            ]
            assert all(entry["outcome"] == "succeeded" for entry in stages)
            non_build = [entry for entry in stages if entry["stage"] != "build"]
            assert all(entry["input_tokens"] is None and entry["output_tokens"] is None for entry in non_build)
            assert all(entry["cost_usd"] is None and entry["model"] is None for entry in non_build)
            build_entries = [entry for entry in stages if entry["stage"] == "build"]
            assert build_entries[0]["commit_sha"] == report.release_v1["commit_sha"]
            assert build_entries[1]["commit_sha"] == report.release_v2["commit_sha"]
            assert [entry["issue_id"] for entry in build_entries] == ["#1", "#2"]
            for entry in build_entries:
                assert entry["model"] == "fake-model"
                assert entry["input_tokens"] == 120
                assert entry["output_tokens"] == 30
                assert entry["cost_usd"] == pytest.approx(0.0004)
                details = entry["details"]
                assert details["codegen_source"] == "model"
                assert details["entrypoint"] == "app.server"
                assert details["manifest"]["schema"] == "forge-product-v1"
                assert len(details["decision_hash"]) == 64
            deploy_entries = [entry for entry in stages if entry["stage"] == "deploy"]
            assert deploy_entries[0]["details"]["world_action"] == "mark_build_complete"
            assert deploy_entries[1]["details"]["world_action"] == "report_change_live"
            assert deploy_entries[1]["details"]["previous_version"] == "1.0.0"

            deliveries_path = work / "deliveries" / run_id / "deliveries.jsonl"
            deliveries = [json.loads(line) for line in deliveries_path.read_text(encoding="utf-8").splitlines()]
            # Duplicate request_id is not recorded twice.
            assert [d["request_id"] for d in deliveries] == [
                f"{prefix}-req-1",
                f"{prefix}-req-2",
                f"{prefix}-req-during",
                f"{prefix}-req-after",
            ]
            assert {d["served_by_version"] for d in deliveries} == {"1.0.0", "2.0.0"}
            assert all(d["status"] == "handled" for d in deliveries)
            assert all(d["duration_ms"] >= 0 for d in deliveries)
            versions_by_request = {d["request_id"]: d["served_by_version"] for d in deliveries}
            assert versions_by_request[f"{prefix}-req-during"] == "1.0.0"
            assert versions_by_request[f"{prefix}-req-after"] == "2.0.0"

            conversations_dir = work / "conversations" / run_id
            initial_conv = [
                json.loads(line)
                for line in (conversations_dir / f"{prefix}-new.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            initial_events = [record["event"] for record in initial_conv]
            assert {"world_brief", "world_clock", "world_tools", "world_ask"} <= set(initial_events)
            assert "client_request" not in initial_events
            for record in initial_conv:
                if record["event"] == "world_ask":
                    _assert_world_ask_record(record)
                elif record["event"] in {"world_brief", "world_clock", "world_tools"}:
                    assert type(record.get("conversation_id")) is int

            change_conv = [
                json.loads(line)
                for line in (conversations_dir / f"{prefix}-change.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            assert change_conv[0]["event"] == "change_order_received"
            assert type(change_conv[0].get("conversation_id")) is int
            change_world_asks = [record for record in change_conv if record["event"] == "world_ask"]
            assert change_world_asks
            for record in change_conv:
                assert type(record.get("conversation_id")) is int
            for record in change_world_asks:
                _assert_world_ask_record(record)

            # --- Redaction: no secret or world token in any evidence/log file ---
            secret_key = base64.b64decode(server.secret.removeprefix("whsec_")).decode("ascii")
            sensitive = [
                server.secret,
                server.secret.removeprefix("whsec_"),
                secret_key,
                world.factory_token,
                world.app_token,
            ]
            scanned = 0
            for path in _scan_files(work, ["ledger", "conversations", "deliveries", "logs"]):
                if path.name.startswith("server-"):
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
                for value in sensitive:
                    assert value not in text, f"secret leaked into {path}"
                scanned += 1
            assert scanned >= 5

            # --- Product repository has real commits matching the releases ---
            repo = work / "products" / report.product_id
            import subprocess

            log = subprocess.run(
                ["git", "-C", str(repo), "log", "--format=%H%x00%s"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip().splitlines()
            shas = [line.split("\x00")[0] for line in log]
            assert report.release_v1["commit_sha"] in shas
            assert report.release_v2["commit_sha"] in shas
            assert (repo / "mold" / "v1.0.0.json").exists()
            assert (repo / "mold" / "v2.0.0.json").exists()
        finally:
            server.stop()

        # --- Discovery evidence, molds, and product repo (server stopped) ---
        db = Database(work / "harness.db")
        await db.initialize()
        try:
            mold_rows = await db.list_molds(report.product_id)
            conversations = await db.list_conversations()
        finally:
            await db.close()

        assert len(mold_rows) == 2
        assert {row["version"] for row in mold_rows} == {"1.0.0", "2.0.0"}
        molds_by_version = {row["version"]: row for row in mold_rows}

        jsonl_by_cid = {}
        for record in initial_conv + change_conv:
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

        v1 = molds_by_version["1.0.0"]["content"]
        v2 = molds_by_version["2.0.0"]["content"]
        for version in ("1.0.0", "2.0.0"):
            committed_path = repo / "mold" / f"v{version}.json"
            assert committed_path.exists()
            committed = json.loads(committed_path.read_text(encoding="utf-8"))
            assert committed == molds_by_version[version]["content"]
            assert validate_mold_traceability(molds_by_version[version]["content"]) == []
            assert validate_mold_traceability(committed) == []

        # --- v1: new-product mold ---
        assert v1["version"] == "1.0.0"
        assert v1["kind"] == "new_product"
        assert v1["product_id"] == report.product_id
        v1_rules = v1["rules"]
        assert isinstance(v1_rules, list) and v1_rules
        v1_rules_by_id = {rule["id"]: rule for rule in v1_rules}
        for rule in v1_rules:
            source = rule.get("source") if isinstance(rule.get("source"), dict) else {}
            if rule.get("is_default") is True:
                assert isinstance(rule.get("rationale"), str) and rule["rationale"].strip()
                assert isinstance(rule.get("risk"), str) and rule["risk"].strip()
            else:
                cid = source.get("conversation_id")
                assert type(cid) is int
                assert cid in db_conversations_by_id
                assert cid in jsonl_by_cid
            cid = source.get("conversation_id")
            if cid is not None:
                assert type(cid) is int
                assert cid in db_conversations_by_id
                assert cid in jsonl_by_cid

        v1_defaults = v1["defaults_and_assumptions"]
        assert isinstance(v1_defaults, list) and v1_defaults
        for default in v1_defaults:
            assert default.get("is_default") is True
            assert isinstance(default.get("rationale"), str) and default["rationale"].strip()
            assert isinstance(default.get("risk"), str) and default["risk"].strip()
            source = default.get("source") if isinstance(default.get("source"), dict) else {}
            cid = source.get("conversation_id")
            if cid is not None:
                assert type(cid) is int and cid in db_conversations_by_id

        coverage = v1["discovery"]["coverage"]
        categories = coverage["categories"]
        assert set(categories) == set(CATEGORIES)
        assert len(categories) == 14
        for category, entry in categories.items():
            assert entry["status"] in {"covered", "defaulted"}, f"{category}: {entry['status']}"
        assert coverage.get("pending") == 0
        assert coverage.get("partial") == 0
        assert validate_mold_traceability(v1, set(db_conversations_by_id)) == []

        # --- v2: change mold ---
        change_order_id = f"{prefix}-change"
        change_cid = change_conv[0]["conversation_id"]
        assert v2["version"] == "2.0.0"
        assert v2["kind"] == "change"
        assert v2["product_id"] == report.product_id

        history = v2["change_history"]
        assert isinstance(history, list) and len(history) >= 2
        assert history[0]["kind"] == "new_product"
        assert history[0]["order_id"] == f"{prefix}-new"
        latest_change = history[-1]
        assert latest_change["kind"] == "change"
        assert latest_change["version"] == "2.0.0"
        assert latest_change["order_id"] == change_order_id
        assert type(latest_change["source"].get("conversation_id")) is int
        assert latest_change["source"]["conversation_id"] == change_cid
        assert latest_change["source"].get("event") == "change_order_received"

        changed = v2["rule_changes"]
        modified_ids = [item["id"] for item in changed["modified"]]
        assert len(modified_ids) == 3
        assert set(modified_ids) == {"R1", "R2", "R10"}
        assert set(latest_change.get("modified_rule_ids") or []) == {"R1", "R2", "R10"}
        preserved_ids = set(changed["preserved"])
        assert {"R5", "R6"} <= preserved_ids
        v2_rules_by_id = {rule["id"]: rule for rule in v2["rules"]}
        for rid in ("R5", "R6"):
            assert v2_rules_by_id[rid]["statement"] == v1_rules_by_id[rid]["statement"]
            assert v2_rules_by_id[rid]["status"] == "preserved"
            assert v2_rules_by_id[rid]["source"] == v1_rules_by_id[rid]["source"]
        for rid in modified_ids:
            rule = v2_rules_by_id[rid]
            assert rule.get("status") == "modified"
            change_source = rule["source"].get("change")
            assert isinstance(change_source, dict)
            assert type(change_source.get("conversation_id")) is int
            assert change_source["conversation_id"] == change_cid
            assert change_source.get("order_id") == change_order_id

        v2_defaults = v2["defaults_and_assumptions"]
        for default in v2_defaults:
            assert default.get("is_default") is True
            assert isinstance(default.get("rationale"), str) and default["rationale"].strip()
            assert isinstance(default.get("risk"), str) and default["risk"].strip()
            source = default.get("source") if isinstance(default.get("source"), dict) else {}
            cid = source.get("conversation_id")
            if cid is not None:
                assert type(cid) is int and cid in db_conversations_by_id
        change_default_topics = {
            default.get("topic") or default.get("key")
            for default in v2_defaults
            if isinstance(default, dict)
        }
        assert {"approval_boundary", "credit_bonus_cap", "in_flight_policy"} <= change_default_topics

        refs = v2["conversation_refs"]
        assert isinstance(refs, list) and refs
        for cid in refs:
            assert type(cid) is int
            assert cid in db_conversations_by_id
            assert cid in jsonl_by_cid
        assert validate_mold_traceability(v2, set(db_conversations_by_id)) == []

        # --- World evidence: every recorded world_ask matches a real world question ---
        questions = world.read_state()["questions"]
        assert 0 < len(questions) <= 60
        world_ask_records = [
            record for record in initial_conv + change_conv if record["event"] == "world_ask"
        ]
        assert len(world_ask_records) == len(questions)
        assert [(record["person_id"], record["question"]) for record in world_ask_records] == [
            (question["person_id"], question["question"]) for question in questions
        ]
