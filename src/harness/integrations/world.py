"""MCP client for the Sim Hours world tools.

Real Sim Hours worlds expose ``view`` and ``ask_person(persona_id, question)``
alongside the service tools and the factory release tools
(``practice_reset``, ``mark_build_complete``, ``report_change_live``).  Older
local simulations exposed ``world_brief``, ``world_ask`` and ``world_clock``
instead.  :class:`WorldClient` discovers the tool names with ``tools/list`` and
uses whichever dialect the world supports, unwrapping the world/service
response envelopes so callers see the actual tool result.

The world is reached over Streamable HTTP with a bearer token (factory token
for build-time tools, app token for live ones).
"""

from __future__ import annotations

import copy
import json
import logging
import re
from typing import Any

import httpx2
from mcp import types as mcp_types
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client

logger = logging.getLogger("harness.world")

CLIENT_INFO = mcp_types.Implementation(name="forge-harness", version="0.1.0")

_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")

WORLD_RETRY_BASE_DELAY_SECONDS = 2.0
WORLD_RETRY_MAX_DELAY_SECONDS = 20.0


def world_retry_delay(attempt: int) -> float:
    """Return the wait after a failed 1-based attempt: 2, 4, 8, 16, 20, 20 ... s."""
    exponent = max(0, int(attempt) - 1)
    return min(WORLD_RETRY_MAX_DELAY_SECONDS, WORLD_RETRY_BASE_DELAY_SECONDS * (2**exponent))


class WorldClientError(RuntimeError):
    pass


class WorldToolError(WorldClientError):
    """The world tool answered with an MCP tool error."""


def _error_details(error: Any) -> tuple[str, str]:
    """Return ``(code, message)`` from an error value of any common shape."""
    if isinstance(error, dict):
        code = str(error.get("code") or error.get("reason") or error.get("type") or "error")
        message = (
            error.get("message")
            or error.get("detail")
            or error.get("description")
            or error.get("error")
            or error
        )
        return code, str(message)
    if isinstance(error, str) and error:
        return "error", error
    return "error", str(error or "world tool returned an error")


def unwrap_tool_payload(data: Any) -> Any:
    """Open the Sim Hours world and service response envelopes.

    Layer 1 (world): ``{"ok": true, "data": ..., "error": null, "grade": null}``
    Layer 2 (service): ``{"status": "ok", "replayed": false, "response": ...}``

    Direct tool results (including the local simulator's ``{"ok": true, ...}``
    release replies) pass through unchanged.
    """
    current = data
    for _ in range(4):
        if not isinstance(current, dict):
            return current
        if "ok" in current and ("data" in current or current.get("ok") is False):
            if current.get("ok") is False:
                code, message = _error_details(current.get("error"))
                raise WorldToolError(f"{code}: {message}" if code else message)
            current = current.get("data")
            continue
        if "status" in current and "response" in current:
            status = str(current.get("status") or "").strip().lower()
            if status not in ("ok", "success", "200", ""):
                _, message = _error_details(current.get("response") or current.get("error"))
                raise WorldToolError(f"{status}: {message}")
            current = current.get("response")
            continue
        return current
    return current


def _is_unknown_tool_error(exc: Exception) -> bool:
    text = str(exc).lower()
    if any(
        marker in text
        for marker in (
            "unknown tool",
            "unknown_tool",
            "tool not found",
            "tool_not_found",
            "no such tool",
            "unrecognized tool",
            "invalid tool",
        )
    ):
        return True
    return "tool" in text and any(
        marker in text
        for marker in ("not found", "does not exist", "not available", "unsupported")
    )


def _format_tool_error(result: Any) -> str:
    message = "world tool returned an error"
    contents = getattr(result, "content", None) or []
    if contents:
        texts = [getattr(item, "text", "") for item in contents if getattr(item, "text", None)]
        if texts:
            message = " ".join(texts)
    if message == "world tool returned an error":
        structured = getattr(result, "structured_content", None)
        if structured is not None:
            try:
                message = json.dumps(structured, ensure_ascii=False)
            except (TypeError, ValueError):
                message = str(structured)
    return message


def extract_tool_result(result: Any) -> Any:
    """Turn an MCP CallToolResult into plain Python data."""
    if getattr(result, "is_error", False):
        raise WorldToolError(_format_tool_error(result))
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    contents = getattr(result, "content", None) or []
    texts = [getattr(item, "text", "") for item in contents if getattr(item, "text", None)]
    if not texts:
        return None
    text = "\n".join(texts)
    try:
        return json.loads(text)
    except ValueError:
        return text


def _extract_quoted_request(instruction: Any) -> str:
    """Extract the first ``> ...`` block quote from a scenario instruction."""
    if not isinstance(instruction, str) or not instruction.strip():
        return ""
    lines: list[str] = []
    started = False
    for raw_line in instruction.splitlines():
        line = raw_line.strip()
        if line.startswith(">"):
            started = True
            text = line.lstrip(">").strip()
            if text:
                lines.append(text)
        elif started:
            break
    return " ".join(lines).strip()


def _suggested_questions(item: dict[str, Any]) -> list[str]:
    raw = item.get("suggested_questions")
    if raw is None:
        raw = item.get("suggestedQuestions")
    if raw is None:
        raw = item.get("suggestedQuestionsList")
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, (list, tuple)):
        return [str(question).strip() for question in raw if str(question).strip()]
    return []


def _person_ask_about(item: dict[str, Any], suggested: list[str]) -> str:
    direct = None
    for key in ("ask_about", "askAbout", "about", "focus", "topics", "expertise", "knowledge", "area"):
        if item.get(key) is not None:
            direct = item.get(key)
            break
    if isinstance(direct, (list, tuple)):
        text = ", ".join(str(value).strip() for value in direct if str(value).strip())
    elif direct is not None:
        text = str(direct).strip()
    else:
        text = ""
    if not text and suggested:
        text = ", ".join(suggested)
    return text


def clock_from_view(view: Any) -> dict[str, Any] | None:
    """Derive the clock response from a ``view`` result (or normalized brief)."""
    if not isinstance(view, dict):
        return None
    run = view.get("run") if isinstance(view.get("run"), dict) else {}
    scenario = view.get("scenario") if isinstance(view.get("scenario"), dict) else {}
    clock_origin = (
        run.get("clock_origin")
        or run.get("clockOrigin")
        or run.get("virtual_now")
        or view.get("clock_origin")
        or view.get("clockOrigin")
        or view.get("virtual_now")
        or scenario.get("clock_origin")
    )
    phase_value = run.get("phase")
    if phase_value is None:
        phase_value = view.get("phase")
    phase_id = ""
    phase_title = ""
    if isinstance(phase_value, dict):
        phase_id = str(phase_value.get("id") or phase_value.get("name") or "").strip()
        phase_title = str(phase_value.get("title") or "").strip()
    elif phase_value is not None:
        phase_id = str(phase_value).strip()
    if not clock_origin and not phase_id and not phase_title:
        return None
    result: dict[str, Any] = {}
    if clock_origin:
        result["virtual_now"] = str(clock_origin)
        result["clock_origin"] = str(clock_origin)
    phase = phase_id or phase_title
    if phase:
        result["phase"] = phase
    if phase_title and phase_title != phase:
        result["phase_title"] = phase_title
    return result


def normalize_world_view(view: Any) -> dict[str, Any]:
    """Normalize a real ``view`` result to the brief shape discovery expects.

    Real personas use ``persona_id``/``display_name``/``suggested_questions``
    and hyphenated roles; discovery and mold code expect ``people`` entries
    with ``person_id``, ``name``, ``role`` and ``ask_about``.  Legacy briefs
    already in that shape pass through with the same fields preserved.
    """
    if not isinstance(view, dict):
        return {}
    if (
        ("ok" in view and ("data" in view or view.get("ok") is False))
        or ("status" in view and "response" in view)
    ):
        view = unwrap_tool_payload(view)
        if not isinstance(view, dict):
            return {}
    scenario = view.get("scenario") if isinstance(view.get("scenario"), dict) else {}
    run = view.get("run") if isinstance(view.get("run"), dict) else {}

    raw_people = view.get("personas")
    if raw_people is None:
        raw_people = view.get("people")
    if raw_people is None:
        raw_people = view.get("stakeholders")
    if isinstance(raw_people, dict):
        converted: list[Any] = []
        for key, value in raw_people.items():
            if isinstance(value, dict):
                item = copy.deepcopy(value)
                item.setdefault("person_id", item.get("id") or item.get("persona_id") or key)
                converted.append(item)
            else:
                converted.append({"person_id": str(key), "name": str(key), "role": value})
        raw_people = converted
    if not isinstance(raw_people, (list, tuple)):
        raw_people = []

    people: list[dict[str, Any]] = []
    for entry in raw_people:
        if isinstance(entry, str):
            name = entry.strip()
            if not name:
                continue
            people.append(
                {
                    "person_id": name,
                    "name": name,
                    "role": "",
                    "ask_about": "",
                }
            )
            continue
        if not isinstance(entry, dict):
            continue
        person_id = (
            entry.get("person_id")
            or entry.get("id")
            or entry.get("persona_id")
            or entry.get("key")
            or entry.get("person")
            or entry.get("name")
        )
        if person_id is None or not str(person_id).strip():
            continue
        suggested = _suggested_questions(entry)
        name = (
            entry.get("name")
            or entry.get("display_name")
            or entry.get("displayName")
            or entry.get("full_name")
            or entry.get("fullName")
            or str(person_id)
        )
        role = (
            entry.get("role")
            or entry.get("title")
            or entry.get("position")
            or entry.get("job_title")
            or entry.get("jobTitle")
            or ""
        )
        normalized = copy.deepcopy(entry)
        normalized["person_id"] = str(person_id).strip()
        normalized["name"] = str(name).strip()
        normalized["role"] = str(role).strip()
        normalized["ask_about"] = _person_ask_about(entry, suggested)
        if suggested:
            normalized["suggested_questions"] = suggested
        people.append(normalized)

    services = view.get("services")
    if services is None:
        components = view.get("components")
        if isinstance(components, (list, tuple)):
            derived: list[str] = []
            for component in components:
                if isinstance(component, str):
                    name = component.strip()
                elif isinstance(component, dict):
                    name = str(
                        component.get("id")
                        or component.get("name")
                        or component.get("title")
                        or ""
                    ).strip()
                else:
                    name = ""
                if name and name not in derived:
                    derived.append(name)
            services = derived
    if services is None:
        services = []

    instruction = scenario.get("instruction_md") or scenario.get("instructionMd")
    request_text = (
        view.get("request_text")
        or view.get("requestText")
        or scenario.get("request_text")
        or scenario.get("requestText")
        or ""
    )
    if not request_text:
        request_text = _extract_quoted_request(instruction)

    client_name = (
        view.get("client_name")
        or view.get("clientName")
        or scenario.get("client_name")
        or scenario.get("clientName")
        or scenario.get("title")
        or ""
    )
    clock = clock_from_view(view) or {}
    normalized_view: dict[str, Any] = {
        "client_name": str(client_name),
        "request_text": str(request_text),
        "people": people,
        "personas": copy.deepcopy(people),
        "services": copy.deepcopy(services),
        "run": copy.deepcopy(run),
        "scenario": copy.deepcopy(scenario),
    }
    if instruction:
        normalized_view["instruction_md"] = str(instruction)
    if view.get("delivery_types") is not None:
        normalized_view["delivery_types"] = copy.deepcopy(view.get("delivery_types"))
    if clock.get("virtual_now"):
        normalized_view["virtual_now"] = clock["virtual_now"]
    if clock.get("phase"):
        normalized_view["phase"] = clock["phase"]
    return normalized_view


class WorldClient:
    def __init__(self, mcp_url: str, token: str, timeout_seconds: float = 15.0) -> None:
        if not mcp_url:
            raise WorldClientError("world mcp_url is empty")
        if not token:
            raise WorldClientError("world token is empty")
        self.mcp_url = mcp_url
        self._token = token
        self.timeout_seconds = timeout_seconds
        self._tools_cache: list[dict[str, Any]] | None = None
        self._tool_names: set[str] | None = None
        self._last_view_raw: Any = None

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self._token}"}
        timeout = httpx2.Timeout(self.timeout_seconds, read=max(self.timeout_seconds, 30.0))
        try:
            http_client = httpx2.AsyncClient(headers=headers, timeout=timeout)
            async with http_client:
                transport = streamable_http_client(self.mcp_url, http_client=http_client)
                async with Client(
                    transport,
                    read_timeout_seconds=max(self.timeout_seconds, 30.0),
                    client_info=CLIENT_INFO,
                ) as client:
                    result = await client.call_tool(name, arguments or {})
        except Exception as exc:  # transport/protocol failure
            raise WorldClientError(f"world call {name} failed: {exc}") from exc
        payload = extract_tool_result(result)
        return unwrap_tool_payload(payload)

    async def list_tools(self) -> list[dict[str, Any]]:
        """Discover the tools the world exposes (docs say schemas may vary)."""
        if self._tools_cache is not None:
            return copy.deepcopy(self._tools_cache)
        headers = {"Authorization": f"Bearer {self._token}"}
        timeout = httpx2.Timeout(self.timeout_seconds, read=max(self.timeout_seconds, 30.0))
        try:
            http_client = httpx2.AsyncClient(headers=headers, timeout=timeout)
            async with http_client:
                transport = streamable_http_client(self.mcp_url, http_client=http_client)
                async with Client(
                    transport,
                    read_timeout_seconds=max(self.timeout_seconds, 30.0),
                    client_info=CLIENT_INFO,
                ) as client:
                    result = await client.list_tools()
        except Exception as exc:
            raise WorldClientError(f"world tools/list failed: {exc}") from exc
        tools = getattr(result, "tools", result) or []
        discovered: list[dict[str, Any]] = []
        for tool in tools:
            if hasattr(tool, "model_dump"):
                discovered.append(tool.model_dump(by_alias=True))
            else:
                discovered.append(dict(tool))
        self._tools_cache = discovered
        self._tool_names = {
            str(tool.get("name")) for tool in discovered if isinstance(tool, dict) and tool.get("name")
        }
        return copy.deepcopy(discovered)

    async def _ensure_tool_names(self) -> set[str] | None:
        if self._tool_names is not None:
            return self._tool_names
        try:
            await self.list_tools()
        except Exception as exc:
            logger.debug("world_tool_list_failed", extra={"error": str(exc)[:200]})
            return None
        return self._tool_names

    async def _call_with_fallback(
        self,
        primary_name: str,
        primary_args: dict[str, Any],
        fallback_name: str,
        fallback_args: dict[str, Any],
        names: set[str] | None,
    ) -> tuple[str, Any]:
        if names is not None:
            if primary_name in names:
                return primary_name, await self.call_tool(primary_name, primary_args)
            if fallback_name in names:
                return fallback_name, await self.call_tool(fallback_name, fallback_args)
            return primary_name, await self.call_tool(primary_name, primary_args)
        try:
            return primary_name, await self.call_tool(primary_name, primary_args)
        except WorldToolError as exc:
            if not _is_unknown_tool_error(exc):
                raise
            return fallback_name, await self.call_tool(fallback_name, fallback_args)

    # ------------------------------------------------------- documented tools

    async def world_brief(self) -> Any:
        """Return the normalized brief using ``view`` (or legacy ``world_brief``)."""
        names = await self._ensure_tool_names()
        chosen, result = await self._call_with_fallback(
            "view", {}, "world_brief", {}, names
        )
        if chosen == "view" or (
            isinstance(result, dict)
            and "personas" in result
            and "people" not in result
        ):
            self._last_view_raw = result
            return normalize_world_view(result)
        if isinstance(result, dict):
            self._last_view_raw = result
        return result

    async def world_ask(self, person_id: str, question: str) -> Any:
        """Ask a persona using real ``ask_person`` (or legacy ``world_ask``)."""
        question_text = str(question)
        if len(question_text) > 500:
            question_text = question_text[:500]
        names = await self._ensure_tool_names()
        _, result = await self._call_with_fallback(
            "ask_person",
            {"persona_id": str(person_id), "question": question_text},
            "world_ask",
            {"person_id": str(person_id), "question": question_text},
            names,
        )
        return result

    async def world_clock(self) -> Any:
        """Return the clock using ``world_clock`` when present, else from ``view``."""
        names = await self._ensure_tool_names()
        if names is None or "world_clock" in names:
            try:
                return await self.call_tool("world_clock", {})
            except WorldToolError as exc:
                if names is not None or not _is_unknown_tool_error(exc):
                    raise
        view_raw = self._last_view_raw
        if view_raw is None and (names is None or "view" in names):
            try:
                view_raw = await self.call_tool("view", {})
            except WorldToolError as exc:
                if not _is_unknown_tool_error(exc):
                    raise
                view_raw = None
            else:
                self._last_view_raw = view_raw
        clock = clock_from_view(view_raw)
        if clock:
            return clock
        raise WorldToolError("world_clock: no world_clock tool and no clock in view")

    async def practice_reset(self) -> Any:
        return await self.call_tool("practice_reset", {})

    async def mark_build_complete(self, order_id: str, release: dict[str, Any]) -> Any:
        return await self.call_tool("mark_build_complete", {"order_id": order_id, "release": release})

    async def report_change_live(
        self,
        order_id: str,
        version: str,
        commit_sha: str | None = None,
        endpoints: dict[str, Any] | None = None,
    ) -> Any:
        arguments: dict[str, Any] = {"order_id": order_id, "version": version}
        if isinstance(commit_sha, str) and commit_sha:
            normalized = commit_sha.strip().lower()
            if _COMMIT_SHA_RE.fullmatch(normalized):
                arguments["commit_sha"] = normalized
        if isinstance(endpoints, dict) and endpoints:
            arguments["endpoints"] = endpoints
        return await self.call_tool("report_change_live", arguments)


def world_client_from_order(order: dict[str, Any], role: str = "factory", timeout_seconds: float = 15.0) -> WorldClient:
    world = order.get("world") or {}
    token_key = "app_token" if role == "app" else "factory_token"
    return WorldClient(str(world.get("mcp_url") or ""), str(world.get(token_key) or ""), timeout_seconds)
