from __future__ import annotations

import base64
import json

import pytest

from harness.sim.contract_check import LocalWorld, run_contract_check
from tests.helpers import HarnessProcess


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
    async with LocalWorld() as world:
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
            assert all(entry["input_tokens"] is None and entry["output_tokens"] is None for entry in stages)
            assert all(entry["cost_usd"] is None and entry["model"] is None for entry in stages)
            build_entries = [entry for entry in stages if entry["stage"] == "build"]
            assert build_entries[0]["commit_sha"] == report.release_v1["commit_sha"]
            assert build_entries[1]["commit_sha"] == report.release_v2["commit_sha"]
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
            assert {record["event"] for record in initial_conv} == {"world_brief", "world_clock"}
            change_conv = [
                json.loads(line)
                for line in (conversations_dir / f"{prefix}-change.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            assert change_conv[0]["event"] == "change_order_received"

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
