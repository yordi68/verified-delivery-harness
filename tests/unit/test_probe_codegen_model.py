from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from harness.redaction import clear_secrets
from harness.runtime.model_gateway import clear_readiness_cache
from scripts.probe_codegen_model import main as probe_main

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


def _valid_source() -> str:
    return "\n".join(
        [
            "PRODUCT_ID = 'freight'",
            "VERSION = '1.0.0'",
            "RULE_IDS = ('R1', 'R2')",
            "POLICY = {'approval_amount_cents': 50000}",
            "",
            "",
            "def evaluate(delivery, facts):",
            "    if not isinstance(delivery, dict):",
            "        delivery = {}",
            "    if not isinstance(facts, dict):",
            "        facts = {}",
            "    payload = delivery.get('payload') if isinstance(delivery.get('payload'), dict) else {}",
            "    shipment_id = str(payload.get('shipment_id') or 'unknown')",
            "    try:",
            "        quote_cents = int(payload.get('quote_cents'))",
            "    except (TypeError, ValueError):",
            "        quote_cents = 0",
            "    base = {",
            "        'summary': '',",
            "        'requires_approval': False,",
            "        'approval_reason': '',",
            "        'amount_cents': None,",
            "        'allowed_tools': None,",
            "        'forbidden_tools': [],",
            "        'required_tools': [],",
            "    }",
            "    lookup_results = facts.get('lookup_results') if isinstance(facts.get('lookup_results'), dict) else {}",
            "    if not isinstance(lookup_results.get('freight_lookup_shipment'), dict):",
            "        base['summary'] = 'Looking up shipment.'",
            "        base['lookup'] = [",
            "            {'tool': 'freight_lookup_shipment', 'arguments': {'shipment_id': shipment_id}}",
            "        ]",
            "        return base",
            "    approval = facts.get('approval')",
            "    decision = str(approval.get('decision') or '').lower() if isinstance(approval, dict) else ''",
            "    if decision in ('rejected', 'denied', 'declined'):",
            "        base['status'] = 'handled'",
            "        base['summary'] = 'Manager rejected the shipment dispatch.'",
            "        base['amount_cents'] = quote_cents",
            "        return base",
            "    if quote_cents > POLICY['approval_amount_cents']:",
            "        if decision != 'approved':",
            "            base['status'] = 'deferred'",
            "            base['summary'] = 'Waiting for manager approval.'",
            "            base['requires_approval'] = True",
            "            base['approval_reason'] = 'Quote exceeds threshold.'",
            "            base['amount_cents'] = quote_cents",
            "            base['actions'] = [",
            "                {",
            "                    'tool': 'freight_request_approval',",
            "                    'arguments': {",
            "                        'shipment_id': shipment_id,",
            "                        'quote_cents': quote_cents,",
            "                        'idempotency_key': 'approval:freight:' + shipment_id,",
            "                    },",
            "                }",
            "            ]",
            "            return base",
            "    if not isinstance(lookup_results.get('freight_dispatch'), dict):",
            "        base['summary'] = 'Dispatching shipment.'",
            "        base['amount_cents'] = quote_cents",
            "        base['actions'] = [",
            "            {",
            "                'tool': 'freight_dispatch',",
            "                'arguments': {",
            "                    'shipment_id': shipment_id,",
            "                    'quote_cents': quote_cents,",
            "                    'idempotency_key': 'dispatch:freight:' + shipment_id,",
            "                },",
            "            }",
            "        ]",
            "        return base",
            "    base['status'] = 'handled'",
            "    base['summary'] = 'Shipment dispatched.'",
            "    base['amount_cents'] = quote_cents",
            "    return base",
            "",
        ]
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


def _openai_payload(text: str, *, cost_usd: float = 0.0123) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 40},
        "cost_usd": cost_usd,
    }


def test_probe_codegen_valid_non_clinic_source(tmp_path, monkeypatch, capsys):
    _clear_model_env(monkeypatch)
    secret = "unit-test-codegen-key-9b2e4c"
    with _FakeServer(payload=_openai_payload(_valid_source())) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", secret)
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        monkeypatch.setenv("SIMHOURS_BUDGET_USD", "3.0")
        out_path = tmp_path / "codegen-probe.json"
        exit_code = probe_main(["--json-out", str(out_path), "--timeout", "5"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 0
        assert summary == json.loads(out_path.read_text(encoding="utf-8"))
        assert summary["configured"] is True
        assert summary["ready"] is True
        assert summary["valid"] is True
        assert summary["code"] == "valid"
        assert summary["provider"] == "openai"
        assert summary["model"] == "probe-codegen-model"
        assert summary["cost_usd"] == pytest.approx(0.0123)
        assert summary["input_tokens"] == 50
        assert summary["output_tokens"] == 40
        assert summary["total_tokens"] == 90
        assert summary["pricing_status"] == "explicit"
        assert isinstance(summary["latency_ms"], int)
        assert summary["latency_ms"] >= 0
        assert summary["errors"] == []
        assert set(summary["tool_names"]) == {
            "freight_lookup_shipment",
            "freight_request_approval",
            "freight_dispatch",
        }
        assert "freight_dispatch" in summary["source_tool_names"]
        assert summary["contract_tool_names"] == summary["tool_names"]
        assert secret not in captured.out
        assert secret not in captured.err
        assert secret not in out_path.read_text(encoding="utf-8")
        assert len(server.requests) == 1
        request = server.requests[0]
        assert request["path"] == "/v1/chat/completions"
        assert request["headers"]["authorization"] == f"Bearer {secret}"
        body = json.loads(request["body"])
        assert body["model"] == "probe-codegen-model"
        assert body["max_tokens"] == 8192
        system_text = body["messages"][0]["content"]
        assert "freight_dispatch" in system_text
        assert "freight_lookup_shipment" in system_text
        assert "clinic_get_request" not in system_text
        assert "appointments_book" not in system_text
        assert "world_brief" not in system_text


def test_probe_codegen_rejects_clinic_tool_source(tmp_path, monkeypatch, capsys):
    _clear_model_env(monkeypatch)
    secret = "unit-test-codegen-invalid-key-3d1a"
    invalid_source = (
        "PRODUCT_ID = 'freight'\n"
        "VERSION = '1.0.0'\n"
        "RULE_IDS = ['R1', 'R2']\n"
        "def evaluate(delivery, facts):\n"
        "    return {'status': 'handled', 'summary': 'x', "
        "'actions': [{'tool': 'clinic_get_request', 'arguments': {'request_id': 'r1'}}]}\n"
    )
    with _FakeServer(payload=_openai_payload(invalid_source)) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", secret)
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        out_path = tmp_path / "invalid.json"
        exit_code = probe_main(["--json-out", str(out_path), "--timeout", "5"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 1
        assert summary == json.loads(out_path.read_text(encoding="utf-8"))
        assert summary["configured"] is True
        assert summary["ready"] is True
        assert summary["valid"] is False
        assert summary["code"] == "invalid_code"
        assert summary["errors"]
        assert any("clinic_get_request" in error for error in summary["errors"])
        assert "clinic_get_request" in summary["source_tool_names"]
        assert secret not in captured.out
        assert secret not in captured.err
        assert secret not in out_path.read_text(encoding="utf-8")


def test_probe_codegen_missing_config_exits_one(tmp_path, monkeypatch, capsys):
    _clear_model_env(monkeypatch)
    out_path = tmp_path / "missing.json"
    exit_code = probe_main(["--json-out", str(out_path)])
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert exit_code == 1
    assert summary == json.loads(out_path.read_text(encoding="utf-8"))
    assert summary["configured"] is False
    assert summary["ready"] is False
    assert summary["valid"] is False
    assert summary["code"] == "not_configured"
    assert summary["tool_names"] == [
        "freight_lookup_shipment",
        "freight_request_approval",
        "freight_dispatch",
    ]
    assert summary["errors"] == []


def test_probe_codegen_gateway_error_redacts_secret(tmp_path, monkeypatch, capsys):
    _clear_model_env(monkeypatch)
    secret = "unit-test-codegen-error-secret-77ff"
    payload = {"error": {"message": f"invalid api key {secret}"}}
    with _FakeServer(status=401, payload=payload) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", secret)
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        out_path = tmp_path / "error.json"
        exit_code = probe_main(["--json-out", str(out_path), "--timeout", "5"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 1
        assert summary == json.loads(out_path.read_text(encoding="utf-8"))
        assert summary["configured"] is True
        assert summary["ready"] is False
        assert summary["valid"] is False
        assert summary["code"] == "http_401"
        assert summary["errors"]
        assert any("[redacted]" in error or "redacted" in error for error in summary["errors"])
        assert secret not in captured.out
        assert secret not in captured.err
        assert secret not in out_path.read_text(encoding="utf-8")


def test_probe_codegen_reports_approval_actions_and_optional_behavior_gate(
    tmp_path, monkeypatch, capsys
):
    _clear_model_env(monkeypatch)
    secret = "unit-test-codegen-behavior-key-4c7e"
    workdir = tmp_path / "production-work-not-used"
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(workdir))
    with _FakeServer(payload=_openai_payload(_valid_source())) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", secret)
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        monkeypatch.setenv("SIMHOURS_BUDGET_USD", "3.0")
        out_path = tmp_path / "behavior-probe.json"
        exit_code = probe_main(
            ["--json-out", str(out_path), "--timeout", "5", "--behavior-gate"]
        )
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 0
        assert summary == json.loads(out_path.read_text(encoding="utf-8"))
        assert summary["valid"] is True
        assert summary["code"] == "valid"
        observations = summary["behavioral_observations"]
        assert observations["approved_action_tools"] == ["freight_dispatch"]
        assert "freight_dispatch" not in observations["denied_action_tools"]
        assert observations["approval_fact_keys"] == [
            "amount_cents",
            "approval_id",
            "by",
            "decision",
            "product_id",
            "status",
            "subject",
        ]
        assert "shipping_charge_cents" in observations["lookup_result_fields"]
        assert "declared_value_cents" in observations["lookup_result_fields"]
        assert observations["scenarios"]["under_threshold"]["plan"]["requires_approval"] is False
        assert observations["scenarios"]["over_threshold"]["plan"]["requires_approval"] is True
        assert observations["scenarios"]["approved"]["plan"]["action_tools"] == [
            "freight_dispatch"
        ]
        assert (
            "freight_dispatch"
            not in observations["scenarios"]["denied"]["plan"]["action_tools"]
        )
        assert "freight_dispatch" in observations["observed_tool_names"]
        assert "freight_request_approval" in observations["observed_tool_names"]
        gate = summary["behavioral_gate"]
        assert gate["passed"] is True
        assert isinstance(gate["candidate_sha"], str)
        assert len(gate["candidate_sha"]) == 40
        assert gate["failed_rule_ids"] == []
        assert gate["covered_rule_count"] >= 1
        assert "freight_dispatch" in gate["practice_action_tools"]
        assert workdir.exists() is False
        assert secret not in captured.out
        assert secret not in captured.err
        assert secret not in out_path.read_text(encoding="utf-8")
