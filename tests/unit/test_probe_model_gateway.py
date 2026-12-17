from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from harness.redaction import clear_secrets
from harness.runtime.model_gateway import clear_readiness_cache
from scripts.probe_model_gateway import main as probe_main

REPO_ROOT = Path(__file__).resolve().parents[2]
MODEL_ENV_KEYS = (
    "SIMHOURS_MODEL_OPENAI_BASE_URL",
    "SIMHOURS_MODEL_ANTHROPIC_BASE_URL",
    "SIMHOURS_MODEL_BASE_URL",
    "SIMHOURS_MODEL_API_KEY",
    "SIMHOURS_MODEL_NAME",
    "SIMHOURS_MODEL",
    "HARNESS_MODELS",
    "SIMHOURS_BUDGET_USD",
    "SIMHOURS_MODEL_CALL_MAX_USD",
    "SIMHOURS_MODEL_INPUT_USD_PER_MTOK",
    "SIMHOURS_MODEL_OUTPUT_USD_PER_MTOK",
)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.requests.append(
            {
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": body.decode("utf-8", errors="replace"),
            }
        )
        delay = getattr(self.server, "delay", 0.0)
        if delay:
            time.sleep(delay)
        payload = self.server.payload
        if callable(payload):
            payload = payload()
        encoded = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(self.server.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            return


class _FakeServer:
    def __init__(self, *, status: int = 200, payload: dict | None = None, delay: float = 0.0) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.requests = []
        self.httpd.status = status
        self.httpd.payload = payload if payload is not None else {}
        self.httpd.delay = delay
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    @property
    def requests(self) -> list[dict]:
        return self.httpd.requests

    def __enter__(self) -> "_FakeServer":
        self.thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2.0)


@pytest.fixture(autouse=True)
def _clean_gateway_state():
    clear_readiness_cache()
    clear_secrets()
    yield
    clear_readiness_cache()
    clear_secrets()


def _clear_model_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in MODEL_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_probe_ready_openai_env_writes_summary_without_secret(tmp_path, monkeypatch, capsys):
    _clear_model_env(monkeypatch)
    secret = "unit-test-openai-key-7c1f9a"
    payload = {
        "choices": [{"message": {"content": "FORGE_READY"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        "cost_usd": 0.0012,
    }
    with _FakeServer(payload=payload) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", secret)
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-model")
        monkeypatch.setenv("SIMHOURS_BUDGET_USD", "4.5")
        out_path = tmp_path / "probe.json"
        exit_code = probe_main(["--json-out", str(out_path), "--timeout", "3"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 0
        assert summary == json.loads(out_path.read_text(encoding="utf-8"))
        assert set(summary) == {
            "budget_usd",
            "code",
            "configured",
            "cost_usd",
            "latency_ms",
            "marker",
            "model",
            "pricing_status",
            "provider",
            "ready",
            "reason",
        }
        assert summary["configured"] is True
        assert summary["provider"] == "openai"
        assert summary["model"] == "probe-model"
        assert summary["ready"] is True
        assert summary["code"] == "ready"
        assert "live response" in summary["reason"]
        assert summary["marker"] is True
        assert isinstance(summary["latency_ms"], int)
        assert summary["latency_ms"] >= 0
        assert summary["cost_usd"] == pytest.approx(0.0012)
        assert summary["pricing_status"] == "explicit"
        assert summary["budget_usd"] == pytest.approx(4.5)
        assert secret not in captured.out
        assert secret not in captured.err
        assert secret not in out_path.read_text(encoding="utf-8")
        assert len(server.requests) == 1
        request = server.requests[0]
        assert request["path"] == "/v1/chat/completions"
        assert request["headers"]["authorization"] == f"Bearer {secret}"
        assert json.loads(request["body"])["model"] == "probe-model"


def test_probe_not_ready_http_error_redacts_key_and_exits_one(tmp_path, monkeypatch, capsys):
    _clear_model_env(monkeypatch)
    secret = "unit-test-secret-key-that-must-not-leak-42"
    payload = {"error": {"message": f"invalid api key {secret}"}}
    with _FakeServer(status=401, payload=payload) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url)
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", secret)
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-model")
        monkeypatch.setenv("SIMHOURS_BUDGET_USD", "1")
        out_path = tmp_path / "probe-error.json"
        exit_code = probe_main(["--json-out", str(out_path)])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 1
        assert summary == json.loads(out_path.read_text(encoding="utf-8"))
        assert summary["configured"] is True
        assert summary["provider"] == "openai"
        assert summary["model"] == "probe-model"
        assert summary["ready"] is False
        assert summary["code"] == "http_401"
        assert summary["reason"] is not None
        assert "invalid api key" in summary["reason"]
        assert "[redacted]" in summary["reason"]
        assert summary["marker"] is None
        assert summary["cost_usd"] is None
        assert summary["pricing_status"] is None
        assert summary["budget_usd"] == pytest.approx(1.0)
        assert isinstance(summary["latency_ms"], int)
        assert summary["latency_ms"] >= 0
        assert secret not in captured.out
        assert secret not in captured.err
        assert secret not in out_path.read_text(encoding="utf-8")
        assert len(server.requests) == 1


def test_probe_missing_config_exits_one(tmp_path, monkeypatch, capsys):
    _clear_model_env(monkeypatch)
    out_path = tmp_path / "missing.json"
    exit_code = probe_main(["--json-out", str(out_path)])
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert exit_code == 1
    assert summary == json.loads(out_path.read_text(encoding="utf-8"))
    assert summary["configured"] is False
    assert summary["provider"] == "openai"
    assert summary["model"] == "gpt-4o-mini"
    assert summary["ready"] is False
    assert summary["code"] == "not_configured"
    assert "not configured" in summary["reason"]
    assert summary["marker"] is None
    assert summary["latency_ms"] is None
    assert summary["cost_usd"] is None
    assert summary["pricing_status"] is None
    assert summary["budget_usd"] is None


def test_probe_anthropic_env_ready_with_false_marker_and_unknown_cost(tmp_path, monkeypatch, capsys):
    _clear_model_env(monkeypatch)
    secret = "unit-test-anthropic-key-8d2e1b"
    payload = {
        "content": [{"type": "text", "text": "plain reply without marker"}],
        "usage": {"input_tokens": 3, "output_tokens": 1},
    }
    with _FakeServer(payload=payload) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_ANTHROPIC_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", secret)
        monkeypatch.setenv("SIMHOURS_MODEL", "claude-probe-model")
        monkeypatch.setenv("SIMHOURS_BUDGET_USD", "7")
        exit_code = probe_main(["--timeout", "5"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 0
        assert summary["configured"] is True
        assert summary["provider"] == "anthropic"
        assert summary["model"] == "claude-probe-model"
        assert summary["ready"] is True
        assert summary["code"] == "ready"
        assert summary["marker"] is False
        assert summary["cost_usd"] is None
        assert summary["pricing_status"] == "unknown"
        assert summary["budget_usd"] == pytest.approx(7.0)
        assert secret not in captured.out
        assert secret not in captured.err
        assert len(server.requests) == 1
        request = server.requests[0]
        assert request["path"] == "/v1/messages"
        assert request["headers"]["x-api-key"] == secret
        assert json.loads(request["body"])["model"] == "claude-probe-model"


def test_probe_timeout_exits_one(monkeypatch, capsys):
    _clear_model_env(monkeypatch)
    secret = "unit-test-timeout-key-5a6b7c"
    payload = {"choices": [{"message": {"content": "FORGE_READY"}}]}
    with _FakeServer(payload=payload, delay=0.4) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url)
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", secret)
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "slow-model")
        exit_code = probe_main(["--timeout", "0.05"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 1
        assert summary["configured"] is True
        assert summary["ready"] is False
        assert summary["code"] == "timeout"
        assert summary["reason"] is not None
        assert secret not in captured.out
        assert secret not in captured.err


def test_probe_script_runs_as_file_without_config(capsys):
    env = os.environ.copy()
    for key in MODEL_ENV_KEYS:
        env.pop(key, None)
    completed = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "probe_model_gateway.py")],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert completed.returncode == 1
    summary = json.loads(completed.stdout)
    assert summary["configured"] is False
    assert summary["ready"] is False
    assert summary["code"] == "not_configured"
    assert "model gateway URL is not configured" in summary["reason"]
