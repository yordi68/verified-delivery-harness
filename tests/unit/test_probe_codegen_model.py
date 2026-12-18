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
from scripts.probe_codegen_model import synthetic_mold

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
    "SIMHOURS_BUILD_MAX_OUTPUT_TOKENS",
    "SIMHOURS_BUILD_MAX_TOKENS",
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
        response_factory = getattr(self.server, "response_factory", None)
        if callable(response_factory):
            status, payload = response_factory()
        else:
            status = self.server.status
            payload = self.server.payload
            if callable(payload):
                payload = payload()
        encoded = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            return


class _FakeServer:
    def __init__(
        self,
        *,
        status: int = 200,
        payload: dict | None = None,
        delay: float = 0.0,
        response_factory=None,
    ) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.requests = []
        self.httpd.status = status
        self.httpd.payload = payload if payload is not None else {}
        self.httpd.delay = delay
        self.httpd.response_factory = response_factory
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
        assert body["max_tokens"] == 16384
        assert summary["requested_max_tokens"] == 16384
        assert summary["attempt_id"] == "codegen-probe:attempt-1"
        assert summary["timeout_seconds"] == 5.0
        assert summary["finish_reason"] is None
        assert summary["stop_reason"] is None
        assert len(summary["attempts"]) == 1
        first_attempt = summary["attempts"][0]
        assert first_attempt["attempt_id"] == "codegen-probe:attempt-1"
        assert first_attempt["outcome"] == "succeeded"
        assert first_attempt["requested_max_tokens"] == 16384
        assert first_attempt["input_tokens"] == 50
        assert first_attempt["output_tokens"] == 40
        assert first_attempt["latency_ms"] >= 0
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


def test_probe_codegen_reports_finish_reason_stop_reason_and_usage(
    tmp_path, monkeypatch, capsys
):
    _clear_model_env(monkeypatch)
    secret = "unit-test-codegen-finish-key-5a2b"
    payload = {
        "choices": [
            {
                "message": {"role": "assistant", "content": _valid_source()},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 21000, "completion_tokens": 3500},
        "cost_usd": 0.0123,
    }
    with _FakeServer(payload=payload) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", secret)
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        monkeypatch.setenv("SIMHOURS_BUDGET_USD", "3.0")
        exit_code = probe_main(["--timeout", "5"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 0
        assert summary["valid"] is True
        assert summary["outcome"] == "succeeded"
        assert summary["finish_reason"] == "stop"
        assert summary["stop_reason"] is None
        assert summary["requested_max_tokens"] == 16384
        assert summary["attempts"][0]["finish_reason"] == "stop"
        assert summary["attempts"][0]["requested_max_tokens"] == 16384
        assert summary["attempts"][0]["input_tokens"] == 21000
        assert summary["attempts"][0]["output_tokens"] == 3500
        assert summary["attempts"][0]["outcome"] == "succeeded"
        body = json.loads(server.requests[0]["body"])
        assert body["max_tokens"] == 16384
        assert secret not in captured.out


def test_probe_codegen_truncation_length_and_missing_finish_reason_at_cap(
    tmp_path, monkeypatch, capsys
):
    _clear_model_env(monkeypatch)
    length_payload = {
        "choices": [
            {
                "message": {"role": "assistant", "content": _valid_source()},
                "finish_reason": "length",
            }
        ],
        "usage": {"prompt_tokens": 21000, "completion_tokens": 16384},
        "cost_usd": 0.02,
    }
    with _FakeServer(payload=length_payload) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "test-key")
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        exit_code = probe_main(["--timeout", "5"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 1
        assert summary["valid"] is False
        assert summary["ready"] is True
        assert summary["outcome"] == "truncated"
        assert summary["code"] == "truncated"
        assert summary["finish_reason"] == "length"
        assert summary["requested_max_tokens"] == 16384
        assert summary["attempts"][0]["outcome"] == "truncated"
        assert "truncated" in summary["attempts"][0]["error"]
        assert summary["decision_sha256"] is None
    missing_finish_payload = {
        "choices": [
            {
                "message": {"role": "assistant", "content": _valid_source()},
            }
        ],
        "usage": {"prompt_tokens": 21000, "completion_tokens": 16384},
    }
    with _FakeServer(payload=missing_finish_payload) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "test-key")
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        exit_code = probe_main(["--timeout", "5"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 1
        assert summary["valid"] is False
        assert summary["code"] == "truncated"
        assert summary["finish_reason"] is None
        assert summary["stop_reason"] is None
        assert summary["requested_max_tokens"] == 16384
        assert summary["output_tokens"] == 16384
        assert summary["attempts"][0]["outcome"] == "truncated"


def test_probe_codegen_max_tokens_override_and_env_limit(
    monkeypatch, capsys
):
    _clear_model_env(monkeypatch)
    payload = {
        "choices": [
            {
                "message": {"role": "assistant", "content": _valid_source()},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 50, "completion_tokens": 40},
    }
    with _FakeServer(payload=payload) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "test-key")
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        exit_code = probe_main(["--timeout", "5", "--max-tokens", "12288"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 0
        assert summary["requested_max_tokens"] == 12288
        assert json.loads(server.requests[0]["body"])["max_tokens"] == 12288
        monkeypatch.setenv("SIMHOURS_BUILD_MAX_OUTPUT_TOKENS", "10000")
        exit_code = probe_main(["--timeout", "5"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 0
        assert summary["requested_max_tokens"] == 10000
        assert json.loads(server.requests[1]["body"])["max_tokens"] == 10000


def test_probe_codegen_unsupported_limit_falls_back_to_8192(
    monkeypatch, capsys
):
    _clear_model_env(monkeypatch)
    responses = iter(
        [
            (400, {"error": {"message": "max_tokens is too large; maximum is 8192"}}),
            (
                200,
                {
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": _valid_source()},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 60, "completion_tokens": 40},
                },
            ),
        ]
    )

    def next_response():
        return next(responses)

    with _FakeServer(response_factory=next_response) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "test-key")
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        exit_code = probe_main(["--timeout", "5"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 0
        assert summary["valid"] is True
        assert [json.loads(item["body"])["max_tokens"] for item in server.requests] == [
            16384,
            8192,
        ]
        assert [attempt["outcome"] for attempt in summary["attempts"]] == [
            "failed",
            "succeeded",
        ]
        assert summary["attempts"][0]["requested_max_tokens"] == 16384
        assert summary["attempts"][0]["finish_reason"] is None
        assert summary["attempts"][1]["requested_max_tokens"] == 8192
        assert summary["attempts"][0]["attempt_id"] != summary["attempts"][1]["attempt_id"]
        assert summary["requested_max_tokens"] == 8192


def test_probe_codegen_mold_file_deduplicates_prompt_and_reports_product(
    tmp_path, monkeypatch, capsys
):
    _clear_model_env(monkeypatch)
    mold = synthetic_mold()
    shared_default = {"id": "D-1", "decision": "Synthetic default decision."}
    mold["defaults_and_assumptions"] = [shared_default]
    mold["outstanding_uncertainties"] = [dict(shared_default)]
    mold["rule_precedence"] = [{"statement": "Synthetic precedence rule."}]
    mold_path = tmp_path / "synthetic-mold.json"
    mold_path.write_text(json.dumps(mold), encoding="utf-8")
    payload = {
        "choices": [
            {
                "message": {"role": "assistant", "content": _valid_source()},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 70, "completion_tokens": 40},
    }
    with _FakeServer(payload=payload) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "test-key")
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        exit_code = probe_main(["--timeout", "5", "--mold", str(mold_path)])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 0
        assert summary["product_id"] == "freight"
        assert summary["version"] == "1.0.0"
        assert summary["rule_ids"] == ["R1", "R2"]
        system_text = json.loads(server.requests[0]["body"])["messages"][0]["content"]
        contract_part, mold_part = system_text.split("Public contract JSON:\n", 1)[1].split(
            "\nClient mold JSON:\n", 1
        )
        prompt_mold = json.loads(mold_part)
        assert "outstanding_uncertainties" not in prompt_mold
        assert prompt_mold["rule_precedence"] == [{"statement": "Synthetic precedence rule."}]
        prompt_contract = json.loads(contract_part)
        assert "freight_dispatch" in prompt_contract["tool_schemas"]
        assert system_text.count("Synthetic default decision.") == 1
        assert "input_schema_ref" in json.dumps(prompt_mold)


def test_probe_codegen_timeout_reports_failed_attempt(
    monkeypatch, capsys
):
    _clear_model_env(monkeypatch)
    payload = {
        "choices": [
            {
                "message": {"role": "assistant", "content": _valid_source()},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 50, "completion_tokens": 40},
    }
    with _FakeServer(payload=payload, delay=0.25) as server:
        monkeypatch.setenv("SIMHOURS_MODEL_OPENAI_BASE_URL", server.base_url + "/v1")
        monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "test-key")
        monkeypatch.setenv("SIMHOURS_MODEL_NAME", "probe-codegen-model")
        exit_code = probe_main(["--timeout", "0.05"])
        captured = capsys.readouterr()
        summary = json.loads(captured.out)
        assert exit_code == 1
        assert summary["valid"] is False
        assert summary["ready"] is False
        assert summary["code"] == "timeout"
        assert summary["timeout_seconds"] == 0.05
        assert summary["attempts"][0]["outcome"] == "failed"
        assert summary["attempts"][0]["requested_max_tokens"] == 16384
        assert summary["attempts"][0]["latency_ms"] >= 0
        assert summary["attempts"][0]["attempt_id"] == "codegen-probe:attempt-1"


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
