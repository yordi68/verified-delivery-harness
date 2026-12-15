"""MCP client for the Sim Hours world tools.

Supports the documented factory tools (``world_brief``, ``world_ask``,
``world_clock``, ``practice_reset``, ``mark_build_complete``,
``report_change_live``) plus dynamic discovery of scenario-specific services
through ``tools/list``. The world is reached over Streamable HTTP with a
bearer token (factory token for build-time tools, app token for live ones).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx2
from mcp import types as mcp_types
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client

logger = logging.getLogger("harness.world")

CLIENT_INFO = mcp_types.Implementation(name="forge-harness", version="0.1.0")


class WorldClientError(RuntimeError):
    pass


class WorldToolError(WorldClientError):
    """The world tool answered with an MCP tool error."""


def extract_tool_result(result: Any) -> Any:
    """Turn an MCP CallToolResult into plain Python data."""
    if getattr(result, "is_error", False):
        message = "world tool returned an error"
        contents = getattr(result, "content", None) or []
        if contents:
            texts = [getattr(item, "text", "") for item in contents if getattr(item, "text", None)]
            if texts:
                message = " ".join(texts)
        raise WorldToolError(message)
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


class WorldClient:
    def __init__(self, mcp_url: str, token: str, timeout_seconds: float = 15.0) -> None:
        if not mcp_url:
            raise WorldClientError("world mcp_url is empty")
        if not token:
            raise WorldClientError("world token is empty")
        self.mcp_url = mcp_url
        self._token = token
        self.timeout_seconds = timeout_seconds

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
        return extract_tool_result(result)

    async def list_tools(self) -> list[dict[str, Any]]:
        """Discover the tools the world exposes (docs say schemas may vary)."""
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
        return discovered

    # ------------------------------------------------------- documented tools

    async def world_brief(self) -> Any:
        return await self.call_tool("world_brief", {})

    async def world_ask(self, person_id: str, question: str) -> Any:
        return await self.call_tool("world_ask", {"person_id": person_id, "question": question})

    async def world_clock(self) -> Any:
        return await self.call_tool("world_clock", {})

    async def practice_reset(self) -> Any:
        return await self.call_tool("practice_reset", {})

    async def mark_build_complete(self, order_id: str, release: dict[str, Any]) -> Any:
        return await self.call_tool("mark_build_complete", {"order_id": order_id, "release": release})

    async def report_change_live(self, order_id: str, version: str, commit_sha: str) -> Any:
        return await self.call_tool(
            "report_change_live",
            {"order_id": order_id, "version": version, "commit_sha": commit_sha},
        )


def world_client_from_order(order: dict[str, Any], role: str = "factory", timeout_seconds: float = 15.0) -> WorldClient:
    world = order.get("world") or {}
    token_key = "app_token" if role == "app" else "factory_token"
    return WorldClient(str(world.get("mcp_url") or ""), str(world.get(token_key) or ""), timeout_seconds)
