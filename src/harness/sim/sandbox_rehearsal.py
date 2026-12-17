from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sqlite3
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from harness.sim.contract_check import FrontDoorClient
from harness.sim.fake_model_gateway import FakeGatewayProcess
from harness.sim.generic_world import GenericWorldProcess

IMAGE = "forge-harness:sandbox-rehearsal"
REPORT_PATH = Path(__file__).resolve().parents[3] / "reports" / "sandbox-rehearsal.json"
REPO_ROOT = Path(__file__).resolve().parents[3]
TEST_SECRET = "whsec_dGVzdC1zZWNyZXQ="
WORLD_WEBHOOK_SECRET = "whsec_" + base64.b64encode(
    b"harbor-clinic-sandbox-rehearsal-world-key"
).decode("ascii")
PUBLIC_HOST = "host.docker.internal"
CONTAINER_PORT = 8123
DOCKER_PLATFORM = "linux/amd64"
HARNESS_REPO_URL = "https://github.com/yordi68/verified-delivery-harness"
CLIENT_NAME = "Harbor Clinic"
REQUEST_TEXT = (
    "Harbor Clinic needs software that reads each appointment request, "
    "checks the slot, books routine appointments, asks for coordinator "
    "approval when needed, sends confirmations, and handles late "
    "cancellations and reminders."
)
CHANGE_TEXT = (
    "Holiday schedule change: appointments more than 14 days ahead no longer need coordinator "
    "approval, and the late cancellation fee is waived during the holiday period. "
    "Everything else stays the same."
)
LOG_ERROR_MARKERS = (
    "Traceback (most recent call last)",
    "ModuleNotFoundError",
    "ImportError",
    "SyntaxError",
    "No module named",
    "Address already in use",
    "Application startup failed",
)


def _free_host_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run(args: list[str], *, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )


def _docker_logs(name: str) -> str:
    proc = _run(["docker", "logs", name], timeout=30.0)
    return (proc.stdout or "") + (proc.stderr or "")


def _stop_container(name: str) -> None:
    _run(["docker", "rm", "-f", name], timeout=30.0)


def _sanitize(text: str, secrets: list[str]) -> str:
    result = text
    for secret in secrets:
        if secret:
            result = result.replace(secret, "***")
    return result


def _inspect_image(image: str) -> dict[str, str] | None:
    proc = _run(
        ["docker", "image", "inspect", image, "--format", "{{.Id}}|{{.Os}}/{{.Architecture}}"],
        timeout=30.0,
    )
    if proc.returncode != 0:
        return None
    output = proc.stdout.strip()
    if "|" not in output:
        return None
    image_id, platform = output.split("|", 1)
    return {"id": image_id.strip(), "platform": platform.strip()}


def _ensure_image(image: str, *, build_if_missing: bool = True) -> dict[str, str]:
    info = _inspect_image(image)
    if info is not None:
        return info
    if not build_if_missing:
        raise RuntimeError(f"docker image {image} is not available")
    proc = _run(
        ["docker", "build", "--platform", DOCKER_PLATFORM, "-t", image, "."],
        timeout=600.0,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"docker build failed: {(proc.stderr or proc.stdout)[-2000:]}")
    info = _inspect_image(image)
    if info is None:
        raise RuntimeError(f"docker image {image} missing after build")
    return info


async def _wait_for_container_health(
    base_url: str, container_name: str, timeout: float
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            response = httpx.get(f"{base_url}/health", timeout=1.0)
            if response.status_code == 200:
                data = response.json()
                if isinstance(data, dict) and data.get("status") == "ok":
                    return data
                last_error = f"unexpected health body: {data}"
        except (httpx.HTTPError, ValueError) as exc:
            last_error = str(exc)
        inspect = _run(
            ["docker", "inspect", "-f", "{{.State.Running}}", container_name], timeout=15.0
        )
        if inspect.returncode != 0 or inspect.stdout.strip() != "true":
            logs = _docker_logs(container_name)
            raise RuntimeError(f"container exited before health: {logs[-2000:]}")
        await asyncio.sleep(0.25)
    logs = _docker_logs(container_name)
    raise RuntimeError(f"container did not become healthy: {last_error}; logs={logs[-2000:]}")


async def _wait_for_state(
    client: FrontDoorClient, order_id: str, targets: set[str], timeout: float = 45.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last = await client.call_tool("order_status", {"order_id": order_id}, timeout=10.0)
        if isinstance(last, dict) and last.get("state") in targets:
            return last
        await asyncio.sleep(0.25)
    raise AssertionError(f"order {order_id} never reached {targets}; last={last}")


def _git(args: list[str]) -> subprocess.CompletedProcess[str]:
    return _run(["git", *args], timeout=30.0)


def _inspect_remote(bare_repo: Path, release_v1_sha: str, release_v2_sha: str) -> dict[str, Any]:
    bare = _git(["--git-dir", str(bare_repo), "rev-parse", "--is-bare-repository"])
    log = _git(["--git-dir", str(bare_repo), "log", "--all", "--format=%H"])
    commits = [line.strip() for line in log.stdout.splitlines() if line.strip()]
    v1_mold = _git(
        ["--git-dir", str(bare_repo), "cat-file", "-e", f"{release_v1_sha}:mold/v1.0.0.json"]
    )
    v2_mold = _git(
        ["--git-dir", str(bare_repo), "cat-file", "-e", f"{release_v2_sha}:mold/v2.0.0.json"]
    )
    v2_v1_mold = _git(
        ["--git-dir", str(bare_repo), "cat-file", "-e", f"{release_v2_sha}:mold/v1.0.0.json"]
    )
    v1_manifest = _git(
        ["--git-dir", str(bare_repo), "cat-file", "-e", f"{release_v1_sha}:product.json"]
    )
    v1_decision = _git(
        ["--git-dir", str(bare_repo), "cat-file", "-e", f"{release_v1_sha}:app/decision.py"]
    )
    v1_issue = _git(
        ["--git-dir", str(bare_repo), "cat-file", "-e", f"{release_v1_sha}:issues/issue-1.md"]
    )
    v2_manifest = _git(
        ["--git-dir", str(bare_repo), "cat-file", "-e", f"{release_v2_sha}:product.json"]
    )
    v2_decision = _git(
        ["--git-dir", str(bare_repo), "cat-file", "-e", f"{release_v2_sha}:app/decision.py"]
    )
    v2_issue = _git(
        ["--git-dir", str(bare_repo), "cat-file", "-e", f"{release_v2_sha}:issues/issue-2.md"]
    )
    return {
        "path": str(bare_repo),
        "is_bare": bare.returncode == 0 and bare.stdout.strip().lower() == "true",
        "commits": commits,
        "contains_v1_commit": release_v1_sha in commits,
        "contains_v2_commit": release_v2_sha in commits,
        "v1_has_mold_v1": v1_mold.returncode == 0,
        "v2_has_mold_v2": v2_mold.returncode == 0,
        "v2_has_mold_v1": v2_v1_mold.returncode == 0,
        "v1_has_manifest": v1_manifest.returncode == 0,
        "v1_has_decision": v1_decision.returncode == 0,
        "v1_has_issue": v1_issue.returncode == 0,
        "v2_has_manifest": v2_manifest.returncode == 0,
        "v2_has_decision": v2_decision.returncode == 0,
        "v2_has_issue": v2_issue.returncode == 0,
    }


def _inspect_db(db_path: Path, product_id: str) -> dict[str, Any]:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        model_calls = [
            dict(row)
            for row in connection.execute(
                "SELECT model, input_tokens, output_tokens, cost_usd, outcome FROM model_calls ORDER BY id"
            )
        ]
        deliveries = [
            dict(row)
            for row in connection.execute(
                "SELECT request_id, status, served_by_version, summary FROM deliveries "
                "WHERE product_id = ? ORDER BY request_id",
                (product_id,),
            )
        ]
        molds = [
            row["version"]
            for row in connection.execute(
                "SELECT version FROM molds WHERE product_id = ? ORDER BY id", (product_id,)
            )
        ]
        releases = [
            dict(row)
            for row in connection.execute(
                "SELECT version, status, commit_sha, repo_url FROM releases "
                "WHERE product_id = ? ORDER BY id",
                (product_id,),
            )
        ]
        products = [
            dict(row) for row in connection.execute("SELECT product_id, active_version FROM products")
        ]
    finally:
        connection.close()
    total_cost = round(sum(float(row.get("cost_usd") or 0.0) for row in model_calls), 6)
    return {
        "model_calls": model_calls,
        "model_calls_count": len(model_calls),
        "model_calls_total_cost_usd": total_cost,
        "deliveries": deliveries,
        "molds": molds,
        "releases": releases,
        "products": products,
    }


def _workdir_structure(workdir: Path, product_id: str) -> dict[str, Any]:
    entries = sorted(item.name for item in workdir.iterdir())
    directories = ("ledger", "conversations", "deliveries", "reports", "logs", "products", "remotes")
    dirs = {name: (workdir / name).is_dir() for name in directories}
    product_repo = workdir / "products" / product_id
    releases_dir = workdir / "releases" / product_id
    return {
        "path": str(workdir),
        "entries": entries,
        "directories": dirs,
        "harness_db_exists": (workdir / "harness.db").is_file(),
        "remotes_dir_exists": (workdir / "remotes").is_dir(),
        "remote_bare_repo_exists": (workdir / "remotes" / f"{product_id}.git").is_dir(),
        "product_repo_exists": product_repo.is_dir(),
        "product_mold_v1_exists": (product_repo / "mold" / "v1.0.0.json").is_file(),
        "product_mold_v2_exists": (product_repo / "mold" / "v2.0.0.json").is_file(),
        "product_manifest_exists": (product_repo / "product.json").is_file(),
        "product_decision_exists": (product_repo / "app" / "decision.py").is_file(),
        "product_server_exists": (product_repo / "app" / "server.py").is_file(),
        "product_issue_1_exists": (product_repo / "issues" / "issue-1.md").is_file(),
        "product_issue_2_exists": (product_repo / "issues" / "issue-2.md").is_file(),
        "releases_dir_exists": releases_dir.is_dir(),
        "release_checkouts": sorted(item.name for item in releases_dir.iterdir())
        if releases_dir.is_dir()
        else [],
        "conversation_entries": (
            sorted(item.name for item in (workdir / "conversations").iterdir())
            if (workdir / "conversations").is_dir()
            else []
        ),
        "ledger_entries": (
            sorted(item.name for item in (workdir / "ledger").iterdir())
            if (workdir / "ledger").is_dir()
            else []
        ),
    }


async def run_rehearsal(
    *,
    image: str = IMAGE,
    report_path: Path | None = REPORT_PATH,
    workdir: Path | None = None,
    timeout: float = 45.0,
    build_if_missing: bool = True,
) -> dict[str, Any]:
    started_at = datetime.now(timezone.utc).isoformat()
    if workdir is None:
        workdir = Path(tempfile.mkdtemp(prefix="sandbox-rehearsal-"))
    workdir = workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    remotes_dir = workdir / "remotes"
    remotes_dir.mkdir(parents=True, exist_ok=True)
    suffix = uuid.uuid4().hex[:8]
    container_name = f"sandbox-rehearsal-{suffix}"
    run_id = f"run-harbor-{suffix}"
    new_order_id = f"harbor-new-{suffix}"
    change_order_id = f"harbor-change-{suffix}"
    host_port = _free_host_port()
    base_url = f"http://127.0.0.1:{host_port}"

    image_info = _ensure_image(image, build_if_missing=build_if_missing)
    report: dict[str, Any] = {
        "timestamp": started_at,
        "image": image,
        "image_id": image_info["id"],
        "docker_platform": image_info["platform"],
        "requested_platform": DOCKER_PLATFORM,
        "container_name": container_name,
        "host_port": host_port,
        "container_port": CONTAINER_PORT,
        "port_env": str(CONTAINER_PORT),
        "public_host": PUBLIC_HOST,
        "run_id": run_id,
        "workdir_path": str(workdir),
        "checks": [],
        "container_logs_no_errors": False,
        "ok": False,
    }
    checks: list[dict[str, Any]] = []
    secrets: list[str] = [TEST_SECRET, WORLD_WEBHOOK_SECRET]
    container_started = False
    error: BaseException | None = None

    def add_check(name: str, condition: bool, detail: Any = "") -> None:
        detail_text = detail if isinstance(detail, str) else json.dumps(detail, sort_keys=True)
        detail_text = _sanitize(detail_text, secrets)
        checks.append({"name": name, "ok": bool(condition), "detail": detail_text[:1500]})
        if not condition:
            raise AssertionError(f"{name}: {detail_text[:1500]}")

    try:
        async with GenericWorldProcess(
            host="0.0.0.0", public_host=PUBLIC_HOST
        ) as world, FakeGatewayProcess(host="0.0.0.0", public_host=PUBLIC_HOST) as gateway:
            secrets.extend([world.factory_token, world.app_token, gateway.api_key])
            report["world_port"] = world.port
            report["gateway_port"] = gateway.port
            world_payload = {**world.world_payload(), "webhook_secret": WORLD_WEBHOOK_SECRET}
            add_check(
                "world_payload_uses_public_host",
                world_payload["mcp_url"] == f"http://{PUBLIC_HOST}:{world.port}/mcp",
                world_payload["mcp_url"],
            )
            add_check(
                "gateway_env_uses_public_host",
                gateway.openai_env()["SIMHOURS_MODEL_OPENAI_BASE_URL"]
                == f"http://{PUBLIC_HOST}:{gateway.port}/v1",
                gateway.openai_env()["SIMHOURS_MODEL_OPENAI_BASE_URL"],
            )
            container_env = {
                "SIMHOURS_REGISTRATION_SECRET": TEST_SECRET,
                "SIMHOURS_WORKDIR": "/work",
                "PORT": str(CONTAINER_PORT),
                "SIMHOURS_MODEL_OPENAI_BASE_URL": f"http://{PUBLIC_HOST}:{gateway.port}/v1",
                "SIMHOURS_MODEL_API_KEY": gateway.api_key,
                "SIMHOURS_MODEL_NAME": gateway.model,
                "SIMHOURS_BUDGET_USD": "2.0",
                "SIMHOURS_GIT_REMOTE": "/work/remotes",
                "HARNESS_REPO_URL": HARNESS_REPO_URL,
            }
            report["container_env_public"] = {
                key: value
                for key, value in container_env.items()
                if key
                not in {
                    "SIMHOURS_REGISTRATION_SECRET",
                    "SIMHOURS_MODEL_API_KEY",
                }
            }
            docker_command = [
                "docker",
                "run",
                "--rm",
                "-d",
                "--name",
                container_name,
                "--platform",
                DOCKER_PLATFORM,
                "-p",
                f"127.0.0.1:{host_port}:{CONTAINER_PORT}",
                "-v",
                f"{workdir}:/work",
            ]
            for key, value in container_env.items():
                docker_command.extend(["-e", f"{key}={value}"])
            docker_command.append(image)
            started = _run(docker_command, timeout=120.0)
            if started.returncode != 0:
                raise RuntimeError(
                    f"docker run failed: {(started.stderr or started.stdout)[-2000:]}"
                )
            container_started = True
            container_id = started.stdout.strip().splitlines()[-1].strip() if started.stdout.strip() else ""
            report["container_id"] = container_id

            health = await _wait_for_container_health(base_url, container_name, timeout=timeout)
            report["health"] = health
            add_check("health_ok", health.get("status") == "ok", health)

            deliveries_report: dict[str, Any] = {}
            async with FrontDoorClient(f"{base_url}/mcp", TEST_SECRET) as client:
                accepted = await client.call_tool(
                    "submit_order",
                    {
                        "order_id": new_order_id,
                        "run_id": run_id,
                        "kind": "new_product",
                        "client_name": CLIENT_NAME,
                        "request_text": REQUEST_TEXT,
                        "world": world_payload,
                        "virtual_now": "2026-12-17T08:00:00Z",
                    },
                    timeout=10.0,
                )
                add_check("new_order_accepted", accepted.get("accepted") is True, accepted)
                product_id = accepted["product_id"]
                add_check("product_id_present", isinstance(product_id, str) and bool(product_id), product_id)
                report["product_id"] = product_id
                report["order_ids"] = {
                    "new_product": new_order_id,
                    "change": change_order_id,
                }

                status_v1 = await _wait_for_state(client, new_order_id, {"live", "failed"}, timeout=timeout)
                add_check("new_order_live", status_v1.get("state") == "live", status_v1)
                add_check("new_order_release_1_0_0", status_v1.get("release") == "1.0.0", status_v1)

                world_state_v1 = world.read_state()
                release_entries = [
                    entry["release"]
                    for entry in world_state_v1.get("releases", [])
                    if entry.get("order_id") == new_order_id
                ]
                add_check("world_release_count_v1", len(release_entries) == 1, len(release_entries))
                release_v1 = release_entries[0]
                add_check(
                    "world_release_v1_version",
                    release_v1.get("version") == "1.0.0"
                    and release_v1.get("product_id") == product_id,
                    release_v1,
                )
                add_check(
                    "world_release_v1_repo_url_https",
                    isinstance(release_v1.get("repo_url"), str)
                    and release_v1["repo_url"].startswith("https://"),
                    release_v1.get("repo_url"),
                )
                add_check(
                    "world_release_v1_commit_sha",
                    isinstance(release_v1.get("commit_sha"), str)
                    and len(release_v1["commit_sha"]) >= 7,
                    release_v1.get("commit_sha"),
                )
                v1_commit = release_v1["commit_sha"]

                first = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-apt-1",
                        "kind": "appointment.requested",
                        "virtual_now": "2026-12-17T09:05:00Z",
                        "payload": {"request_id": "apt-1"},
                    },
                    timeout=60.0,
                )
                deliveries_report["req-apt-1"] = first
                add_check("apt1_handled", first.get("status") == "handled", first)
                add_check("apt1_served_v1", first.get("served_by_version") == "1.0.0", first)
                add_check(
                    "apt1_not_placeholder",
                    isinstance(first.get("summary"), str)
                    and bool(first["summary"])
                    and not first["summary"].startswith("Placeholder app"),
                    first.get("summary"),
                )
                live = world.read_state()["live"]
                booking_one = next(
                    (
                        item
                        for item in live.get("bookings", {}).values()
                        if item.get("request_id") == "apt-1"
                    ),
                    None,
                )
                add_check(
                    "apt1_world_booking",
                    isinstance(booking_one, dict)
                    and booking_one.get("patient_id") == "pat-1"
                    and booking_one.get("slot_id") == "slot-1",
                    booking_one,
                )
                confirmation_one = next(
                    (
                        item
                        for item in live.get("notifications", {}).values()
                        if isinstance(booking_one, dict)
                        and item.get("booking_id") == booking_one.get("booking_id")
                    ),
                    None,
                )
                add_check(
                    "apt1_world_confirmation",
                    isinstance(confirmation_one, dict)
                    and confirmation_one.get("patient_id") == "pat-1",
                    confirmation_one,
                )

                cancel_v1 = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-cancel-v1",
                        "kind": "appointment.cancel_requested",
                        "virtual_now": "2026-12-17T11:30:00Z",
                        "payload": {"patient_id": "pat-9", "late": True},
                    },
                    timeout=60.0,
                )
                deliveries_report["req-cancel-v1"] = cancel_v1
                add_check("cancel_v1_handled", cancel_v1.get("status") == "handled", cancel_v1)
                add_check(
                    "cancel_v1_served_v1", cancel_v1.get("served_by_version") == "1.0.0", cancel_v1
                )
                charges_v1 = world.read_state()["live"].get("charges", {})
                add_check("cancel_v1_charge_count", len(charges_v1) == 1, len(charges_v1))
                charge_one = next(iter(charges_v1.values()))
                add_check(
                    "cancel_v1_charge_2500",
                    charge_one.get("patient_id") == "pat-9"
                    and charge_one.get("amount_cents") == 2500,
                    charge_one,
                )

                accepted_change = await client.call_tool(
                    "submit_order",
                    {
                        "order_id": change_order_id,
                        "run_id": run_id,
                        "kind": "change",
                        "product_id": product_id,
                        "client_name": CLIENT_NAME,
                        "request_text": CHANGE_TEXT,
                        "world": world_payload,
                        "virtual_now": "2026-12-17T12:00:00Z",
                    },
                    timeout=10.0,
                )
                add_check(
                    "change_order_accepted",
                    accepted_change.get("accepted") is True
                    and accepted_change.get("product_id") == product_id,
                    accepted_change,
                )

                status_v2 = await _wait_for_state(
                    client, change_order_id, {"live", "failed"}, timeout=timeout
                )
                add_check("change_order_live", status_v2.get("state") == "live", status_v2)
                add_check("change_order_release_2_0_0", status_v2.get("release") == "2.0.0", status_v2)

                world_state_v2 = world.read_state()
                changes_live = [
                    item
                    for item in world_state_v2.get("changes_live", [])
                    if item.get("order_id") == change_order_id
                ]
                add_check("world_changes_live_count", len(changes_live) == 1, len(changes_live))
                change_live = changes_live[0]
                v2_commit = change_live.get("commit_sha")
                add_check(
                    "world_change_v2_version",
                    change_live.get("version") == "2.0.0"
                    and isinstance(v2_commit, str)
                    and bool(v2_commit)
                    and v2_commit != v1_commit,
                    change_live,
                )

                cancel_v2 = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-cancel-v2",
                        "kind": "appointment.cancel_requested",
                        "virtual_now": "2026-12-17T12:30:00Z",
                        "payload": {"patient_id": "pat-10", "late": True},
                    },
                    timeout=60.0,
                )
                deliveries_report["req-cancel-v2"] = cancel_v2
                add_check("cancel_v2_handled", cancel_v2.get("status") == "handled", cancel_v2)
                add_check(
                    "cancel_v2_served_v2", cancel_v2.get("served_by_version") == "2.0.0", cancel_v2
                )
                charges_v2 = world.read_state()["live"].get("charges", {})
                add_check(
                    "cancel_v2_no_new_charge",
                    len(charges_v2) == 1
                    and all(item.get("patient_id") != "pat-10" for item in charges_v2.values()),
                    charges_v2,
                )

                apt2_v2 = await client.call_tool(
                    "deliver",
                    {
                        "product_id": product_id,
                        "request_id": "req-apt-2-v2",
                        "kind": "appointment.requested",
                        "virtual_now": "2026-12-17T13:00:00Z",
                        "payload": {"request_id": "apt-2"},
                    },
                    timeout=60.0,
                )
                deliveries_report["req-apt-2-v2"] = apt2_v2
                add_check("apt2_v2_handled", apt2_v2.get("status") == "handled", apt2_v2)
                add_check(
                    "apt2_v2_served_v2", apt2_v2.get("served_by_version") == "2.0.0", apt2_v2
                )
                live_v2 = world.read_state()["live"]
                booking_two = next(
                    (
                        item
                        for item in live_v2.get("bookings", {}).values()
                        if item.get("request_id") == "apt-2"
                    ),
                    None,
                )
                add_check(
                    "apt2_v2_world_booking",
                    isinstance(booking_two, dict)
                    and booking_two.get("patient_id") == "pat-2"
                    and booking_two.get("slot_id") == "slot-2",
                    booking_two,
                )
                report["deliveries"] = {
                    key: {
                        "request_id": value.get("request_id"),
                        "status": value.get("status"),
                        "served_by_version": value.get("served_by_version"),
                        "summary": value.get("summary"),
                    }
                    for key, value in deliveries_report.items()
                }
                report["releases"] = {
                    "v1": release_v1,
                    "v2": {
                        "order_id": change_order_id,
                        "product_id": product_id,
                        "version": change_live.get("version"),
                        "commit_sha": v2_commit,
                        "repo_url": release_v1.get("repo_url"),
                    },
                }
                report["gateway"] = {
                    "call_count": gateway.read_state().get("call_count"),
                    "total_cost_usd": gateway.read_state().get("total_cost_usd"),
                }
                report["world_state_summary"] = {
                    "phase": world.read_state().get("phase"),
                    "releases": len(world.read_state().get("releases", [])),
                    "changes_live": len(world.read_state().get("changes_live", [])),
                    "live_bookings": len(live_v2.get("bookings", {})),
                    "live_notifications": len(live_v2.get("notifications", {})),
                    "live_charges": len(live_v2.get("charges", {})),
                    "live_approvals": len(live_v2.get("approvals", {})),
                }

            logs = _docker_logs(container_name)
            log_tail = _sanitize(logs[-4000:], secrets)
            report["container_logs_tail"] = log_tail
            log_errors = [marker for marker in LOG_ERROR_MARKERS if marker in logs]
            report["container_logs_no_errors"] = not log_errors
            add_check(
                "container_logs_no_tracebacks_or_import_errors",
                not log_errors,
                log_errors,
            )
            _stop_container(container_name)
            container_started = False

            structure = _workdir_structure(workdir, product_id)
            report["workdir_structure"] = structure
            report["workdir"] = structure
            add_check("workdir_harness_db", structure["harness_db_exists"], structure)
            add_check("workdir_remotes_dir", structure["remotes_dir_exists"], structure)
            add_check("workdir_bare_remote_repo", structure["remote_bare_repo_exists"], structure)
            add_check(
                "workdir_ledger_and_conversations",
                structure["directories"]["ledger"] and structure["directories"]["conversations"],
                structure["directories"],
            )
            add_check(
                "workdir_product_repo",
                structure["product_repo_exists"]
                and structure["product_mold_v1_exists"]
                and structure["product_mold_v2_exists"],
                structure,
            )
            add_check(
                "workdir_product_forge_layout",
                structure["product_manifest_exists"]
                and structure["product_decision_exists"]
                and structure["product_server_exists"]
                and structure["product_issue_1_exists"]
                and structure["product_issue_2_exists"],
                structure,
            )
            add_check(
                "workdir_release_checkouts",
                structure["releases_dir_exists"] and len(structure["release_checkouts"]) >= 2,
                structure["release_checkouts"],
            )

            remote = _inspect_remote(
                workdir / "remotes" / f"{product_id}.git", v1_commit, v2_commit
            )
            report["remote"] = remote
            report["remote_commits"] = remote["commits"]
            add_check("remote_is_bare", remote["is_bare"], remote)
            add_check(
                "remote_contains_both_release_commits",
                remote["contains_v1_commit"] and remote["contains_v2_commit"],
                remote,
            )
            add_check(
                "remote_mold_files_in_commits",
                remote["v1_has_mold_v1"]
                and remote["v2_has_mold_v2"]
                and remote["v2_has_mold_v1"],
                remote,
            )
            add_check(
                "remote_product_artifacts_in_commits",
                remote["v1_has_manifest"]
                and remote["v1_has_decision"]
                and remote["v1_has_issue"]
                and remote["v2_has_manifest"]
                and remote["v2_has_decision"]
                and remote["v2_has_issue"],
                remote,
            )

            db_info = _inspect_db(workdir / "harness.db", product_id)
            report["db"] = db_info
            model_calls = db_info["model_calls"]
            add_check("db_model_calls_present", db_info["model_calls_count"] > 0, db_info["model_calls_count"])
            add_check(
                "db_model_calls_cost_positive",
                all(
                    float(row.get("cost_usd") or 0.0) > 0
                    and int(row.get("input_tokens") or 0) > 0
                    and int(row.get("output_tokens") or 0) > 0
                    for row in model_calls
                ),
                model_calls,
            )
            report["model_calls"] = {
                "count": db_info["model_calls_count"],
                "total_cost_usd": db_info["model_calls_total_cost_usd"],
                "models": sorted({str(row.get("model")) for row in model_calls}),
                "all_cost_positive": all(
                    float(row.get("cost_usd") or 0.0) > 0 for row in model_calls
                ),
            }
            delivery_rows = {row["request_id"]: row for row in db_info["deliveries"]}
            expected_deliveries = {
                "req-apt-1": ("handled", "1.0.0"),
                "req-cancel-v1": ("handled", "1.0.0"),
                "req-cancel-v2": ("handled", "2.0.0"),
                "req-apt-2-v2": ("handled", "2.0.0"),
            }
            add_check(
                "db_deliveries_recorded",
                set(delivery_rows) == set(expected_deliveries)
                and all(
                    delivery_rows[key]["status"] == status
                    and delivery_rows[key]["served_by_version"] == version
                    for key, (status, version) in expected_deliveries.items()
                ),
                delivery_rows,
            )
            add_check("db_molds_versions", db_info["molds"] == ["1.0.0", "2.0.0"], db_info["molds"])
            add_check(
                "db_release_rows",
                {row["version"] for row in db_info["releases"]} == {"1.0.0", "2.0.0"},
                db_info["releases"],
            )

        report["ok"] = True
    except BaseException as exc:
        error = exc
        report["ok"] = False
        report["error"] = _sanitize(f"{type(exc).__name__}: {exc}", secrets)
        if container_started:
            logs = _docker_logs(container_name)
            report["container_logs_tail"] = _sanitize(logs[-4000:], secrets)
            _stop_container(container_name)
            container_started = False
    finally:
        if container_started:
            _stop_container(container_name)
        report["checks"] = checks
        report["checks_passed"] = sum(1 for check in checks if check["ok"])
        report["checks_total"] = len(checks)
        report["completed_at"] = datetime.now(timezone.utc).isoformat()
        if report_path is not None:
            report_path = Path(report_path)
            report["report_path"] = str(report_path)
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    if error is not None:
        raise error
    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the Docker sandbox rehearsal.")
    parser.add_argument("--image", default=IMAGE)
    parser.add_argument("--report", default=str(REPORT_PATH))
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--timeout", type=float, default=45.0)
    parser.add_argument("--no-build", action="store_true")
    args = parser.parse_args(argv)
    report = asyncio.run(
        run_rehearsal(
            image=args.image,
            report_path=Path(args.report),
            workdir=Path(args.workdir) if args.workdir else None,
            timeout=args.timeout,
            build_if_missing=not args.no_build,
        )
    )
    print(json.dumps({"ok": report["ok"], "checks_passed": report["checks_passed"], "report_path": report.get("report_path")}))


if __name__ == "__main__":
    main()
