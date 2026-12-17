from __future__ import annotations

import os
from pathlib import Path

import pytest

from harness.sim.sandbox_rehearsal import IMAGE, REPORT_PATH, run_rehearsal


@pytest.mark.skipif(
    os.environ.get("RUN_DOCKER_REHEARSAL") != "1",
    reason="set RUN_DOCKER_REHEARSAL=1 to run the Docker sandbox rehearsal",
)
async def test_sandbox_container_rehearsal():
    report = await run_rehearsal(
        image=os.environ.get("SANDBOX_REHEARSAL_IMAGE", IMAGE),
        report_path=REPORT_PATH,
    )
    assert report["ok"] is True
    assert report["checks_total"] > 0
    assert report["checks_passed"] == report["checks_total"]
    assert report["image_id"]
    assert report["docker_platform"] == "linux/amd64"
    assert report["port_env"] == str(report["container_port"])
    assert report["container_port"] == 8123
    assert report["health"]["status"] == "ok"
    assert report["releases"]["v1"]["version"] == "1.0.0"
    assert report["releases"]["v2"]["version"] == "2.0.0"
    assert report["releases"]["v1"]["commit_sha"] != report["releases"]["v2"]["commit_sha"]
    assert report["deliveries"]["req-apt-1"]["status"] == "handled"
    assert report["deliveries"]["req-apt-1"]["served_by_version"] == "1.0.0"
    assert report["deliveries"]["req-cancel-v1"]["served_by_version"] == "1.0.0"
    assert report["deliveries"]["req-cancel-v2"]["served_by_version"] == "2.0.0"
    assert report["deliveries"]["req-apt-2-v2"]["status"] == "handled"
    assert report["model_calls"]["count"] > 0
    assert report["model_calls"]["total_cost_usd"] > 0
    assert report["remote"]["is_bare"] is True
    assert report["remote"]["contains_v1_commit"] is True
    assert report["remote"]["contains_v2_commit"] is True
    assert report["container_logs_no_errors"] is True
    assert report["workdir_structure"]["harness_db_exists"] is True
    assert report["workdir_structure"]["directories"]["ledger"] is True
    assert report["workdir_structure"]["directories"]["conversations"] is True
    assert Path(REPORT_PATH).is_file()
