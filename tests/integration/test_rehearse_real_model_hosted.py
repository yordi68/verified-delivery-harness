from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness.sim.freight_model_gateway import FreightGatewayProcess
from scripts.rehearse_real_model_hosted import (
    _assert_no_stage_notifications,
    _notification_snapshot,
    _record_notification_stage,
    _validate_pickup_notification,
    _verify_final_notifications,
)

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "rehearse_real_model_hosted.py"


def _dispatch_notice(
    *,
    notification_id: str = "nt-1",
    shipment_id: str = "shp-normal",
    idempotency_key: str = "dispatch:freight:shp-normal:req-normal",
) -> dict:
    return {
        "ok": True,
        "notification_id": notification_id,
        "shipment_id": shipment_id,
        "message": "Dispatched shipment " + shipment_id + ".",
        "idempotency_key": idempotency_key,
        "status": "sent",
    }


def _pickup_notice(
    *,
    notification_id: str = "nt-4",
    shipment_id: str = "shp-normal",
    idempotency_key: str = "pickup:freight:shp-normal:req-pickup",
    status: str = "sent",
    message: str = "Pickup is due for shipment shp-normal.",
) -> dict:
    return {
        "ok": True,
        "notification_id": notification_id,
        "shipment_id": shipment_id,
        "message": message,
        "idempotency_key": idempotency_key,
        "status": status,
    }


def _notification_state(*records: dict) -> dict:
    return {
        "live": {
            "notifications": {
                str(record["idempotency_key"]): dict(record) for record in records
            }
        }
    }


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("SIMHOURS_", "HARNESS_")) or key in {
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "HARNESS_GIT_TOKEN",
        }:
            env.pop(key, None)
    existing = env.get("PYTHONPATH", "")
    src = str(ROOT / "src")
    env["PYTHONPATH"] = f"{src}{os.pathsep}{existing}" if existing else src
    return env


def _assert_success_summary(summary: dict, workdir: Path) -> None:
    assert summary["ok"] is True
    assert summary["outcome"] == "passed"
    assert summary["errors"] == []
    assert summary["workdir"] == str(workdir)
    assert summary["describe"]["contract_version"] == "1"
    assert summary["describe"]["name"] == "forge"
    assert isinstance(summary["describe"]["version"], str) and summary["describe"]["version"]
    assert isinstance(summary["describe"]["models"], list) and summary["describe"]["models"]
    assert isinstance(summary["describe"]["harnesses"], list) and summary["describe"]["harnesses"]
    assert summary["latencies_ms"]["describe"] <= 5000
    for name in ("new", "new_duplicate", "change", "change_duplicate", "change_duplicate_live"):
        assert summary["latencies_ms"]["submit_order"][name] <= 10000
    assert summary["latencies_ms"]["order_status_max"] <= 5000
    for name, value in summary["latencies_ms"]["deliver"].items():
        assert value <= 20000, (name, value)
    lifecycle_v1 = summary["lifecycle"]["initial"]
    lifecycle_v2 = summary["lifecycle"]["change"]
    assert lifecycle_v1["states"][-1] == "live"
    assert lifecycle_v2["states"][-1] == "live"
    assert lifecycle_v1["seconds"] >= 0
    assert lifecycle_v2["seconds"] >= 0
    release_v1 = summary["releases"]["v1"]
    release_v2 = summary["releases"]["v2"]
    assert release_v1["version"] == "1.0.0"
    assert release_v2["version"] == "2.0.0"
    assert release_v1["commit_sha"] != release_v2["commit_sha"]
    assert release_v1["repo_url"].startswith("https://")
    for version, release in (("1.0.0", release_v1), ("2.0.0", release_v2)):
        build = release["build"]
        assert build["source"] == "model"
        assert build["outcome"] == "succeeded"
        assert build["codegen_outcome"] == "succeeded"
        assert build["model"] == build["codegen_model"]
        assert isinstance(build["model"], str) and build["model"]
        assert isinstance(build["duration_ms"], int) and build["duration_ms"] >= 0
        assert build["input_tokens"] > 0
        assert build["output_tokens"] > 0
        gate = release["gate"]
        assert gate["gate"] == "passed"
        assert gate["test_outcome"] == "succeeded"
        behavioral = gate["behavioral_checks"]
        assert behavioral["outcome"] == "passed"
        assert behavioral["passed"] is True
        assert behavioral["candidate_sha"] == release["commit_sha"]
        assert behavioral["rule_count"] >= 5
        assert behavioral["covered_rule_count"] > 0
        assert isinstance(behavioral["covered_rule_ids"], list) and behavioral["covered_rule_ids"]
        assert behavioral["errors"] in (None, [])
        assert release["stage_counts"]["build_rows"] == 1
        assert release["stage_counts"]["test_rows"] == 1
        assert release["stage_counts"]["deploy_rows"] == 1
        assert version in ("1.0.0", "2.0.0")
    assert release_v1["deploy"]["world_action"] == "mark_build_complete"
    assert release_v2["deploy"]["world_action"] == "report_change_live"
    assert release_v2["deploy"]["previous_version"] == "1.0.0"
    change = summary["change"]
    assert change["approved_webhook"]["dispatches"] == 1
    assert change["approved_webhook"]["duplicate_webhook_dispatches"] == 1
    assert change["denied_approval"]["dispatches"] == 0
    report_change = change["report_change_live"]
    assert report_change["count"] == 1
    assert report_change["world_action"] == "report_change_live"
    assert report_change["previous_version"] == "1.0.0"
    assert report_change["commit_sha"] == release_v2["commit_sha"]
    notifications = summary["notifications"]
    assert notifications["before_normal"]["ids"] == []
    assert notifications["before_normal"]["count"] == 0
    assert notifications["after_normal"]["ids"] == []
    assert notifications["after_normal"]["count"] == 0
    stages = notifications["stages"]
    expected_empty_stages = {
        "normal_dispatch",
        "normal_duplicate",
        "approval_pending",
        "approval_pending_duplicate",
        "approval_approved_webhook",
        "approval_approved_webhook_duplicate",
        "approval_value_pending",
        "approval_denied",
        "transient_503",
        "transient_503_duplicate",
        "scheduled_pickup_duplicate",
        "during_change",
        "change_live",
        "change_live_duplicate",
        "after_change",
        "after_change_over",
    }
    assert expected_empty_stages <= set(stages)
    for stage in expected_empty_stages:
        assert stages[stage]["new_ids"] == []
        assert stages[stage]["removed_ids"] == []
        assert stages[stage]["before_count"] == stages[stage]["after_count"]
    pickup_new_ids = notifications["pickup_new_ids"]
    assert isinstance(pickup_new_ids, list) and len(pickup_new_ids) == 1
    pickup_notice = notifications["pickup_notification"]
    assert pickup_notice["notification_id"] == pickup_new_ids[0]
    assert pickup_notice["shipment_id"] == "shp-normal"
    assert pickup_notice["status"] == "sent"
    assert pickup_notice["ok"] is True
    assert isinstance(pickup_notice["message"], str) and pickup_notice["message"].strip()
    assert isinstance(pickup_notice["idempotency_key"], str) and pickup_notice["idempotency_key"].strip()
    assert notifications["before_pickup"]["ids"] == []
    assert notifications["before_pickup"]["count"] == 0
    assert notifications["after_pickup"]["ids"] == pickup_new_ids
    assert notifications["after_pickup"]["count"] == 1
    pickup_stage = stages["scheduled_pickup"]
    assert pickup_stage["before_ids"] == []
    assert pickup_stage["after_ids"] == pickup_new_ids
    assert pickup_stage["new_ids"] == pickup_new_ids
    assert pickup_stage["before_count"] == 0
    assert pickup_stage["after_count"] == 1
    assert notifications["after_pickup_duplicate"]["ids"] == pickup_new_ids
    assert notifications["after_pickup_duplicate"]["count"] == 1
    assert notifications["pickup_duplicate_new_ids"] == []
    assert notifications["final_ids"] == pickup_new_ids
    assert notifications["final_pickup_notification"] == pickup_notice
    assert notifications["unexpected_ids"] == []
    effects = summary["world_effects"]
    assert effects["approval_charge_dispatches"] == 1
    assert effects["approval_value_dispatches"] == 0
    assert effects["normal_dispatches"] == 1
    assert effects["normal_notifications"] == 1
    assert effects["pickup_notification_id"] == pickup_notice["notification_id"]
    assert effects["pickup_notification_ids"] == pickup_new_ids
    assert effects["unexpected_notifications"] == 0
    assert effects["unexpected_notification_ids"] == []
    assert effects["transient_dispatches"] == 1
    assert effects["change_boundary_dispatches"] == 1
    assert effects["change_over_dispatches"] == 0
    assert effects["change_over_approvals"] == 1
    assert effects["final"]["failure_events_total"] == 1
    assert effects["final"]["releases_total"] == 1
    assert effects["final"]["changes_live_total"] == 1
    assert set(effects["final"]["live_tool_names"]) <= {
        "freight_get_shipment",
        "freight_dispatch",
        "freight_request_approval",
        "freight_notify",
    }
    deliveries = {item["name"]: item for item in summary["deliveries"]}
    assert deliveries["normal"]["served_by_version"] == "1.0.0"
    assert deliveries["normal_duplicate"]["served_by_version"] == "1.0.0"
    assert deliveries["approval_pending"]["status"] == "deferred"
    assert deliveries["approval_pending"]["served_by_version"] == "1.0.0"
    assert deliveries["approval_pending_duplicate"]["status"] == "deferred"
    assert deliveries["approval_value_pending"]["status"] == "deferred"
    assert deliveries["approval_denied"]["status"] == "handled"
    assert deliveries["transient_503"]["status"] == "handled"
    assert deliveries["transient_503_duplicate"]["status"] == "handled"
    assert deliveries["scheduled_pickup"]["status"] == "handled"
    assert deliveries["scheduled_pickup_duplicate"]["status"] == "handled"
    assert deliveries["during_change"]["status"] == "deferred"
    assert deliveries["during_change"]["served_by_version"] == "1.0.0"
    assert deliveries["after_change"]["status"] == "handled"
    assert deliveries["after_change"]["served_by_version"] == "2.0.0"
    assert deliveries["after_change_over"]["status"] == "deferred"
    assert deliveries["after_change_over"]["served_by_version"] == "2.0.0"
    model_calls = summary["model_calls"]
    assert len(model_calls) == 2
    assert {call["stage"] for call in model_calls} == {"build"}
    assert all(call["outcome"] == "succeeded" for call in model_calls)
    assert all(call["model"] for call in model_calls)
    spend = summary["spend"]
    assert spend["call_count"] == 2
    assert spend["input_tokens"] > 0
    assert spend["output_tokens"] > 0
    assert spend["models"] == summary["build_model_ids"]
    persisted = summary["persisted_deliveries_by_version"]
    assert any(item.endswith("-req-during") for item in persisted["1.0.0"])
    assert any(item.endswith("-req-after") for item in persisted["2.0.0"])
    assert any(item.endswith("-req-after-over") for item in persisted["2.0.0"])
    assert (workdir / "harness.db").is_file()
    remote_path = workdir / "remotes" / f"{summary['product_id']}.git"
    assert remote_path.is_dir()
    head = subprocess.run(
        ["git", "--git-dir", str(remote_path), "rev-parse", "--is-bare-repository"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert head == "true"
    assert (workdir / "ledger" / summary["run_id"] / "stages.jsonl").is_file()


async def test_rehearse_real_model_hosted_uses_inherited_local_model_env_via_stdin(
    tmp_path,
):
    workdir = tmp_path / "rehearsal-stdin"
    out_path = tmp_path / "summary.json"
    script_text = SCRIPT.read_text(encoding="utf-8")
    async with FreightGatewayProcess() as gateway:
        gateway.api_key = "fake-model-key"
        env = _clean_env()
        env.update(
            {
                "SIMHOURS_MODEL_OPENAI_BASE_URL": gateway.base_url,
                "SIMHOURS_MODEL_API_KEY": "fake-model-key",
                "SIMHOURS_MODEL_NAME": gateway.model,
                "SIMHOURS_BUILD_MODEL": gateway.model,
                "HARNESS_MODELS": json.dumps([gateway.model]),
                "SIMHOURS_BUDGET_USD": "3.0",
            }
        )
        proc = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                "-",
                "--workdir",
                str(workdir),
                "--json-out",
                str(out_path),
            ],
            input=script_text,
            text=True,
            capture_output=True,
            env=env,
            timeout=180,
            cwd=str(tmp_path),
        )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "fake-model-key" not in proc.stdout
    assert "fake-model-key" not in proc.stderr
    assert "whsec_" not in proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["mode"] == "model_env"
    assert summary["model_config"]["fake_gateway"] is False
    assert summary["model_config"]["expected_build_model"] == gateway.model
    assert summary["build_model_ids"] == [gateway.model]
    assert summary["describe"]["models"] == [gateway.model]
    _assert_success_summary(summary, workdir)
    assert json.loads(out_path.read_text(encoding="utf-8")) == summary
    assert "fake-model-key" not in out_path.read_text(encoding="utf-8")


def test_rehearse_real_model_hosted_fake_gateway_flag(tmp_path):
    workdir = tmp_path / "rehearsal-fake"
    out_path = tmp_path / "summary-fake.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--fake-gateway",
            "--workdir",
            str(workdir),
            "--json-out",
            str(out_path),
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(tmp_path),
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "freight-fake-model-key" not in proc.stdout
    assert "freight-fake-model-key" not in proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["mode"] == "fake_gateway"
    assert summary["model_config"]["fake_gateway"] is True
    assert summary["model_config"]["expected_build_model"] == "freight-fake-model"
    assert summary["build_model_ids"] == ["freight-fake-model"]
    assert summary["describe"]["models"] == ["freight-fake-model"]
    assert summary["spend"]["gateway"]["call_count"] == 2
    _assert_success_summary(summary, workdir)
    assert json.loads(out_path.read_text(encoding="utf-8")) == summary


def test_notification_verification_accepts_pickup_only_output():
    summary = {"notifications": {"stages": {}}}
    empty = _notification_snapshot(_notification_state())
    _assert_no_stage_notifications(
        summary=summary,
        stage="normal_dispatch",
        before=empty,
        after=_notification_snapshot(_notification_state()),
        reason="rules R1-R5 require a notification only for schedule.pickup_due (R4)",
    )
    pickup = _pickup_notice()
    pickup_state = _notification_state(pickup)
    after_pickup = _notification_snapshot(pickup_state)
    _record_notification_stage(summary, "scheduled_pickup", empty, after_pickup)
    notice = _validate_pickup_notification(
        before=empty,
        after=after_pickup,
        shipment_id="shp-normal",
    )
    assert notice["notification_id"] == "nt-4"
    assert notice["shipment_id"] == "shp-normal"
    assert notice["status"] == "sent"
    assert notice["message"]
    assert notice["idempotency_key"]
    _assert_no_stage_notifications(
        summary=summary,
        stage="scheduled_pickup_duplicate",
        before=after_pickup,
        after=after_pickup,
        baseline=after_pickup,
        reason="duplicate schedule.pickup_due must return the existing notification and add none",
    )
    final = _verify_final_notifications(
        final_state=pickup_state,
        expected_snapshot=after_pickup,
        pickup_notification=notice,
    )
    assert final["final_ids"] == ["nt-4"]
    assert final["shipment_notification_ids"] == ["nt-4"]
    assert final["unexpected_ids"] == []
    assert final["final_pickup_notification"] == notice
    assert summary["notifications"]["stages"]["normal_dispatch"]["new_ids"] == []
    assert summary["notifications"]["stages"]["scheduled_pickup"]["new_ids"] == ["nt-4"]
    assert summary["notifications"]["stages"]["scheduled_pickup_duplicate"]["new_ids"] == []


def test_notification_verification_rejects_extra_dispatch_notification():
    summary = {"notifications": {"stages": {}}}
    empty = _notification_snapshot(_notification_state())
    dispatch = _dispatch_notice()
    after_dispatch = _notification_snapshot(_notification_state(dispatch))
    with pytest.raises(AssertionError) as excinfo:
        _assert_no_stage_notifications(
            summary=summary,
            stage="normal_dispatch",
            before=empty,
            after=after_dispatch,
            reason="rules R1-R5 require a notification only for schedule.pickup_due (R4)",
        )
    message = str(excinfo.value)
    assert "normal_dispatch" in message
    assert "nt-1" in message
    assert "schedule.pickup_due" in message
    assert summary["notifications"]["stages"]["normal_dispatch"]["new_ids"] == ["nt-1"]
    pickup = _pickup_notice()
    before_pickup = _notification_snapshot(_notification_state(dispatch))
    after_pickup = _notification_snapshot(_notification_state(dispatch, pickup))
    notice = _validate_pickup_notification(
        before=before_pickup,
        after=after_pickup,
        shipment_id="shp-normal",
    )
    assert notice["notification_id"] == "nt-4"
    assert notice["idempotency_key"] == pickup["idempotency_key"]
    with pytest.raises(AssertionError) as final_exc:
        _verify_final_notifications(
            final_state=_notification_state(dispatch, pickup),
            expected_snapshot=after_pickup,
            pickup_notification=notice,
        )
    final_message = str(final_exc.value)
    assert "non-pickup" in final_message
    assert "nt-1" in final_message


def test_notification_verification_rejects_duplicate_pickup_notification():
    pickup = _pickup_notice()
    after_pickup = _notification_snapshot(_notification_state(pickup))
    duplicate = _pickup_notice(
        notification_id="nt-5",
        idempotency_key="pickup:freight:shp-normal:req-pickup-replay",
    )
    after_duplicate = _notification_snapshot(_notification_state(pickup, duplicate))
    summary = {"notifications": {"stages": {}}}
    with pytest.raises(AssertionError) as excinfo:
        _assert_no_stage_notifications(
            summary=summary,
            stage="scheduled_pickup_duplicate",
            before=after_pickup,
            after=after_duplicate,
            baseline=after_pickup,
            reason="duplicate schedule.pickup_due must return the existing notification and add none",
        )
    message = str(excinfo.value)
    assert "scheduled_pickup_duplicate" in message
    assert "nt-5" in message
    assert summary["notifications"]["stages"]["scheduled_pickup_duplicate"]["new_ids"] == ["nt-5"]
    empty = _notification_snapshot(_notification_state())
    two_in_one = _notification_snapshot(
        _notification_state(
            _pickup_notice(),
            _pickup_notice(
                notification_id="nt-5",
                idempotency_key="pickup:freight:shp-normal:req-pickup-extra",
            ),
        )
    )
    with pytest.raises(AssertionError) as pickup_exc:
        _validate_pickup_notification(
            before=empty,
            after=two_in_one,
            shipment_id="shp-normal",
        )
    assert "exactly one new notification" in str(pickup_exc.value)
    wrong_shipment = _notification_snapshot(
        _notification_state(
            _pickup_notice(
                shipment_id="shp-approval-charge",
                idempotency_key="pickup:freight:shp-approval-charge:req-pickup",
            )
        )
    )
    with pytest.raises(AssertionError) as wrong_exc:
        _validate_pickup_notification(
            before=empty,
            after=wrong_shipment,
            shipment_id="shp-normal",
        )
    assert "shipment_id" in str(wrong_exc.value)
    bad_status = _notification_snapshot(
        _notification_state(
            _pickup_notice(
                idempotency_key="pickup:freight:shp-normal:req-pickup-failed",
                status="failed",
            )
        )
    )
    with pytest.raises(AssertionError) as status_exc:
        _validate_pickup_notification(
            before=empty,
            after=bad_status,
            shipment_id="shp-normal",
        )
    assert "status" in str(status_exc.value)


def test_rehearse_real_model_hosted_refuses_unconfigured_model_env(tmp_path):
    workdir = tmp_path / "rehearsal-no-model"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--workdir",
            str(workdir),
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(tmp_path),
    )
    assert proc.returncode == 1
    summary = json.loads(proc.stdout)
    assert summary["ok"] is False
    assert summary["outcome"] == "failed"
    assert any("model gateway is not configured" in item for item in summary["errors"])
    assert summary["releases"] == {}
