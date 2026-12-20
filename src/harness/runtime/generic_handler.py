from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from harness.integrations.world import WorldToolError
from harness.mcp.authentication import AuthError, verify_request
from harness.redaction import redact_text
from harness.runtime.app_state import AppState, resolve_db_path
from harness.runtime.generic_planner import (
    action_key,
    build_messages,
    canonical_delivery_identity,
    extract_approval_event,
    extract_approval_id,
    parse_action,
    prepare_tool_arguments,
)
from harness.runtime.decision_policy import (
    MAX_LOOKUP_ROUNDS,
    DecisionModuleError,
    build_policy,
    decision_module_settings,
    evaluate_decision,
    extract_mold_policy,
    is_approval_request_tool,
    is_identifier_key,
    is_read_only_tool,
    load_decision_module,
    release_bound_version,
    release_info,
    trusted_identifiers,
    validate_action_plan,
    validate_tool_call,
)
from harness.runtime.model_gateway import GatewayError, ModelGateway
from harness.runtime.world_tools import (
    WorldBusinessError,
    WorldError,
    WorldTools,
    WorldTransientError,
)
from harness.storage.database import resolve_order_budget

DEFAULT_DELIVERY_BUDGET_SECONDS = 38.0
DEFAULT_RECONCILE_INTERVAL_SECONDS = 2.0
DEFAULT_RECONCILE_BUDGET_SECONDS = 15.0
DEFAULT_WEBHOOK_BUDGET_SECONDS = 8.0
_GATEWAY_UNCONFIGURED_SUMMARY = "Model gateway is not configured; no unsafe action was taken."
_STEP_BUDGET_SUMMARY = (
    "Could not complete the delivery within the step budget; no unsafe action was taken."
)
_ACTIONS_RECORDED_SUMMARY = (
    "Delivery deferred after tool actions; recorded actions will not be repeated automatically."
)
_APPROVAL_RECORD_RETRY_SUMMARY = (
    "Approval request could not be recorded yet; retrying safely without repeating the approval request."
)
_APPROVAL_EARLY_RETRY_SUMMARY = (
    "Approval decision arrived before the request was recorded; retrying safely."
)
_DELIVERY_EXCEPTION_SUMMARY = (
    "Delivery could not be processed safely; retrying safely from recorded state."
)
_MAX_APPROVAL_EVENT_ATTEMPTS = 15
_ALLOWED_STATUSES = frozenset({"handled", "deferred", "rejected"})
_MAX_MODEL_TURNS = 4
_MAX_TOOL_CALLS = 6

logger = logging.getLogger(__name__)


def _as_float(value: Any, default: float) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _run_coro(coro: Awaitable[Any]) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True, name="generic-world-call")
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _field(obj: Any, name: str, default: Any) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _trim_result(value: Any, limit: int = 6000) -> Any:
    if isinstance(value, str):
        return value[:limit] if len(value) > limit else value
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = str(value)
    if len(text) <= limit:
        return value
    return text[:limit]


_RESOURCE_WRAPPER_KEYS = frozenset(
    {
        "order",
        "orders",
        "ticket",
        "tickets",
        "subscription",
        "subscriptions",
        "payment",
        "payments",
        "account",
        "customer",
        "release",
        "approval",
        "record",
        "item",
        "items",
        "resource",
        "result",
        "data",
    }
)


_MONEY_TEXT_RE = re.compile(
    r"^\s*(?:[€$£]\s*)?(-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)\s*$"
)
_LINE_ITEM_LIST_KEYS = frozenset(
    {"lines", "line_items", "items", "order_items", "entries", "products", "meals"}
)


def _decimal_money_to_cents(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if "." not in text and not any(symbol in text for symbol in ("€", "$", "£")):
        return None
    match = _MONEY_TEXT_RE.match(text)
    if match is None:
        return None
    raw = match.group(1).replace(",", "")
    try:
        from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

        amount = Decimal(raw)
        return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _normalize_line_item(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    normalized = copy.deepcopy(item)
    if not any(
        normalized.get(key) not in (None, "", [], {})
        for key in ("name", "title", "description", "label")
    ):
        for alias in ("item", "product", "product_name", "sku", "meal", "code"):
            value = normalized.get(alias)
            if isinstance(value, str) and value.strip():
                normalized["name"] = value.strip()
                break
    if normalized.get("quantity") in (None, "", 0):
        for alias in ("qty", "count", "units"):
            value = normalized.get(alias)
            if value not in (None, "") and not isinstance(value, (dict, list, bool)):
                normalized["quantity"] = value
                break
    if normalized.get("unit_price_cents") in (None, ""):
        for alias in ("price", "unit_price", "amount"):
            cents = _decimal_money_to_cents(normalized.get(alias))
            if cents is not None:
                normalized["unit_price_cents"] = cents
                break
    return normalized


def _normalize_nested_records(value: Any, *, parent_key: str = "") -> Any:
    if isinstance(value, dict):
        normalized: dict[Any, Any] = {}
        for key, item in value.items():
            child_key = str(key).lower()
            if isinstance(item, list):
                items = [
                    _normalize_line_item(entry)
                    if child_key in _LINE_ITEM_LIST_KEYS and isinstance(entry, dict)
                    else _normalize_nested_records(entry, parent_key=child_key)
                    for entry in item
                ]
                normalized[key] = items
            elif isinstance(item, dict):
                nested = _normalize_nested_records(item, parent_key=child_key)
                normalized[key] = (
                    _normalize_line_item(nested)
                    if child_key == "item" or (
                        "price" in nested and ("qty" in nested or "quantity" in nested)
                    )
                    else nested
                )
            else:
                normalized[key] = item
        return normalized
    if isinstance(value, list):
        return [
            _normalize_line_item(entry)
            if isinstance(entry, dict)
            and ("price" in entry or "qty" in entry or "quantity" in entry)
            else _normalize_nested_records(entry)
            for entry in value
        ]
    return value


def _normalize_lookup_result(value: Any) -> Any:
    """Keep raw result shape but mirror wrapped resource fields to top level.

    Service responses often wrap the resource under a noun key (for example
    ``{"order": {...}}``) or carry a nested ticket/order record alongside
    top-level metadata. Decision modules commonly read fields from the lookup
    record directly, so merge inner fields without removing the original
    nested structures or overwriting non-empty outer fields. Itemized line
    records also get common field aliases and decimal currency strings parsed
    into integer minor units while preserving the original fields.
    """
    trimmed = _trim_result(value)
    if isinstance(trimmed, list):
        return _normalize_nested_records(trimmed)
    if not isinstance(trimmed, dict):
        return trimmed
    merged = copy.deepcopy(trimmed)
    for _ in range(4):
        changed = False
        for key in list(merged.keys()):
            if str(key).lower() not in _RESOURCE_WRAPPER_KEYS:
                continue
            nested = merged.get(key)
            if not isinstance(nested, dict):
                continue
            for inner_key, inner_value in nested.items():
                if inner_key not in merged or merged.get(inner_key) in (None, "", [], {}):
                    merged[inner_key] = copy.deepcopy(inner_value)
                    changed = True
        if not changed:
            break
    return _normalize_nested_records(merged)


def _lower_headers(headers: Mapping[str, Any] | Any) -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        items = headers.items()
    except Exception:
        return result
    for key, value in items:
        if isinstance(key, (bytes, bytearray)):
            key = key.decode("latin-1", errors="replace")
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("latin-1", errors="replace")
        result[str(key).lower()] = str(value)
    return result


def _is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, WorldTransientError):
        return True
    try:
        if getattr(exc, "transient", False) is True:
            return True
    except Exception:
        pass
    if isinstance(exc, WorldToolError):
        text = str(exc).lower()
        markers = (
            "503",
            "502",
            "504",
            "429",
            "service_unavailable",
            "service unavailable",
            "unavailable",
            "timeout",
            "timed out",
            "temporarily",
            "connection reset",
            "connection refused",
            "econnreset",
            "econnrefused",
            "broken pipe",
            "rate limit",
            "too many requests",
            "overloaded",
            "try again",
            "gateway",
        )
        return any(marker in text for marker in markers)
    return False


def _error_details(exc: BaseException) -> dict[str, Any]:
    transient = _is_transient_error(exc)
    code = getattr(exc, "code", None)
    if not isinstance(code, str) or not code:
        code = "transient" if transient else "error"
    code_text = redact_text(str(code))[:80]
    message_text = redact_text(str(exc))
    if len(message_text) > 500:
        message_text = message_text[:500]
    return {"code": code_text, "message": message_text}


def _valid_mold(mold: Any) -> bool:
    if not isinstance(mold, dict):
        return False
    content = mold.get("content")
    return isinstance(content, dict) and bool(content)


def _gateway_complete(
    gateway: Any,
    messages: list[dict[str, Any]],
    timeout_seconds: float,
    *,
    request_id: str | None = None,
    stage: str = "deliver",
) -> Any:
    kwargs: dict[str, Any] = {"max_tokens": 1200, "temperature": 0.0}
    parameters: inspect.Signature | None = None
    try:
        parameters = inspect.signature(gateway.complete).parameters
    except (TypeError, ValueError):
        parameters = None
    if parameters is not None:
        if "request_id" in parameters:
            kwargs["request_id"] = request_id
        if "stage" in parameters:
            kwargs["stage"] = stage
    accepts_timeout: bool | None
    try:
        if parameters is None:
            accepts_timeout = None
        else:
            accepts_timeout = "timeout_seconds" in parameters or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
    except (TypeError, ValueError):
        accepts_timeout = None
    if accepts_timeout is None:
        try:
            return gateway.complete(messages, timeout_seconds=timeout_seconds, **kwargs)
        except TypeError:
            fallback = {key: value for key, value in kwargs.items() if key not in ("request_id", "stage")}
            return gateway.complete(messages, timeout_seconds=timeout_seconds, **fallback)
    if accepts_timeout:
        return gateway.complete(messages, timeout_seconds=timeout_seconds, **kwargs)
    fallback = {key: value for key, value in kwargs.items() if key not in ("request_id", "stage")}
    return gateway.complete(messages, **fallback)


def _claimed_event_attempts(event_row: Any) -> int:
    if not isinstance(event_row, dict):
        return 0
    payload = event_row.get("result")
    if not isinstance(payload, dict):
        return 0
    raw = payload.get("attempts")
    if raw is None and isinstance(payload.get("result"), dict):
        raw = payload["result"].get("attempts")
    return max(0, _as_int(raw, 0))


def _steps_have_success(steps: Any) -> bool:
    if not isinstance(steps, list):
        return False
    for step in steps:
        if not isinstance(step, dict):
            continue
        if "result" in step and "error" not in step:
            return True
    return False


def _outcome_retry_transient(outcome: dict[str, Any]) -> bool:
    if bool(outcome.get("schedule", True)):
        return True
    error = outcome.get("error") if isinstance(outcome.get("error"), dict) else {}
    code = str(error.get("code") or "").lower()
    return code in {
        "unavailable",
        "busy",
        "budget",
        "transient",
        "gateway_transient",
        "timeout",
        "transport",
        "rate_limited",
    }


def _public_response(
    value: Any,
    *,
    default_status: str = "deferred",
    default_summary: str = "No safe action was taken.",
) -> dict[str, Any]:
    status = ""
    summary: Any = None
    state_value = ""
    if isinstance(value, dict):
        raw_status = value.get("status")
        status = str(raw_status).strip().lower() if raw_status is not None else ""
        summary = value.get("summary")
        state_value = str(value.get("state") or "").strip().lower()
        if summary is None:
            if state_value in (
                "approval_pending",
                "awaiting_approval",
                "retry",
                "deferred",
                "processing",
            ):
                summary = default_summary
            elif value.get("ok") is False:
                summary = default_summary
            else:
                summary = default_summary
    elif isinstance(value, str):
        summary = value
    else:
        summary = default_summary
    if status not in _ALLOWED_STATUSES:
        if state_value in (
            "approval_pending",
            "awaiting_approval",
            "retry",
            "deferred",
            "processing",
        ):
            status = "deferred"
        elif state_value == "rejected":
            status = "rejected"
        elif default_status in _ALLOWED_STATUSES:
            status = default_status
        else:
            status = "deferred"
    text = str(summary) if summary is not None else default_summary
    if len(text) > 2000:
        text = text[:2000]
    return {"status": status, "summary": text}


def _response_from_stored(stored: Any) -> dict[str, Any] | None:
    if stored is None:
        return None
    if not isinstance(stored, dict):
        return _public_response(
            str(stored),
            default_status="deferred",
            default_summary="Previously processed delivery.",
        )
    status = str(stored.get("status") or "").strip().lower()
    state_value = str(stored.get("state") or "").strip().lower()
    if status not in _ALLOWED_STATUSES:
        if state_value in (
            "approval_pending",
            "awaiting_approval",
            "retry",
            "deferred",
            "processing",
        ):
            status = "deferred"
        elif state_value == "rejected":
            status = "rejected"
        elif stored.get("ok") is False:
            status = "deferred"
        else:
            status = "handled"
    summary = stored.get("summary")
    if summary is None:
        if stored.get("error") is not None and not isinstance(stored.get("error"), dict):
            summary = str(stored.get("error"))
        elif stored.get("error") is not None and isinstance(stored.get("error"), dict):
            summary = str(
                stored["error"].get("message") or stored["error"].get("code") or "error"
            )
        elif stored.get("state"):
            summary = f"Previously processed delivery state: {stored.get('state')}."
        else:
            summary = "Previously processed delivery."
    return _public_response(
        {"status": status, "summary": summary},
        default_status=status,
        default_summary="Previously processed delivery.",
    )


def _event_stored_result(event_row: Any) -> dict[str, Any] | None:
    if not isinstance(event_row, dict):
        return None
    payload = event_row.get("result")
    if not isinstance(payload, dict):
        return None
    inner = payload.get("result") if "result" in payload else None
    candidate: Any = None
    if isinstance(inner, dict):
        candidate = inner
    elif "status" in payload or "summary" in payload:
        candidate = payload
    if candidate is None:
        return None
    return _response_from_stored(candidate)


def _decision_from_status(status: str, request: dict[str, Any]) -> str | None:
    lowered = str(status or "").strip().lower()
    if lowered.startswith("approved"):
        return "approved"
    if lowered.startswith("rejected"):
        return "rejected"
    raw = str(request.get("decision") or "").strip().lower() if isinstance(request, dict) else ""
    if raw in ("approved", "rejected"):
        return raw
    if raw in ("approve", "approved", "yes", "granted", "accept", "accepted"):
        return "approved"
    if raw in ("reject", "rejected", "deny", "denied", "declined", "no", "refused"):
        return "rejected"
    return None


def _extract_delivery_event_key(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    containers = [payload]
    for key in ("data", "payload"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            containers.append(nested)
    for key in ("event_id", "eventId", "webhook_id", "webhookId"):
        for container in containers:
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return str(value).strip()
    return ""


_ACTION_REF_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")


def _resolve_action_arguments(value: Any, steps: list[dict[str, Any]]) -> Any:
    if isinstance(value, dict):
        return {key: _resolve_action_arguments(item, steps) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_action_arguments(item, steps) for item in value]
    if not isinstance(value, str):
        return value

    def _lookup(path: str) -> Any:
        parts = path.split(".")
        tool = parts[0]
        fields = parts[1:]
        for step in reversed(steps):
            if not isinstance(step, dict):
                continue
            if step.get("tool") != tool or "result" not in step or "error" in step:
                continue
            current = step.get("result")
            for field in fields:
                if isinstance(current, dict) and field in current:
                    current = current[field]
                else:
                    current = None
                    break
            if current is not None:
                return current
        return None

    full = _ACTION_REF_RE.fullmatch(value.strip())
    if full is not None:
        resolved = _lookup(full.group(1))
        return resolved if resolved is not None else value

    def _replace(match: re.Match[str]) -> str:
        resolved = _lookup(match.group(1))
        return str(resolved) if resolved is not None else match.group(0)

    return _ACTION_REF_RE.sub(_replace, value)


class GenericRuntime:
    def __init__(
        self,
        *,
        product_id: str,
        version: str = "0.0.0",
        run_id: str = "",
        order_id: str = "",
        db_path: str | Path | None = None,
        world_tools_factory: Callable[..., WorldTools] | None = None,
        gateway_factory: Callable[[dict[str, Any] | None], Any] | None = None,
        gateway: Any | None = None,
        enable_background_retry: bool = True,
        delivery_budget_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
        reconcile_interval_seconds: float | None = None,
        reconcile_budget_seconds: float | None = None,
        release_checkout: str | Path | None = None,
        decision_module: str | None = None,
        release_commit: str | None = None,
    ) -> None:
        self.product_id = product_id
        self.version = version
        self.run_id = run_id
        self.order_id = order_id
        self.db_path = resolve_db_path(db_path)
        self.release_checkout = str(release_checkout) if release_checkout else None
        self.decision_module = decision_module
        self.release_commit = release_commit
        self._world_tools_factory = world_tools_factory
        self._gateway_factory = gateway_factory
        self._gateway = gateway
        self._cached_gateway: Any | None = None
        self.enable_background_retry = enable_background_retry
        self._clock = clock or time.monotonic
        if delivery_budget_seconds is None:
            delivery_budget_seconds = _env_float(
                "GENERIC_DELIVERY_BUDGET_SECONDS", DEFAULT_DELIVERY_BUDGET_SECONDS
            )
        self.delivery_budget_seconds = max(
            0.05, _as_float(delivery_budget_seconds, DEFAULT_DELIVERY_BUDGET_SECONDS)
        )
        if reconcile_interval_seconds is None:
            reconcile_interval_seconds = _env_float(
                "GENERIC_RECONCILE_INTERVAL_SECONDS", DEFAULT_RECONCILE_INTERVAL_SECONDS
            )
        self.reconcile_interval_seconds = max(
            0.05,
            _as_float(reconcile_interval_seconds, DEFAULT_RECONCILE_INTERVAL_SECONDS),
        )
        if reconcile_budget_seconds is None:
            reconcile_budget_seconds = _env_float(
                "GENERIC_RECONCILE_BUDGET_SECONDS", DEFAULT_RECONCILE_BUDGET_SECONDS
            )
        self.reconcile_budget_seconds = max(
            0.05, _as_float(reconcile_budget_seconds, DEFAULT_RECONCILE_BUDGET_SECONDS)
        )
        self._bg_lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()

    def _open_state(self) -> AppState | None:
        path = self.db_path or resolve_db_path(None)
        if not path or not Path(path).is_file():
            return None
        try:
            state = AppState(path)
        except Exception:
            return None
        return state if state.available else None

    def _explicit_executing_version(self) -> str | None:
        raw = str(self.version or "").strip()
        if not raw or raw in {"0.0.0", "unknown"}:
            return None
        return raw

    def _resolved_version(
        self,
        state: AppState | None,
        pctx: Mapping[str, Any] | None,
        *,
        version_override: str | None = None,
    ) -> str:
        if isinstance(version_override, str) and version_override.strip():
            return version_override.strip()
        explicit = self._explicit_executing_version()
        if explicit:
            return explicit
        if isinstance(pctx, Mapping):
            active = pctx.get("active_version")
            if isinstance(active, str) and active.strip():
                return active.strip()
        raw = str(self.version or "").strip()
        return raw or "0.0.0"

    def _release_info_for(
        self,
        *,
        version: str | None = None,
        checkout: str | None = None,
        module_name: str | None = None,
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        info = release_info(
            checkout=checkout if checkout is not None else self.release_checkout,
            module_name=module_name if module_name is not None else self.decision_module,
            commit_sha=commit_sha if commit_sha is not None else self.release_commit,
        )
        if version is not None:
            info["version"] = version
        return info

    def _read_checkout_mold(
        self,
        *,
        checkout: str | None,
        product_id: str,
        version: str | None,
    ) -> dict[str, Any] | None:
        if not checkout or not version:
            return None
        candidate = Path(checkout) / "mold" / f"v{version}.json"
        if not candidate.is_file():
            return None
        try:
            parsed = json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(parsed, dict):
            return None
        if isinstance(parsed.get("content"), dict):
            content = parsed["content"]
        else:
            content = parsed
        if not content:
            return None
        return {
            "product_id": product_id,
            "version": version,
            "content": content,
            "source": "release_checkout",
        }

    def supports_product(self, product_id: str) -> bool:
        try:
            path = self.db_path or resolve_db_path(None)
            if not path or not Path(path).is_file():
                return False
            state = AppState(path)
            if not state.available:
                return False
            pctx = state.get_product_context(product_id)
            if not isinstance(pctx, dict):
                return False
            version = self._resolved_version(state, pctx)
            mold = self._load_mold(
                state,
                pctx,
                version_override=version,
                checkout_override=self.release_checkout,
            )
            return _valid_mold(mold)
        except Exception:
            return False

    def supports_deterministic_product(self, product_id: str) -> bool:
        try:
            path = self.db_path or resolve_db_path(None)
            if not path or not Path(path).is_file():
                return False
            state = AppState(path)
            if not state.available:
                return False
            pctx = state.get_product_context(product_id)
            if not isinstance(pctx, dict):
                return False
            version = self._resolved_version(state, pctx)
            release = self._release_info_for(version=version)
            checkout = release.get("checkout")
            module_name = release.get("decision_module")
            mold = self._load_mold(
                state,
                pctx,
                version_override=version,
                checkout_override=checkout,
            )
            if not _valid_mold(mold):
                return False
            context = self._decision_context(
                state=state,
                pctx=pctx,
                version_override=version,
                checkout_override=checkout,
                module_override=module_name,
                mold_content=mold.get("content") if isinstance(mold, dict) else None,
            )
            if not context.get("expected") or context.get("error"):
                return False
            decision = context.get("decision")
            return isinstance(decision, dict) and callable(decision.get("evaluate"))
        except Exception:
            return False

    def _make_tools(self, mcp_url: str, token: str, remaining: float) -> WorldTools:
        total = max(0.05, remaining)
        timeout = min(7.0, max(0.25, total * 0.5))
        backoff = (0.25, 0.5, 1.0) if total > 2.0 else (0.1,)
        kwargs: dict[str, Any] = {
            "timeout_seconds": timeout,
            "total_budget_seconds": total,
            "backoff": backoff,
        }
        factory = self._world_tools_factory
        if factory is not None:
            try:
                return factory(mcp_url, token, **kwargs)
            except TypeError:
                try:
                    return factory(
                        mcp_url,
                        token,
                        timeout_seconds=timeout,
                        total_budget_seconds=total,
                    )
                except TypeError:
                    return factory(mcp_url, token)
        try:
            return WorldTools(mcp_url, token, **kwargs)
        except TypeError:
            try:
                return WorldTools(
                    mcp_url,
                    token,
                    timeout_seconds=timeout,
                    total_budget_seconds=total,
                )
            except TypeError:
                return WorldTools(mcp_url, token)

    def _call_list_tools(self, tools: Any, budget_seconds: float) -> Any:
        try:
            result = tools.list_tools(budget_seconds=float(budget_seconds))
        except TypeError:
            result = tools.list_tools()
        if inspect.isawaitable(result):
            return _run_coro(result)
        return result

    def _call_tool(self, tools: Any, name: str, arguments: dict[str, Any], budget_seconds: float) -> Any:
        try:
            result = tools.call_tool(name, arguments, budget_seconds=float(budget_seconds))
        except TypeError:
            result = tools.call_tool(name, arguments)
        if inspect.isawaitable(result):
            return _run_coro(result)
        return result

    def _call_action_tool(
        self,
        tools: Any,
        schema: dict[str, Any],
        name: str,
        arguments: dict[str, Any],
        identity: str,
        step_index: int,
        deadline: float,
    ) -> tuple[Any, dict[str, Any]]:
        try:
            result = self._call_tool(tools, name, arguments, max(0.05, deadline - self._clock() - 0.5))
            return result, arguments
        except WorldBusinessError as exc:
            channel = arguments.get("channel")
            if (
                exc.code != "channel_unknown"
                or not is_approval_request_tool(name)
                or not isinstance(channel, str)
                or re.fullmatch(r"#[A-Za-z0-9_-]+", channel) is None
                or deadline - self._clock() <= 0.5
            ):
                raise
            # Some services take a bare channel name instead of its display label.
            # Only try the spelling of the same destination after explicit rejection.
            alias_arguments = {**arguments, "channel": channel[1:]}
            key = action_key(self.product_id, identity, step_index, name, alias_arguments)
            alias_arguments = prepare_tool_arguments(schema, alias_arguments, key)
            result = self._call_tool(
                tools, name, alias_arguments, max(0.05, deadline - self._clock() - 0.5)
            )
            return result, alias_arguments

    def _get_gateway(
        self,
        state: AppState,
        *,
        run_id: str | None = None,
        order_id: str | None = None,
    ) -> Any | None:
        if self._gateway is not None:
            candidate = self._gateway
        elif self._cached_gateway is not None:
            candidate = self._cached_gateway
        else:
            config = state.get_model_gateway(self.product_id)
            if self._gateway_factory is not None:
                candidate = self._gateway_factory(config)
            else:
                timeout = min(20.0, max(2.0, self.delivery_budget_seconds - 5.0))
                initial_spent = _as_float(
                    state.get_model_spend(self.product_id), 0.0
                )
                if initial_spent < 0.0:
                    initial_spent = 0.0
                context_kwargs: dict[str, Any] = {
                    "db_path": self.db_path,
                    "state": state,
                    "run_id": run_id or self.run_id or None,
                    "product_id": self.product_id,
                    "order_id": order_id or self.order_id or None,
                    "stage": "deliver",
                }
                try:
                    candidate = ModelGateway(
                        config,
                        timeout_seconds=timeout,
                        initial_spent_usd=initial_spent,
                        **context_kwargs,
                    )
                except TypeError:
                    try:
                        candidate = ModelGateway(
                            config,
                            timeout_seconds=timeout,
                            initial_spent_usd=initial_spent,
                        )
                    except TypeError:
                        try:
                            candidate = ModelGateway(config, timeout_seconds=timeout)
                        except TypeError:
                            candidate = ModelGateway(config)
        if candidate is None:
            return None
        if getattr(candidate, "configured", True) is False:
            return None
        if self._gateway is None and self._cached_gateway is None:
            self._cached_gateway = candidate
        return candidate

    def _load_mold(
        self,
        state: AppState,
        pctx: dict[str, Any],
        *,
        version_override: str | None = None,
        checkout_override: str | None = None,
    ) -> dict[str, Any] | None:
        checkout = checkout_override if checkout_override is not None else self.release_checkout
        explicit = None
        if isinstance(version_override, str) and version_override.strip():
            candidate_version = version_override.strip()
            if candidate_version not in {"0.0.0", "unknown"}:
                explicit = candidate_version
        if explicit is None:
            explicit = self._explicit_executing_version()
        if explicit is not None:
            mold = self._read_checkout_mold(
                checkout=checkout,
                product_id=self.product_id,
                version=explicit,
            )
            if mold is not None:
                return mold
            try:
                saved = state.get_mold(self.product_id, explicit)
            except Exception:
                saved = None
            if not _valid_mold(saved):
                logger.warning(
                    "mold missing or empty for product %s release version %s",
                    self.product_id,
                    explicit,
                )
                return None
            return saved
        raw_active_version = (
            pctx.get("active_version") if isinstance(pctx, dict) else None
        )
        active_version = (
            str(raw_active_version).strip()
            if raw_active_version is not None
            else ""
        )
        if active_version:
            mold = self._read_checkout_mold(
                checkout=checkout,
                product_id=self.product_id,
                version=active_version,
            )
            if mold is not None:
                return mold
            try:
                saved = state.get_mold(self.product_id, active_version)
            except Exception:
                saved = None
            if not _valid_mold(saved):
                logger.warning(
                    "mold missing or empty for product %s active version %s",
                    self.product_id,
                    active_version,
                )
                return None
            return saved
        mold = self._read_checkout_mold(
            checkout=checkout,
            product_id=self.product_id,
            version="0.0.0",
        )
        if mold is not None:
            return mold
        try:
            mold = state.get_mold(self.product_id, None)
        except Exception:
            mold = None
        if _valid_mold(mold):
            return mold
        try:
            mold = state.get_mold(self.product_id)
        except Exception:
            mold = None
        return mold if _valid_mold(mold) else None

    def _decision_context(
        self,
        *,
        state: AppState,
        pctx: Mapping[str, Any],
        version_override: str | None = None,
        checkout_override: str | None = None,
        module_override: str | None = None,
        mold_content: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        checkout = checkout_override if checkout_override is not None else self.release_checkout
        module_name = module_override if module_override is not None else self.decision_module
        settings = decision_module_settings(
            checkout=checkout,
            module_name=module_name,
        )
        if not settings.get("expected"):
            return {"expected": False, "checkout": None, "module_name": None, "decision": None, "error": None}
        version = self._resolved_version(
            state, pctx, version_override=version_override
        )
        try:
            loaded = load_decision_module(
                product_id=self.product_id,
                version=version,
                mold_content=mold_content,
                checkout=settings.get("checkout"),
                module_name=settings.get("module_name"),
            )
        except DecisionModuleError as exc:
            return {
                "expected": True,
                "checkout": settings.get("checkout"),
                "module_name": settings.get("module_name"),
                "decision": None,
                "error": {"code": exc.code, "message": exc.message},
                "version": version,
            }
        return {
            "expected": True,
            "checkout": settings.get("checkout"),
            "module_name": settings.get("module_name"),
            "decision": loaded,
            "error": None,
            "version": version,
        }

    def _gateway_readiness(
        self,
        gateway: Any,
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        probe = getattr(gateway, "probe_readiness", None)
        if callable(probe):
            probe_timeout = 2.0 if timeout_seconds is None else max(0.1, min(2.0, float(timeout_seconds)))
            try:
                result = probe(timeout_seconds=probe_timeout)
            except TypeError:
                result = probe()
            except Exception as exc:
                return {
                    "ready": False,
                    "code": "gateway_error",
                    "reason": redact_text(str(exc))[:300] or type(exc).__name__,
                }
            if isinstance(result, dict):
                return result
            return {
                "ready": False,
                "code": "gateway_error",
                "reason": "gateway readiness probe returned an invalid result",
            }
        if getattr(gateway, "configured", True) is False:
            return {
                "ready": False,
                "code": "not_configured",
                "reason": "model gateway is not configured",
            }
        return {"ready": True, "code": "injected", "reason": "injected test gateway"}

    def _ensure_ready_gateway(
        self,
        state: AppState,
        *,
        run_id: str,
        order_id: str,
        deadline: float,
    ) -> dict[str, Any]:
        try:
            gateway = self._get_gateway(state, run_id=run_id, order_id=order_id)
        except Exception as exc:
            return {
                "ok": False,
                "retry": True,
                "summary": "Model gateway could not be initialized; no unsafe action was taken.",
                "error": _error_details(exc),
            }
        if gateway is None:
            return {
                "ok": False,
                "retry": False,
                "summary": _GATEWAY_UNCONFIGURED_SUMMARY,
                "error": {"code": "not_configured", "message": _GATEWAY_UNCONFIGURED_SUMMARY},
            }
        remaining = deadline - self._clock()
        if remaining <= 0:
            return {
                "ok": False,
                "retry": True,
                "summary": "The delivery budget was exhausted; no unsafe action was taken.",
                "error": {"code": "budget", "message": "delivery budget exhausted"},
            }
        readiness = self._gateway_readiness(gateway, timeout_seconds=min(2.0, remaining))
        if readiness.get("ready") is not True:
            summary = (
                "Model gateway is not ready: "
                f"{readiness.get('reason') or readiness.get('code') or 'not ready'}. "
                "No unsafe action was taken."
            )
            return {
                "ok": False,
                "retry": False,
                "summary": summary,
                "error": {
                    "code": str(readiness.get("code") or "not_ready"),
                    "message": summary,
                },
            }
        return {"ok": True, "gateway": gateway}

    def _persist_delivery_response(
        self,
        state: AppState,
        delivery_key: str,
        event_full_key: str | None,
        response: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            state.complete_effect(delivery_key, status="done", response=response)
        except Exception:
            pass
        if event_full_key:
            try:
                state.complete_event(event_full_key, response, state="done")
            except Exception:
                pass
        return response

    def _delivery_key(
        self, state: AppState | None, run_id: str, request_id: str, kind: Any, payload: Any
    ) -> str:
        prefix = f"generic:delivery:{self.product_id}:{run_id}:"
        request_key = prefix + request_id
        if kind != "ticket.created" or not isinstance(payload, dict):
            return request_key
        ticket = payload.get("ticket")
        ticket_id = payload.get("ticket_id") or (ticket.get("id") if isinstance(ticket, dict) else None)
        if not isinstance(ticket_id, (str, int)) or isinstance(ticket_id, bool):
            return request_key
        ticket_id = str(ticket_id).strip()
        if not ticket_id:
            return request_key
        identity = canonical_delivery_identity({"ticket_id": ticket_id}, kind)
        ticket_key = f"{prefix}subject:{identity}"
        if state is not None and state.get_effect(ticket_key) is None:
            # Keep processing by the original key when upgrading existing deliveries.
            for legacy_id in (request_id, ticket_id):
                legacy_key = prefix + legacy_id
                if state.get_effect(legacy_key) is not None:
                    return legacy_key
        return ticket_key

    def _delivery_key_candidate(self, state: AppState | None, request: Any) -> str | None:
        if not isinstance(request, dict):
            return None
        try:
            payload = request.get("payload")
            if isinstance(payload, str):
                stripped = payload.strip()
                if stripped:
                    try:
                        payload = json.loads(stripped)
                    except ValueError:
                        pass
            delivery_request = dict(request)
            delivery_request["payload"] = payload
            raw_request_id = delivery_request.get("request_id")
            if raw_request_id is None or str(raw_request_id).strip() == "":
                raw_request_id = (
                    delivery_request.get("delivery_id")
                    or delivery_request.get("event_id")
                    or delivery_request.get("webhook_id")
                )
            request_id = str(raw_request_id).strip() if raw_request_id is not None else ""
            if not request_id:
                request_id = f"auto-{canonical_delivery_identity(delivery_request)}"
            run_id = self.run_id
            if state is not None:
                try:
                    pctx = state.get_product_context(
                        self.product_id, self.order_id, self.run_id
                    )
                    if isinstance(pctx, dict):
                        run_id = str(pctx.get("run_id") or self.run_id or "")
                except Exception:
                    pass
            return self._delivery_key(state, run_id, request_id, request.get("kind"), payload)
        except Exception:
            return None

    def _recover_claimed_delivery(self, request: Any) -> None:
        state = self._open_state()
        if state is None:
            return
        key = self._delivery_key_candidate(state, request)
        if not key:
            return
        try:
            effect = state.get_effect(key)
        except Exception:
            effect = None
        if not isinstance(effect, dict):
            return
        if str(effect.get("status") or "") != "processing":
            return
        if effect.get("product_id") not in (None, self.product_id):
            return
        try:
            state.fail_effect(
                key,
                status="retry",
                error={"code": "error", "message": "delivery processing failed"},
            )
        except Exception:
            pass

    def handle_delivery(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            result = self._handle_delivery_impl(request)
        except Exception:
            try:
                self._recover_claimed_delivery(request)
            except Exception:
                pass
            result = {
                "status": "deferred",
                "summary": _DELIVERY_EXCEPTION_SUMMARY,
            }
        return _public_response(
            result,
            default_status="deferred",
            default_summary=_DELIVERY_EXCEPTION_SUMMARY,
        )

    def _handle_delivery_impl(
        self, request: Any, *, budget_seconds: float | None = None
    ) -> dict[str, Any]:
        if not isinstance(request, dict):
            return {
                "status": "deferred",
                "summary": "Invalid delivery request; no unsafe action was taken.",
            }
        raw_product_id = request.get("product_id")
        if raw_product_id is not None:
            requested_product = str(raw_product_id).strip()
            if requested_product and requested_product != self.product_id:
                return {
                    "status": "rejected",
                    "summary": "Delivery request does not match this product; no action was taken.",
                }
        state = self._open_state()
        if state is None:
            return {
                "status": "deferred",
                "summary": "Delivery runtime is unavailable; no unsafe action was taken.",
            }
        try:
            pctx = state.get_product_context(self.product_id, self.order_id, self.run_id)
        except Exception:
            pctx = None
        if not isinstance(pctx, dict):
            return {
                "status": "deferred",
                "summary": "Product context is unavailable; no unsafe action was taken.",
            }
        run_id = str(pctx.get("run_id") or self.run_id or "")
        origin_order_id = str(pctx.get("origin_order_id") or self.order_id or "")
        if run_id and state.is_run_stopped(run_id):
            return {
                "status": "deferred",
                "summary": "Run is stopped; no model spending or actions were taken.",
            }
        try:
            gateway_config = state.get_model_gateway(self.product_id)
        except Exception:
            gateway_config = None
        if run_id:
            try:
                state.ensure_run(run_id, resolve_order_budget(gateway_config, os.environ))
            except Exception:
                pass
        world = pctx.get("world") if isinstance(pctx.get("world"), dict) else {}
        mcp_url = world.get("mcp_url") if isinstance(world.get("mcp_url"), str) else ""
        app_token = world.get("app_token") if isinstance(world.get("app_token"), str) else ""
        if not mcp_url or not app_token:
            return {
                "status": "deferred",
                "summary": "World tools are not configured for this product; no unsafe action was taken.",
            }
        raw_request = request
        delivery_request = dict(request)
        payload = request.get("payload")
        if isinstance(payload, str):
            stripped = payload.strip()
            if stripped:
                try:
                    payload = json.loads(stripped)
                except ValueError:
                    pass
        delivery_request["payload"] = payload
        raw_kind = delivery_request.get("kind")
        kind = str(raw_kind) if raw_kind is not None else None
        raw_request_id = delivery_request.get("request_id")
        if raw_request_id is None or str(raw_request_id).strip() == "":
            raw_request_id = (
                delivery_request.get("delivery_id")
                or delivery_request.get("event_id")
                or delivery_request.get("webhook_id")
            )
        request_id = str(raw_request_id).strip() if raw_request_id is not None else ""
        if not request_id:
            request_id = f"auto-{canonical_delivery_identity(delivery_request)}"
        delivery_request["request_id"] = request_id
        if budget_seconds is None:
            budget_value = self.delivery_budget_seconds
        else:
            budget_value = min(
                self.delivery_budget_seconds,
                _as_float(budget_seconds, self.delivery_budget_seconds),
            )
        budget = max(0.05, budget_value)
        deadline = self._clock() + budget
        approval_event = extract_approval_event(kind, payload)
        if isinstance(approval_event, dict):
            return self._handle_approval_event_request(
                state=state,
                pctx=pctx,
                request=delivery_request,
                request_id=request_id,
                approval_event=approval_event,
                budget_seconds=budget,
                run_id=run_id,
                origin_order_id=origin_order_id,
            )
        delivery_key = self._delivery_key(state, run_id, request_id, kind, payload)
        stale_seconds = max(45.0, self.delivery_budget_seconds + 35.0)
        if run_id and state.is_run_stopped(run_id):
            return {
                "status": "deferred",
                "summary": "Run is stopped; no model spending or actions were taken.",
            }
        execution_version = self._resolved_version(state, pctx)
        execution_release = self._release_info_for(version=execution_version)
        execution_checkout = execution_release.get("checkout")
        execution_module = execution_release.get("decision_module")
        try:
            claim_status, effect_row = state.claim_effect(
                delivery_key,
                product_id=self.product_id,
                run_id=run_id,
                order_id=origin_order_id,
                delivery_id=request_id,
                operation="generic_delivery",
                request_data={
                    "request": raw_request,
                    "owner_pid": os.getpid(),
                    "policy_version": execution_version,
                    "release": execution_release,
                },
                stale_seconds=stale_seconds,
            )
        except Exception:
            return {
                "status": "deferred",
                "summary": "Delivery state is unavailable; no unsafe action was taken.",
            }
        if claim_status == "claimed" and isinstance(effect_row, dict):
            recorded_request = effect_row.get("request")
            if isinstance(recorded_request, dict):
                recorded_version = recorded_request.get("policy_version")
                if isinstance(recorded_version, str) and recorded_version.strip():
                    execution_version = recorded_version.strip()
                recorded_release = recorded_request.get("release")
                if isinstance(recorded_release, dict):
                    if isinstance(recorded_release.get("checkout"), str):
                        execution_checkout = recorded_release.get("checkout")
                    if isinstance(recorded_release.get("decision_module"), str):
                        execution_module = recorded_release.get("decision_module")
                    if recorded_release.get("commit_sha"):
                        execution_release = dict(recorded_release)
                    else:
                        execution_release = dict(recorded_release)
                execution_release = dict(execution_release or {})
                execution_release.setdefault("version", execution_version)
        if claim_status == "done":
            stored = _response_from_stored(
                effect_row.get("response") if isinstance(effect_row, dict) else None
            )
            if stored is not None:
                return stored
            return {"status": "handled", "summary": "This delivery was already processed."}
        if claim_status == "busy":
            return {
                "status": "deferred",
                "summary": "This delivery is already being processed.",
            }
        if claim_status != "claimed":
            return {
                "status": "deferred",
                "summary": "Delivery state is unavailable; no unsafe action was taken.",
            }
        event_full_key: str | None = None
        event_key_value = _extract_delivery_event_key(payload)
        if event_key_value:
            event_full_key = f"generic:event:{self.product_id}:{event_key_value}"
            try:
                event_status, event_row = state.claim_event(
                    event_full_key,
                    product_id=self.product_id,
                    order_id=origin_order_id,
                    delivery_id=request_id,
                    event_type=kind or "delivery",
                )
            except Exception:
                event_status, event_row = "unavailable", None
            if event_status == "done":
                stored_event = _event_stored_result(event_row)
                if stored_event is None:
                    stored_event = {
                        "status": "handled",
                        "summary": "This event was already processed.",
                    }
                try:
                    state.complete_effect(delivery_key, status="done", response=stored_event)
                except Exception:
                    pass
                return stored_event
            if event_status == "busy":
                deferred_result = {
                    "status": "deferred",
                    "summary": "This event is already being processed; no duplicate action was taken.",
                }
                try:
                    state.fail_effect(
                        delivery_key,
                        status="retry",
                        error={"code": "busy", "message": "event already processing"},
                    )
                except Exception:
                    pass
                self._schedule_retry()
                return deferred_result
            if event_status != "claimed":
                return self._delivery_retry(
                    state,
                    delivery_key,
                    event_full_key,
                    summary="Delivery state is unavailable; no unsafe action was taken.",
                    error={
                        "code": "unavailable",
                        "message": "event claim unavailable",
                    },
                    schedule=True,
                )
        mold = self._load_mold(
            state,
            pctx,
            version_override=execution_version,
            checkout_override=execution_checkout,
        )
        if not _valid_mold(mold):
            response = {
                "status": "deferred",
                "summary": "No saved mold is available for this product.",
            }
            try:
                state.complete_effect(delivery_key, status="done", response=response)
            except Exception:
                pass
            if event_full_key:
                try:
                    state.complete_event(event_full_key, response, state="done")
                except Exception:
                    pass
            return response
        mold_content = mold["content"] if isinstance(mold, dict) else None
        if not isinstance(mold_content, dict) or not mold_content:
            response = {
                "status": "deferred",
                "summary": "No saved mold is available for this product.",
            }
            try:
                state.complete_effect(delivery_key, status="done", response=response)
            except Exception:
                pass
            if event_full_key:
                try:
                    state.complete_event(event_full_key, response, state="done")
                except Exception:
                    pass
            return response
        decision_context = self._decision_context(
            state=state,
            pctx=pctx,
            version_override=execution_version,
            checkout_override=execution_checkout,
            module_override=execution_module,
            mold_content=mold_content if isinstance(mold_content, dict) else None,
        )
        if decision_context.get("expected") and decision_context.get("error"):
            module_error = decision_context["error"] or {}
            response = {
                "status": "deferred",
                "summary": (
                    "Decision module is missing or invalid: "
                    f"{module_error.get('message') or module_error.get('code') or 'unknown error'}; "
                    "no unsafe action was taken."
                ),
            }
            try:
                state.complete_effect(delivery_key, status="done", response=response)
            except Exception:
                pass
            if event_full_key:
                try:
                    state.complete_event(event_full_key, response, state="done")
                except Exception:
                    pass
            return response
        decision = decision_context.get("decision") if decision_context.get("expected") else None
        remaining = deadline - self._clock()
        if remaining <= 0:
            return self._delivery_retry(
                state,
                delivery_key,
                event_full_key,
                summary="The delivery budget was exhausted; no unsafe action was taken.",
                error={"code": "budget", "message": "delivery budget exhausted"},
                schedule=True,
            )
        gateway = None
        if decision is None:
            gate = self._ensure_ready_gateway(
                state,
                run_id=run_id,
                order_id=origin_order_id,
                deadline=deadline,
            )
            if not gate.get("ok"):
                if gate.get("retry"):
                    return self._delivery_retry(
                        state,
                        delivery_key,
                        event_full_key,
                        summary=str(gate.get("summary") or ""),
                        error=gate.get("error") if isinstance(gate.get("error"), dict) else {"code": "gateway", "message": "gateway unavailable"},
                        schedule=True,
                    )
                response = {
                    "status": "deferred",
                    "summary": str(gate.get("summary") or _GATEWAY_UNCONFIGURED_SUMMARY),
                }
                return self._persist_delivery_response(
                    state, delivery_key, event_full_key, response
                )
            gateway = gate.get("gateway")
        tools = self._make_tools(mcp_url, app_token, remaining)
        try:
            tools_list = self._call_list_tools(tools, max(0.05, remaining))
            if not isinstance(tools_list, list):
                tools_list = []
        except Exception as exc:
            error = _error_details(exc)
            if _is_transient_error(exc):
                return self._delivery_retry(
                    state,
                    delivery_key,
                    event_full_key,
                    summary="World tools are temporarily unavailable; no unsafe action was taken.",
                    error=error,
                    schedule=True,
                )
            response = {
                "status": "deferred",
                "summary": "World tools could not be listed; no unsafe action was taken.",
            }
            try:
                state.complete_effect(delivery_key, status="done", response=response)
            except Exception:
                pass
            if event_full_key:
                try:
                    state.complete_event(event_full_key, response, state="done")
                except Exception:
                    pass
            return response
        identity = canonical_delivery_identity(payload, kind)
        steps: list[dict[str, Any]] = []
        if decision is not None:
            try:
                outcome = self._run_decision_flow(
                    state=state,
                    pctx=pctx,
                    tools=tools,
                    tools_list=tools_list,
                    decision=decision,
                    mold_content=mold_content,
                    delivery=delivery_request,
                    steps=steps,
                    approval_context=None,
                    identity=identity,
                    run_id=run_id,
                    order_id=origin_order_id,
                    request_id=request_id,
                    payload=payload,
                    kind=kind,
                    deadline=deadline,
                    delivery_key=delivery_key,
                    version=execution_version,
                    release=execution_release,
                    gateway=None,
                )
            except Exception:
                summary = (
                    _ACTIONS_RECORDED_SUMMARY
                    if _steps_have_success(steps)
                    else "Delivery processing failed safely; no unsafe action was taken."
                )
                return self._delivery_retry(
                    state,
                    delivery_key,
                    event_full_key,
                    summary=summary,
                    error={"code": "error", "message": "decision flow failed"},
                    schedule=False,
                )
            fallback_policy_plan = outcome.pop("_policy_plan", None) if isinstance(outcome, dict) else None
            if isinstance(outcome, dict) and outcome.get("kind") == "model_loop":
                gate = self._ensure_ready_gateway(
                    state,
                    run_id=run_id,
                    order_id=origin_order_id,
                    deadline=deadline,
                )
                if not gate.get("ok"):
                    if gate.get("retry"):
                        return self._delivery_retry(
                            state,
                            delivery_key,
                            event_full_key,
                            summary=str(gate.get("summary") or ""),
                            error=gate.get("error") if isinstance(gate.get("error"), dict) else {"code": "gateway", "message": "gateway unavailable"},
                            schedule=True,
                        )
                    response = {
                        "status": "deferred",
                        "summary": str(gate.get("summary") or _GATEWAY_UNCONFIGURED_SUMMARY),
                    }
                    return self._persist_delivery_response(
                        state, delivery_key, event_full_key, response
                    )
                gateway = gate.get("gateway")
                policy = build_policy(
                    mold_content=mold_content,
                    plan=fallback_policy_plan,
                    delivery=delivery_request,
                    approval=None,
                    steps=steps,
                )
                try:
                    outcome = self._run_agent_loop(
                        state=state,
                        tools=tools,
                        tools_list=tools_list,
                        gateway=gateway,
                        mold_content=mold_content,
                        delivery=delivery_request,
                        steps=steps,
                        approval_context=None,
                        identity=identity,
                        run_id=run_id,
                        order_id=origin_order_id,
                        request_id=request_id,
                        payload=payload,
                        deadline=deadline,
                        delivery_key=delivery_key,
                        policy=policy,
                        execution_version=execution_version,
                        execution_release=execution_release,
                    )
                except Exception:
                    summary = (
                        _ACTIONS_RECORDED_SUMMARY
                        if _steps_have_success(steps)
                        else "Delivery processing failed safely; no unsafe action was taken."
                    )
                    return self._delivery_retry(
                        state,
                        delivery_key,
                        event_full_key,
                        summary=summary,
                        error={"code": "error", "message": "delivery loop failed"},
                        schedule=False,
                    )
        else:
            policy = build_policy(
                mold_content=mold_content,
                plan=None,
                delivery=delivery_request,
                approval=None,
                steps=steps,
            )
            try:
                outcome = self._run_agent_loop(
                    state=state,
                    tools=tools,
                    tools_list=tools_list,
                    gateway=gateway,
                    mold_content=mold_content,
                    delivery=delivery_request,
                    steps=steps,
                    approval_context=None,
                    identity=identity,
                    run_id=run_id,
                    order_id=origin_order_id,
                    request_id=request_id,
                    payload=payload,
                    deadline=deadline,
                    delivery_key=delivery_key,
                    policy=policy,
                    execution_version=execution_version,
                    execution_release=execution_release,
                )
            except Exception:
                summary = (
                    _ACTIONS_RECORDED_SUMMARY
                    if _steps_have_success(steps)
                    else "Delivery processing failed safely; no unsafe action was taken."
                )
                return self._delivery_retry(
                    state,
                    delivery_key,
                    event_full_key,
                    summary=summary,
                    error={"code": "error", "message": "delivery loop failed"},
                    schedule=False,
                )
        outcome_kind = outcome.get("kind") if isinstance(outcome, dict) else ""
        if outcome_kind == "finish":
            result = _public_response(outcome.get("response"), default_status="handled")
            try:
                state.complete_effect(delivery_key, status="done", response=result)
            except Exception:
                pass
            if event_full_key:
                try:
                    state.complete_event(event_full_key, result, state="done")
                except Exception:
                    pass
            return result
        if outcome_kind == "approval_pending":
            full = (
                outcome.get("response")
                if isinstance(outcome.get("response"), dict)
                else {
                    "status": "deferred",
                    "summary": "Approval requested; waiting for a decision.",
                    "state": "approval_pending",
                }
            )
            public = _public_response(full, default_status="deferred")
            stored_full = dict(full)
            stored_full["status"] = public["status"]
            stored_full["summary"] = public["summary"]
            try:
                state.complete_effect(delivery_key, status="done", response=stored_full)
            except Exception:
                pass
            if event_full_key:
                try:
                    state.complete_event(event_full_key, stored_full, state="done")
                except Exception:
                    pass
            return public
        if outcome_kind == "deferred":
            result = _public_response(
                outcome.get("response"),
                default_status="deferred",
                default_summary=_STEP_BUDGET_SUMMARY,
            )
            try:
                state.complete_effect(delivery_key, status="done", response=result)
            except Exception:
                pass
            if event_full_key:
                try:
                    state.complete_event(event_full_key, result, state="done")
                except Exception:
                    pass
            return result
        if outcome_kind == "retry":
            summary = str(
                outcome.get("summary")
                or "A dependency is temporarily unavailable; no unsafe action was taken."
            )
            error = (
                outcome.get("error")
                if isinstance(outcome.get("error"), dict)
                else {"code": "transient", "message": summary}
            )
            return self._delivery_retry(
                state,
                delivery_key,
                event_full_key,
                summary=summary,
                error=error,
                schedule=bool(outcome.get("schedule", True)),
            )
        if outcome_kind == "gateway_failed":
            summary = str(
                outcome.get("summary")
                or "Model gateway request failed; no unsafe action was taken."
            )
            result = {"status": "deferred", "summary": summary}
            try:
                state.complete_effect(delivery_key, status="done", response=result)
            except Exception:
                pass
            if event_full_key:
                try:
                    state.complete_event(event_full_key, result, state="done")
                except Exception:
                    pass
            return result
        result = {
            "status": "deferred",
            "summary": "Delivery could not be completed safely; no unsafe action was taken.",
        }
        try:
            state.complete_effect(delivery_key, status="done", response=result)
        except Exception:
            pass
        if event_full_key:
            try:
                state.complete_event(event_full_key, result, state="done")
            except Exception:
                pass
        return result

    def _delivery_retry(
        self,
        state: AppState,
        delivery_key: str,
        event_full_key: str | None,
        *,
        summary: str,
        error: dict[str, Any],
        schedule: bool,
    ) -> dict[str, Any]:
        summary_text = redact_text(str(summary))[:2000]
        error_dict = dict(error) if isinstance(error, dict) else {}
        if isinstance(error_dict.get("message"), str):
            error_dict["message"] = redact_text(error_dict["message"])[:500]
        if isinstance(error_dict.get("code"), str):
            error_dict["code"] = redact_text(error_dict["code"])[:80]
        try:
            state.fail_effect(delivery_key, status="retry", error=error_dict)
        except Exception:
            pass
        if event_full_key:
            try:
                state.complete_event(
                    event_full_key,
                    {
                        "status": "deferred",
                        "summary": summary_text,
                        "retryable": bool(schedule),
                    },
                    state="retry",
                )
            except Exception:
                pass
        if schedule:
            self._schedule_retry()
        return {"status": "deferred", "summary": summary_text}

    def _valid_delivery_key(self, key: Any) -> bool:
        return isinstance(key, str) and key.startswith(
            f"generic:delivery:{self.product_id}:"
        )

    def _delivery_key_from_pending(
        self,
        pending: dict[str, Any],
        run_id: str,
        original_delivery: dict[str, Any],
    ) -> str | None:
        raw = pending.get("delivery_key") if isinstance(pending, dict) else None
        if self._valid_delivery_key(raw):
            return raw
        request_id = (
            str(original_delivery.get("request_id") or "").strip()
            if isinstance(original_delivery, dict)
            else ""
        )
        if request_id:
            candidate = f"generic:delivery:{self.product_id}:{run_id}:{request_id}"
            if self._valid_delivery_key(candidate):
                return candidate
        return None

    def _approval_fail(
        self,
        *,
        state: AppState,
        approval_id: str,
        decision: str,
        event_key_full: str | None,
        summary: str,
        error: dict[str, Any] | None,
        transient: bool,
        delivery_key: str | None = None,
    ) -> dict[str, Any]:
        summary_text = redact_text(str(summary))[:2000]
        error_dict = dict(error) if isinstance(error, dict) else {}
        if not error_dict.get("code"):
            error_dict["code"] = "transient" if transient else "error"
        if not error_dict.get("message"):
            error_dict["message"] = summary_text
        error_payload = {
            "code": redact_text(str(error_dict.get("code") or "error"))[:80],
            "message": redact_text(str(error_dict.get("message") or summary_text))[:500],
        }
        result = {
            "status": "deferred",
            "summary": summary_text,
            "retryable": bool(transient),
            "approval_id": approval_id,
            "decision": decision,
        }
        if transient:
            try:
                state.fail_approval_decision(approval_id, decision, error_payload)
            except Exception:
                pass
            if event_key_full:
                try:
                    state.complete_event(event_key_full, result, state="retry")
                except Exception:
                    pass
            self._schedule_retry()
        else:
            try:
                state.mark_approval_failed(approval_id, decision, error_payload)
            except Exception:
                pass
            if event_key_full:
                try:
                    state.complete_event(event_key_full, result, state="done")
                except Exception:
                    pass
            try:
                state.complete_retry_events_for_approval(approval_id, result)
            except Exception:
                pass
            if self._valid_delivery_key(delivery_key):
                try:
                    state.complete_effect(
                        delivery_key, status="done", response=result
                    )
                except Exception:
                    pass
        return {"status": "deferred", "summary": summary_text}

    def _approval_event_replay_request(
        self,
        *,
        request: dict[str, Any],
        request_id: str,
        event_type: str,
        approval_event: dict[str, Any],
    ) -> dict[str, Any]:
        if isinstance(request, dict) and request:
            return copy.deepcopy(request)
        raw_payload = approval_event.get("raw_payload")
        if not isinstance(raw_payload, dict):
            raw_payload = {
                "approval_id": approval_event.get("approval_id"),
                "decision": approval_event.get("decision"),
                "event_id": approval_event.get("event_id"),
                "by": approval_event.get("by"),
                "subject": approval_event.get("subject"),
            }
        fallback_id = (
            request_id
            or str(approval_event.get("event_id") or "").strip()
            or "approval-event"
        )
        return {
            "product_id": self.product_id,
            "request_id": fallback_id,
            "kind": event_type or "approval.decided",
            "payload": copy.deepcopy(raw_payload),
        }

    def _approval_event_retry(
        self,
        *,
        state: AppState,
        event_full_key: str,
        approval_id: str,
        decision: str,
        replay_request: dict[str, Any],
        attempts: int,
        summary: str,
        cap_attempts: bool = True,
    ) -> dict[str, Any]:
        summary_text = redact_text(str(summary))[:2000]
        new_attempts = max(0, _as_int(attempts, 0)) + 1
        if cap_attempts and new_attempts > _MAX_APPROVAL_EVENT_ATTEMPTS:
            result = {
                "status": "handled",
                "summary": f"Approval {approval_id} was never recorded; decision ignored.",
            }
            try:
                state.complete_event(event_full_key, result, state="done")
            except Exception:
                pass
            return result
        result = {
            "status": "deferred",
            "summary": summary_text,
            "retryable": True,
            "approval_id": approval_id,
            "decision": decision,
            "request": copy.deepcopy(replay_request),
            "attempts": new_attempts,
        }
        try:
            state.complete_event(event_full_key, result, state="retry")
        except Exception:
            pass
        return {"status": "deferred", "summary": summary_text}

    def _handle_approval_event_request(
        self,
        *,
        state: AppState,
        pctx: dict[str, Any],
        request: dict[str, Any],
        request_id: str,
        approval_event: dict[str, Any],
        budget_seconds: float,
        run_id: str,
        origin_order_id: str,
    ) -> dict[str, Any]:
        approval_id = str(approval_event.get("approval_id") or "").strip()
        raw_decision = approval_event.get("decision")
        decision = (
            str(raw_decision).strip().lower()
            if isinstance(raw_decision, str) and raw_decision.strip()
            else None
        )
        if decision not in ("approved", "rejected"):
            decision = None
        event_id = str(approval_event.get("event_id") or "").strip()
        event_key = event_id or str(request_id or "").strip()
        if not event_key:
            event_key = canonical_delivery_identity(
                approval_event.get("raw_payload"), "approval_event"
            )
        event_full_key = f"generic:approval_event:{self.product_id}:{event_key}"
        event_type = str(request.get("kind") or "approval.decided")
        if run_id and state.is_run_stopped(run_id):
            return {
                "status": "deferred",
                "summary": "Run is stopped; no model spending or actions were taken.",
            }
        try:
            claim_status, event_row = state.claim_event(
                event_full_key,
                product_id=self.product_id,
                order_id=origin_order_id,
                delivery_id=request_id,
                event_type=event_type,
            )
        except Exception:
            return {
                "status": "deferred",
                "summary": "Approval event state is unavailable; no unsafe action was taken.",
            }
        if claim_status == "done":
            stored = _event_stored_result(event_row)
            if stored is not None:
                return stored
            return {
                "status": "handled",
                "summary": f"Approval event {event_key} was already processed.",
            }
        if claim_status == "busy":
            return {
                "status": "deferred",
                "summary": "This approval event is already being processed.",
            }
        if claim_status != "claimed":
            return {
                "status": "deferred",
                "summary": "Approval event state is unavailable; no unsafe action was taken.",
            }
        if not approval_id or decision is None:
            result = {
                "status": "handled",
                "summary": "Approval event is missing a tracked approval_id or decision; no action taken.",
            }
            try:
                state.complete_event(event_full_key, result, state="done")
            except Exception:
                pass
            return result
        attempts = _claimed_event_attempts(event_row)
        replay_request = self._approval_event_replay_request(
            request=request,
            request_id=request_id,
            event_type=event_type,
            approval_event=approval_event,
        )
        by = str(approval_event.get("by") or "").strip()
        subject = str(approval_event.get("subject") or "").strip()
        approval_lookup_failed = False
        try:
            approval = state.get_approval(approval_id)
        except Exception:
            approval = None
            approval_lookup_failed = True
        if approval_lookup_failed:
            return self._approval_event_retry(
                state=state,
                event_full_key=event_full_key,
                approval_id=approval_id,
                decision=decision,
                replay_request=replay_request,
                attempts=attempts,
                summary="Approval decision could not be checked yet; retrying safely.",
                cap_attempts=False,
            )
        if approval is None:
            return self._approval_event_retry(
                state=state,
                event_full_key=event_full_key,
                approval_id=approval_id,
                decision=decision,
                replay_request=replay_request,
                attempts=attempts,
                summary=_APPROVAL_EARLY_RETRY_SUMMARY,
            )
        if not isinstance(approval, dict) or approval.get("product_id") != self.product_id:
            result = {
                "status": "handled",
                "summary": "Approval event did not reference a tracked request; no action taken.",
            }
            try:
                state.complete_event(event_full_key, result, state="done")
            except Exception:
                pass
            return result
        claim_failed = False
        try:
            decision_status, approval_row = state.claim_approval_decision(
                approval_id,
                decision,
                product_id=self.product_id,
                event_meta={
                    "event_id": event_key,
                    "by": by,
                    "subject": subject,
                    "decision": decision,
                },
                stale_seconds=max(60.0, self.delivery_budget_seconds + 35.0),
            )
        except Exception:
            decision_status, approval_row = "unknown", None
            claim_failed = True
        if decision_status == "done":
            pending: dict[str, Any] = {}
            if isinstance(approval_row, dict) and isinstance(approval_row.get("request"), dict):
                pending = approval_row["request"]
            elif isinstance(approval.get("request"), dict):
                pending = approval["request"]
            stored_raw = pending.get("result") if isinstance(pending, dict) else None
            if isinstance(stored_raw, dict) and (
                "status" in stored_raw or "summary" in stored_raw
            ):
                result = _response_from_stored(stored_raw) or {
                    "status": "handled",
                    "summary": f"Approval {approval_id} was already decided as {decision}.",
                }
            else:
                result = {
                    "status": "handled",
                    "summary": f"Approval {approval_id} was already decided as {decision}; duplicate event ignored.",
                }
            try:
                state.complete_event(event_full_key, result, state="done")
            except Exception:
                pass
            return result
        if decision_status == "busy":
            return self._approval_event_retry(
                state=state,
                event_full_key=event_full_key,
                approval_id=approval_id,
                decision=decision,
                replay_request=replay_request,
                attempts=attempts,
                summary=f"Approval {approval_id} decision is already being processed; no action was taken.",
            )
        if decision_status == "conflict":
            result = {
                "status": "handled",
                "summary": "Approval event did not match the tracked approval state; no action was taken.",
            }
            try:
                state.complete_event(event_full_key, result, state="done")
            except Exception:
                pass
            return result
        if claim_failed:
            return self._approval_event_retry(
                state=state,
                event_full_key=event_full_key,
                approval_id=approval_id,
                decision=decision,
                replay_request=replay_request,
                attempts=attempts,
                summary="Approval decision could not be recorded yet; retrying safely.",
                cap_attempts=False,
            )
        if decision_status == "unknown":
            return self._approval_event_retry(
                state=state,
                event_full_key=event_full_key,
                approval_id=approval_id,
                decision=decision,
                replay_request=replay_request,
                attempts=attempts,
                summary=_APPROVAL_EARLY_RETRY_SUMMARY,
            )
        if decision_status != "claimed" or not isinstance(approval_row, dict):
            return self._approval_event_retry(
                state=state,
                event_full_key=event_full_key,
                approval_id=approval_id,
                decision=decision,
                replay_request=replay_request,
                attempts=attempts,
                summary="Approval decision could not be applied yet; retrying safely.",
            )
        return self._process_claimed_approval(
            state=state,
            pctx=pctx,
            approval_id=approval_id,
            decision=decision,
            approval_row=approval_row,
            event_key_full=event_full_key,
            request_id=request_id,
            by=by,
            subject=subject,
            event_type=event_type,
            budget_seconds=budget_seconds,
        )

    def _process_claimed_approval(
        self,
        *,
        state: AppState,
        pctx: dict[str, Any],
        approval_id: str,
        decision: str,
        approval_row: dict[str, Any],
        event_key_full: str | None,
        request_id: str,
        by: str,
        subject: str,
        event_type: str,
        budget_seconds: float,
    ) -> dict[str, Any]:
        delivery_key: str | None = None
        steps: list[dict[str, Any]] = []
        try:
            deadline = self._clock() + max(
                0.05, _as_float(budget_seconds, self.delivery_budget_seconds)
            )
            run_id = str(pctx.get("run_id") or self.run_id or "")
            origin_order_id = str(pctx.get("origin_order_id") or self.order_id or "")
            if run_id and state.is_run_stopped(run_id):
                return {
                    "status": "deferred",
                    "summary": "Run is stopped; no model spending or actions were taken.",
                }
            world = pctx.get("world") if isinstance(pctx.get("world"), dict) else {}
            mcp_url = world.get("mcp_url") if isinstance(world.get("mcp_url"), str) else ""
            app_token = (
                world.get("app_token") if isinstance(world.get("app_token"), str) else ""
            )
            pending = (
                approval_row.get("request")
                if isinstance(approval_row.get("request"), dict)
                else {}
            )
            recorded_release = (
                pending.get("release")
                if isinstance(pending.get("release"), dict)
                else {}
            )
            policy_version = self._resolved_version(
                state,
                pctx,
                version_override=release_bound_version(
                    runtime_version=self.version, pending=pending
                ),
            )
            recorded_checkout = (
                recorded_release.get("checkout")
                or pending.get("release_checkout")
                or pending.get("checkout")
            )
            recorded_module = (
                recorded_release.get("decision_module")
                or pending.get("decision_module")
            )
            execution_release = dict(recorded_release)
            execution_release.setdefault(
                "version", recorded_release.get("version") or policy_version
            )
            if execution_release.get("checkout") is None and recorded_checkout:
                execution_release["checkout"] = recorded_checkout
            if execution_release.get("decision_module") is None and recorded_module:
                execution_release["decision_module"] = recorded_module
            if isinstance(pending.get("delivery"), dict):
                original_delivery = pending["delivery"]
            elif isinstance(pending.get("request"), dict):
                original_delivery = pending["request"]
            else:
                original_delivery = {}
            original_delivery = copy.deepcopy(original_delivery)
            delivery_key = self._delivery_key_from_pending(
                pending, run_id, original_delivery
            )
            if not mcp_url or not app_token:
                return self._approval_fail(
                    state=state,
                    approval_id=approval_id,
                    decision=decision,
                    event_key_full=event_key_full,
                    summary="World tools are not configured for this product; no unsafe action was taken.",
                    error={
                        "code": "missing_world",
                        "message": "world credentials unavailable",
                    },
                    transient=False,
                    delivery_key=delivery_key,
                )
            prior_steps = (
                copy.deepcopy(pending.get("steps"))
                if isinstance(pending.get("steps"), list)
                else []
            )
            approval_context = {
                "approval_id": approval_id,
                "decision": decision,
                "by": by,
                "subject": subject,
                "original_delivery": copy.deepcopy(original_delivery),
                "prior_steps": copy.deepcopy(prior_steps),
            }
            if pending.get("amount_cents") is not None:
                approval_context["amount_cents"] = pending.get("amount_cents")
            steps = list(prior_steps) + [
                {"approval_decision": decision, "approval_id": approval_id}
            ]
            payload_for_prompt = copy.deepcopy(
                pending.get("payload", original_delivery.get("payload"))
            )
            identity = canonical_delivery_identity(
                {
                    "payload": payload_for_prompt,
                    "approval_id": approval_id,
                    "decision": decision,
                },
                "approval",
            )
            mold = self._load_mold(
                state,
                pctx,
                version_override=policy_version,
                checkout_override=recorded_checkout,
            )
            if not _valid_mold(mold):
                return self._approval_fail(
                    state=state,
                    approval_id=approval_id,
                    decision=decision,
                    event_key_full=event_key_full,
                    summary="No saved mold is available for this product.",
                    error={"code": "missing_mold", "message": "no saved mold"},
                    transient=False,
                    delivery_key=delivery_key,
                )
            mold_content = mold["content"] if isinstance(mold, dict) else None
            if not isinstance(mold_content, dict) or not mold_content:
                return self._approval_fail(
                    state=state,
                    approval_id=approval_id,
                    decision=decision,
                    event_key_full=event_key_full,
                    summary="No saved mold is available for this product.",
                    error={"code": "missing_mold", "message": "no saved mold"},
                    transient=False,
                    delivery_key=delivery_key,
                )
            decision_context = self._decision_context(
                state=state,
                pctx=pctx,
                version_override=policy_version,
                checkout_override=recorded_checkout,
                module_override=recorded_module,
                mold_content=mold_content if isinstance(mold_content, dict) else None,
            )
            if decision_context.get("expected") and decision_context.get("error"):
                module_error = decision_context["error"] or {}
                return self._approval_fail(
                    state=state,
                    approval_id=approval_id,
                    decision=decision,
                    event_key_full=event_key_full,
                    summary=(
                        "Decision module is missing or invalid: "
                        f"{module_error.get('message') or module_error.get('code') or 'unknown error'}; "
                        "no unsafe action was taken."
                    ),
                    error={
                        "code": str(module_error.get("code") or "decision_module_invalid"),
                        "message": str(module_error.get("message") or "decision module invalid"),
                    },
                    transient=False,
                    delivery_key=delivery_key,
                )
            decision_module = (
                decision_context.get("decision")
                if decision_context.get("expected")
                else None
            )
            remaining = deadline - self._clock()
            if remaining <= 0:
                return self._approval_fail(
                    state=state,
                    approval_id=approval_id,
                    decision=decision,
                    event_key_full=event_key_full,
                    summary="The delivery budget was exhausted; no unsafe action was taken.",
                    error={"code": "budget", "message": "delivery budget exhausted"},
                    transient=True,
                    delivery_key=delivery_key,
                )
            tools = self._make_tools(mcp_url, app_token, remaining)
            try:
                tools_list = self._call_list_tools(tools, max(0.05, remaining))
                if not isinstance(tools_list, list):
                    tools_list = []
            except Exception as exc:
                error = _error_details(exc)
                transient = _is_transient_error(exc)
                if transient:
                    return self._approval_fail(
                        state=state,
                        approval_id=approval_id,
                        decision=decision,
                        event_key_full=event_key_full,
                        summary="World tools are temporarily unavailable; no unsafe action was taken.",
                        error=error,
                        transient=True,
                        delivery_key=delivery_key,
                    )
                return self._approval_fail(
                    state=state,
                    approval_id=approval_id,
                    decision=decision,
                    event_key_full=event_key_full,
                    summary="World tools could not be listed; no unsafe action was taken.",
                    error=error,
                    transient=False,
                    delivery_key=delivery_key,
                )
            effective_request_id = str(
                request_id or original_delivery.get("request_id") or ""
            ).strip()
            if decision_module is not None:
                outcome = self._run_decision_flow(
                    state=state,
                    pctx=pctx,
                    tools=tools,
                    tools_list=tools_list,
                    decision=decision_module,
                    mold_content=mold_content,
                    delivery=original_delivery,
                    steps=steps,
                    approval_context=approval_context,
                    identity=identity,
                    run_id=run_id,
                    order_id=origin_order_id,
                    request_id=effective_request_id,
                    payload=payload_for_prompt,
                    kind=original_delivery.get("kind"),
                    deadline=deadline,
                    delivery_key=delivery_key,
                    version=policy_version,
                    release=execution_release,
                    gateway=None,
                )
                policy_plan = None
                if isinstance(outcome, dict) and outcome.get("kind") == "model_loop":
                    policy_plan = outcome.pop("_policy_plan", None)
                    gate = self._ensure_ready_gateway(
                        state,
                        run_id=run_id,
                        order_id=origin_order_id,
                        deadline=deadline,
                    )
                    if not gate.get("ok"):
                        return self._approval_fail(
                            state=state,
                            approval_id=approval_id,
                            decision=decision,
                            event_key_full=event_key_full,
                            summary=str(gate.get("summary") or _GATEWAY_UNCONFIGURED_SUMMARY),
                            error=gate.get("error") if isinstance(gate.get("error"), dict) else {"code": "gateway", "message": "gateway unavailable"},
                            transient=bool(gate.get("retry")),
                            delivery_key=delivery_key,
                        )
                    gateway = gate.get("gateway")
                    approval_fact = self._approval_fact_from_context(approval_context)
                    policy = build_policy(
                        mold_content=mold_content,
                        plan=policy_plan,
                        delivery=original_delivery,
                        approval=approval_fact,
                        steps=steps,
                    )
                    outcome = self._run_agent_loop(
                        state=state,
                        tools=tools,
                        tools_list=tools_list,
                        gateway=gateway,
                        mold_content=mold_content,
                        delivery=original_delivery,
                        steps=steps,
                        approval_context=approval_context,
                        identity=identity,
                        run_id=run_id,
                        order_id=origin_order_id,
                        request_id=effective_request_id,
                        payload=payload_for_prompt,
                        deadline=deadline,
                        delivery_key=delivery_key,
                        policy=policy,
                        execution_version=policy_version,
                        execution_release=execution_release,
                    )
            else:
                gate = self._ensure_ready_gateway(
                    state,
                    run_id=run_id,
                    order_id=origin_order_id,
                    deadline=deadline,
                )
                if not gate.get("ok"):
                    return self._approval_fail(
                        state=state,
                        approval_id=approval_id,
                        decision=decision,
                        event_key_full=event_key_full,
                        summary=str(gate.get("summary") or _GATEWAY_UNCONFIGURED_SUMMARY),
                        error=gate.get("error") if isinstance(gate.get("error"), dict) else {"code": "gateway", "message": "gateway unavailable"},
                        transient=bool(gate.get("retry")),
                        delivery_key=delivery_key,
                    )
                gateway = gate.get("gateway")
                approval_fact = self._approval_fact_from_context(approval_context)
                policy = build_policy(
                    mold_content=mold_content,
                    plan=None,
                    delivery=original_delivery,
                    approval=approval_fact,
                    steps=steps,
                )
                outcome = self._run_agent_loop(
                    state=state,
                    tools=tools,
                    tools_list=tools_list,
                    gateway=gateway,
                    mold_content=mold_content,
                    delivery=original_delivery,
                    steps=steps,
                    approval_context=approval_context,
                    identity=identity,
                    run_id=run_id,
                    order_id=origin_order_id,
                    request_id=effective_request_id,
                    payload=payload_for_prompt,
                    deadline=deadline,
                    delivery_key=delivery_key,
                    policy=policy,
                    execution_version=policy_version,
                    execution_release=execution_release,
                )
            outcome_kind = outcome.get("kind") if isinstance(outcome, dict) else ""
            if outcome_kind in ("finish", "approval_pending"):
                result = _public_response(
                    outcome.get("response"),
                    default_status="handled" if outcome_kind == "finish" else "deferred",
                )
                try:
                    state.complete_approval(approval_id, decision, result)
                except Exception:
                    pass
                if event_key_full:
                    try:
                        state.complete_event(event_key_full, result, state="done")
                    except Exception:
                        pass
                try:
                    state.complete_retry_events_for_approval(approval_id, result)
                except Exception:
                    pass
                if self._valid_delivery_key(delivery_key):
                    try:
                        state.complete_effect(
                            delivery_key, status="done", response=result
                        )
                    except Exception:
                        pass
                return result
            if outcome_kind == "deferred":
                summary = _public_response(
                    outcome.get("response"),
                    default_status="deferred",
                    default_summary=_STEP_BUDGET_SUMMARY,
                ).get("summary") or _STEP_BUDGET_SUMMARY
                return self._approval_fail(
                    state=state,
                    approval_id=approval_id,
                    decision=decision,
                    event_key_full=event_key_full,
                    summary=summary,
                    error={"code": "step_budget", "message": summary},
                    transient=False,
                    delivery_key=delivery_key,
                )
            if outcome_kind == "retry":
                summary = str(
                    outcome.get("summary")
                    or "A dependency is temporarily unavailable; no unsafe action was taken."
                )
                error = (
                    outcome.get("error")
                    if isinstance(outcome.get("error"), dict)
                    else {"code": "transient", "message": summary}
                )
                return self._approval_fail(
                    state=state,
                    approval_id=approval_id,
                    decision=decision,
                    event_key_full=event_key_full,
                    summary=summary,
                    error=error,
                    transient=_outcome_retry_transient(outcome),
                    delivery_key=delivery_key,
                )
            if outcome_kind == "gateway_failed":
                summary = str(
                    outcome.get("summary")
                    or "Model gateway request failed; no unsafe action was taken."
                )
                error = (
                    outcome.get("error")
                    if isinstance(outcome.get("error"), dict)
                    else {"code": "gateway_error", "message": summary}
                )
                return self._approval_fail(
                    state=state,
                    approval_id=approval_id,
                    decision=decision,
                    event_key_full=event_key_full,
                    summary=summary,
                    error=error,
                    transient=False,
                    delivery_key=delivery_key,
                )
            return self._approval_fail(
                state=state,
                approval_id=approval_id,
                decision=decision,
                event_key_full=event_key_full,
                summary="Approval decision could not be completed safely; no unsafe action was taken.",
                error={"code": "error", "message": "unexpected outcome"},
                transient=False,
                delivery_key=delivery_key,
            )
        except Exception:
            summary = (
                _ACTIONS_RECORDED_SUMMARY
                if _steps_have_success(steps)
                else "Approval decision processing failed safely; no unsafe action was taken."
            )
            return self._approval_fail(
                state=state,
                approval_id=approval_id,
                decision=decision,
                event_key_full=event_key_full,
                summary=summary,
                error={"code": "error", "message": "approval loop failed"},
                transient=False,
                delivery_key=delivery_key,
            )

    def _approval_pending_outcome(
        self,
        *,
        state: AppState,
        approval_id: str,
        delivery: dict[str, Any],
        payload: Any,
        steps: list[dict[str, Any]],
        tool_name: str,
        prepared: dict[str, Any],
        request_id: str,
        order_id: str,
        run_id: str,
        delivery_key: str | None = None,
        policy_version: str | None = None,
        release: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        saved_row: Any = None
        request_data: dict[str, Any] = {
            "delivery": copy.deepcopy(delivery),
            "payload": copy.deepcopy(payload),
            "steps": copy.deepcopy(steps),
            "approval_id": approval_id,
            "tool": tool_name,
            "arguments": copy.deepcopy(prepared),
            "delivery_key": delivery_key,
        }
        if isinstance(extra, dict):
            request_data.update(copy.deepcopy(extra))
        resolved_version = policy_version or self._resolved_version(state, None)
        request_data["policy_version"] = resolved_version
        request_data["release_version"] = resolved_version
        release_info = dict(release) if isinstance(release, dict) else self._release_info_for(version=resolved_version)
        release_info.setdefault("version", resolved_version)
        request_data["release"] = release_info
        try:
            saved_row = state.save_approval_pending(
                approval_id,
                product_id=self.product_id,
                order_id=order_id,
                delivery_id=request_id,
                run_id=run_id,
                request_data=request_data,
            )
        except Exception:
            saved_row = None
        saved_ok = (
            isinstance(saved_row, dict)
            and str(saved_row.get("product_id") or "") == self.product_id
        )
        if not saved_ok:
            error = {
                "code": "approval_save_failed",
                "message": "approval request could not be recorded",
            }
            if self._valid_delivery_key(delivery_key):
                try:
                    state.fail_effect(delivery_key, status="retry", error=error)
                except Exception:
                    pass
            self._schedule_retry()
            return {
                "kind": "retry",
                "summary": _APPROVAL_RECORD_RETRY_SUMMARY,
                "error": error,
                "schedule": True,
            }
        response = {
            "status": "deferred",
            "summary": f"Approval {approval_id} requested; waiting for a decision.",
            "state": "approval_pending",
            "approval_id": approval_id,
        }
        return {
            "kind": "approval_pending",
            "response": response,
            "approval_id": approval_id,
        }

    def _decision_delivery_view(self, delivery: dict[str, Any]) -> dict[str, Any]:
        return {
            "request_id": delivery.get("request_id"),
            "kind": delivery.get("kind"),
            "virtual_now": delivery.get("virtual_now"),
            "payload": copy.deepcopy(delivery.get("payload")),
        }

    def _decision_facts(
        self,
        delivery: dict[str, Any],
        *,
        lookup_results: dict[str, Any] | None,
        lookup_steps: list[dict[str, Any]],
        approval: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "lookup_results": copy.deepcopy(lookup_results or {}),
            "lookup_steps": copy.deepcopy(lookup_steps),
            "approval": copy.deepcopy(approval),
            "virtual_now": delivery.get("virtual_now"),
        }

    def _approval_fact_from_context(
        self,
        approval_context: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if not isinstance(approval_context, dict):
            return None
        decision = str(
            approval_context.get("decision")
            or approval_context.get("status")
            or ""
        ).strip().lower()
        fact = {
            "approval_id": str(approval_context.get("approval_id") or "").strip(),
            "decision": decision,
            "status": decision,
            "by": str(approval_context.get("by") or "").strip(),
            "subject": approval_context.get("subject"),
            "product_id": self.product_id,
        }
        amount = approval_context.get("amount_cents")
        if amount is not None and not isinstance(amount, bool):
            try:
                fact["amount_cents"] = int(amount)
            except (TypeError, ValueError):
                pass
        return fact

    def _tool_schema_lookup(
        self, tools_list: list[Any], tool_name: str
    ) -> dict[str, Any] | None:
        for tool in tools_list:
            if isinstance(tool, dict) and tool.get("name") == tool_name:
                return tool
        return None

    def _execute_tool_step(
        self,
        *,
        state: AppState,
        tools: Any,
        tools_list: list[Any],
        policy: dict[str, Any],
        tool_name: str,
        arguments: dict[str, Any],
        identity: str,
        step_index: int,
        request_id: str,
        order_id: str,
        run_id: str,
        deadline: float,
        delivery_key: str | None,
        steps: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if state.is_run_stopped(run_id):
            return {
                "status": "blocked",
                "code": "run_stopped",
                "http_status": "deferred",
                "message": "Run is stopped; no model spending or actions were taken.",
            }
        tool_schema = self._tool_schema_lookup(tools_list, tool_name)
        if tool_schema is None:
            steps.append({"tool": tool_name, "error": "unknown_tool"})
            return {"status": "unknown_tool"}
        blocked = validate_tool_call(policy, tool_name, arguments)
        if blocked is not None:
            steps.append(
                {
                    "tool": tool_name,
                    "arguments": copy.deepcopy(arguments),
                    "error": blocked["message"],
                    "code": blocked["code"],
                }
            )
            http_status = "deferred" if blocked.get("code") == "approval_required" else "rejected"
            return {
                "status": "blocked",
                "code": blocked["code"],
                "http_status": http_status,
                "message": blocked["message"],
            }
        key = action_key(self.product_id, identity, step_index, tool_name, arguments)
        prepared = prepare_tool_arguments(tool_schema, arguments, key)
        stale_seconds = max(45.0, self.delivery_budget_seconds + 35.0)
        try:
            claim_status, action_row = state.claim_effect(
                key,
                product_id=self.product_id,
                run_id=run_id,
                order_id=order_id,
                delivery_id=request_id,
                operation="generic_action",
                request_data={
                    "tool": tool_name,
                    "arguments": prepared,
                    "delivery_request_id": request_id,
                    "identity": identity,
                    "owner_pid": os.getpid(),
                },
                stale_seconds=stale_seconds,
            )
        except Exception:
            return {
                "status": "retry",
                "summary": "Delivery state is unavailable; no unsafe action was taken.",
                "error": {"code": "unavailable", "message": "effect claim failed"},
                "schedule": False,
            }
        if claim_status == "done":
            response = action_row.get("response") if isinstance(action_row, dict) else None
            if isinstance(response, dict) and response.get("ok") is False:
                steps.append(
                    {
                        "tool": tool_name,
                        "arguments": prepared,
                        "error": str(response.get("error") or "tool_error"),
                        "code": str(response.get("code") or "error"),
                    }
                )
                return {
                    "status": "error",
                    "code": str(response.get("code") or "error"),
                    "message": str(response.get("error") or "tool_error"),
                    "prepared": prepared,
                }
            raw_result = (
                response.get("result")
                if isinstance(response, dict) and "result" in response
                else response
            )
            if isinstance(response, dict) and isinstance(response.get("arguments"), dict):
                prepared = response["arguments"]
            steps.append(
                {
                    "tool": tool_name,
                    "arguments": prepared,
                    "result": _trim_result(raw_result),
                }
            )
            return {
                "status": "done",
                "result": raw_result,
                "prepared": prepared,
                "approval_id": extract_approval_id(raw_result),
                "duplicate": True,
            }
        if claim_status == "busy":
            return {
                "status": "retry",
                "summary": "This action is already being processed; no duplicate action was taken.",
                "error": {"code": "busy", "message": "action effect is busy"},
                "schedule": True,
            }
        if claim_status != "claimed":
            return {
                "status": "retry",
                "summary": "Delivery state is unavailable; no unsafe action was taken.",
                "error": {"code": "unavailable", "message": "effect claim unavailable"},
                "schedule": False,
            }
        if state.is_run_stopped(run_id):
            error = {"code": "run_stopped", "message": "run is stopped"}
            try:
                state.fail_effect(key, status="retry", error=error)
            except Exception:
                pass
            return {
                "status": "blocked",
                "code": "run_stopped",
                "http_status": "deferred",
                "message": "Run is stopped; no model spending or actions were taken.",
            }
        remaining = deadline - self._clock()
        if remaining <= 0:
            error = {"code": "budget", "message": "delivery budget exhausted"}
            try:
                state.fail_effect(key, status="retry", error=error)
            except Exception:
                pass
            return {
                "status": "retry",
                "summary": "The delivery budget was exhausted before the required step; no unsafe action was taken.",
                "error": error,
                "schedule": True,
            }
        try:
            raw_result, prepared = self._call_action_tool(
                tools, tool_schema, tool_name, prepared, identity, step_index, deadline
            )
        except Exception as exc:
            error = _error_details(exc)
            if _is_transient_error(exc):
                try:
                    state.fail_effect(key, status="retry", error=error)
                except Exception:
                    pass
                return {
                    "status": "retry",
                    "summary": "A world tool is temporarily unavailable; no unsafe action was taken.",
                    "error": error,
                    "schedule": True,
                }
            try:
                state.complete_effect(
                    key,
                    status="done",
                    response={
                        "ok": False,
                        "error": error["message"],
                        "code": error["code"],
                    },
                )
            except Exception:
                pass
            steps.append(
                {
                    "tool": tool_name,
                    "arguments": prepared,
                    "error": error["message"],
                    "code": error["code"],
                }
            )
            return {
                "status": "error",
                "code": error["code"],
                "message": error["message"],
                "prepared": prepared,
            }
        try:
            state.complete_effect(
                key, status="done", response={"ok": True, "result": raw_result, "arguments": prepared}
            )
        except Exception:
            pass
        steps.append(
            {
                "tool": tool_name,
                "arguments": prepared,
                "result": _trim_result(raw_result),
            }
        )
        return {
            "status": "done",
            "result": raw_result,
            "prepared": prepared,
            "approval_id": extract_approval_id(raw_result),
            "duplicate": False,
        }

    def _run_decision_flow(
        self,
        *,
        state: AppState,
        pctx: Mapping[str, Any],
        tools: Any,
        tools_list: list[Any],
        decision: dict[str, Any],
        mold_content: dict[str, Any],
        delivery: dict[str, Any],
        steps: list[dict[str, Any]],
        approval_context: dict[str, Any] | None,
        identity: str,
        run_id: str,
        order_id: str,
        request_id: str,
        payload: Any,
        kind: str | None,
        deadline: float,
        delivery_key: str | None,
        version: str | None,
        release: dict[str, Any] | None,
        gateway: Any = None,
    ) -> dict[str, Any]:
        delivery_view = self._decision_delivery_view(delivery)
        approval_fact = self._approval_fact_from_context(approval_context)
        evaluate = decision.get("evaluate")
        lookup_results: dict[str, Any] = {}
        lookup_steps: list[dict[str, Any]] = []
        plan: dict[str, Any] | None = None
        for round_index in range(MAX_LOOKUP_ROUNDS):
            if state.is_run_stopped(run_id):
                return {
                    "kind": "finish",
                    "response": {
                        "status": "deferred",
                        "summary": "Run is stopped; no model spending or actions were taken.",
                    },
                }
            facts = self._decision_facts(
                delivery,
                lookup_results=lookup_results,
                lookup_steps=lookup_steps,
                approval=approval_fact,
            )
            try:
                plan = evaluate_decision(evaluate, delivery_view, facts)
            except DecisionModuleError as exc:
                return {
                    "kind": "finish",
                    "response": {
                        "status": "deferred",
                        "summary": (
                            "Decision module evaluation failed: "
                            f"{exc.message}; no unsafe action was taken."
                        ),
                    },
                }
            if not plan.get("lookup"):
                break
            if round_index >= MAX_LOOKUP_ROUNDS - 1:
                return {
                    "kind": "finish",
                    "response": {
                        "status": "deferred",
                        "summary": "Decision module exceeded lookup rounds; no unsafe action was taken.",
                    },
                }
            lookup_policy = build_policy(
                mold_content=mold_content,
                plan=plan,
                delivery=delivery_view,
                approval=approval_fact,
                lookup_results=lookup_results,
                steps=steps,
            )
            for lookup in plan["lookup"]:
                if state.is_run_stopped(run_id):
                    return {
                        "kind": "finish",
                        "response": {
                            "status": "deferred",
                            "summary": "Run is stopped; no model spending or actions were taken.",
                        },
                    }
                tool_name = lookup["tool"]
                arguments = lookup["arguments"]
                if not is_read_only_tool(tool_name):
                    return {
                        "kind": "finish",
                        "response": {
                            "status": "rejected",
                            "summary": (
                                f"Decision module lookup tool {tool_name} is mutating or an action tool; "
                                "lookup accepts read-only lookup tools only; no unsafe action was taken."
                            ),
                        },
                    }
                if self._tool_schema_lookup(tools_list, tool_name) is None:
                    return {
                        "kind": "finish",
                        "response": {
                            "status": "deferred",
                            "summary": f"Decision module lookup tool {tool_name} is unavailable; no unsafe action was taken.",
                        },
                    }
                blocked = validate_tool_call(lookup_policy, tool_name, arguments)
                if blocked is not None:
                    return {
                        "kind": "finish",
                        "response": {
                            "status": "rejected",
                            "summary": blocked["message"],
                        },
                    }
                remaining = deadline - self._clock()
                if remaining <= 0.05:
                    return {
                        "kind": "retry",
                        "summary": "The delivery budget was exhausted before a lookup; no unsafe action was taken.",
                        "error": {"code": "budget", "message": "delivery budget exhausted"},
                        "schedule": True,
                    }
                try:
                    raw_result = self._call_tool(
                        tools, tool_name, arguments, max(0.05, remaining - 0.5)
                    )
                except Exception as exc:
                    error = _error_details(exc)
                    if _is_transient_error(exc):
                        return {
                            "kind": "retry",
                            "summary": "A lookup tool is temporarily unavailable; no unsafe action was taken.",
                            "error": error,
                            "schedule": True,
                        }
                    lookup_results[tool_name] = {
                        "ok": False,
                        "error": error["code"],
                        "message": error["message"],
                    }
                    lookup_step = {
                        "tool": tool_name,
                        "arguments": copy.deepcopy(arguments),
                        "error": error["message"],
                        "code": error["code"],
                    }
                    lookup_steps.append(lookup_step)
                    steps.append(copy.deepcopy(lookup_step))
                    continue
                normalized_result = _normalize_lookup_result(raw_result)
                lookup_results[tool_name] = normalized_result
                lookup_step = {
                    "tool": tool_name,
                    "arguments": copy.deepcopy(arguments),
                    "result": copy.deepcopy(normalized_result),
                }
                lookup_steps.append(lookup_step)
                steps.append(copy.deepcopy(lookup_step))
        if plan is None:
            return {
                "kind": "finish",
                "response": {
                    "status": "deferred",
                    "summary": "Decision module returned no plan; no unsafe action was taken.",
                },
            }
        has_deterministic = bool(plan.get("has_actions") or plan.get("has_status"))
        if not has_deterministic:
            return {"kind": "model_loop", "_policy_plan": plan}
        policy = build_policy(
            mold_content=mold_content,
            plan=plan,
            delivery=delivery_view,
            approval=approval_fact,
            lookup_results=lookup_results,
            steps=steps,
        )
        summary = str(plan.get("summary") or "")
        actions = list(plan.get("actions") or [])
        approval = policy.get("approval")
        approval_decision = ""
        if isinstance(approval, dict):
            approval_decision = str(
                approval.get("decision") or approval.get("status") or ""
            ).strip().lower()
        if approval_decision.startswith("reject") or approval_decision in {
            "denied",
            "deny",
            "declined",
        }:
            result_status = (
                plan.get("status")
                if plan.get("status") in _ALLOWED_STATUSES
                else "rejected"
            )
            text = summary or "Approval rejected; no action was taken."
            return {
                "kind": "finish",
                "response": {"status": result_status, "summary": text},
            }
        requires_approval = bool(policy.get("requires_approval"))
        approved_context = approval_decision.startswith("approv")
        defer_approval = bool(requires_approval and not approved_context)
        preview_actions = [
            {
                "tool": action["tool"],
                "arguments": _resolve_action_arguments(action["arguments"], steps),
            }
            for action in actions
        ]
        plan_block = validate_action_plan(
            policy,
            preview_actions,
            defer_approval=defer_approval,
        )
        if plan_block is not None:
            http_status = "deferred" if plan_block.get("code") == "approval_required" else "rejected"
            return {
                "kind": "finish",
                "response": {
                    "status": http_status,
                    "summary": plan_block["message"],
                },
            }
        if requires_approval and not approved_context:
            approval_actions = [
                action for action in actions if is_approval_request_tool(action["tool"])
            ]
            if not approval_actions:
                approval_tool = ""
                approval_schema_tool = None
                for tool_entry in tools_list:
                    if not isinstance(tool_entry, dict):
                        continue
                    candidate_name = str(tool_entry.get("name") or "").strip()
                    if (
                        candidate_name
                        and not is_read_only_tool(candidate_name)
                        and is_approval_request_tool(candidate_name)
                    ):
                        approval_tool = candidate_name
                        approval_schema_tool = tool_entry
                        break
                if approval_schema_tool is not None:
                    mold_facts = extract_mold_policy(mold_content)
                    approval_channel = str(mold_facts.get("approval_channel") or "").strip()
                    if not approval_channel:
                        action_tools = {
                            str(action.get("tool") or "")
                            for action in actions
                            if isinstance(action, dict)
                        }
                        intent_policy = (
                            policy.get("action_intent")
                            if isinstance(policy.get("action_intent"), dict)
                            else {}
                        )
                        for rule_action in intent_policy.get("rule_actions") or []:
                            if not isinstance(rule_action, dict):
                                continue
                            if not (
                                rule_action.get("requires_approval")
                                or rule_action.get("approval_limit_cents") is not None
                            ):
                                continue
                            channel = str(rule_action.get("approval_channel") or "").strip()
                            if not channel:
                                continue
                            if action_tools and not (
                                set(rule_action.get("tools") or []) & action_tools
                            ):
                                continue
                            approval_channel = channel
                            break
                    approval_channel = approval_channel or "#approvals"
                    reason_text = (
                        plan.get("approval_reason")
                        or summary
                        or "Approval requested for delivery."
                    )
                    amount_value = int(plan.get("amount_cents") or 0)
                    schema_obj = (
                        approval_schema_tool.get("inputSchema")
                        if isinstance(approval_schema_tool.get("inputSchema"), dict)
                        else approval_schema_tool.get("input_schema")
                        if isinstance(approval_schema_tool.get("input_schema"), dict)
                        else {}
                    )
                    props = (
                        schema_obj.get("properties")
                        if isinstance(schema_obj, dict) and isinstance(schema_obj.get("properties"), dict)
                        else {}
                    )
                    required = (
                        schema_obj.get("required")
                        if isinstance(schema_obj, dict) and isinstance(schema_obj.get("required"), list)
                        else list(props.keys())
                    )
                    trusted_map = policy.get("trusted_ids") or {}
                    subject_value = ""

                    def _trusted_values(key_name: str) -> list[str]:
                        values = (
                            trusted_map.get(key_name)
                            if isinstance(trusted_map, dict)
                            else None
                        )
                        if not values:
                            return []
                        return sorted(
                            {
                                str(item).strip()
                                for item in values
                                if str(item).strip()
                            }
                        )

                    for action in preview_actions:
                        action_args = (
                            action.get("arguments")
                            if isinstance(action.get("arguments"), dict)
                            else {}
                        )
                        for arg_key, arg_value in action_args.items():
                            arg_key_text = str(arg_key)
                            if not is_identifier_key(arg_key_text):
                                continue
                            if isinstance(arg_value, bool) or arg_value is None or isinstance(
                                arg_value, (dict, list)
                            ):
                                continue
                            text = str(arg_value).strip()
                            if text and "{{" not in text:
                                subject_value = text
                                break
                        if subject_value:
                            break
                    if not subject_value:
                        for prop_name in props:
                            prop_lower = str(prop_name).lower()
                            if not is_identifier_key(prop_lower):
                                continue
                            values = _trusted_values(str(prop_name))
                            if values:
                                subject_value = values[0]
                                break
                    if not subject_value and isinstance(trusted_map, dict):
                        for key_name in trusted_map:
                            if str(key_name).lower() in {
                                "request_id",
                                "delivery_id",
                                "event_id",
                                "approval_id",
                            }:
                                continue
                            if not is_identifier_key(str(key_name)):
                                continue
                            values = _trusted_values(str(key_name))
                            if values:
                                subject_value = values[0]
                                break
                    if not subject_value:
                        values = _trusted_values("request_id")
                        subject_value = values[0] if values else ""
                    if not subject_value:
                        subject_value = str(
                            (delivery.get("payload") or {}).get("request_id")
                            if isinstance(delivery.get("payload"), dict)
                            else ""
                        ) or str(delivery.get("request_id") or "")
                    generated_args: dict[str, Any] = {}
                    if props:
                        for prop_name in props:
                            key = str(prop_name)
                            lowered = key.lower()
                            prop_schema = props.get(prop_name) if isinstance(props.get(prop_name), dict) else {}
                            if lowered == "channel":
                                generated_args[key] = approval_channel
                            elif is_identifier_key(lowered):
                                generated_args[key] = subject_value
                            elif lowered in {"amount", "amount_cents"}:
                                generated_args[key] = amount_value
                            elif lowered in {"reason", "summary", "text", "message", "body"}:
                                generated_args[key] = reason_text
                            elif lowered in {"idempotency_key", "idempotencykey"}:
                                continue
                            elif key in required:
                                prop_type = prop_schema.get("type")
                                if prop_type == "integer" or prop_type == "number":
                                    generated_args[key] = 0
                                elif prop_type == "boolean":
                                    generated_args[key] = False
                                elif isinstance(prop_schema.get("enum"), list) and prop_schema["enum"]:
                                    generated_args[key] = prop_schema["enum"][0]
                                else:
                                    generated_args[key] = reason_text
                    else:
                        generated_args = {
                            "channel": approval_channel,
                            "summary": reason_text,
                            "amount_cents": amount_value,
                        }
                    approval_actions = [
                        {"tool": approval_tool, "arguments": generated_args}
                    ]
            if not approval_actions:
                return {
                    "kind": "finish",
                    "response": {
                        "status": "deferred",
                        "summary": "Approval is required before this action and no approval tool is available; no action was taken.",
                    },
                }
            step_index = 0
            for action in approval_actions:
                step_result = self._execute_tool_step(
                    state=state,
                    tools=tools,
                    tools_list=tools_list,
                    policy=policy,
                    tool_name=action["tool"],
                    arguments=action["arguments"],
                    identity=identity,
                    step_index=step_index,
                    request_id=request_id,
                    order_id=order_id,
                    run_id=run_id,
                    deadline=deadline,
                    delivery_key=delivery_key,
                    steps=steps,
                )
                step_index += 1
                status_value = step_result.get("status")
                if status_value == "blocked":
                    return {
                        "kind": "finish",
                        "response": {
                            "status": step_result.get("http_status", "rejected"),
                            "summary": step_result.get("message", "Action blocked; no action was taken."),
                        },
                    }
                if status_value == "retry":
                    return {
                        "kind": "retry",
                        "summary": step_result.get("summary", "A dependency is temporarily unavailable; no unsafe action was taken."),
                        "error": step_result.get("error") or {"code": "transient", "message": "retry"},
                        "schedule": bool(step_result.get("schedule", True)),
                    }
                if status_value != "done":
                    return {
                        "kind": "finish",
                        "response": {
                            "status": "deferred",
                            "summary": "Approval request could not be completed safely; no action was taken.",
                        },
                    }
                approval_id = str(step_result.get("approval_id") or "").strip()
                if approval_id:
                    return self._approval_pending_outcome(
                        state=state,
                        approval_id=approval_id,
                        delivery=delivery,
                        payload=payload,
                        steps=steps,
                        tool_name=action["tool"],
                        prepared=step_result.get("prepared") or action["arguments"],
                        request_id=request_id,
                        order_id=order_id,
                        run_id=run_id,
                        delivery_key=delivery_key,
                        policy_version=version,
                        release=release,
                        extra={
                            "requires_approval": True,
                            "approval_reason": plan.get("approval_reason") or summary,
                            "amount_cents": plan.get("amount_cents"),
                        },
                    )
            return {
                "kind": "finish",
                "response": {
                    "status": "deferred",
                    "summary": "Approval request did not return an approval identifier; no action was taken.",
                },
            }
        executable_actions = actions
        if approved_context:
            executable_actions = [
                action for action in actions if not is_approval_request_tool(action["tool"])
            ]
        successful_tools: set[str] = {
            str(step.get("tool"))
            for step in steps
            if isinstance(step, dict)
            and step.get("tool")
            and "result" in step
            and "error" not in step
        }
        executed_names: list[str] = []
        step_index = 0
        for action in executable_actions:
            tool_name = action["tool"]
            fresh_ids, fresh_values = trusted_identifiers(
                delivery_view, lookup_results=lookup_results, steps=steps
            )
            step_policy = dict(policy)
            step_policy["trusted_ids"] = fresh_ids
            step_policy["all_trusted_values"] = fresh_values
            resolved_arguments = _resolve_action_arguments(action["arguments"], steps)
            step_result = self._execute_tool_step(
                state=state,
                tools=tools,
                tools_list=tools_list,
                policy=step_policy,
                tool_name=tool_name,
                arguments=resolved_arguments,
                identity=identity,
                step_index=step_index,
                request_id=request_id,
                order_id=order_id,
                run_id=run_id,
                deadline=deadline,
                delivery_key=delivery_key,
                steps=steps,
            )
            step_index += 1
            status_value = step_result.get("status")
            if status_value == "done":
                successful_tools.add(tool_name)
                executed_names.append(tool_name)
                continue
            if status_value == "blocked":
                return {
                    "kind": "finish",
                    "response": {
                        "status": step_result.get("http_status", "rejected"),
                        "summary": step_result.get("message", "Action blocked; no action was taken."),
                    },
                }
            if status_value == "retry":
                return {
                    "kind": "retry",
                    "summary": step_result.get("summary", "A dependency is temporarily unavailable; no unsafe action was taken."),
                    "error": step_result.get("error") or {"code": "transient", "message": "retry"},
                    "schedule": bool(step_result.get("schedule", True)),
                }
            if status_value == "error":
                return {
                    "kind": "finish",
                    "response": {
                        "status": "deferred",
                        "summary": (
                            f"Tool {tool_name} failed: {step_result.get('message') or 'error'}; "
                            "recorded actions will not be repeated automatically."
                        ),
                    },
                }
            if status_value == "unknown_tool":
                return {
                    "kind": "finish",
                    "response": {
                        "status": "deferred",
                        "summary": f"Action tool {tool_name} is unavailable; no unsafe action was taken.",
                    },
                }
        missing_required = [
            tool for tool in policy.get("required_tools") or [] if tool not in successful_tools
        ]
        if missing_required:
            return {
                "kind": "finish",
                "response": {
                    "status": "deferred",
                    "summary": (
                        "Required tool(s) were not executed: "
                        + ", ".join(missing_required)
                        + "; no safe completion was claimed."
                    ),
                },
            }
        result_status = plan.get("status")
        if result_status not in _ALLOWED_STATUSES:
            result_status = "handled"
        if not summary:
            if result_status == "rejected":
                summary = "Delivery rejected; no unsafe action was taken."
            elif result_status == "deferred":
                summary = "Delivery deferred; no unsafe action was taken."
            elif executed_names:
                summary = "Delivery handled."
            else:
                summary = "No action was required."
        return {
            "kind": "finish",
            "response": {"status": result_status, "summary": summary},
        }

    def _result_cost(self, result: Any) -> tuple[float | None, str]:
        raw_cost = _field(result, "cost_usd", None)
        if raw_cost is None:
            return None, str(_field(result, "pricing_status", None) or "unknown")
        cost = _as_float(raw_cost, -1.0)
        if cost < 0.0:
            return None, str(_field(result, "pricing_status", None) or "unknown")
        status = _field(result, "pricing_status", None)
        if not isinstance(status, str) or not status.strip():
            status = "explicit"
        return cost, status

    def _run_agent_loop(
        self,
        *,
        state: AppState,
        tools: Any,
        tools_list: list[Any],
        gateway: Any,
        mold_content: dict[str, Any],
        delivery: dict[str, Any],
        steps: list[dict[str, Any]],
        approval_context: dict[str, Any] | None,
        identity: str,
        run_id: str,
        order_id: str,
        request_id: str,
        payload: Any,
        deadline: float,
        delivery_key: str | None = None,
        policy: dict[str, Any] | None = None,
        execution_version: str | None = None,
        execution_release: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        turns = 0
        tool_actions = 0
        tool_index = 0
        tool_succeeded = False
        if policy is None:
            approval_fact = self._approval_fact_from_context(approval_context)
            policy = build_policy(
                mold_content=mold_content,
                plan=None,
                delivery=delivery,
                approval=approval_fact,
                steps=steps,
            )
        auto_records = bool(getattr(gateway, "records_model_calls", False))
        resolved_version = execution_version or self._resolved_version(state, None)
        if execution_release is None:
            execution_release = self._release_info_for(version=resolved_version)
        else:
            execution_release = dict(execution_release)
            execution_release.setdefault("version", resolved_version)

        def failure_summary(default: str) -> str:
            if not tool_succeeded:
                return default
            reason = default.replace("no unsafe action was taken.", "").strip()
            reason = reason.rstrip(";. ")
            if reason:
                return f"{reason}; {_ACTIONS_RECORDED_SUMMARY}"
            return _ACTIONS_RECORDED_SUMMARY

        while turns < _MAX_MODEL_TURNS:
            if state.is_run_stopped(run_id):
                return {
                    "kind": "finish",
                    "response": {
                        "status": "deferred",
                        "summary": "Run is stopped; no model spending or actions were taken.",
                    },
                }
            remaining = deadline - self._clock()
            if remaining <= 0.2:
                return {
                    "kind": "retry",
                    "summary": failure_summary(
                        "The delivery budget was exhausted; no unsafe action was taken."
                    ),
                    "error": {"code": "budget", "message": "delivery budget exhausted"},
                    "schedule": True,
                }
            turns += 1
            try:
                messages = build_messages(
                    mold=mold_content,
                    tools=tools_list,
                    delivery=delivery,
                    steps=steps,
                    approval_context=approval_context,
                    max_steps=_MAX_TOOL_CALLS,
                )
            except Exception:
                return {
                    "kind": "retry",
                    "summary": failure_summary(
                        "Delivery prompt could not be prepared; no unsafe action was taken."
                    ),
                    "error": {"code": "prompt_error", "message": "prompt build failed"},
                    "schedule": False,
                }
            remaining = deadline - self._clock()
            if remaining <= 0.2:
                return {
                    "kind": "retry",
                    "summary": failure_summary(
                        "The delivery budget was exhausted; no unsafe action was taken."
                    ),
                    "error": {"code": "budget", "message": "delivery budget exhausted"},
                    "schedule": True,
                }
            timeout_seconds = max(0.05, min(remaining - 0.2, 20.0))
            reservation_id: str | None = None
            if not auto_records and run_id:
                bound_fn = getattr(gateway, "call_cost_bound", None)
                try:
                    if callable(bound_fn):
                        reserved_amount = float(bound_fn(messages, 1200))
                    else:
                        reserved_amount = float(
                            os.environ.get("SIMHOURS_MODEL_CALL_MAX_USD", "0.05")
                        )
                except Exception:
                    reserved_amount = 0.05
                reserved_amount = max(0.0, reserved_amount)
                reservation = state.reserve_model_budget(
                    run_id=run_id,
                    amount_usd=reserved_amount,
                    product_id=self.product_id,
                    order_id=order_id,
                    stage="deliver",
                    request_id=request_id,
                )
                if not reservation.get("ok"):
                    reason = str(reservation.get("reason") or "budget_exhausted")
                    if reason == "run_stopped":
                        return {
                            "kind": "finish",
                            "response": {
                                "status": "deferred",
                                "summary": "Run is stopped; no model spending or actions were taken.",
                            },
                        }
                    return {
                        "kind": "gateway_failed",
                        "summary": "Model run budget exhausted; no unsafe action was taken.",
                        "error": {"code": "budget_exhausted", "message": "model run budget exhausted"},
                    }
                reservation_id = reservation.get("reservation_id")
            started = self._clock()
            try:
                result = _gateway_complete(
                    gateway,
                    messages,
                    timeout_seconds,
                    request_id=request_id,
                    stage="deliver",
                )
            except Exception as exc:
                latency_ms = max(0, int(round((self._clock() - started) * 1000.0)))
                if not auto_records:
                    state.record_model_call(
                        run_id=run_id,
                        product_id=self.product_id,
                        order_id=order_id,
                        stage="deliver",
                        request_id=request_id,
                        model=getattr(gateway, "model", None),
                        provider=getattr(gateway, "provider", None),
                        input_tokens=0,
                        output_tokens=0,
                        cost_usd=0.0,
                        pricing_status="not_billed",
                        latency_ms=latency_ms,
                        outcome="failed",
                        reservation_id=reservation_id,
                    )
                transient = _is_transient_error(exc) or bool(
                    isinstance(exc, GatewayError) and getattr(exc, "transient", False)
                )
                raw_code = getattr(exc, "code", None)
                error = _error_details(exc)
                if raw_code == "run_stopped":
                    return {
                        "kind": "finish",
                        "response": {
                            "status": "deferred",
                            "summary": "Run is stopped; no model spending or actions were taken.",
                        },
                    }
                if raw_code == "budget_exhausted":
                    return {
                        "kind": "gateway_failed",
                        "summary": "Model run budget exhausted; no unsafe action was taken.",
                        "error": {
                            "code": "budget_exhausted",
                            "message": "model run budget exhausted",
                        },
                    }
                if not isinstance(raw_code, str) or not raw_code:
                    error["code"] = "gateway_transient" if transient else "gateway_error"
                if transient:
                    return {
                        "kind": "retry",
                        "summary": failure_summary(
                            "Model gateway is temporarily unavailable; no unsafe action was taken."
                        ),
                        "error": error,
                        "schedule": True,
                    }
                return {
                    "kind": "gateway_failed",
                    "summary": failure_summary(
                        "Model gateway request failed; no unsafe action was taken."
                    ),
                    "error": error,
                }
            latency_ms = max(0, int(round((self._clock() - started) * 1000.0)))
            raw_text = _field(result, "text", "")
            text = raw_text if isinstance(raw_text, str) else ("" if raw_text is None else str(raw_text))
            cost_value, pricing_status = self._result_cost(result)
            if not auto_records:
                state.record_model_call(
                    run_id=run_id,
                    product_id=self.product_id,
                    order_id=order_id,
                    stage="deliver",
                    request_id=request_id,
                    model=_field(result, "model", None),
                    provider=_field(result, "provider", None) or getattr(gateway, "provider", None),
                    input_tokens=_as_int(_field(result, "input_tokens", 0)),
                    output_tokens=_as_int(_field(result, "output_tokens", 0)),
                    cost_usd=cost_value,
                    pricing_status=pricing_status,
                    latency_ms=latency_ms,
                    outcome="succeeded",
                    reservation_id=reservation_id,
                )
            try:
                action = parse_action(text)
            except (ValueError, TypeError):
                steps.append({"type": "error", "error": "invalid_action_json"})
                continue
            action_type = action.get("action")
            if action_type == "finish":
                status = str(action.get("status") or "handled").strip().lower()
                if status not in _ALLOWED_STATUSES:
                    status = "handled"
                raw_summary = action.get("summary")
                summary = "" if raw_summary is None else str(raw_summary)
                required_tools = policy.get("required_tools") or []
                if required_tools and status == "handled":
                    successful_tools = {
                        str(step.get("tool"))
                        for step in steps
                        if isinstance(step, dict)
                        and step.get("tool")
                        and "result" in step
                        and "error" not in step
                    }
                    missing_required = [
                        tool for tool in required_tools if tool not in successful_tools
                    ]
                    if missing_required:
                        return {
                            "kind": "finish",
                            "response": {
                                "status": "deferred",
                                "summary": (
                                    "Required tool(s) were not executed: "
                                    + ", ".join(missing_required)
                                    + "; no safe completion was claimed."
                                ),
                            },
                        }
                return {
                    "kind": "finish",
                    "response": {"status": status, "summary": summary},
                }
            if action_type != "call_tool":
                steps.append({"type": "error", "error": "invalid_action_json"})
                continue
            tool_name = str(action.get("tool") or "").strip()
            arguments = action.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}
            step_index = tool_index
            tool_index += 1
            tool_actions += 1
            if tool_actions > _MAX_TOOL_CALLS:
                return {
                    "kind": "deferred",
                    "response": {
                        "status": "deferred",
                        "summary": failure_summary(_STEP_BUDGET_SUMMARY),
                    },
                }
            fresh_ids, fresh_values = trusted_identifiers(delivery, steps=steps)
            step_policy = dict(policy)
            step_policy["trusted_ids"] = fresh_ids
            step_policy["all_trusted_values"] = fresh_values
            fresh_lookup_tools = set(policy.get("lookup_tools_done") or set())
            for step_entry in steps:
                if (
                    isinstance(step_entry, dict)
                    and step_entry.get("tool")
                    and "result" in step_entry
                    and "error" not in step_entry
                ):
                    fresh_lookup_tools.add(str(step_entry.get("tool")))
            step_policy["lookup_tools_done"] = fresh_lookup_tools
            step_result = self._execute_tool_step(
                state=state,
                tools=tools,
                tools_list=tools_list,
                policy=step_policy,
                tool_name=tool_name,
                arguments=arguments,
                identity=identity,
                step_index=step_index,
                request_id=request_id,
                order_id=order_id,
                run_id=run_id,
                deadline=deadline,
                delivery_key=delivery_key,
                steps=steps,
            )
            status_value = step_result.get("status")
            if status_value == "unknown_tool":
                continue
            if status_value == "blocked":
                return {
                    "kind": "finish",
                    "response": {
                        "status": step_result.get("http_status", "rejected"),
                        "summary": step_result.get("message", "Action blocked; no action was taken."),
                    },
                }
            if status_value == "retry":
                return {
                    "kind": "retry",
                    "summary": failure_summary(
                        step_result.get("summary")
                        or "A dependency is temporarily unavailable; no unsafe action was taken."
                    ),
                    "error": step_result.get("error") or {"code": "transient", "message": "retry"},
                    "schedule": bool(step_result.get("schedule", True)),
                }
            if status_value == "error":
                continue
            if status_value != "done":
                continue
            tool_succeeded = True
            approval_id = str(step_result.get("approval_id") or "").strip()
            if approval_id:
                return self._approval_pending_outcome(
                    state=state,
                    approval_id=approval_id,
                    delivery=delivery,
                    payload=payload,
                    steps=steps,
                    tool_name=tool_name,
                    prepared=step_result.get("prepared") or {},
                    request_id=request_id,
                    order_id=order_id,
                    run_id=run_id,
                    delivery_key=delivery_key,
                    policy_version=resolved_version,
                    release=execution_release,
                )
        return {
            "kind": "deferred",
            "response": {
                "status": "deferred",
                "summary": failure_summary(_STEP_BUDGET_SUMMARY),
            },
        }

    def _schedule_retry(self) -> None:
        if not self.enable_background_retry:
            return
        self.start_background_reconciler()
        self._wake_event.set()

    def start_background_reconciler(self) -> None:
        if not self.enable_background_retry:
            return
        with self._bg_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            thread = threading.Thread(
                target=self._background_loop,
                daemon=True,
                name=f"generic-reconciler-{self.product_id}",
            )
            self._thread = thread
            thread.start()

    def stop_background_reconciler(self) -> None:
        with self._bg_lock:
            thread = self._thread
            self._stop_event.set()
            self._wake_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._bg_lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    def _background_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                self.reconcile_once()
            except Exception:
                pass
            if self._stop_event.is_set():
                break
            self._wake_event.wait(self.reconcile_interval_seconds)

    def _resume_approval(
        self,
        *,
        state: AppState,
        approval_id: str,
        decision: str,
        budget_seconds: float,
    ) -> bool:
        try:
            pctx = state.get_product_context(self.product_id, self.order_id, self.run_id)
            if not isinstance(pctx, dict):
                return False
            world = pctx.get("world") if isinstance(pctx.get("world"), dict) else {}
            mcp_url = world.get("mcp_url") if isinstance(world.get("mcp_url"), str) else ""
            app_token = (
                world.get("app_token") if isinstance(world.get("app_token"), str) else ""
            )
            if not mcp_url or not app_token:
                return False
            approval = state.get_approval(approval_id)
            if not isinstance(approval, dict) or approval.get("product_id") != self.product_id:
                return False
            run_id = str(pctx.get("run_id") or self.run_id or "")
            if run_id and state.is_run_stopped(run_id):
                return False
            pending = approval.get("request") if isinstance(approval.get("request"), dict) else {}
            meta = (
                pending.get("decision_meta")
                if isinstance(pending.get("decision_meta"), dict)
                else {}
            )
            by = str(meta.get("by") or pending.get("decision_by") or "").strip()
            subject = str(meta.get("subject") or "").strip()
            event_meta: dict[str, Any] = {"decision": decision}
            if meta.get("event_id"):
                event_meta["event_id"] = meta.get("event_id")
            if by:
                event_meta["by"] = by
            if subject:
                event_meta["subject"] = subject
            claim_status, approval_row = state.claim_approval_decision(
                approval_id,
                decision,
                product_id=self.product_id,
                event_meta=event_meta,
                stale_seconds=max(60.0, self.delivery_budget_seconds + 35.0),
            )
            if claim_status != "claimed" or not isinstance(approval_row, dict):
                return False
            row_pending = (
                approval_row.get("request")
                if isinstance(approval_row.get("request"), dict)
                else pending
            )
            original_delivery = (
                row_pending.get("delivery")
                if isinstance(row_pending.get("delivery"), dict)
                else row_pending.get("request")
                if isinstance(row_pending.get("request"), dict)
                else {}
            )
            request_id = str(
                approval_row.get("delivery_id")
                or original_delivery.get("request_id")
                or ""
            ).strip()
            self._process_claimed_approval(
                state=state,
                pctx=pctx,
                approval_id=approval_id,
                decision=decision,
                approval_row=approval_row,
                event_key_full=None,
                request_id=request_id,
                by=by,
                subject=subject,
                event_type="approval.decided",
                budget_seconds=budget_seconds,
            )
            return True
        except Exception:
            return False

    def _retry_event_request(
        self, state: AppState, row: dict[str, Any]
    ) -> dict[str, Any] | None:
        payload = row.get("result") if isinstance(row, dict) else None
        if not isinstance(payload, dict):
            return None
        inner = (
            payload.get("result")
            if isinstance(payload.get("result"), dict)
            else payload
        )
        if not isinstance(inner, dict):
            return None
        request = inner.get("request")
        if isinstance(request, dict) and request:
            return copy.deepcopy(request)
        approval_id = str(
            inner.get("approval_id") or payload.get("approval_id") or ""
        ).strip()
        raw_decision = (
            inner.get("decision")
            if inner.get("decision") is not None
            else payload.get("decision")
        )
        decision = (
            str(raw_decision).strip().lower()
            if isinstance(raw_decision, str)
            else ""
        )
        if decision not in ("approved", "rejected"):
            decision = ""
        if not approval_id or not decision:
            return None
        event_full_id = str(row.get("event_id") or "")
        raw_event_key = event_full_id
        prefix = f"generic:approval_event:{self.product_id}:"
        if event_full_id.startswith(prefix):
            raw_event_key = event_full_id[len(prefix):]
        try:
            approval = state.get_approval(approval_id)
        except Exception:
            approval = None
        if not isinstance(approval, dict) or approval.get("product_id") != self.product_id:
            approval = None
        pending = (
            approval.get("request")
            if isinstance(approval, dict) and isinstance(approval.get("request"), dict)
            else {}
        )
        original_delivery = (
            pending.get("delivery")
            if isinstance(pending.get("delivery"), dict)
            else pending.get("request")
            if isinstance(pending.get("request"), dict)
            else {}
        )
        event_payload: dict[str, Any] = {}
        if isinstance(pending.get("payload"), dict):
            event_payload = copy.deepcopy(pending["payload"])
        elif isinstance(original_delivery.get("payload"), dict):
            event_payload = copy.deepcopy(original_delivery["payload"])
        event_payload["approval_id"] = approval_id
        event_payload["decision"] = decision
        if raw_event_key:
            event_payload["event_id"] = raw_event_key
        meta = (
            pending.get("decision_meta")
            if isinstance(pending.get("decision_meta"), dict)
            else {}
        )
        by = str(
            inner.get("by")
            or meta.get("by")
            or pending.get("decision_by")
            or ""
        ).strip()
        if by and "by" not in event_payload:
            event_payload["by"] = by
        subject = str(inner.get("subject") or meta.get("subject") or "").strip()
        if subject and "subject" not in event_payload:
            event_payload["subject"] = subject
        event_request_id = raw_event_key or f"reconcile-approval-{approval_id}"
        return {
            "product_id": self.product_id,
            "request_id": event_request_id,
            "kind": "approval.decided",
            "payload": event_payload,
        }

    def reconcile_once(self, *, max_items: int | None = None) -> int:
        try:
            state = self._open_state()
            if state is None:
                return 0
            limit = 20 if max_items is None else max(1, _as_int(max_items, 20))
            budget = max(
                0.05, min(self.delivery_budget_seconds, self.reconcile_budget_seconds)
            )
            deadline = self._clock() + max(0.05, self.reconcile_budget_seconds)
            processed = 0

            def _expired() -> bool:
                return self._clock() >= deadline

            def _should_stop() -> bool:
                return (
                    self._stop_event.is_set()
                    or processed >= limit
                    or _expired()
                )

            def _remaining_budget() -> float:
                remaining = deadline - self._clock()
                return max(0.05, min(budget, remaining))

            effects = state.list_reconcilable_effects(
                operation="generic_delivery",
                product_id=self.product_id,
                limit=limit,
                include_approval_pending=False,
            )
            for row in effects:
                if _should_stop():
                    break
                if not isinstance(row, dict):
                    continue
                req_data = row.get("request")
                original: Any = None
                if isinstance(req_data, dict):
                    candidate = req_data.get("request")
                    original = candidate if isinstance(candidate, dict) else req_data
                if not isinstance(original, dict) or not original:
                    continue
                try:
                    self._handle_delivery_impl(
                        original, budget_seconds=_remaining_budget()
                    )
                except Exception:
                    pass
                processed += 1

            if not _should_stop():
                remaining_limit = limit - processed
                retry_events = state.list_retry_events(
                    product_id=self.product_id, limit=remaining_limit
                )
                for row in retry_events:
                    if _should_stop():
                        break
                    if not isinstance(row, dict):
                        continue
                    replay_request = self._retry_event_request(state, row)
                    if not isinstance(replay_request, dict) or not replay_request:
                        continue
                    try:
                        self.handle_delivery(replay_request)
                    except Exception:
                        pass
                    processed += 1

            if not _should_stop():
                remaining_limit = limit - processed
                approvals = state.list_reconcilable_approvals(
                    product_id=self.product_id, limit=remaining_limit
                )
                for row in approvals:
                    if _should_stop():
                        break
                    if not isinstance(row, dict):
                        continue
                    approval_id = str(row.get("approval_id") or "").strip()
                    if not approval_id:
                        continue
                    status = str(row.get("status") or "")
                    req = row.get("request") if isinstance(row.get("request"), dict) else {}
                    decision = _decision_from_status(status, req)
                    if decision not in ("approved", "rejected"):
                        continue
                    handled = False
                    try:
                        handled = bool(
                            self._resume_approval(
                                state=state,
                                approval_id=approval_id,
                                decision=decision,
                                budget_seconds=_remaining_budget(),
                            )
                        )
                    except Exception:
                        handled = False
                    if handled:
                        processed += 1
            return processed
        except Exception:
            return 0


def handle_inbound_webhook_generic(
    product_id: str,
    raw_body: bytes,
    headers: Mapping[str, str],
    db_path: str | None = None,
) -> tuple[int, dict[str, Any]]:
    try:
        if isinstance(raw_body, str):
            body_bytes = raw_body.encode("utf-8")
        elif isinstance(raw_body, (bytes, bytearray)):
            body_bytes = bytes(raw_body)
        else:
            body_bytes = bytes(raw_body)
    except Exception:
        body_bytes = b""
    header_map = _lower_headers(headers)
    webhook_id = header_map.get("webhook-id") or header_map.get("svix-id")
    webhook_timestamp = header_map.get("webhook-timestamp") or header_map.get(
        "svix-timestamp"
    )
    webhook_signature = header_map.get("webhook-signature") or header_map.get(
        "svix-signature"
    )
    path = resolve_db_path(db_path)
    if not path or not Path(path).is_file():
        return (
            401,
            {
                "ok": False,
                "error": "invalid_signature",
                "detail": "signing secret unavailable",
            },
        )
    state = AppState(path)
    if not state.available:
        return (
            401,
            {
                "ok": False,
                "error": "invalid_signature",
                "detail": "signing secret unavailable",
            },
        )
    pctx = state.get_product_webhook_context(product_id)
    if not pctx:
        return (
            401,
            {"ok": False, "error": "invalid_signature", "detail": "unknown product"},
        )
    world = pctx.get("world") if isinstance(pctx.get("world"), dict) else {}
    secret = world.get("webhook_secret")
    if not isinstance(secret, str) or not secret:
        return (
            401,
            {
                "ok": False,
                "error": "invalid_signature",
                "detail": "signing secret unavailable",
            },
        )
    try:
        verify_request(
            secret=secret,
            webhook_id=webhook_id,
            webhook_timestamp=webhook_timestamp,
            webhook_signature=webhook_signature,
            body=body_bytes,
        )
    except AuthError as exc:
        return (401, {"ok": False, "error": exc.reason, "detail": exc.message})
    except ValueError:
        return (
            401,
            {
                "ok": False,
                "error": "invalid_signature",
                "detail": "signing secret invalid",
            },
        )
    try:
        body = json.loads(body_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return (400, {"ok": False, "error": "invalid_json"})
    if not isinstance(body, dict):
        return (400, {"ok": False, "error": "invalid_json"})
    event_type = str(
        body.get("type") or body.get("event_type") or body.get("kind") or ""
    ).strip()
    data_node = body.get("data") if isinstance(body.get("data"), dict) else body
    data = data_node
    if isinstance(data_node, dict) and isinstance(data_node.get("payload"), dict):
        data = data_node["payload"]
    candidate = dict(data) if isinstance(data, dict) else {}
    root_keys = (
        "approval_id",
        "approvalId",
        "id",
        "decision",
        "decision_status",
        "status",
        "result",
        "outcome",
        "approved",
        "is_approved",
        "by",
        "decided_by",
        "decision_by",
        "approver",
        "reviewer",
        "actor",
        "user",
        "subject",
        "ticket_id",
        "ticketId",
        "reference",
        "resource_id",
        "resource",
        "amount",
        "event_id",
        "eventId",
        "webhook_id",
        "webhookId",
    )
    sources: list[dict[str, Any]] = []
    if isinstance(data_node, dict) and data_node is not data:
        sources.append(data_node)
    sources.append(body)
    for source in sources:
        for key in root_keys:
            if (key not in candidate or candidate.get(key) is None) and key in source:
                candidate[key] = source[key]
    probe_kind = event_type or "approval.decided"
    approval_event = extract_approval_event(probe_kind, candidate)
    if approval_event is None:
        return (
            200,
            {
                "ok": True,
                "status": "handled",
                "summary": "Event acknowledged; no action required.",
            },
        )
    approval_id = str(approval_event.get("approval_id") or "").strip()
    event_id = str(approval_event.get("event_id") or "").strip()
    request_id = webhook_id or event_id or f"webhook-{approval_id}"
    payload = dict(candidate)
    if webhook_id and not payload.get("webhook_id"):
        payload["webhook_id"] = webhook_id
    if not payload.get("event_id"):
        payload["event_id"] = event_id or webhook_id or ""
    virtual_now = body.get("virtual_now")
    if virtual_now is None and isinstance(data_node, dict):
        virtual_now = data_node.get("virtual_now")
    synthetic: dict[str, Any] = {
        "product_id": product_id,
        "request_id": request_id,
        "kind": event_type or "approval.decided",
        "payload": payload,
    }
    if virtual_now is not None:
        synthetic["virtual_now"] = virtual_now
    runtime = GenericRuntime(
        product_id=product_id,
        db_path=db_path,
        enable_background_retry=False,
        delivery_budget_seconds=_env_float(
            "GENERIC_WEBHOOK_BUDGET_SECONDS", DEFAULT_WEBHOOK_BUDGET_SECONDS
        ),
    )
    try:
        result = runtime.handle_delivery(synthetic)
    finally:
        try:
            runtime.stop_background_reconciler()
        except Exception:
            pass
    status_value = "deferred" if result.get("status") == "deferred" else "handled"
    return (
        200,
        {
            "ok": True,
            "status": status_value,
            "summary": result.get("summary", ""),
            "approval_id": approval_id,
        },
    )
