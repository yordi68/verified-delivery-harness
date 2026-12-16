"""Local Sim Hours contract check for Factory contract v1.

Acts like Sim Hours: signs every request with Standard Webhooks, exercises all
four front-door tools (``describe``, ``submit_order``, ``order_status``,
``deliver``), checks the negative authentication cases, verifies the background
lifecycle and change order through a local world simulator, and measures
response times against the contract deadlines.

Run as a library from tests or as a CLI against any running front door::

    python -m harness.sim.contract_check --url http://127.0.0.1:8000/mcp \\
        --secret "$SIMHOURS_REGISTRATION_SECRET"
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
import httpx2
from mcp import types as mcp_types
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client

from harness.mcp.authentication import build_webhook_headers, webhook_signature
from harness.sim.world_server import DEFAULT_CLIENT_NAME, DEFAULT_REQUEST_TEXT

CLIENT_INFO = mcp_types.Implementation(name="simhours-contract-check", version="1.0.0")

HALDEN_CHANGE_TEXT = (
    "Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get "
    "45 days for a full refund; other orders keep 30. Store credit for late returns gets a 10% bonus "
    "on the credit amount, after the label fee. And finance wants to see more of the refunds: the "
    "approval limit drops to $150. Everything else stays the same."
)


class ContractCheckError(AssertionError):
    pass


def _contains_none(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, dict):
        return any(_contains_none(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_none(item) for item in value)
    return False


def _validate_order_status_output(status: Any) -> str:
    """Return a contract violation description, or '' when the output is valid."""
    if not isinstance(status, dict) or "state" not in status:
        return f"malformed order_status: {status!r}"
    if _contains_none(status):
        return f"order_status contains null value: {status!r}"
    if "stage" in status and (not isinstance(status["stage"], str) or not status["stage"]):
        return f"order_status stage must be a non-empty string: {status!r}"
    if "note" in status and (not isinstance(status["note"], str) or not status["note"]):
        return f"order_status note must be a non-empty string: {status!r}"
    if "release" in status and (not isinstance(status["release"], str) or not status["release"]):
        return f"order_status release must be a version string: {status!r}"
    return ""


def _validate_deliver_output(
    response: Any,
    *,
    request_id: str,
    expect_version: str | None = None,
    forbid_version: bool = False,
) -> str:
    """Return a contract violation description, or '' when the output is valid."""
    if not isinstance(response, dict):
        return f"malformed deliver response: {response!r}"
    if _contains_none(response):
        return f"deliver response contains null value: {response!r}"
    if response.get("request_id") != request_id:
        return f"deliver request_id mismatch: {response!r}"
    if response.get("status") not in {"handled", "deferred", "rejected"}:
        return f"deliver status invalid: {response!r}"
    if "summary" in response:
        summary = response["summary"]
        if not isinstance(summary, str) or len(summary) > 2000:
            return f"deliver summary must be a string <= 2000 chars: {response!r}"
    if forbid_version and "served_by_version" in response:
        return f"rejected deliver must omit served_by_version: {response!r}"
    if "served_by_version" in response:
        version = response["served_by_version"]
        if not isinstance(version, str) or not version:
            return f"deliver served_by_version must be a non-empty string: {response!r}"
    if expect_version is not None and response.get("served_by_version") != expect_version:
        return f"deliver served_by_version mismatch: {response!r}"
    return ""


@dataclass
class CheckRecord:
    name: str
    ok: bool
    detail: str = ""
    duration_ms: int | None = None


@dataclass
class ContractReport:
    checks: list[CheckRecord] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    run_id: str | None = None
    product_id: str | None = None
    release_v1: dict[str, Any] | None = None
    release_v2: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(check.ok for check in self.checks)

    @property
    def failures(self) -> list[CheckRecord]:
        return [check for check in self.checks if not check.ok]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "run_id": self.run_id,
            "product_id": self.product_id,
            "release_v1": self.release_v1,
            "release_v2": self.release_v2,
            "metrics": self.metrics,
            "checks": [asdict(check) for check in self.checks],
        }


class SimHoursSigner(httpx2.Auth):
    """Signs every MCP HTTP request with Standard Webhooks headers."""

    def __init__(self, secret: str) -> None:
        self.secret = secret

    def auth_flow(self, request: Any):  # type: ignore[no-untyped-def]
        body = request.content if request.content is not None else b""
        for key, value in build_webhook_headers(self.secret, body).items():
            request.headers[key] = value
        yield request


def extract_result(result: Any) -> Any:
    if getattr(result, "is_error", False):
        texts = [getattr(item, "text", "") for item in (getattr(result, "content", None) or [])]
        raise ContractCheckError("tool error: " + " ".join(texts or ["unknown"]))
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    texts = [getattr(item, "text", "") for item in (getattr(result, "content", None) or [])]
    text = "\n".join(texts)
    try:
        return json.loads(text)
    except ValueError:
        return text


class FrontDoorClient:
    def __init__(self, url: str, secret: str, *, mode: str = "auto", read_timeout: float = 70.0) -> None:
        self.url = url
        self.secret = secret
        self.mode = mode
        self.read_timeout = read_timeout
        self._http: httpx2.AsyncClient | None = None
        self._client: Client | None = None

    async def __aenter__(self) -> "FrontDoorClient":
        timeout = httpx2.Timeout(10.0, read=self.read_timeout)
        self._http = httpx2.AsyncClient(auth=SimHoursSigner(self.secret), timeout=timeout)
        transport = streamable_http_client(self.url, http_client=self._http)
        self._client = Client(
            transport,
            mode=self.mode,
            client_info=CLIENT_INFO,
            read_timeout_seconds=self.read_timeout,
        )
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        if self._client is not None:
            await self._client.__aexit__(*exc_info)
        if self._http is not None:
            await self._http.aclose()

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *, timeout: float = 30.0) -> Any:
        assert self._client is not None
        try:
            result = await asyncio.wait_for(self._client.call_tool(name, arguments or {}), timeout)
        except asyncio.TimeoutError as exc:
            raise ContractCheckError(f"{name} timed out after {timeout}s") from exc
        return extract_result(result)

    async def raw_call(self, name: str, arguments: dict[str, Any], *, timeout: float = 30.0) -> tuple[Any, float]:
        started = time.perf_counter()
        data = await self.call_tool(name, arguments, timeout=timeout)
        return data, (time.perf_counter() - started) * 1000.0


def _signed_post(url: str, body: bytes, headers: dict[str, str], timeout: float = 10.0) -> httpx.Response:
    base = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    base.update(headers)
    return httpx.post(url, content=body, headers=base, timeout=timeout)


def check_negative_auth(url: str, secret: str) -> list[CheckRecord]:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8")
    now = int(time.time())

    bad_headers = build_webhook_headers(secret, body)
    bad_headers["webhook-signature"] = "v1," + base64.b64encode(b"\x00" * 32).decode("ascii")

    stale_id = str(uuid.uuid4())
    stale_timestamp = now - 3600
    stale_headers = {
        "webhook-id": stale_id,
        "webhook-timestamp": str(stale_timestamp),
        "webhook-signature": f"v1,{webhook_signature(secret, stale_id, stale_timestamp, body)}",
    }

    orig_body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode("utf-8")
    tampered_body = json.dumps(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {"tampered": True}}
    ).encode("utf-8")
    tampered_headers = build_webhook_headers(secret, orig_body)

    cases: list[tuple[str, bytes, dict[str, str]]] = [
        ("auth_missing", body, {}),
        ("auth_bearer_only_rejected", body, {"Authorization": f"Bearer {secret}"}),
        ("auth_bad_signature", body, bad_headers),
        ("auth_stale_timestamp", body, stale_headers),
        ("auth_tampered_body", tampered_body, tampered_headers),
    ]
    records: list[CheckRecord] = []
    for name, payload, headers in cases:
        started = time.perf_counter()
        try:
            response = _signed_post(url, payload, headers)
            elapsed = int((time.perf_counter() - started) * 1000)
            records.append(
                CheckRecord(
                    name=name,
                    ok=response.status_code == 401,
                    detail=f"status={response.status_code}",
                    duration_ms=elapsed,
                )
            )
        except httpx.HTTPError as exc:
            records.append(CheckRecord(name=name, ok=False, detail=f"connection error: {exc}"))

    replay_body = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}).encode("utf-8")
    replay_id = str(uuid.uuid4())
    replay_headers = build_webhook_headers(secret, replay_body, webhook_id=replay_id)
    started = time.perf_counter()
    try:
        first = _signed_post(url, replay_body, replay_headers)
        second = _signed_post(url, replay_body, replay_headers)
        elapsed = int((time.perf_counter() - started) * 1000)
        records.append(
            CheckRecord(
                name="auth_replay_webhook_id",
                ok=first.status_code != 401 and second.status_code == 401,
                detail=f"first={first.status_code} replay={second.status_code}",
                duration_ms=elapsed,
            )
        )
    except httpx.HTTPError as exc:
        records.append(CheckRecord(name="auth_replay_webhook_id", ok=False, detail=f"connection error: {exc}"))
    return records


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LocalWorld:
    """Context manager running the local Sim Hours world simulator subprocess."""

    def __init__(
        self,
        *,
        factory_token: str | None = None,
        app_token: str | None = None,
        state_file: Path | None = None,
    ) -> None:
        self.factory_token = factory_token or f"factory-{uuid.uuid4().hex[:12]}"
        self.app_token = app_token or f"app-{uuid.uuid4().hex[:12]}"
        self.state_file = state_file or (Path(tempfile.mkdtemp(prefix="simworld-")) / "world-state.json")
        self.port = _free_port()
        self.process: subprocess.Popen[Any] | None = None

    @property
    def mcp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    @property
    def health_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/health"

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    async def __aenter__(self) -> "LocalWorld":
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        log_path = self.state_file.with_suffix(".log")
        log_file = log_path.open("w", encoding="utf-8")
        env = os.environ.copy()
        src_dir = str(Path(__file__).resolve().parents[2])
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else src_dir
        try:
            self.process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "harness.sim.world_server",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(self.port),
                    "--factory-token",
                    self.factory_token,
                    "--app-token",
                    self.app_token,
                    "--state-file",
                    str(self.state_file),
                ],
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        finally:
            log_file.close()
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                tail = log_path.read_text(encoding="utf-8")[-1000:]
                raise ContractCheckError(f"world simulator exited early: {tail}")
            try:
                response = httpx.get(self.health_url, timeout=0.5)
                if response.status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
        raise ContractCheckError("world simulator did not become healthy")

    async def __aexit__(self, *exc_info: Any) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                await asyncio.to_thread(self.process.wait, 5)
            except subprocess.TimeoutExpired:
                self.process.kill()


async def run_contract_check(
    target_url: str,
    secret: str,
    *,
    world: LocalWorld | None = None,
    delivery_timeout: float = 60.0,
    mode: str = "auto",
    order_prefix: str | None = None,
    lifecycle_timeout: float = 45.0,
) -> ContractReport:
    """Run the full contract check against ``target_url`` and return a report."""

    report = ContractReport()
    prefix = order_prefix or f"contract-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    run_id = f"run-{prefix}"
    report.run_id = run_id
    order_id = f"{prefix}-new"
    change_order_id = f"{prefix}-change"
    virtual_now = "2026-12-14T08:00:00Z"

    def add(name: str, ok: bool, detail: str = "", duration_ms: int | None = None) -> None:
        report.checks.append(CheckRecord(name=name, ok=ok, detail=detail, duration_ms=duration_ms))

    own_world = world is None
    active_world = world or LocalWorld()

    try:
        # Negative auth checks are independent of MCP sessions.
        report.checks.extend(await asyncio.to_thread(check_negative_auth, target_url, secret))

        if own_world:
            await active_world.__aenter__()

        async with FrontDoorClient(target_url, secret, mode=mode, read_timeout=delivery_timeout + 15) as client:
            # 1. describe
            try:
                described, ms = await client.raw_call("describe", {}, timeout=5.0)
                report.metrics["describe_ms"] = round(ms, 1)
                required = ("contract_version", "name", "version", "repo_url", "harnesses", "models")
                missing = [key for key in required if key not in described] if isinstance(described, dict) else list(required)
                ok = (
                    isinstance(described, dict)
                    and described.get("contract_version") == "1"
                    and not missing
                    and isinstance(described.get("harnesses"), (list, tuple, dict))
                    and isinstance(described.get("models"), (list, tuple, dict))
                    and isinstance(described.get("name"), str)
                    and bool(described.get("name"))
                    and isinstance(described.get("version"), str)
                    and bool(described.get("version"))
                    and ms <= 5000
                )
                add("describe", ok, f"missing={missing} ms={ms:.1f}", int(ms))
            except Exception as exc:
                add("describe", False, str(exc)[:300])

            world_info = {
                "mcp_url": active_world.mcp_url,
                "factory_token": active_world.factory_token,
                "app_token": active_world.app_token,
                "expires_at": "2026-12-20T00:00:00Z",
            }
            new_order = {
                "order_id": order_id,
                "run_id": run_id,
                "kind": "new_product",
                "client_name": DEFAULT_CLIENT_NAME,
                "request_text": DEFAULT_REQUEST_TEXT,
                "world": world_info,
                "virtual_now": virtual_now,
            }

            # 2. submit_order (new product)
            product_id: str | None = None
            accepted: Any = None
            try:
                accepted, ms = await client.raw_call("submit_order", new_order, timeout=10.0)
                report.metrics["submit_order_ms"] = round(ms, 1)
                product_id = accepted.get("product_id") if isinstance(accepted, dict) else None
                report.product_id = product_id
                ok = (
                    isinstance(accepted, dict)
                    and not _contains_none(accepted)
                    and accepted.get("accepted") is True
                    and isinstance(product_id, str)
                    and bool(product_id)
                    and isinstance(accepted.get("message"), str)
                    and ms <= 10000
                )
                add("submit_order", ok, f"product_id={product_id} ms={ms:.1f}", int(ms))
            except Exception as exc:
                add("submit_order", False, str(exc)[:300])

            # 3. duplicate submit_order is idempotent on order_id: exact same answer
            try:
                duplicate, ms = await client.raw_call("submit_order", new_order, timeout=10.0)
                ok = (
                    isinstance(duplicate, dict)
                    and isinstance(accepted, dict)
                    and not _contains_none(duplicate)
                    and duplicate == accepted
                )
                add(
                    "submit_order_duplicate",
                    ok,
                    f"first={accepted} duplicate={duplicate} ms={ms:.1f}",
                    int(ms),
                )
            except Exception as exc:
                add("submit_order_duplicate", False, str(exc)[:300])

            # 4. order_status until live
            release_v1: dict[str, Any] | None = None
            if product_id:
                started = time.perf_counter()
                seen_states: list[str] = []
                status_error = ""
                slow_status = False
                release_v1_version: str | None = None
                while time.perf_counter() - started < lifecycle_timeout:
                    try:
                        status, ms = await client.raw_call("order_status", {"order_id": order_id}, timeout=5.0)
                        if ms > 5000:
                            slow_status = True
                        output_error = _validate_order_status_output(status)
                        if output_error:
                            status_error = output_error
                            break
                        state = status["state"]
                        if not seen_states or seen_states[-1] != state:
                            seen_states.append(state)
                        if state == "live":
                            release = status.get("release")
                            if not isinstance(release, str) or not release:
                                status_error = f"live order_status missing release version: {status!r}"
                            else:
                                release_v1_version = release
                            break
                        if state == "failed":
                            status_error = f"order failed: {status.get('note')}"
                            break
                    except Exception as exc:
                        status_error = str(exc)[:200]
                        break
                    await asyncio.sleep(0.1)
                lifecycle_s = time.perf_counter() - started
                report.metrics["initial_lifecycle_seconds"] = round(lifecycle_s, 2)
                report.metrics["initial_states_seen"] = seen_states
                if release_v1_version and active_world.state_file.exists():
                    world_state = active_world.read_state()
                    matching = [
                        r
                        for r in world_state.get("releases", [])
                        if r.get("order_id") == order_id and isinstance(r.get("release"), dict)
                    ]
                    if len(matching) == 1:
                        release_v1 = dict(matching[0]["release"])
                ok_release = (
                    isinstance(release_v1, dict)
                    and release_v1.get("product_id") == product_id
                    and bool(release_v1.get("version"))
                    and release_v1.get("version") == release_v1_version
                    and bool(release_v1.get("commit_sha"))
                    and bool(release_v1.get("repo_url"))
                )
                report.release_v1 = release_v1
                add(
                    "order_status_live",
                    isinstance(release_v1_version, str)
                    and bool(release_v1_version)
                    and ok_release
                    and not status_error
                    and not slow_status,
                    status_error
                    or f"states={seen_states} release_version={release_v1_version} "
                    f"release={release_v1} slow_status={slow_status}",
                    int(lifecycle_s * 1000),
                )
            else:
                add("order_status_live", False, "no product_id from submit_order")

            # 5. world received mark_build_complete and duplicate order made one build
            if release_v1 and active_world.state_file.exists():
                world_state = active_world.read_state()
                matching = [r for r in world_state.get("releases", []) if r.get("order_id") == order_id]
                ok_mark = (
                    len(matching) == 1
                    and matching[0]["release"].get("version") == release_v1.get("version")
                    and matching[0]["release"].get("commit_sha") == release_v1.get("commit_sha")
                    and matching[0]["release"].get("product_id") == product_id
                )
                add("mark_build_complete", ok_mark, f"matching_releases={len(matching)}")

            # 6. deliver + duplicate delivery + different request_id
            if product_id and release_v1:
                deliver_args = {
                    "product_id": product_id,
                    "request_id": f"{prefix}-req-1",
                    "kind": "ticket.created",
                    "virtual_now": "2026-12-14T09:05:00Z",
                    "payload": {
                        "ticket_id": f"{prefix}-t1",
                        "message": "Rain jacket, $180, not final sale. Delivered Dec 1, ticket Dec 14. Tags on, too big, wants money back.",
                    },
                }
                try:
                    first, ms = await client.raw_call("deliver", deliver_args, timeout=delivery_timeout)
                    report.metrics["deliver_ms"] = round(ms, 1)
                    output_error = _validate_deliver_output(
                        first,
                        request_id=deliver_args["request_id"],
                        expect_version=release_v1.get("version"),
                    )
                    ok = (
                        not output_error
                        and isinstance(first.get("summary"), str)
                        and first.get("status") in {"handled", "deferred", "rejected"}
                        and ms <= delivery_timeout * 1000
                    )
                    add("deliver", ok, output_error or f"response={first} ms={ms:.1f}", int(ms))
                except Exception as exc:
                    add("deliver", False, str(exc)[:300])
                    first = None
                if first is not None:
                    try:
                        second, ms2 = await client.raw_call("deliver", deliver_args, timeout=delivery_timeout)
                        add(
                            "deliver_duplicate",
                            isinstance(second, dict)
                            and not _contains_none(second)
                            and second == first,
                            f"first={first} second={second} ms={ms2:.1f}",
                            int(ms2),
                        )
                    except Exception as exc:
                        add("deliver_duplicate", False, str(exc)[:300])
                    changed = {**deliver_args, "request_id": f"{prefix}-req-2"}
                    try:
                        other, ms2 = await client.raw_call("deliver", changed, timeout=delivery_timeout)
                        other_error = _validate_deliver_output(
                            other,
                            request_id=changed["request_id"],
                            expect_version=release_v1.get("version"),
                        )
                        add(
                            "deliver_distinct_request",
                            not other_error
                            and other.get("status") in {"handled", "deferred", "rejected"}
                            and ms2 <= delivery_timeout * 1000,
                            other_error or f"response={other} ms={ms2:.1f}",
                            int(ms2),
                        )
                    except Exception as exc:
                        add("deliver_distinct_request", False, str(exc)[:300])

                # Rejected/no-release deliveries omit served_by_version and contain no nulls.
                try:
                    rejected_args = {
                        "product_id": f"{prefix}-missing-product",
                        "request_id": f"{prefix}-req-rejected",
                        "kind": "ticket.created",
                        "virtual_now": "2026-12-14T09:00:00Z",
                        "payload": {"message": "Delivery to a product with no live release."},
                    }
                    rejected, ms = await client.raw_call("deliver", rejected_args, timeout=delivery_timeout)
                    rejected_error = _validate_deliver_output(
                        rejected,
                        request_id=rejected_args["request_id"],
                        forbid_version=True,
                    )
                    ok = (
                        not rejected_error
                        and rejected.get("status") == "rejected"
                        and isinstance(rejected.get("summary"), str)
                        and ms <= delivery_timeout * 1000
                    )
                    add(
                        "deliver_rejected_no_release",
                        ok,
                        rejected_error or f"response={rejected} ms={ms:.1f}",
                        int(ms),
                    )
                except Exception as exc:
                    add("deliver_rejected_no_release", False, str(exc)[:300])

                # 7. change order while busy; old version keeps serving, new version goes live
                change_payload = {
                    "order_id": change_order_id,
                    "run_id": run_id,
                    "kind": "change",
                    "product_id": product_id,
                    "client_name": DEFAULT_CLIENT_NAME,
                    "request_text": HALDEN_CHANGE_TEXT,
                    "world": world_info,
                    "virtual_now": "2026-12-14T12:00:00Z",
                }
                try:
                    accepted_change, ms = await client.raw_call("submit_order", change_payload, timeout=10.0)
                    add(
                        "submit_change_order",
                        isinstance(accepted_change, dict)
                        and accepted_change.get("accepted") is True
                        and accepted_change.get("product_id") == product_id
                        and ms <= 10000,
                        f"response={accepted_change} ms={ms:.1f}",
                        int(ms),
                    )
                except Exception as exc:
                    add("submit_change_order", False, str(exc)[:300])

                try:
                    during_args = {
                        "product_id": product_id,
                        "request_id": f"{prefix}-req-during",
                        "kind": "ticket.created",
                        "virtual_now": "2026-12-14T12:01:00Z",
                        "payload": {"message": "Delivery arriving during the change-over."},
                    }
                    during, ms = await client.raw_call("deliver", during_args, timeout=delivery_timeout)
                    during_error = _validate_deliver_output(during, request_id=during_args["request_id"])
                    add(
                        "deliver_during_change",
                        not during_error
                        and during.get("status") in {"handled", "deferred", "rejected"}
                        and isinstance(during.get("served_by_version"), str)
                        and ms <= delivery_timeout * 1000,
                        during_error or f"response={during} ms={ms:.1f}",
                        int(ms),
                    )
                except Exception as exc:
                    add("deliver_during_change", False, str(exc)[:300])

                release_v2: dict[str, Any] | None = None
                release_v2_version: str | None = None
                started = time.perf_counter()
                change_error = ""
                seen_change_states: list[str] = []
                while time.perf_counter() - started < lifecycle_timeout:
                    try:
                        status, _ms = await client.raw_call(
                            "order_status", {"order_id": change_order_id}, timeout=5.0
                        )
                        output_error = _validate_order_status_output(status)
                        if output_error:
                            change_error = output_error
                            break
                        state = status["state"]
                        if not seen_change_states or seen_change_states[-1] != state:
                            seen_change_states.append(state)
                        if state == "live":
                            release = status.get("release")
                            if not isinstance(release, str) or not release:
                                change_error = f"live change order_status missing release version: {status!r}"
                            else:
                                release_v2_version = release
                            break
                        if state == "failed":
                            change_error = f"change failed: {status.get('note')}"
                            break
                    except Exception as exc:
                        change_error = str(exc)[:200]
                        break
                    await asyncio.sleep(0.1)
                change_s = time.perf_counter() - started
                report.metrics["change_lifecycle_seconds"] = round(change_s, 2)
                report.metrics["change_states_seen"] = seen_change_states
                changes: list[dict[str, Any]] = []
                if active_world.state_file.exists():
                    world_state = active_world.read_state()
                    changes = [
                        c for c in world_state.get("changes_live", []) if c.get("order_id") == change_order_id
                    ]
                    if len(changes) == 1:
                        change_record = changes[0]
                        version_value = change_record.get("version")
                        commit_value = change_record.get("commit_sha")
                        if (
                            isinstance(release_v2_version, str)
                            and release_v2_version
                            and isinstance(version_value, str)
                            and version_value
                            and isinstance(commit_value, str)
                            and commit_value
                        ):
                            repo_url = release_v1.get("repo_url") if isinstance(release_v1, dict) else ""
                            release_v2 = {
                                "product_id": product_id,
                                "version": version_value,
                                "repo_url": repo_url if isinstance(repo_url, str) else "",
                                "commit_sha": commit_value,
                            }
                report.release_v2 = release_v2
                ok_change_release = (
                    isinstance(release_v2, dict)
                    and isinstance(release_v2_version, str)
                    and bool(release_v2_version)
                    and release_v2.get("product_id") == product_id
                    and bool(release_v2.get("version"))
                    and release_v2.get("version") == release_v2_version
                    and isinstance(release_v1, dict)
                    and release_v2.get("version") != release_v1.get("version")
                    and bool(release_v2.get("commit_sha"))
                    and release_v2.get("commit_sha") != release_v1.get("commit_sha")
                    and len(changes) == 1
                    and changes[0].get("version") == release_v2_version
                )
                add(
                    "change_order_live",
                    isinstance(release_v2_version, str)
                    and bool(release_v2_version)
                    and ok_change_release
                    and not change_error,
                    change_error
                    or f"states={seen_change_states} release_version={release_v2_version} release={release_v2}",
                    int(change_s * 1000),
                )

                if release_v2 and active_world.state_file.exists():
                    ok_report = (
                        len(changes) == 1
                        and changes[0].get("version") == release_v2_version
                        and changes[0].get("commit_sha") == release_v2.get("commit_sha")
                        and isinstance(release_v1, dict)
                        and changes[0].get("commit_sha") != release_v1.get("commit_sha")
                    )
                    add("report_change_live", ok_report, f"matching_changes={len(changes)}")

                    after_args = {
                        "product_id": product_id,
                        "request_id": f"{prefix}-req-after",
                        "kind": "ticket.created",
                        "virtual_now": "2026-12-14T12:05:00Z",
                        "payload": {"message": "Ticket after the change order is live."},
                    }
                    try:
                        after, ms = await client.raw_call("deliver", after_args, timeout=delivery_timeout)
                        after_error = _validate_deliver_output(
                            after,
                            request_id=after_args["request_id"],
                            expect_version=release_v2.get("version"),
                        )
                        add(
                            "deliver_after_change",
                            not after_error
                            and after.get("status") in {"handled", "deferred", "rejected"}
                            and ms <= delivery_timeout * 1000,
                            after_error or f"response={after} ms={ms:.1f}",
                            int(ms),
                        )
                    except Exception as exc:
                        add("deliver_after_change", False, str(exc)[:300])

                    # order_status for unknown order is an error, not a crash
                    try:
                        unknown = await client.call_tool("order_status", {"order_id": f"{prefix}-missing"}, timeout=5.0)
                        add("order_status_unknown", False, f"expected tool error, got {unknown}")
                    except Exception as exc:
                        add("order_status_unknown", True, str(exc)[:120])
    except Exception as exc:
        add("contract_check_internal", False, f"{type(exc).__name__}: {exc}")
    finally:
        if own_world:
            await active_world.__aexit__(None, None, None)
    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the local Sim Hours Factory contract v1 check.")
    parser.add_argument("--url", required=True, help="Front door MCP URL (e.g. http://127.0.0.1:8000/mcp)")
    parser.add_argument(
        "--secret",
        default=os.environ.get("SIMHOURS_REGISTRATION_SECRET"),
        help="Registration secret (default: SIMHOURS_REGISTRATION_SECRET)",
    )
    parser.add_argument("--delivery-timeout", type=float, default=60.0)
    parser.add_argument("--mode", default="auto", choices=["auto", "legacy"])
    parser.add_argument("--order-prefix", default=None)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    if not args.secret:
        parser.error("--secret or SIMHOURS_REGISTRATION_SECRET is required")

    report = asyncio.run(
        run_contract_check(
            args.url,
            args.secret,
            delivery_timeout=args.delivery_timeout,
            mode=args.mode,
            order_prefix=args.order_prefix,
        )
    )
    output = report.to_dict()
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(json.dumps(output, indent=2))
    raise SystemExit(0 if report.ok else 1)


if __name__ == "__main__":
    main()
