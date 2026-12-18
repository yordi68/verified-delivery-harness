from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import httpx

from harness.runtime.app_state import AppState, resolve_db_path
from harness.redaction import register_secret

DEFAULT_MODEL_CALL_MAX_USD = 0.05
READINESS_MARKER = "FORGE_READY"
DEFAULT_BUILD_MAX_OUTPUT_TOKENS = 16384
FALLBACK_BUILD_MAX_OUTPUT_TOKENS = 8192
DEFAULT_BUILD_TIMEOUT_SECONDS = 300.0
BUILD_TIMEOUT_ENV_KEYS = (
    "SIMHOURS_BUILD_TIMEOUT_SECONDS",
    "SIMHOURS_BUILD_TIMEOUT",
)
BUILD_TIMEOUT_CONFIG_KEYS = (
    "build_timeout_seconds",
    "build_timeout",
)
BUILD_MAX_OUTPUT_TOKENS_ENV_KEYS = (
    "SIMHOURS_BUILD_MAX_OUTPUT_TOKENS",
    "SIMHOURS_BUILD_MAX_TOKENS",
)
BUILD_MAX_OUTPUT_TOKENS_CONFIG_KEYS = (
    "build_max_output_tokens",
    "build_max_tokens",
)
_READINESS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_READINESS_LOCK = threading.Lock()
_READINESS_TTL_SECONDS = 60.0


def clear_readiness_cache() -> None:
    with _READINESS_LOCK:
        _READINESS_CACHE.clear()


_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)[^/\s?#@]+@")
_URL_QUERY_RE = re.compile(
    r"([?&][^=\s&#]*(?:key|token|secret|signature|password)[^=\s&#]*=)([^&#\s]*)",
    re.IGNORECASE,
)


class GatewayError(RuntimeError):
    def __init__(self, message: str, *, code: str = "error", transient: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.transient = transient


@dataclass
class ModelResult:
    text: str
    model: str
    provider: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = 0.0
    raw: dict[str, Any] | None = None
    pricing_status: str = "explicit"
    latency_ms: int = 0
    finish_reason: str | None = None
    stop_reason: str | None = None
    requested_max_tokens: int | None = None
    attempt_id: str | None = None


def _positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0.0 or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = int(text)
        except ValueError:
            return None
        return parsed if parsed > 0 else None
    return None


def resolve_build_max_output_tokens(
    *,
    environ: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
) -> int:
    env = os.environ if environ is None else environ
    configs: list[Mapping[str, Any]] = []
    if isinstance(config, Mapping):
        configs.append(config)
        for nested_key in ("openai", "anthropic", "provider"):
            nested = config.get(nested_key)
            if isinstance(nested, Mapping):
                configs.append(nested)
    for cfg in configs:
        for key in BUILD_MAX_OUTPUT_TOKENS_CONFIG_KEYS:
            parsed = _positive_int(cfg.get(key))
            if parsed is not None:
                return parsed
    for key in BUILD_MAX_OUTPUT_TOKENS_ENV_KEYS:
        parsed = _positive_int(_env_value(env, key))
        if parsed is not None:
            return parsed
    return DEFAULT_BUILD_MAX_OUTPUT_TOKENS


def _positive_timeout_value(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0.0:
        return None
    return parsed


def resolve_build_timeout_seconds(
    *,
    environ: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
) -> float:
    env = os.environ if environ is None else environ
    configs: list[Mapping[str, Any]] = []
    if isinstance(config, Mapping):
        configs.append(config)
        for nested_key in ("openai", "anthropic", "provider"):
            nested = config.get(nested_key)
            if isinstance(nested, Mapping):
                configs.append(nested)
    for cfg in configs:
        for key in BUILD_TIMEOUT_CONFIG_KEYS:
            parsed = _positive_timeout_value(cfg.get(key))
            if parsed is not None:
                return parsed
    for key in BUILD_TIMEOUT_ENV_KEYS:
        parsed = _positive_timeout_value(_env_value(env, key))
        if parsed is not None:
            return parsed
    return DEFAULT_BUILD_TIMEOUT_SECONDS


def is_unsupported_build_limit_error(exc: BaseException) -> bool:
    code = str(getattr(exc, "code", "") or "").strip().lower()
    text = str(exc).lower()
    limit_terms = (
        "max_tokens",
        "max_output_tokens",
        "max_completion_tokens",
        "max_output",
        "max tokens",
        "output tokens",
        "completion tokens",
        "token limit",
    )
    rejection_terms = (
        "too large",
        "too many",
        "exceed",
        "maximum",
        "max allowed",
        "greater than",
        "at most",
        "unsupported",
        "invalid",
        "limit",
        "must be",
        "range",
    )
    if not any(term in text for term in limit_terms):
        return False
    if not any(term in text for term in rejection_terms):
        return False
    if code and not (
        code in {"invalid_request", "unsupported_parameter", "invalid_parameter"}
        or "invalid" in code
        or code.startswith("http_4")
    ):
        return False
    return True


def is_model_output_truncated(
    *,
    finish_reason: Any = None,
    stop_reason: Any = None,
    output_tokens: Any = None,
    requested_max_tokens: Any = None,
) -> bool:
    finish = _clean_str(finish_reason)
    stop = _clean_str(stop_reason)
    finishes = {value.lower() for value in (finish, stop) if value is not None}
    if finishes & {
        "length",
        "max_tokens",
        "max_output_tokens",
        "max_completion_tokens",
        "token_limit",
        "length_limit",
    }:
        return True
    if finishes:
        return False
    limit = _positive_int(requested_max_tokens)
    produced = _to_int(output_tokens)
    if limit is None or produced is None:
        return False
    return produced >= limit


def _http_transport(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
) -> Any:
    return httpx.post(url, headers=headers, json=payload, timeout=timeout)


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


def _first_str(*values: Any) -> str | None:
    for value in values:
        text = _clean_str(value)
        if text is not None:
            return text
    return None


def _env_value(environ: Mapping[str, str], key: str) -> str | None:
    value = environ.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _finite_nonnegative(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return parsed


def _parse_budget(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    if parsed < 0.0:
        return 0.0
    return parsed


def _positive_timeout(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0.0:
        return None
    return parsed


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _pick_int(mapping: dict[str, Any], *keys: str) -> int:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            parsed = _to_int(mapping[key])
            if parsed is not None:
                return parsed
    return 0


def _first_model_name(value: Any) -> str | None:
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return _first_model_name(parsed)
        for part in raw.split(","):
            item = part.strip()
            if item:
                return item
        return None
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
            if isinstance(item, dict):
                nested = _first_str(item.get("model"), item.get("id"), item.get("name"))
                if nested is not None:
                    return nested
    return None


def _normalise_url(url: str, provider: str) -> str:
    base = url.strip().rstrip("/")
    if base.endswith("/chat/completions") or base.endswith("/messages"):
        return base
    if provider == "anthropic":
        suffix = "/messages"
    else:
        suffix = "/chat/completions"
    if base.endswith("/v1"):
        return base + suffix
    return base + "/v1" + suffix


def _content_to_text(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                part_type = part.get("type")
                if part_type in (None, "text", "output_text"):
                    text = part.get("text")
                    if isinstance(text, str):
                        parts.append(text)
                    elif isinstance(text, dict):
                        inner = text.get("value")
                        if isinstance(inner, str):
                            parts.append(inner)
        return "".join(parts)
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text
    return None


def _openai_text(data: dict[str, Any]) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise GatewayError(
            "invalid model gateway response: missing choices",
            code="invalid_response",
            transient=False,
        )
    first = choices[0]
    if not isinstance(first, dict):
        raise GatewayError(
            "invalid model gateway response: malformed choice",
            code="invalid_response",
            transient=False,
        )
    message = first.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    text = _content_to_text(content)
    if text is None:
        legacy = first.get("text")
        if isinstance(legacy, str):
            text = legacy
    if text is None:
        raise GatewayError(
            "invalid model gateway response: missing content",
            code="invalid_response",
            transient=False,
        )
    return text


def _anthropic_text(data: dict[str, Any]) -> str:
    content = data.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise GatewayError(
            "invalid model gateway response: missing content",
            code="invalid_response",
            transient=False,
        )
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def _finish_reasons(data: dict[str, Any]) -> tuple[str | None, str | None]:
    finish_reason: str | None = None
    stop_reason: str | None = None
    choices = data.get("choices")
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    stop_reason = _first_str(data.get("stop_reason"), first.get("stop_reason"))
    finish_reason = _first_str(
        first.get("finish_reason"),
        data.get("finish_reason"),
    )
    if finish_reason is None and stop_reason is None:
        return None, None
    return finish_reason, stop_reason


def _explicit_cost(data: dict[str, Any], usage: dict[str, Any]) -> float | None:
    candidates = (
        data.get("cost_usd"),
        data.get("cost"),
        usage.get("cost_usd"),
        usage.get("cost"),
    )
    for value in candidates:
        parsed = _finite_nonnegative(value)
        if parsed is not None:
            return parsed
    return None


def _exception_names(exc: BaseException) -> list[str]:
    names: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for cls in type(current).__mro__:
            names.append(cls.__name__.lower())
        current = current.__cause__ or current.__context__
    return names


def _exception_text(exc: BaseException) -> str:
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        parts.append(str(current))
        current = current.__cause__ or current.__context__
    return " ".join(parts)


def _is_timeout_exception(exc: BaseException) -> bool:
    names = _exception_names(exc)
    if any("timeout" in name for name in names):
        return True
    text = _exception_text(exc).lower()
    return "timeout" in text or "timed out" in text


def _is_transient_exception(exc: BaseException) -> bool:
    if _is_timeout_exception(exc):
        return True
    names = _exception_names(exc)
    name_markers = (
        "connect",
        "network",
        "transport",
        "protocol",
        "proxy",
        "pool",
        "socket",
        "brokenpipe",
        "remotedisconnected",
        "connection",
        "oserror",
    )
    for name in names:
        if any(marker in name for marker in name_markers):
            return True
    text = _exception_text(exc).lower()
    markers = (
        "timeout",
        "timed out",
        "connection",
        "connect",
        "network",
        "reset",
        "refused",
        "broken pipe",
        "econn",
        "socket",
        "ssl",
        "tls",
        "temporarily",
        "unavailable",
        "overloaded",
        "rate limit",
        "too many requests",
        "bad gateway",
        "service unavailable",
        "gateway timeout",
        "server error",
        "internal error",
        "dns",
        "name resolution",
        "getaddrinfo",
        "remote end closed",
        "disconnected",
    )
    return any(marker in text for marker in markers)


class ModelGateway:
    def __init__(
        self,
        order_model_gateway: dict[str, Any] | None = None,
        *,
        environ: Mapping[str, str] | None = None,
        model: str | None = None,
        timeout_seconds: float = 30.0,
        budget_usd: float | None = None,
        initial_spent_usd: float = 0.0,
        transport: Callable[[str, dict[str, str], dict[str, Any], float], Any] | None = None,
        db_path: str | Path | None = None,
        state: AppState | None = None,
        run_id: str | None = None,
        product_id: str | None = None,
        order_id: str | None = None,
        stage: str | None = None,
        request_id: str | None = None,
        max_call_cost_usd: float | None = None,
        run_context: dict[str, Any] | None = None,
    ) -> None:
        env = environ if environ is not None else os.environ
        if isinstance(run_context, dict):
            db_path = db_path if db_path is not None else run_context.get("db_path")
            if state is None and isinstance(run_context.get("state"), AppState):
                state = run_context["state"]
            run_id = run_id if run_id is not None else run_context.get("run_id")
            product_id = product_id if product_id is not None else run_context.get("product_id")
            order_id = order_id if order_id is not None else run_context.get("order_id")
            stage = stage if stage is not None else run_context.get("stage")
            request_id = request_id if request_id is not None else run_context.get("request_id")
            if max_call_cost_usd is None:
                max_call_cost_usd = run_context.get("max_call_cost_usd")
        cfg = order_model_gateway if isinstance(order_model_gateway, dict) else {}
        openai_cfg = cfg.get("openai") if isinstance(cfg.get("openai"), dict) else {}
        anthropic_cfg = cfg.get("anthropic") if isinstance(cfg.get("anthropic"), dict) else {}
        provider_value = cfg.get("provider")
        provider_name: str | None = None
        provider_cfg: dict[str, Any] = {}
        if isinstance(provider_value, str):
            provider_name = provider_value.strip().lower() or None
        elif isinstance(provider_value, dict):
            provider_cfg = provider_value
            provider_name = _first_str(
                provider_cfg.get("name"),
                provider_cfg.get("provider"),
                provider_cfg.get("type"),
            )
            if provider_name is not None:
                provider_name = provider_name.lower()

        order_openai_url = _first_str(
            cfg.get("openai_base_url"),
            openai_cfg.get("base_url"),
            openai_cfg.get("openai_base_url"),
            openai_cfg.get("url"),
        )
        order_anthropic_url = _first_str(
            cfg.get("anthropic_base_url"),
            anthropic_cfg.get("base_url"),
            anthropic_cfg.get("anthropic_base_url"),
            anthropic_cfg.get("url"),
        )
        order_base_url = _first_str(
            cfg.get("base_url"),
            cfg.get("url"),
            provider_cfg.get("base_url"),
            provider_cfg.get("url"),
        )
        env_openai_url = _env_value(env, "SIMHOURS_MODEL_OPENAI_BASE_URL")
        env_anthropic_url = _env_value(env, "SIMHOURS_MODEL_ANTHROPIC_BASE_URL")
        env_base_url = _env_value(env, "SIMHOURS_MODEL_BASE_URL")

        if order_openai_url is not None:
            provider = "openai"
            raw_url = order_openai_url
        elif order_anthropic_url is not None:
            provider = "anthropic"
            raw_url = order_anthropic_url
        elif order_base_url is not None:
            provider = "anthropic" if provider_name == "anthropic" else "openai"
            raw_url = order_base_url
        elif env_openai_url is not None:
            provider = "openai"
            raw_url = env_openai_url
        elif env_anthropic_url is not None:
            provider = "anthropic"
            raw_url = env_anthropic_url
        elif env_base_url is not None:
            provider = "anthropic" if provider_name == "anthropic" else "openai"
            raw_url = env_base_url
        else:
            provider = "anthropic" if provider_name == "anthropic" else "openai"
            raw_url = None

        self.provider = provider
        selected_cfg = anthropic_cfg if provider == "anthropic" else openai_cfg
        other_cfg = openai_cfg if provider == "anthropic" else anthropic_cfg
        self._url = _normalise_url(raw_url, provider) if raw_url is not None else None
        self._opencode_session = f"forge-{uuid.uuid4().hex}"
        self.build_max_output_tokens = resolve_build_max_output_tokens(
            environ=env,
            config=cfg,
        )
        self._api_key = _first_str(
            cfg.get("api_key"),
            cfg.get("key"),
            cfg.get("token"),
            selected_cfg.get("api_key"),
            selected_cfg.get("key"),
            selected_cfg.get("token"),
            provider_cfg.get("api_key"),
            provider_cfg.get("key"),
            provider_cfg.get("token"),
            other_cfg.get("api_key"),
            other_cfg.get("key"),
            other_cfg.get("token"),
            _env_value(env, "SIMHOURS_MODEL_API_KEY"),
        )
        if self._api_key:
            register_secret(self._api_key)
        configured_timeout = _positive_timeout(timeout_seconds)
        self.timeout_seconds = configured_timeout if configured_timeout is not None else 0.05
        self._transport = transport if transport is not None else _http_transport
        initial_spent = _finite_nonnegative(initial_spent_usd)
        self._spent = initial_spent if initial_spent is not None else 0.0

        budget_candidates = (
            budget_usd,
            cfg.get("budget_usd"),
            selected_cfg.get("budget_usd"),
            provider_cfg.get("budget_usd"),
            _env_value(env, "SIMHOURS_BUDGET_USD"),
        )
        self._budget = None
        for candidate in budget_candidates:
            parsed_budget = _parse_budget(candidate)
            if parsed_budget is not None:
                self._budget = parsed_budget
                break

        input_order_rate = _finite_nonnegative(
            cfg.get("input_usd_per_mtok")
            if cfg.get("input_usd_per_mtok") is not None
            else (
                selected_cfg.get("input_usd_per_mtok")
                if selected_cfg.get("input_usd_per_mtok") is not None
                else provider_cfg.get("input_usd_per_mtok")
            )
        )
        if input_order_rate is None:
            input_order_rate = _finite_nonnegative(
                _env_value(env, "SIMHOURS_MODEL_INPUT_USD_PER_MTOK")
            )
        self._input_rate_configured = input_order_rate is not None
        self._input_rate = input_order_rate if input_order_rate is not None else 0.0

        output_order_rate = _finite_nonnegative(
            cfg.get("output_usd_per_mtok")
            if cfg.get("output_usd_per_mtok") is not None
            else (
                selected_cfg.get("output_usd_per_mtok")
                if selected_cfg.get("output_usd_per_mtok") is not None
                else provider_cfg.get("output_usd_per_mtok")
            )
        )
        if output_order_rate is None:
            output_order_rate = _finite_nonnegative(
                _env_value(env, "SIMHOURS_MODEL_OUTPUT_USD_PER_MTOK")
            )
        self._output_rate_configured = output_order_rate is not None
        self._output_rate = output_order_rate if output_order_rate is not None else 0.0

        call_cap_candidates = (
            max_call_cost_usd,
            cfg.get("max_call_cost_usd"),
            cfg.get("call_max_usd"),
            selected_cfg.get("max_call_cost_usd"),
            provider_cfg.get("max_call_cost_usd"),
            _env_value(env, "SIMHOURS_MODEL_CALL_MAX_USD"),
        )
        self._max_call_cost_usd: float | None = None
        for candidate in call_cap_candidates:
            parsed_cap = _finite_nonnegative(candidate)
            if parsed_cap is not None:
                self._max_call_cost_usd = parsed_cap
                break

        self._lock = threading.Lock()
        self._reserved_usd = 0.0
        self._unknown_spend_usd = 0.0
        self._state = state
        if self._state is None and db_path is not None:
            resolved = resolve_db_path(db_path)
            self._state = AppState(resolved) if resolved else None
        self._run_id = run_id
        self._product_id = product_id
        self._order_id = order_id
        self._stage = stage
        self._request_id = request_id
        if (
            self._state is not None
            and self._state.available
            and self._run_id
        ):
            self._state.ensure_run(self._run_id, self._budget)

        order_model = _first_str(
            cfg.get("model"),
            selected_cfg.get("model"),
            provider_cfg.get("model"),
        )
        order_models = _first_model_name(cfg.get("models"))
        if order_models is None:
            order_models = _first_model_name(selected_cfg.get("models"))
        if order_models is None:
            order_models = _first_model_name(provider_cfg.get("models"))
        env_model = _first_str(
            _env_value(env, "SIMHOURS_MODEL"),
            _env_value(env, "SIMHOURS_MODEL_NAME"),
        )
        if env_model is None:
            env_model = _first_model_name(_env_value(env, "HARNESS_MODELS"))
        default_model = "claude-3-5-haiku-latest" if provider == "anthropic" else "gpt-4o-mini"
        build_model = None
        if stage == "build" and not (order_openai_url or order_anthropic_url or order_base_url):
            build_model = _env_value(env, "SIMHOURS_BUILD_MODEL")
        self.model = _first_str(model, order_model, order_models, build_model, env_model) or default_model

    def _uses_opencode(self) -> bool:
        if not self._url:
            return False
        hostname = (urlsplit(self._url).hostname or "").lower()
        return hostname == "opencode.ai" or hostname.endswith(".opencode.ai")

    @property
    def records_model_calls(self) -> bool:
        return bool(
            self._state is not None
            and self._state.available
            and self._run_id
        )

    @staticmethod
    def _context_fingerprint(
        provider: str,
        model: str,
        url: str | None,
        api_key: str | None,
    ) -> str:
        raw = f"{provider}|{model}|{url or ''}|{api_key or ''}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @property
    def configured(self) -> bool:
        return bool(self._url)

    @property
    def budget_usd(self) -> float | None:
        return self._budget

    @property
    def spent_usd(self) -> float:
        return self._spent

    @property
    def pricing_configured(self) -> bool:
        return self._input_rate_configured or self._output_rate_configured

    @property
    def remaining_usd(self) -> float | None:
        if self._budget is None:
            return None
        with self._lock:
            committed = self._spent + self._reserved_usd + self._unknown_spend_usd
        return max(0.0, self._budget - committed)

    def _estimate_from_rates(
        self, input_tokens: int, output_tokens: int
    ) -> tuple[float | None, str]:
        input_known = self._input_rate_configured or input_tokens == 0
        output_known = self._output_rate_configured or output_tokens == 0
        if not (input_known and output_known):
            return None, "unknown"
        if not (self._input_rate_configured or self._output_rate_configured):
            return None, "unknown"
        cost = (
            (max(0, input_tokens) / 1_000_000.0) * self._input_rate
            + (max(0, output_tokens) / 1_000_000.0) * self._output_rate
        )
        return cost, "estimated"

    def call_cost_bound(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int,
    ) -> float:
        if self._max_call_cost_usd is not None:
            return self._max_call_cost_usd
        if self.pricing_configured:
            try:
                encoded = json.dumps(messages, ensure_ascii=False, default=str).encode("utf-8")
                input_bound = len(encoded) + 16
            except Exception:
                input_bound = 65536
            output_bound = max(0, int(max_tokens or 0))
            return (
                (input_bound / 1_000_000.0) * self._input_rate
                + (output_bound / 1_000_000.0) * self._output_rate
            )
        env = os.environ
        configured = _finite_nonnegative(
            _env_value(env, "SIMHOURS_MODEL_CALL_MAX_USD")
        )
        if configured is not None:
            return configured
        return DEFAULT_MODEL_CALL_MAX_USD

    def __repr__(self) -> str:
        url = self._redact(self._url or "")
        return (
            f"ModelGateway(provider={self.provider!r}, url={url!r}, model={self.model!r}, "
            f"configured={self.configured!r}, budget_usd={self._budget!r}, spent_usd={self._spent!r})"
        )

    def _redact(self, text: str) -> str:
        value = str(text or "")
        if self._api_key:
            value = value.replace(self._api_key, "[redacted]")
        value = _URL_USERINFO_RE.sub(r"\1***@", value)
        value = _URL_QUERY_RE.sub(r"\1***", value)
        return value

    def _response_error_detail(self, response: Any) -> str:
        detail = ""
        json_attr = getattr(response, "json", None)
        if json_attr is not None:
            try:
                data = json_attr() if callable(json_attr) else json_attr
            except Exception:
                data = None
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    detail = _first_str(
                        err.get("message"),
                        err.get("detail"),
                        err.get("type"),
                        err.get("code"),
                    ) or ""
                elif isinstance(err, str):
                    detail = err
                if not detail:
                    detail = _first_str(
                        data.get("message"),
                        data.get("detail"),
                        data.get("error_description"),
                    ) or ""
        if not detail:
            text_attr = getattr(response, "text", None)
            if isinstance(text_attr, str) and text_attr.strip():
                raw = text_attr.strip()
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    err = parsed.get("error")
                    if isinstance(err, dict):
                        detail = _first_str(
                            err.get("message"),
                            err.get("detail"),
                            err.get("type"),
                        ) or ""
                    elif isinstance(err, str):
                        detail = err
                    if not detail:
                        detail = _first_str(parsed.get("message"), parsed.get("detail")) or ""
                if not detail:
                    detail = raw
        detail = self._redact(detail).strip()
        if len(detail) > 300:
            detail = detail[:300]
        return detail

    def _decode_response(self, response: Any) -> dict[str, Any]:
        if isinstance(response, dict):
            return response
        if isinstance(response, list):
            raise GatewayError(
                "invalid model gateway response shape",
                code="invalid_response",
                transient=False,
            )
        if not (
            hasattr(response, "status_code")
            or hasattr(response, "json")
            or hasattr(response, "text")
        ):
            raise GatewayError(
                "invalid model gateway response type",
                code="invalid_response",
                transient=False,
            )
        status_raw = getattr(response, "status_code", None)
        if status_raw is not None:
            status = _to_int(status_raw)
            if status is not None and status >= 400:
                detail = self._response_error_detail(response)
                message = f"model gateway request failed with status {status}"
                if detail:
                    message = f"{message}: {detail}"
                transient = status == 429 or status >= 500
                raise GatewayError(
                    self._redact(message),
                    code=f"http_{status}",
                    transient=transient,
                )
        data: Any = None
        json_attr = getattr(response, "json", None)
        if json_attr is not None:
            try:
                data = json_attr() if callable(json_attr) else json_attr
            except Exception:
                data = None
        if data is None:
            text_attr = getattr(response, "text", None)
            if isinstance(text_attr, str) and text_attr.strip():
                try:
                    data = json.loads(text_attr)
                except ValueError:
                    raise GatewayError(
                        "invalid JSON in model gateway response",
                        code="invalid_json",
                        transient=False,
                    ) from None
        if isinstance(data, (bytes, bytearray)):
            try:
                data = json.loads(data.decode("utf-8", errors="replace"))
            except ValueError:
                raise GatewayError(
                    "invalid JSON in model gateway response",
                    code="invalid_json",
                    transient=False,
                ) from None
        if data is None:
            raise GatewayError(
                "empty model gateway response",
                code="invalid_response",
                transient=False,
            )
        if not isinstance(data, dict):
            raise GatewayError(
                "invalid model gateway response shape",
                code="invalid_response",
                transient=False,
            )
        return data

    def _build_request(
        self,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        if self.provider == "anthropic":
            system_parts: list[str] = []
            chat_messages: list[Any] = []
            for message in messages:
                if isinstance(message, dict) and message.get("role") == "system":
                    text = _content_to_text(message.get("content"))
                    if text:
                        system_parts.append(text)
                else:
                    chat_messages.append(message)
            payload: dict[str, Any] = {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": chat_messages,
            }
            if system_parts:
                payload["system"] = "\n\n".join(system_parts)
            headers = {
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
            if self._api_key:
                headers["x-api-key"] = self._api_key
            if self._uses_opencode():
                headers["x-opencode-session"] = self._opencode_session
                headers["User-Agent"] = "verified-delivery-harness/0.1"
            return headers, payload
        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        if self._uses_opencode():
            if self._stage == "build" and model == "deepseek-v4.1-flash":
                payload["thinking"] = {"type": "disabled"}
            headers["x-opencode-session"] = self._opencode_session
            headers["User-Agent"] = "verified-delivery-harness/0.1"
        return headers, payload

    def _build_result(
        self,
        data: dict[str, Any],
        model: str,
        requested_max_tokens: int | None = None,
    ) -> ModelResult:
        if self.provider == "anthropic":
            text = _anthropic_text(data)
        else:
            text = _openai_text(data)
        usage = data.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        input_tokens = _pick_int(usage, "input_tokens", "prompt_tokens")
        output_tokens = _pick_int(usage, "output_tokens", "completion_tokens")
        cost = _explicit_cost(data, usage)
        pricing_status = "explicit"
        if cost is None:
            cost, pricing_status = self._estimate_from_rates(input_tokens, output_tokens)
        safe_cost = _finite_nonnegative(cost) if cost is not None else None
        if safe_cost is None:
            pricing_status = "unknown"
        finish_reason, stop_reason = _finish_reasons(data)
        return ModelResult(
            text=text,
            model=model,
            provider=self.provider,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=safe_cost,
            raw=data,
            pricing_status=pricing_status,
            finish_reason=finish_reason,
            stop_reason=stop_reason,
            requested_max_tokens=requested_max_tokens,
        )

    def probe_readiness(self, *, timeout_seconds: float = 2.0) -> dict[str, Any]:
        if not self.configured or self._url is None:
            return {
                "ready": False,
                "code": "not_configured",
                "reason": "model gateway URL is not configured",
            }
        if self._state is not None and self._run_id and self._state.is_run_stopped(self._run_id):
            return {
                "ready": False,
                "code": "run_stopped",
                "reason": "run is stopped; no new model spending is allowed",
            }
        cache_key = self._context_fingerprint(
            self.provider, self.model, self._url, self._api_key
        )
        now = time.monotonic()
        with _READINESS_LOCK:
            cached = _READINESS_CACHE.get(cache_key)
            if cached is not None:
                expires_at, payload = cached
                if expires_at > now:
                    return dict(payload)
                _READINESS_CACHE.pop(cache_key, None)
        started = time.monotonic()
        try:
            result = self.complete(
                [
                    {
                        "role": "user",
                        "content": (
                            f"FORGE readiness probe: reply with {READINESS_MARKER}."
                        ),
                    }
                ],
                max_tokens=8,
                temperature=0.0,
                timeout_seconds=timeout_seconds,
                request_id="readiness-probe",
                stage="readiness",
            )
        except GatewayError as exc:
            return {
                "ready": False,
                "code": str(exc.code or "error"),
                "reason": self._redact(str(exc))[:300],
                "latency_ms": max(0, int(round((time.monotonic() - started) * 1000.0))),
            }
        except Exception as exc:
            return {
                "ready": False,
                "code": "error",
                "reason": self._redact(str(exc))[:300] or type(exc).__name__,
                "latency_ms": max(0, int(round((time.monotonic() - started) * 1000.0))),
            }
        text = str(getattr(result, "text", "") or "").strip()
        latency_ms = max(0, int(round((time.monotonic() - started) * 1000.0)))
        if not text:
            return {
                "ready": False,
                "code": "empty_response",
                "reason": "model gateway returned an empty response",
                "latency_ms": latency_ms,
            }
        payload = {
            "ready": True,
            "code": "ready",
            "reason": "model gateway returned a live response",
            "marker": READINESS_MARKER in text.upper(),
            "model": getattr(result, "model", self.model),
            "provider": self.provider,
            "latency_ms": latency_ms,
            "cost_usd": getattr(result, "cost_usd", None),
            "pricing_status": getattr(result, "pricing_status", None),
        }
        with _READINESS_LOCK:
            _READINESS_CACHE[cache_key] = (
                time.monotonic() + _READINESS_TTL_SECONDS,
                dict(payload),
            )
        return payload

    def _reserve_in_memory(self, bound: float) -> None:
        with self._lock:
            if self._budget is not None:
                committed = self._spent + self._reserved_usd + self._unknown_spend_usd
                available = self._budget - committed
                if available <= 0.0 or bound > available + 1e-9:
                    raise GatewayError(
                        "model budget exhausted",
                        code="budget_exhausted",
                        transient=False,
                    )
            self._reserved_usd += bound

    def _release_in_memory(self, bound: float) -> None:
        with self._lock:
            self._reserved_usd = max(0.0, self._reserved_usd - bound)

    def _finish_in_memory(self, bound: float, cost: float | None) -> None:
        with self._lock:
            self._reserved_usd = max(0.0, self._reserved_usd - bound)
            if cost is None:
                self._unknown_spend_usd += bound
            else:
                self._spent += cost

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        max_tokens: int = 1400,
        temperature: float = 0.0,
        timeout_seconds: float | None = None,
        request_id: str | None = None,
        stage: str | None = None,
        attempt_id: str | None = None,
    ) -> ModelResult:
        if not self.configured or self._url is None:
            raise GatewayError(
                "model gateway is not configured",
                code="not_configured",
                transient=False,
            )
        call_stage = stage or self._stage or "model"
        call_request_id = request_id or self._request_id
        if self._state is not None and self._run_id and self._state.is_run_stopped(self._run_id):
            raise GatewayError(
                "run is stopped; no new model spending is allowed",
                code="run_stopped",
                transient=False,
            )
        chosen_model = _first_str(model) or self.model
        bound = self.call_cost_bound(messages, max_tokens)
        self._reserve_in_memory(bound)
        reservation_id: str | None = None
        if self.records_model_calls:
            reserved = self._state.reserve_model_budget(
                run_id=self._run_id,
                amount_usd=bound,
                product_id=self._product_id,
                order_id=self._order_id,
                stage=call_stage,
                request_id=call_request_id,
            )
            if not reserved.get("ok"):
                self._release_in_memory(bound)
                reason = str(reserved.get("reason") or "budget_exhausted")
                if reason == "run_stopped":
                    raise GatewayError(
                        "run is stopped; no new model spending is allowed",
                        code="run_stopped",
                        transient=False,
                    )
                if reason == "invalid_amount":
                    raise GatewayError(
                        "model call cost bound is invalid",
                        code="invalid_amount",
                        transient=False,
                    )
                raise GatewayError(
                    "model budget exhausted",
                    code="budget_exhausted",
                    transient=False,
                )
            reservation_id = reserved.get("reservation_id")
        headers, payload = self._build_request(chosen_model, messages, max_tokens, temperature)
        base_timeout = _positive_timeout(self.timeout_seconds)
        if base_timeout is None:
            base_timeout = 0.05
        requested_timeout = _positive_timeout(timeout_seconds)
        if requested_timeout is not None:
            effective_timeout = min(base_timeout, requested_timeout)
        else:
            effective_timeout = base_timeout
        started = time.monotonic()
        try:
            response = self._transport(self._url, headers, payload, effective_timeout)
        except GatewayError as exc:
            self._finish_in_memory(bound, 0.0)
            self._record_call(
                reservation_id=reservation_id,
                run_id=self._run_id,
                product_id=self._product_id,
                order_id=self._order_id,
                stage=call_stage,
                request_id=call_request_id,
                attempt_id=attempt_id,
                model=chosen_model,
                input_tokens=0,
                output_tokens=0,
                cost_usd=0.0,
                pricing_status="not_billed",
                latency_ms=max(0, int(round((time.monotonic() - started) * 1000.0))),
                outcome="failed",
                finish_reason=None,
                stop_reason=None,
                requested_max_tokens=max_tokens,
            )
            raise
        except Exception as exc:
            self._finish_in_memory(bound, 0.0)
            timed_out = _is_timeout_exception(exc)
            transient = _is_transient_exception(exc)
            if timed_out:
                code = "timeout"
            elif transient:
                code = "transport"
            else:
                code = "error"
            detail = self._redact(str(exc)) or type(exc).__name__
            self._record_call(
                reservation_id=reservation_id,
                run_id=self._run_id,
                product_id=self._product_id,
                order_id=self._order_id,
                stage=call_stage,
                request_id=call_request_id,
                attempt_id=attempt_id,
                model=chosen_model,
                input_tokens=0,
                output_tokens=0,
                cost_usd=0.0,
                pricing_status="not_billed",
                latency_ms=max(0, int(round((time.monotonic() - started) * 1000.0))),
                outcome="failed",
                finish_reason=None,
                stop_reason=None,
                requested_max_tokens=max_tokens,
            )
            raise GatewayError(
                f"model gateway transport failed: {detail}",
                code=code,
                transient=transient,
            ) from None
        try:
            data = self._decode_response(response)
            result = self._build_result(
                data,
                chosen_model,
                requested_max_tokens=max_tokens,
            )
        except GatewayError:
            self._finish_in_memory(bound, 0.0)
            self._record_call(
                reservation_id=reservation_id,
                run_id=self._run_id,
                product_id=self._product_id,
                order_id=self._order_id,
                stage=call_stage,
                request_id=call_request_id,
                attempt_id=attempt_id,
                model=chosen_model,
                input_tokens=0,
                output_tokens=0,
                cost_usd=0.0,
                pricing_status="not_billed",
                latency_ms=max(0, int(round((time.monotonic() - started) * 1000.0))),
                outcome="failed",
                finish_reason=None,
                stop_reason=None,
                requested_max_tokens=max_tokens,
            )
            raise
        latency_ms = max(0, int(round((time.monotonic() - started) * 1000.0)))
        result.latency_ms = latency_ms
        result.attempt_id = attempt_id
        self._finish_in_memory(bound, result.cost_usd)
        self._record_call(
            reservation_id=reservation_id,
            run_id=self._run_id,
            product_id=self._product_id,
            order_id=self._order_id,
            stage=call_stage,
            request_id=call_request_id,
            attempt_id=attempt_id,
            model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=result.cost_usd,
            pricing_status=result.pricing_status,
            latency_ms=latency_ms,
            outcome="succeeded",
            finish_reason=result.finish_reason,
            stop_reason=result.stop_reason,
            requested_max_tokens=max_tokens,
        )
        return result

    def _record_call(
        self,
        *,
        reservation_id: str | None,
        run_id: str | None,
        product_id: str | None,
        order_id: str | None,
        stage: str,
        request_id: str | None,
        model: str | None,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float | None,
        pricing_status: str,
        latency_ms: int,
        outcome: str,
        attempt_id: str | None = None,
        finish_reason: str | None = None,
        stop_reason: str | None = None,
        requested_max_tokens: int | None = None,
    ) -> None:
        if self._state is None or not self._state.available or not run_id:
            return
        self._state.record_model_call(
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            stage=stage,
            request_id=request_id,
            attempt_id=attempt_id,
            model=model,
            provider=self.provider,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            pricing_status=pricing_status,
            latency_ms=latency_ms,
            outcome=outcome,
            reservation_id=reservation_id,
            finish_reason=finish_reason,
            stop_reason=stop_reason,
            requested_max_tokens=requested_max_tokens,
        )


def gateway_from_order(
    order: dict[str, Any] | None,
    *,
    environ: Mapping[str, str] | None = None,
    transport: Any | None = None,
) -> ModelGateway | None:
    gateway_config: dict[str, Any] | None = None
    if isinstance(order, dict):
        candidate = order.get("model_gateway")
        if isinstance(candidate, dict):
            gateway_config = candidate
    gateway = ModelGateway(gateway_config, environ=environ, transport=transport)
    if gateway.configured:
        return gateway
    return None
