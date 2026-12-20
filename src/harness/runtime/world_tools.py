"""Resilient MCP client wrapper for the real Sim Hours service tools.

The world wraps service results in a few different envelopes, sometimes returns
MCP tool errors as text, and occasionally answers 503.  This module normalises
those shapes, classifies transient vs business errors, and retries transient
failures with the *same* arguments (so the same idempotency key is reused).
Tokens are never logged or included in error messages.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable

from harness.integrations.world import (
    WorldClient,
    WorldClientError,
    WorldToolError,
)

TRANSIENT_MARKERS = (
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
    "gateway",
    "overloaded",
    "try again",
    "internal error",
    "server error",
)

BUSINESS_MARKERS = (
    "out_of_stock",
    "out of stock",
    "exceeds_remaining",
    "exceeds remaining",
    "ticket_merged",
    "ticket merged",
    "not_found",
    "not found",
    "declined",
    "unauthorized",
    "forbidden",
    "invalid",
    "no such",
    "already_refunded",
    "already refunded",
    "already_credited",
    "already credited",
    "not_returnable",
    "unknown order",
    "unknown ticket",
    "duplicate",
)


class WorldError(RuntimeError):
    def __init__(self, message: str, *, code: str = "error", transient: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.transient = transient


class WorldTransientError(WorldError):
    def __init__(self, message: str = "world service temporarily unavailable", *, code: str = "transient") -> None:
        super().__init__(message, code=code, transient=True)


class WorldBusinessError(WorldError):
    def __init__(self, message: str = "world rejected the request", *, code: str = "error") -> None:
        super().__init__(message, code=code, transient=False)


def _make_error(code: str, message: str) -> WorldError:
    code_c = str(code or "error")
    msg_c = str(message or code_c)
    combined = f"{code_c} {msg_c}".lower()
    # Business errors win over generic words like "unavailable" in their text.
    if any(marker in combined for marker in ("out_of_stock", "out of stock")):
        return WorldBusinessError(msg_c, code="out_of_stock")
    if any(marker in combined for marker in ("exceeds_remaining", "exceeds remaining")):
        return WorldBusinessError(msg_c, code="exceeds_remaining")
    if any(marker in combined for marker in ("ticket_merged", "ticket merged")):
        return WorldBusinessError(msg_c, code="ticket_merged")
    if any(marker in combined for marker in BUSINESS_MARKERS):
        return WorldBusinessError(msg_c, code=code_c)
    if any(marker in combined for marker in TRANSIENT_MARKERS):
        return WorldTransientError(msg_c, code=code_c)
    return WorldBusinessError(msg_c, code=code_c)


def _raise_error(code: str, message: str) -> None:
    raise _make_error(code, message)


def _extract_error_info(obj: Any) -> tuple[str, str]:
    if not isinstance(obj, dict):
        return "error", str(obj)
    err = obj.get("error")
    code = ""
    message = ""
    if isinstance(err, dict):
        code = str(err.get("code") or err.get("error_code") or err.get("type") or "")
        message = str(
            err.get("message")
            or err.get("detail")
            or err.get("reason")
            or err.get("description")
            or ""
        )
    elif err is not None:
        message = str(err) if not isinstance(err, str) else err
        code = str(obj.get("code") or "")
    if not code:
        code = str(obj.get("code") or obj.get("error_code") or obj.get("reason") or "")
    if not message:
        message = str(obj.get("message") or obj.get("detail") or obj.get("reason") or "")
    if not code and message:
        lowered = message.lower()
        for marker in ("out_of_stock", "exceeds_remaining", "ticket_merged", "channel_unknown", "service_unavailable"):
            if marker in lowered:
                code = marker
                break
    if not code:
        code = "error"
    if not message:
        message = code
    return code, message


def _error_from_text(text: str) -> WorldError:
    raw = str(text or "").strip()
    if raw.startswith("{") or raw.startswith("["):
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            if obj.get("ok") is False or "error" in obj or "code" in obj or "reason" in obj:
                code, message = _extract_error_info(obj)
                return _make_error(code, message)
    lowered = raw.lower()
    code = "error"
    for marker in ("out_of_stock", "exceeds_remaining", "ticket_merged", "channel_unknown", "service_unavailable"):
        if marker in lowered:
            code = marker
            break
    if code == "error":
        if "out of stock" in lowered:
            code = "out_of_stock"
        elif "exceeds remaining" in lowered:
            code = "exceeds_remaining"
    return _make_error(code, raw or code)


def unwrap_world_result(raw: Any) -> Any:
    """Unwrap the world's response envelopes and raise typed errors."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            return unwrap_world_result(json.loads(stripped))
        except ValueError:
            raise _error_from_text(stripped)
    if isinstance(raw, dict):
        if raw.get("ok") is False or raw.get("error") == "channel_unknown":
            code, message = _extract_error_info(raw)
            _raise_error(code, message)
        if raw.get("ok") is True and ("data" in raw or "grade" in raw):
            data = raw.get("data")
            if isinstance(data, dict):
                if "response" in data:
                    return unwrap_world_result(data.get("response"))
                metadata_only = {"status", "replayed", "tool", "error", "grade", "response", "result"}
                if set(data.keys()) <= metadata_only:
                    if "result" in data:
                        return unwrap_world_result(data["result"])
                    return None
                return unwrap_world_result(data)
            if isinstance(data, str):
                return unwrap_world_result(data)
            return data
        metadata_only = {"status", "replayed", "response", "tool", "error", "grade"}
        if "response" in raw and set(raw.keys()) <= metadata_only:
            return unwrap_world_result(raw.get("response"))
        return raw
    if isinstance(raw, list):
        return [unwrap_world_result(item) for item in raw]
    return raw


def _normalise_tool_list(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise _error_from_text(raw)
    if isinstance(raw, dict):
        if raw.get("ok") is False:
            code, message = _extract_error_info(raw)
            _raise_error(code, message)
        tools = raw.get("tools")
        if tools is None and isinstance(raw.get("data"), dict):
            tools = raw["data"].get("tools") or raw["data"].get("response")
        if tools is None:
            tools = raw.get("data")
        raw = tools
    if raw is None:
        return []
    result: list[dict[str, Any]] = []
    for tool in raw:
        if isinstance(tool, dict):
            name = tool.get("name")
            if isinstance(name, str) and name:
                result.append(
                    {
                        "name": name,
                        "input_schema": tool.get("inputSchema")
                        or tool.get("input_schema")
                        or tool.get("schema")
                        or {},
                    }
                )
        else:
            name = getattr(tool, "name", None)
            if isinstance(name, str) and name:
                schema: Any = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None)
                if hasattr(schema, "model_dump"):
                    schema = schema.model_dump(by_alias=True)
                result.append({"name": name, "input_schema": schema or {}})
    return result


class SdkWorldTransport:
    """Default transport built on the existing MCP SDK client."""

    def __init__(self, mcp_url: str, token: str, timeout_seconds: float = 7.0) -> None:
        self.mcp_url = mcp_url
        self._token = token
        self.timeout_seconds = timeout_seconds

    def _client(self) -> WorldClient:
        return WorldClient(self.mcp_url, self._token, self.timeout_seconds)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        return await self._client().call_tool(name, arguments)

    async def list_tools(self) -> Any:
        return await self._client().list_tools()


class WorldTools:
    """Async service-tool caller with normalised responses and transient retries."""

    def __init__(
        self,
        mcp_url: str,
        token: str,
        *,
        timeout_seconds: float = 7.0,
        total_budget_seconds: float = 24.0,
        backoff: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 4.0, 4.0, 4.0),
        transport: Any | None = None,
        sleep_func: Callable[[float], Awaitable[Any]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not mcp_url:
            raise ValueError("mcp_url is required")
        if not token:
            raise ValueError("token is required")
        self.mcp_url = mcp_url
        self._token = token
        self.timeout_seconds = float(timeout_seconds)
        self.total_budget_seconds = float(total_budget_seconds)
        self.backoff = tuple(float(item) for item in backoff)
        self._transport = transport or SdkWorldTransport(mcp_url, token, self.timeout_seconds)
        self._sleep = sleep_func or asyncio.sleep
        self._clock = clock or time.monotonic

    def _effective_deadline(self, budget_seconds: float | None) -> float:
        start = self._clock()
        total = self.total_budget_seconds
        if budget_seconds is not None:
            try:
                total = min(total, max(0.0, float(budget_seconds)))
            except (TypeError, ValueError):
                pass
        return start + total

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        budget_seconds: float | None = None,
    ) -> Any:
        args = arguments or {}
        deadline = self._effective_deadline(budget_seconds)
        attempt = 0
        last_error: WorldError | None = None
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0.01:
                raise last_error or WorldTransientError("world call budget exhausted", code="budget")
            attempt_timeout = min(self.timeout_seconds, max(0.01, remaining))
            try:
                raw = await asyncio.wait_for(
                    self._transport.call_tool(name, args), timeout=attempt_timeout
                )
                return unwrap_world_result(raw)
            except WorldBusinessError:
                raise
            except WorldTransientError as exc:
                last_error = exc
            except WorldToolError as exc:
                last_error = _error_from_text(str(exc))
                if not last_error.transient:
                    raise last_error from exc
            except WorldClientError as exc:
                text = str(exc).lower()
                if any(key in text for key in ("401", "403", "unauthorized", "invalid token", "invalid world token")):
                    raise WorldBusinessError("world authentication failed", code="unauthorized") from exc
                last_error = WorldTransientError("world transport error", code="transport")
            except (TimeoutError, asyncio.TimeoutError) as exc:
                last_error = WorldTransientError("world call timed out", code="timeout")
            except WorldError as exc:
                if not exc.transient:
                    raise
                last_error = exc
            except Exception as exc:  # fake transports / unexpected transport failures
                try:
                    err = _error_from_text(str(exc))
                except Exception:
                    err = WorldTransientError("world transport error", code="transport")
                if not err.transient:
                    raise err from exc
                last_error = err

            if attempt >= len(self.backoff):
                raise last_error or WorldTransientError()
            delay = self.backoff[attempt]
            attempt += 1
            remaining = deadline - self._clock()
            if delay >= remaining or remaining <= 0.01:
                raise last_error or WorldTransientError()
            if delay > 0:
                await self._sleep(delay)

    async def list_tools(self, *, budget_seconds: float | None = None) -> list[dict[str, Any]]:
        deadline = self._effective_deadline(budget_seconds)
        attempt = 0
        last_error: WorldError | None = None
        list_backoff = (0.5, 1.0)
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0.01:
                raise last_error or WorldTransientError("world call budget exhausted", code="budget")
            attempt_timeout = min(self.timeout_seconds, max(0.01, remaining))
            try:
                raw = await asyncio.wait_for(
                    self._transport.list_tools(), timeout=attempt_timeout
                )
                return _normalise_tool_list(raw)
            except WorldBusinessError:
                raise
            except WorldTransientError as exc:
                last_error = exc
            except WorldToolError as exc:
                last_error = _error_from_text(str(exc))
                if not last_error.transient:
                    raise last_error from exc
            except WorldClientError as exc:
                text = str(exc).lower()
                if any(key in text for key in ("401", "403", "unauthorized", "invalid token", "invalid world token")):
                    raise WorldBusinessError("world authentication failed", code="unauthorized") from exc
                last_error = WorldTransientError("world transport error", code="transport")
            except (TimeoutError, asyncio.TimeoutError):
                last_error = WorldTransientError("world call timed out", code="timeout")
            except WorldError as exc:
                if not exc.transient:
                    raise
                last_error = exc
            except Exception as exc:
                try:
                    err = _error_from_text(str(exc))
                except Exception:
                    err = WorldTransientError("world transport error", code="transport")
                if not err.transient:
                    raise err from exc
                last_error = err

            if attempt >= len(list_backoff):
                raise last_error or WorldTransientError()
            delay = list_backoff[attempt]
            attempt += 1
            remaining = deadline - self._clock()
            if delay >= remaining or remaining <= 0.01:
                raise last_error or WorldTransientError()
            if delay > 0:
                await self._sleep(delay)
