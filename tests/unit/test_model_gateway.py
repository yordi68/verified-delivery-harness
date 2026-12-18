from __future__ import annotations

from typing import Any

import pytest

from harness.runtime.model_gateway import (
    DEFAULT_BUILD_MAX_OUTPUT_TOKENS,
    FALLBACK_BUILD_MAX_OUTPUT_TOKENS,
    GatewayError,
    ModelGateway,
    ModelResult,
    gateway_from_order,
    is_model_output_truncated,
    is_unsupported_build_limit_error,
    resolve_build_max_output_tokens,
)


class FakeResponse:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class ConnectError(Exception):
    pass


class ReadTimeout(Exception):
    pass


def test_openai_request_and_response_shape() -> None:
    captured: dict[str, Any] = {}

    def transport(url, headers, payload, timeout):
        captured["url"] = url
        captured["headers"] = headers
        captured["payload"] = payload
        captured["timeout"] = timeout
        return FakeResponse(
            200,
            {
                "choices": [{"message": {"content": "hello openai"}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7},
            },
        )

    gateway = ModelGateway(
        {
            "openai_base_url": "https://api.openai.test/",
            "api_key": "sk-test-key",
            "model": "gpt-custom",
        },
        environ={},
        timeout_seconds=12.5,
        transport=transport,
    )
    messages = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi"},
    ]
    result = gateway.complete(messages, max_tokens=64, temperature=0.3)
    assert captured["url"] == "https://api.openai.test/v1/chat/completions"
    assert captured["payload"] == {
        "model": "gpt-custom",
        "messages": messages,
        "max_tokens": 64,
        "temperature": 0.3,
    }
    assert captured["headers"]["Authorization"] == "Bearer sk-test-key"
    assert captured["headers"]["Content-Type"] == "application/json"
    assert "x-opencode-session" not in captured["headers"]
    assert captured["timeout"] == 12.5
    assert isinstance(result, ModelResult)
    assert result.text == "hello openai"
    assert result.model == "gpt-custom"
    assert result.provider == "openai"
    assert result.input_tokens == 11
    assert result.output_tokens == 7
    assert result.cost_usd is None
    assert result.pricing_status == "unknown"
    assert result.raw is not None


def test_anthropic_request_and_response_shape() -> None:
    captured: dict[str, Any] = {}

    def transport(url, headers, payload, timeout):
        captured["url"] = url
        captured["headers"] = headers
        captured["payload"] = payload
        captured["timeout"] = timeout
        return FakeResponse(
            200,
            {
                "content": [
                    {"type": "text", "text": "part one "},
                    {"type": "tool_use", "name": "ignored"},
                    {"type": "text", "text": "part two"},
                ],
                "usage": {"input_tokens": 13, "output_tokens": 4, "cost_usd": 0.0012},
            },
        )

    gateway = ModelGateway(
        {
            "anthropic_base_url": "https://api.anthropic.test/",
            "api_key": "sk-ant-key",
            "model": "claude-test",
        },
        environ={},
        transport=transport,
    )
    messages = [
        {"role": "system", "content": "sys one"},
        {"role": "system", "content": "sys two"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "prior"},
    ]
    result = gateway.complete(messages, max_tokens=80, temperature=0.1)
    assert captured["url"] == "https://api.anthropic.test/v1/messages"
    assert captured["payload"] == {
        "model": "claude-test",
        "max_tokens": 80,
        "temperature": 0.1,
        "system": "sys one\n\nsys two",
        "messages": [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "prior"},
        ],
    }
    assert captured["headers"]["x-api-key"] == "sk-ant-key"
    assert captured["headers"]["anthropic-version"] == "2023-06-01"
    assert captured["headers"]["content-type"] == "application/json"
    assert "x-opencode-session" not in captured["headers"]
    assert captured["timeout"] == 30.0
    assert result.text == "part one part two"
    assert result.model == "claude-test"
    assert result.provider == "anthropic"
    assert result.input_tokens == 13
    assert result.output_tokens == 4
    assert result.cost_usd == 0.0012


def test_opencode_requests_include_stable_session_header() -> None:
    captured: list[dict[str, str]] = []

    def transport(url, headers, payload, timeout):
        captured.append(headers)
        return {"choices": [{"message": {"content": "ok"}}]}

    gateway = ModelGateway(
        {
            "openai_base_url": "https://opencode.ai/inference/go/openai/v1",
            "api_key": "oc_sk_test",
            "model": "qwen3.8-flash",
        },
        environ={},
        transport=transport,
    )
    gateway.complete([{"role": "user", "content": "one"}])
    gateway.complete([{"role": "user", "content": "two"}])
    assert len(captured) == 2
    assert captured[0]["x-opencode-session"].startswith("forge-")
    assert captured[0]["x-opencode-session"] == captured[1]["x-opencode-session"]
    assert captured[0]["User-Agent"] == "verified-delivery-harness/0.1"


@pytest.mark.parametrize("stage", ["build", "deliver"])
def test_deepseek_opencode_thinking_only_disabled_for_build(stage) -> None:
    payloads = []

    def transport(url, headers, payload, timeout):
        payloads.append(payload)
        return {"choices": [{"message": {"content": "ok"}}]}

    gateway = ModelGateway(
        environ={
            "SIMHOURS_MODEL_OPENAI_BASE_URL": "https://opencode.ai/inference/go/openai/v1",
            "SIMHOURS_MODEL_API_KEY": "test",
            "SIMHOURS_MODEL_NAME": "deepseek-v4.1-flash",
        },
        stage=stage,
        transport=transport,
    )
    gateway.complete([{"role": "user", "content": "test"}])
    if stage == "build":
        assert payloads[0]["thinking"] == {"type": "disabled"}
    else:
        assert "thinking" not in payloads[0]


def test_opencode_anthropic_requests_include_session_header() -> None:
    captured: dict[str, Any] = {}

    def transport(url, headers, payload, timeout):
        captured["headers"] = headers
        return {"content": [{"type": "text", "text": "ok"}]}

    gateway = ModelGateway(
        {
            "anthropic_base_url": "https://opencode.ai/inference/go/anthropic/v1",
            "api_key": "oc_sk_test",
            "model": "claude-haiku-5-5",
        },
        environ={},
        transport=transport,
    )
    gateway.complete([{"role": "user", "content": "x"}])
    assert captured["headers"]["x-opencode-session"].startswith("forge-")
    assert captured["headers"]["User-Agent"] == "verified-delivery-harness/0.1"


def test_openai_content_parts_and_top_level_cost() -> None:
    def transport(url, headers, payload, timeout):
        return {
            "choices": [
                {
                    "message": {
                        "content": [
                            {"type": "text", "text": "alpha"},
                            {"type": "text", "text": "beta"},
                        ]
                    }
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            "cost_usd": "0.25",
            "cost": 0.99,
        }

    gateway = ModelGateway(
        {"openai_base_url": "https://api.openai.test"},
        environ={},
        transport=transport,
    )
    result = gateway.complete([{"role": "user", "content": "hi"}])
    assert result.text == "alphabeta"
    assert result.input_tokens == 100
    assert result.output_tokens == 50
    assert result.cost_usd == 0.25


@pytest.mark.parametrize(
    "config,expected_url,expected_provider,response",
    [
        (
            {"openai_base_url": "https://oa.test"},
            "https://oa.test/v1/chat/completions",
            "openai",
            {"choices": [{"message": {"content": "ok"}}]},
        ),
        (
            {"openai_base_url": "https://oa.test/"},
            "https://oa.test/v1/chat/completions",
            "openai",
            {"choices": [{"message": {"content": "ok"}}]},
        ),
        (
            {"openai_base_url": "https://oa.test/v1"},
            "https://oa.test/v1/chat/completions",
            "openai",
            {"choices": [{"message": {"content": "ok"}}]},
        ),
        (
            {"openai_base_url": "https://oa.test/v1/chat/completions/"},
            "https://oa.test/v1/chat/completions",
            "openai",
            {"choices": [{"message": {"content": "ok"}}]},
        ),
        (
            {"openai_base_url": "https://oa.test/custom/chat/completions"},
            "https://oa.test/custom/chat/completions",
            "openai",
            {"choices": [{"message": {"content": "ok"}}]},
        ),
        (
            {"anthropic_base_url": "https://an.test"},
            "https://an.test/v1/messages",
            "anthropic",
            {"content": [{"type": "text", "text": "ok"}]},
        ),
        (
            {"anthropic_base_url": "https://an.test/v1/"},
            "https://an.test/v1/messages",
            "anthropic",
            {"content": [{"type": "text", "text": "ok"}]},
        ),
        (
            {"anthropic_base_url": "https://an.test/v1/messages/"},
            "https://an.test/v1/messages",
            "anthropic",
            {"content": [{"type": "text", "text": "ok"}]},
        ),
        (
            {"base_url": "https://compat.test/v1"},
            "https://compat.test/v1/chat/completions",
            "openai",
            {"choices": [{"message": {"content": "ok"}}]},
        ),
        (
            {
                "openai_base_url": "https://oa.test",
                "anthropic_base_url": "https://an.test",
            },
            "https://oa.test/v1/chat/completions",
            "openai",
            {"choices": [{"message": {"content": "ok"}}]},
        ),
    ],
)
def test_url_normalization(
    config: dict[str, Any],
    expected_url: str,
    expected_provider: str,
    response: dict[str, Any],
) -> None:
    seen: dict[str, Any] = {}

    def transport(url, headers, payload, timeout):
        seen["url"] = url
        return response

    gateway = ModelGateway(config, environ={}, transport=transport)
    result = gateway.complete([{"role": "user", "content": "x"}])
    assert seen["url"] == expected_url
    assert result.provider == expected_provider


def test_flexible_order_gateway_keys_and_nested_dicts() -> None:
    captured: dict[str, Any] = {}

    def transport(url, headers, payload, timeout):
        captured["url"] = url
        captured["headers"] = headers
        captured["payload"] = payload
        return {"choices": [{"message": {"content": "ok"}}]}

    gateway = ModelGateway(
        {
            "openai": {
                "url": "https://nested.test",
                "key": "nested-key",
                "model": "nested-model",
            },
            "budget_usd": "2.5",
        },
        environ={},
        transport=transport,
    )
    assert gateway.configured
    assert gateway.budget_usd == 2.5
    result = gateway.complete([{"role": "user", "content": "x"}])
    assert captured["url"] == "https://nested.test/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer nested-key"
    assert result.model == "nested-model"


def test_base_url_with_explicit_anthropic_provider() -> None:
    captured: dict[str, Any] = {}

    def transport(url, headers, payload, timeout):
        captured["url"] = url
        captured["headers"] = headers
        return {"content": [{"type": "text", "text": "ok"}]}

    gateway = ModelGateway(
        {
            "provider": "anthropic",
            "url": "https://provider.test",
            "token": "anth-token",
            "model": "claude-custom",
        },
        environ={},
        transport=transport,
    )
    result = gateway.complete([{"role": "user", "content": "x"}])
    assert captured["url"] == "https://provider.test/v1/messages"
    assert captured["headers"]["x-api-key"] == "anth-token"
    assert result.provider == "anthropic"
    assert result.model == "claude-custom"


def test_usage_and_cost_parsing_variants() -> None:
    def anthropic_transport(url, headers, payload, timeout):
        return {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 10, "output_tokens": 20, "cost": 0.77},
        }

    anthropic_gateway = ModelGateway(
        {
            "anthropic_base_url": "https://an.test",
            "input_usd_per_mtok": 100.0,
            "output_usd_per_mtok": 100.0,
        },
        environ={},
        transport=anthropic_transport,
    )
    anthropic_result = anthropic_gateway.complete([{"role": "user", "content": "x"}])
    assert anthropic_result.input_tokens == 10
    assert anthropic_result.output_tokens == 20
    assert anthropic_result.cost_usd == 0.77

    def order_rate_transport(url, headers, payload, timeout):
        return {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 250000, "completion_tokens": 125000},
        }

    order_rate_gateway = ModelGateway(
        {
            "openai_base_url": "https://oa.test",
            "input_usd_per_mtok": 2.0,
            "output_usd_per_mtok": 6.0,
        },
        environ={},
        transport=order_rate_transport,
    )
    order_rate_result = order_rate_gateway.complete([{"role": "user", "content": "x"}])
    assert order_rate_result.cost_usd == pytest.approx(1.25)

    env_rate_gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={
            "SIMHOURS_MODEL_INPUT_USD_PER_MTOK": "1.0",
            "SIMHOURS_MODEL_OUTPUT_USD_PER_MTOK": "4.0",
        },
        transport=order_rate_transport,
    )
    env_rate_result = env_rate_gateway.complete([{"role": "user", "content": "x"}])
    assert env_rate_result.cost_usd == pytest.approx(0.75)


def test_budget_tracking_and_exhaustion() -> None:
    calls: list[int] = []
    costs = iter([0.4, 0.7])

    def transport(url, headers, payload, timeout):
        calls.append(1)
        return {
            "choices": [{"message": {"content": "ok"}}],
            "cost_usd": next(costs),
        }

    gateway = ModelGateway(
        {
            "openai_base_url": "https://oa.test",
            "output_usd_per_mtok": 500.0,
        },
        environ={"SIMHOURS_BUDGET_USD": "10.0"},
        budget_usd=1.0,
        transport=transport,
    )
    assert gateway.budget_usd == 1.0
    assert gateway.spent_usd == 0.0
    assert gateway.remaining_usd == 1.0
    first = gateway.complete([{"role": "user", "content": "x"}])
    assert first.cost_usd == 0.4
    assert gateway.spent_usd == pytest.approx(0.4)
    assert gateway.remaining_usd == pytest.approx(0.6)
    with pytest.raises(GatewayError) as excinfo:
        gateway.complete([{"role": "user", "content": "x"}])
    assert excinfo.value.code == "budget_exhausted"
    assert excinfo.value.transient is False
    assert str(excinfo.value) == "model budget exhausted"
    assert gateway.spent_usd == pytest.approx(0.4)
    assert len(calls) == 1


def test_hosted_build_routing_and_order_limits() -> None:
    env = {
        "SIMHOURS_MODEL_OPENAI_BASE_URL": "https://gateway.test/v1",
        "SIMHOURS_MODEL_NAME": "live",
        "SIMHOURS_BUILD_MODEL": "builder",
    }
    build = ModelGateway(environ=env, stage="build")
    assert build.model == "builder"
    assert build.budget_usd is None
    for stage in ("deliver", "readiness", None):
        assert ModelGateway(environ=env, stage=stage).model == "live"
    order = ModelGateway({"model": "provided", "budget_usd": 2}, environ=env, stage="build")
    assert order.model == "provided"
    assert order.budget_usd == 2
    external = ModelGateway({"base_url": "https://order.test"}, environ=env, stage="build")
    assert external.model == "live"


def test_budget_resolution_and_remaining_none() -> None:
    order_budget = ModelGateway(
        {"openai_base_url": "https://oa.test", "budget_usd": 5.0},
        environ={"SIMHOURS_BUDGET_USD": "100.0"},
        transport=lambda url, headers, payload, timeout: {},
    )
    assert order_budget.budget_usd == 5.0

    env_budget = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={"SIMHOURS_BUDGET_USD": "4.5"},
        transport=lambda url, headers, payload, timeout: {},
    )
    assert env_budget.budget_usd == 4.5

    no_budget = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        transport=lambda url, headers, payload, timeout: {},
    )
    assert no_budget.budget_usd is None
    assert no_budget.remaining_usd is None

    zero_budget = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        budget_usd=0.0,
        transport=lambda url, headers, payload, timeout: {},
    )
    with pytest.raises(GatewayError) as excinfo:
        zero_budget.complete([{"role": "user", "content": "x"}])
    assert excinfo.value.code == "budget_exhausted"


@pytest.mark.parametrize(
    "status,transient",
    [
        (429, True),
        (500, True),
        (502, True),
        (503, True),
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (422, False),
    ],
)
def test_http_status_error_classification(status: int, transient: bool) -> None:
    gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        transport=lambda url, headers, payload, timeout: FakeResponse(
            status,
            {"error": {"message": "oops"}},
        ),
    )
    with pytest.raises(GatewayError) as excinfo:
        gateway.complete([{"role": "user", "content": "x"}])
    assert excinfo.value.transient is transient
    assert gateway.spent_usd == 0.0


@pytest.mark.parametrize(
    "error,transient,code",
    [
        (TimeoutError("timed out"), True, "timeout"),
        (ReadTimeout("slow"), True, "timeout"),
        (ConnectError("boom"), True, "transport"),
        (ConnectionError("refused"), True, "transport"),
        (RuntimeError("connection reset by peer"), True, "transport"),
        (ValueError("bad input"), False, "error"),
    ],
)
def test_transport_exception_classification(
    error: Exception,
    transient: bool,
    code: str,
) -> None:
    def transport(url, headers, payload, timeout):
        raise error

    gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        transport=transport,
    )
    with pytest.raises(GatewayError) as excinfo:
        gateway.complete([{"role": "user", "content": "x"}])
    assert excinfo.value.transient is transient
    assert excinfo.value.code == code


def test_invalid_json_and_shape_are_non_transient() -> None:
    invalid_json_gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        transport=lambda url, headers, payload, timeout: FakeResponse(200, None, "not json"),
    )
    with pytest.raises(GatewayError) as invalid_json:
        invalid_json_gateway.complete([{"role": "user", "content": "x"}])
    assert invalid_json.value.transient is False
    assert invalid_json.value.code == "invalid_json"

    missing_choices_gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        transport=lambda url, headers, payload, timeout: {"foo": "bar"},
    )
    with pytest.raises(GatewayError) as missing_choices:
        missing_choices_gateway.complete([{"role": "user", "content": "x"}])
    assert missing_choices.value.transient is False
    assert missing_choices.value.code == "invalid_response"

    list_gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        transport=lambda url, headers, payload, timeout: [],
    )
    with pytest.raises(GatewayError) as list_error:
        list_gateway.complete([{"role": "user", "content": "x"}])
    assert list_error.value.transient is False
    assert list_error.value.code == "invalid_response"

    malformed_anthropic_gateway = ModelGateway(
        {"anthropic_base_url": "https://an.test"},
        environ={},
        transport=lambda url, headers, payload, timeout: {"unexpected": True},
    )
    with pytest.raises(GatewayError) as malformed_anthropic:
        malformed_anthropic_gateway.complete([{"role": "user", "content": "x"}])
    assert malformed_anthropic.value.transient is False
    assert malformed_anthropic.value.code == "invalid_response"


def test_api_key_never_leaks_into_errors_or_repr() -> None:
    secret = "sk-very-secret-value"
    payload = {"error": {"message": f"invalid api key {secret}"}}
    gateway = ModelGateway(
        {"openai_base_url": "https://oa.test", "api_key": secret},
        environ={},
        transport=lambda url, headers, payload_arg, timeout: FakeResponse(401, payload),
    )
    with pytest.raises(GatewayError) as excinfo:
        gateway.complete([{"role": "user", "content": "x"}])
    assert secret not in str(excinfo.value)
    assert secret not in repr(excinfo.value)
    assert secret not in repr(gateway)
    assert "[redacted]" in str(excinfo.value)

    def failing_transport(url, headers, payload_arg, timeout):
        raise RuntimeError(f"request failed with key {secret}")

    gateway_from_env = ModelGateway(
        {"openai_base_url": "https://oa.test", "api_key": secret},
        environ={},
        transport=failing_transport,
    )
    with pytest.raises(GatewayError) as transport_error:
        gateway_from_env.complete([{"role": "user", "content": "x"}])
    assert secret not in str(transport_error.value)
    assert secret not in repr(transport_error.value)
    assert secret not in repr(gateway_from_env)


def test_gateway_from_order_uses_order_config_and_env_fallback() -> None:
    gateway = gateway_from_order(
        {
            "model_gateway": {
                "openai_base_url": "https://order.test",
                "api_key": "order-key",
                "budget_usd": 2,
            }
        },
        environ={},
    )
    assert gateway is not None
    assert gateway.configured
    assert gateway.provider == "openai"
    assert gateway.budget_usd == 2.0

    env_gateway = gateway_from_order(
        None,
        environ={
            "SIMHOURS_MODEL_BASE_URL": "https://env-compat.test/v1",
            "SIMHOURS_MODEL_API_KEY": "env-key",
            "SIMHOURS_BUDGET_USD": "3.5",
            "SIMHOURS_MODEL": "env-model",
        },
    )
    assert env_gateway is not None
    assert env_gateway.configured
    assert env_gateway.provider == "openai"
    assert env_gateway.model == "env-model"
    assert env_gateway.budget_usd == 3.5

    anthropic_env_gateway = gateway_from_order(
        {"model_gateway": {}},
        environ={"SIMHOURS_MODEL_ANTHROPIC_BASE_URL": "https://env-an.test"},
    )
    assert anthropic_env_gateway is not None
    assert anthropic_env_gateway.provider == "anthropic"
    assert anthropic_env_gateway.model == "claude-3-5-haiku-latest"


def test_gateway_from_order_returns_none_when_unconfigured() -> None:
    assert gateway_from_order(None, environ={}) is None
    assert gateway_from_order({}, environ={}) is None
    assert gateway_from_order({"model_gateway": "not-a-dict"}, environ={}) is None
    assert gateway_from_order({"model_gateway": {"api_key": "only-key"}}, environ={}) is None
    assert gateway_from_order({"model_gateway": ["bad"]}, environ={}) is None
    env_configured = gateway_from_order(
        {"model_gateway": "bad"},
        environ={"SIMHOURS_MODEL_OPENAI_BASE_URL": "https://env.test"},
    )
    assert env_configured is not None
    assert env_configured.provider == "openai"


def test_model_resolution_order_and_defaults() -> None:
    openai_response = {"choices": [{"message": {"content": "ok"}}]}
    seen: list[str] = []

    def openai_transport(url, headers, payload, timeout):
        seen.append(payload["model"])
        return openai_response

    env_wins = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={"HARNESS_MODELS": "first-model,second-model"},
        transport=openai_transport,
    )
    assert env_wins.model == "first-model"

    env_json = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={"HARNESS_MODELS": '["json-first", "json-second"]'},
        transport=openai_transport,
    )
    assert env_json.model == "json-first"

    env_name = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={"SIMHOURS_MODEL_NAME": "name-model", "HARNESS_MODELS": "harness-model"},
        transport=openai_transport,
    )
    assert env_name.model == "name-model"

    env_model = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={"SIMHOURS_MODEL": "sim-model", "SIMHOURS_MODEL_NAME": "name-model"},
        transport=openai_transport,
    )
    assert env_model.model == "sim-model"

    order_models = ModelGateway(
        {"openai_base_url": "https://oa.test", "models": ["m-one", "m-two"]},
        environ={"SIMHOURS_MODEL": "env-model"},
        transport=openai_transport,
    )
    assert order_models.model == "m-one"

    order_model = ModelGateway(
        {
            "openai_base_url": "https://oa.test",
            "model": "order-model",
            "models": ["m-one"],
        },
        environ={"SIMHOURS_MODEL": "env-model"},
        transport=openai_transport,
    )
    assert order_model.model == "order-model"

    constructor_model = ModelGateway(
        {"openai_base_url": "https://oa.test", "model": "order-model"},
        environ={"SIMHOURS_MODEL": "env-model"},
        model="constructor-model",
        transport=openai_transport,
    )
    assert constructor_model.model == "constructor-model"

    default_openai = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        transport=openai_transport,
    )
    assert default_openai.model == "gpt-4o-mini"

    default_anthropic = ModelGateway(
        {"anthropic_base_url": "https://an.test"},
        environ={},
        transport=openai_transport,
    )
    assert default_anthropic.model == "claude-3-5-haiku-latest"

    explicit_result = constructor_model.complete(
        [{"role": "user", "content": "x"}],
        model="explicit-model",
    )
    assert explicit_result.model == "explicit-model"
    assert seen[-1] == "explicit-model"


def test_initial_spent_usd_resumes_cumulative_budget() -> None:
    calls: list[int] = []

    def transport(url, headers, payload, timeout):
        calls.append(1)
        return {
            "choices": [{"message": {"content": "ok"}}],
            "cost_usd": 0.25,
        }

    gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        budget_usd=1.0,
        initial_spent_usd=0.7,
        max_call_cost_usd=0.25,
        transport=transport,
    )
    assert gateway.spent_usd == pytest.approx(0.7)
    assert gateway.remaining_usd == pytest.approx(0.3)
    result = gateway.complete([{"role": "user", "content": "x"}])
    assert result.cost_usd == 0.25
    assert gateway.spent_usd == pytest.approx(0.95)
    assert gateway.remaining_usd == pytest.approx(0.05)
    with pytest.raises(GatewayError) as excinfo:
        gateway.complete([{"role": "user", "content": "x"}])
    assert excinfo.value.code == "budget_exhausted"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "initial_spent",
    [float("nan"), float("inf"), float("-inf"), -3.0, "bad", None, True],
)
def test_invalid_initial_spent_usd_defaults_to_zero(initial_spent: Any) -> None:
    gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        initial_spent_usd=initial_spent,
        transport=lambda url, headers, payload, timeout: {
            "choices": [{"message": {"content": "ok"}}]
        },
    )
    assert gateway.spent_usd == 0.0


@pytest.mark.parametrize(
    "cost",
    [float("nan"), float("inf"), float("-inf"), -2.5, "-0.1", "nan"],
)
def test_invalid_or_negative_cost_does_not_reduce_spent(cost: Any) -> None:
    def transport(url, headers, payload, timeout):
        return {
            "choices": [{"message": {"content": "ok"}}],
            "cost_usd": cost,
        }

    gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        initial_spent_usd=0.5,
        transport=transport,
    )
    result = gateway.complete([{"role": "user", "content": "x"}])
    assert result.cost_usd is None
    assert result.pricing_status == "unknown"
    assert gateway.spent_usd == pytest.approx(0.5)


def test_invalid_estimated_cost_defaults_to_zero() -> None:
    def transport(url, headers, payload, timeout):
        return {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
        }

    for rate in (float("nan"), float("inf"), -5.0):
        gateway = ModelGateway(
            {
                "openai_base_url": "https://oa.test",
                "input_usd_per_mtok": rate,
            },
            environ={},
            initial_spent_usd=0.25,
            transport=transport,
        )
        result = gateway.complete([{"role": "user", "content": "x"}])
        assert result.cost_usd is None
        assert result.pricing_status == "unknown"
        assert gateway.spent_usd == pytest.approx(0.25)


def test_invalid_explicit_cost_falls_back_to_valid_candidate() -> None:
    def transport(url, headers, payload, timeout):
        return {
            "choices": [{"message": {"content": "ok"}}],
            "cost_usd": float("nan"),
            "cost": 0.3,
        }

    gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        transport=transport,
    )
    result = gateway.complete([{"role": "user", "content": "x"}])
    assert result.cost_usd == pytest.approx(0.3)
    assert gateway.spent_usd == pytest.approx(0.3)


@pytest.mark.parametrize("budget", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_budget_is_ignored(budget: float) -> None:
    gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        budget_usd=budget,
        transport=lambda url, headers, payload, timeout: {
            "choices": [{"message": {"content": "ok"}}]
        },
    )
    assert gateway.budget_usd is None
    assert gateway.remaining_usd is None
    result = gateway.complete([{"role": "user", "content": "x"}])
    assert result.text == "ok"


def test_nonfinite_budget_sources_fall_back_and_negative_clamps_to_zero() -> None:
    order_fallback = ModelGateway(
        {"openai_base_url": "https://oa.test", "budget_usd": float("nan")},
        environ={"SIMHOURS_BUDGET_USD": "3.0"},
        budget_usd=float("inf"),
        transport=lambda url, headers, payload, timeout: {},
    )
    assert order_fallback.budget_usd == 3.0

    env_budget = ModelGateway(
        {"openai_base_url": "https://oa.test", "budget_usd": float("-inf")},
        environ={"SIMHOURS_BUDGET_USD": "4.0"},
        transport=lambda url, headers, payload, timeout: {},
    )
    assert env_budget.budget_usd == 4.0

    env_nonfinite = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={"SIMHOURS_BUDGET_USD": "nan"},
        transport=lambda url, headers, payload, timeout: {},
    )
    assert env_nonfinite.budget_usd is None

    for config, environ, arg in (
        ({"openai_base_url": "https://oa.test"}, {}, -1.0),
        ({"openai_base_url": "https://oa.test", "budget_usd": -2.0}, {}, None),
        ({"openai_base_url": "https://oa.test"}, {"SIMHOURS_BUDGET_USD": "-3.0"}, None),
    ):
        calls: list[int] = []

        def transport(url, headers, payload, timeout):
            calls.append(1)
            return {"choices": [{"message": {"content": "ok"}}]}

        gateway = ModelGateway(
            config,
            environ=environ,
            budget_usd=arg,
            transport=transport,
        )
        assert gateway.budget_usd == 0.0
        assert gateway.remaining_usd == 0.0
        with pytest.raises(GatewayError) as excinfo:
            gateway.complete([{"role": "user", "content": "x"}])
        assert excinfo.value.code == "budget_exhausted"
        assert calls == []


def test_per_call_timeout_override_and_fallback() -> None:
    timeouts: list[float] = []

    def transport(url, headers, payload, timeout):
        timeouts.append(timeout)
        return {"choices": [{"message": {"content": "ok"}}]}

    gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        timeout_seconds=12.5,
        transport=transport,
    )
    messages = [{"role": "user", "content": "x"}]
    gateway.complete(messages)
    gateway.complete(messages, timeout_seconds=3.0)
    gateway.complete(messages, timeout_seconds=20.0)
    gateway.complete(messages, timeout_seconds=0.0)
    gateway.complete(messages, timeout_seconds=-4.0)
    gateway.complete(messages, timeout_seconds=float("nan"))
    gateway.complete(messages, timeout_seconds=float("inf"))
    gateway.complete(messages, timeout_seconds=float("-inf"))
    gateway.complete(messages, timeout_seconds=None)
    assert timeouts == [12.5, 3.0, 12.5, 12.5, 12.5, 12.5, 12.5, 12.5, 12.5]

    gateway.timeout_seconds = float("nan")
    timeouts.clear()
    gateway.complete(messages, timeout_seconds=-1.0)
    assert timeouts == [0.05]


def test_url_credentials_redacted_in_repr_and_errors() -> None:
    secret = "sk-url-api-key"
    url = (
        "https://alice:user-pass-secret@api.example.test"
        "?api_key=query-key-secret"
        "&access_token=query-token-secret"
        "&client_secret=query-client-secret"
        "&X-Amz-Signature=query-signature-secret"
        "&password=query-password-secret"
    )
    gateway = ModelGateway(
        {"openai_base_url": url, "api_key": secret},
        environ={},
        transport=lambda u, headers, payload, timeout: FakeResponse(
            401,
            {
                "error": {
                    "message": (
                        "failed https://bob:err-user-secret@err.example.test/v1"
                        "?token=err-token-secret&password=err-password-secret"
                    )
                }
            },
        ),
    )
    rendered = repr(gateway)
    for leaked in (
        "alice",
        "user-pass-secret",
        "query-key-secret",
        "query-token-secret",
        "query-client-secret",
        "query-signature-secret",
        "query-password-secret",
        secret,
    ):
        assert leaked not in rendered
    assert "https://***@api.example.test" in rendered
    assert "api_key=***" in rendered
    assert "access_token=***" in rendered
    assert "client_secret=***" in rendered
    assert "X-Amz-Signature=***" in rendered
    assert "password=***" in rendered

    with pytest.raises(GatewayError) as excinfo:
        gateway.complete([{"role": "user", "content": "x"}])
    message = str(excinfo.value)
    assert "https://***@err.example.test" in message
    assert "token=***" in message
    assert "password=***" in message
    for leaked in ("err-user-secret", "err-token-secret", "err-password-secret", secret):
        assert leaked not in message
        assert leaked not in repr(excinfo.value)

    def failing_transport(u, headers, payload, timeout):
        raise RuntimeError(
            "request to https://carol:transport-pass@t.example.test/x"
            "?secret=transport-secret&api_key="
            f"{secret} failed"
        )

    transport_gateway = ModelGateway(
        {"openai_base_url": "https://api.example.test", "api_key": secret},
        environ={},
        transport=failing_transport,
    )
    with pytest.raises(GatewayError) as transport_excinfo:
        transport_gateway.complete([{"role": "user", "content": "x"}])
    transport_message = str(transport_excinfo.value)
    assert "https://***@t.example.test" in transport_message
    assert "secret=***" in transport_message
    assert "transport-pass" not in transport_message
    assert "transport-secret" not in transport_message
    assert secret not in transport_message
    assert secret not in repr(transport_excinfo.value)
    assert secret not in repr(transport_gateway)


def test_result_records_finish_reason_stop_reason_and_requested_limit() -> None:
    openai_gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={},
        transport=lambda url, headers, payload, timeout: {
            "choices": [
                {
                    "message": {"content": "partial"},
                    "finish_reason": "length",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 16384},
        },
    )
    openai_result = openai_gateway.complete(
        [{"role": "user", "content": "x"}],
        max_tokens=16384,
        attempt_id="attempt-openai-1",
    )
    assert openai_result.finish_reason == "length"
    assert openai_result.stop_reason is None
    assert openai_result.requested_max_tokens == 16384
    assert openai_result.attempt_id == "attempt-openai-1"
    assert openai_result.output_tokens == 16384

    anthropic_gateway = ModelGateway(
        {"anthropic_base_url": "https://an.test"},
        environ={},
        transport=lambda url, headers, payload, timeout: {
            "content": [{"type": "text", "text": "partial"}],
            "stop_reason": "max_tokens",
            "usage": {"input_tokens": 12, "output_tokens": 16384},
        },
    )
    anthropic_result = anthropic_gateway.complete(
        [{"role": "user", "content": "x"}],
        max_tokens=16384,
        attempt_id="attempt-anthropic-1",
    )
    assert anthropic_result.finish_reason is None
    assert anthropic_result.stop_reason == "max_tokens"
    assert anthropic_result.requested_max_tokens == 16384
    assert anthropic_result.attempt_id == "attempt-anthropic-1"


def test_build_output_limit_resolution_is_build_only_and_fail_safe() -> None:
    assert DEFAULT_BUILD_MAX_OUTPUT_TOKENS == 16384
    assert FALLBACK_BUILD_MAX_OUTPUT_TOKENS == 8192
    assert resolve_build_max_output_tokens(environ={}, config=None) == 16384
    assert (
        resolve_build_max_output_tokens(
            environ={"SIMHOURS_BUILD_MAX_OUTPUT_TOKENS": "12000"},
            config=None,
        )
        == 12000
    )
    assert (
        resolve_build_max_output_tokens(
            environ={"SIMHOURS_BUILD_MAX_TOKENS": "11000"},
            config=None,
        )
        == 11000
    )
    assert (
        resolve_build_max_output_tokens(
            environ={"SIMHOURS_BUILD_MAX_OUTPUT_TOKENS": "12000"},
            config={"build_max_output_tokens": 10000},
        )
        == 10000
    )
    assert (
        resolve_build_max_output_tokens(
            environ={"SIMHOURS_BUILD_MAX_OUTPUT_TOKENS": "not-a-number"},
            config=None,
        )
        == 16384
    )
    assert (
        resolve_build_max_output_tokens(
            environ={"SIMHOURS_BUILD_MAX_OUTPUT_TOKENS": "-5"},
            config={"build_max_tokens": 0},
        )
        == 16384
    )
    payloads: list[dict[str, Any]] = []

    def transport(url, headers, payload, timeout):
        payloads.append(payload)
        return {"choices": [{"message": {"content": "ok"}}]}

    gateway = ModelGateway(
        {"openai_base_url": "https://oa.test"},
        environ={"SIMHOURS_BUILD_MAX_OUTPUT_TOKENS": "12000"},
        stage="deliver",
        transport=transport,
    )
    assert gateway.build_max_output_tokens == 12000
    gateway.complete([{"role": "user", "content": "live"}])
    assert payloads[0]["max_tokens"] == 1400


def test_truncation_and_unsupported_limit_classification() -> None:
    assert is_model_output_truncated(
        finish_reason="length",
        stop_reason=None,
        output_tokens=100,
        requested_max_tokens=16384,
    )
    assert is_model_output_truncated(
        finish_reason=None,
        stop_reason="max_tokens",
        output_tokens=100,
        requested_max_tokens=16384,
    )
    assert is_model_output_truncated(
        finish_reason=None,
        stop_reason=None,
        output_tokens=16384,
        requested_max_tokens=16384,
    )
    assert not is_model_output_truncated(
        finish_reason="stop",
        stop_reason=None,
        output_tokens=16384,
        requested_max_tokens=16384,
    )
    assert not is_model_output_truncated(
        finish_reason=None,
        stop_reason=None,
        output_tokens=100,
        requested_max_tokens=16384,
    )
    assert not is_model_output_truncated(
        finish_reason="stop",
        stop_reason=None,
        output_tokens=0,
        requested_max_tokens=None,
    )
    limit_error = GatewayError(
        "model gateway request failed with status 400: max_tokens is too large; maximum is 8192",
        code="http_400",
    )
    assert is_unsupported_build_limit_error(limit_error)
    auth_error = GatewayError(
        "model gateway request failed with status 401: invalid api key",
        code="http_401",
    )
    assert not is_unsupported_build_limit_error(auth_error)
    timeout_error = GatewayError("model gateway transport failed: timed out", code="timeout")
    assert not is_unsupported_build_limit_error(timeout_error)


def test_resolve_build_timeout_seconds_defaults_and_overrides():
    from harness.runtime.model_gateway import (
        DEFAULT_BUILD_TIMEOUT_SECONDS,
        resolve_build_timeout_seconds,
    )

    assert DEFAULT_BUILD_TIMEOUT_SECONDS >= 240.0
    assert resolve_build_timeout_seconds(environ={}) == DEFAULT_BUILD_TIMEOUT_SECONDS
    assert resolve_build_timeout_seconds(environ={"SIMHOURS_BUILD_TIMEOUT_SECONDS": "240"}) == 240.0
    assert resolve_build_timeout_seconds(environ={"SIMHOURS_BUILD_TIMEOUT": "bad"}) == DEFAULT_BUILD_TIMEOUT_SECONDS
    assert resolve_build_timeout_seconds(environ={}, config={"openai": {"build_timeout": 210}}) == 210.0
