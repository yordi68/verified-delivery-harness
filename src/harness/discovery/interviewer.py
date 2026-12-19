"""Discovery interviewer: world brief, stakeholder questions, and mold creation.

The interviewer is the bridge between the pure discovery modules and the live
world/database.  It records every world interaction as a conversation event so
that every rule in the resulting mold can cite a real recorded answer, and it
never fails an order merely because the world is unreachable: missing answers
become clearly marked defaults.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable

from harness.config import Settings
from harness.discovery.coverage import (
    CoverageMatrix,
    QuestionBudget,
    Stakeholder,
    classify_answer,
    is_generic_reply,
    is_refusal,
    non_substantive_reason,
    plan_domain_followup_questions,
    plan_followup_questions,
    plan_initial_questions,
    route_category,
    stakeholders_from_brief,
    uses_domain_role_plan,
    uses_targeted_plan,
)
from harness.discovery.mold import (
    build_change_mold,
    build_initial_mold,
    compute_next_version,
    validate_mold_traceability,
)
from harness.discovery.requirements import (
    default_for_category,
    default_for_topic,
    extract_delivery_types,
    extract_objectives,
    extract_rule_candidates,
    general_defaults,
    merge_rule_lists,
    plan_change_questions,
    resolve_followup,
)
from harness.evidence.ledger import EvidenceLedger
from harness.integrations.world import (
    WorldClientError,
    WorldToolError,
    clock_from_view,
    normalize_world_view,
    world_client_from_order,
    world_retry_delay,
)
from harness.redaction import REDACTED, redact_text
from harness.storage.database import Database

logger = logging.getLogger("harness.discovery")


class DiscoveryEngine:
    """Run Phase 3 discovery for a new-product or change order."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        evidence: EvidenceLedger,
        client_factory: Callable[[dict], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.evidence = evidence
        self.client_factory = client_factory or (
            lambda order: world_client_from_order(
                order,
                role="factory",
                timeout_seconds=settings.world_call_timeout_seconds,
            )
        )

    # ---------------------------------------------------------------- public

    async def discover(self, order: dict[str, Any]) -> dict[str, Any]:
        """Run discovery for ``order`` and return JSON-serializable stage details."""
        if order.get("kind") == "change":
            return await self._discover_change(order)
        return await self._discover_new(order)

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _norm_question(question: Any) -> str:
        return " ".join(str(question or "").lower().split())

    def _world_secrets(self, order: dict[str, Any] | None) -> list[str]:
        world = order.get("world") if isinstance(order, dict) else None
        if not isinstance(world, dict):
            return []
        secrets: set[str] = set()
        for key, value in world.items():
            if not isinstance(value, str) or len(value) < 3:
                continue
            lowered = str(key).lower()
            if lowered in {"factory_token", "app_token", "token", "secret"} or any(
                marker in lowered for marker in ("token", "secret", "password", "api_key")
            ):
                secrets.add(value)
        return sorted(secrets, key=len, reverse=True)

    def _redact(self, text: Any, order: dict[str, Any] | None = None) -> str:
        cleaned = redact_text(str(text))
        for secret in self._world_secrets(order):
            if secret in cleaned:
                cleaned = cleaned.replace(secret, REDACTED)
        return cleaned

    def _warning(self, order: dict[str, Any] | None, message: Any) -> str:
        return self._redact(message, order)[:500]

    @staticmethod
    def _is_budget_error(exc: Exception) -> bool:
        if not isinstance(exc, WorldToolError):
            return False
        text = str(exc).lower()
        return any(
            marker in text
            for marker in (
                "budget",
                "exhaust",
                "maximum 60",
                "60 per order",
                "60 questions",
                "max questions",
                "too many questions",
                "question limit",
                "question_budget",
                "question budget",
                "quota",
            )
        )

    async def _retry_sleep(self, delay: float) -> None:
        await asyncio.sleep(delay)

    async def _call_with_retries(
        self,
        label: str,
        fn: Callable[[], Any],
        *,
        retry_tool_error: bool = True,
    ) -> Any:
        attempts = max(1, int(self.settings.world_retries))
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return await fn()
            except WorldToolError as exc:
                last_exc = exc
                if not retry_tool_error:
                    raise
                if attempt < attempts:
                    await self._retry_sleep(world_retry_delay(attempt))
            except Exception as exc:  # transport / protocol / client failure
                last_exc = exc
                if attempt < attempts:
                    await self._retry_sleep(world_retry_delay(attempt))
        assert last_exc is not None
        raise WorldClientError(f"{label} failed after retries: {last_exc}") from last_exc

    async def _record_event(
        self,
        order: dict[str, Any],
        event: str,
        *,
        data: Any = None,
        person_id: str | None = None,
        question: str | None = None,
        answer: str | None = None,
    ) -> int:
        return await self.evidence.record_conversation_event(
            run_id=order.get("run_id"),
            order_id=order.get("order_id"),
            event=event,
            data=data,
            person_id=person_id,
            question=question,
            answer=answer,
            virtual_now=order.get("virtual_now"),
        )

    @staticmethod
    def _extract_answer(result: Any) -> str:
        """Pull answer text from any world reply shape (direct or nested)."""
        text_fields = ("reply", "answer", "text", "message")
        container_fields = ("response", "data", "result", "payload", "value", "content")

        def pick(value: Any) -> str | None:
            if value is None:
                return None
            if isinstance(value, str):
                return value
            if isinstance(value, (int, float, bool)):
                return str(value)
            if isinstance(value, dict):
                for key in text_fields:
                    if key in value and value[key] is not None:
                        found = pick(value[key])
                        if found is not None:
                            return found
                for key in container_fields:
                    if key in value and value[key] is not None:
                        found = pick(value[key])
                        if found is not None:
                            return found
                return None
            if isinstance(value, (list, tuple)):
                for item in value:
                    found = pick(item)
                    if found is not None:
                        return found
                return None
            return str(value)

        extracted = pick(result)
        return extracted if extracted is not None else ""

    @staticmethod
    async def _fetch_brief(client: Any) -> Any:
        view_method = getattr(client, "view", None)
        if callable(view_method):
            return normalize_world_view(await view_method())
        brief_method = getattr(client, "world_brief", None)
        if callable(brief_method):
            raw = await brief_method()
            return normalize_world_view(raw)
        raise WorldClientError("world client has no view or world_brief method")

    @staticmethod
    async def _ask_client(client: Any, person_id: str, question: str) -> Any:
        ask_person = getattr(client, "ask_person", None)
        if callable(ask_person):
            try:
                return await ask_person(person_id, question)
            except TypeError:
                return await ask_person(persona_id=person_id, question=question)
        world_ask = getattr(client, "world_ask", None)
        if callable(world_ask):
            return await world_ask(person_id, question)
        raise WorldClientError("world client has no ask_person or world_ask method")

    @staticmethod
    def _clock_from_brief(brief: Any, order: dict[str, Any] | None = None) -> dict[str, Any] | None:
        clock = clock_from_view(brief)
        if clock is not None:
            return clock
        if isinstance(brief, dict):
            virtual_now = brief.get("virtual_now") or brief.get("clock_origin")
            phase = brief.get("phase")
            if virtual_now or phase:
                result: dict[str, Any] = {}
                if virtual_now:
                    result["virtual_now"] = str(virtual_now)
                if phase:
                    result["phase"] = str(phase)
                return result
        if isinstance(order, dict) and order.get("virtual_now"):
            return {"virtual_now": str(order["virtual_now"]), "phase": "order"}
        return None

    async def _fetch_clock(
        self, client: Any, *, brief: Any = None, order: dict[str, Any] | None = None
    ) -> Any:
        clock_method = getattr(client, "world_clock", None)
        if callable(clock_method):
            return await clock_method()
        derived = self._clock_from_brief(brief, order)
        if derived is not None:
            return derived
        view_method = getattr(client, "view", None)
        if callable(view_method):
            raw = await view_method()
            derived = self._clock_from_brief(normalize_world_view(raw), order)
            if derived is not None:
                return derived
        return None

    @staticmethod
    def _parse_policy_datetime(value: Any) -> datetime | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
            for fmt in (
                "%Y-%m-%d",
                "%Y/%m/%d",
                "%d %b %Y",
                "%d %B %Y",
                "%b %d, %Y",
                "%B %d, %Y",
                "%b %d %Y",
                "%B %d %Y",
            ):
                try:
                    parsed = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @classmethod
    def _policy_staleness(
        cls, updated: Any, virtual_now: Any, order: dict[str, Any] | None = None
    ) -> tuple[bool, int | None]:
        updated_dt = cls._parse_policy_datetime(updated)
        now_dt = cls._parse_policy_datetime(virtual_now)
        if now_dt is None and isinstance(order, dict):
            now_dt = cls._parse_policy_datetime(order.get("virtual_now"))
        if updated_dt is None:
            return True, None
        if now_dt is None:
            return False, None
        age_days = (now_dt - updated_dt).days
        return age_days > 180 or age_days < 0, age_days

    @classmethod
    def _policy_items(cls, raw: Any) -> list[dict[str, Any]]:
        if raw is None:
            return []
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return []
            try:
                parsed = json.loads(text)
            except ValueError:
                return [{"page_id": text, "title": text}]
            return cls._policy_items(parsed)
        if isinstance(raw, dict):
            for key in (
                "pages",
                "policies",
                "policy_pages",
                "items",
                "results",
                "data",
                "response",
                "result",
                "payload",
                "page",
                "policy",
            ):
                if key in raw and isinstance(raw[key], (list, tuple, dict)):
                    return cls._policy_items(raw[key])
            if isinstance(raw.get("ids"), (list, tuple)):
                return [
                    {"page_id": str(item), "title": str(item)}
                    for item in raw["ids"]
                    if str(item).strip()
                ]
            if any(
                key in raw
                for key in ("id", "page_id", "key", "slug", "title", "name")
            ):
                return [raw]
            mapped: list[dict[str, Any]] = []
            for key, value in raw.items():
                if not isinstance(key, str) or key.lower() in {
                    "ok",
                    "status",
                    "error",
                    "count",
                    "total",
                }:
                    continue
                if isinstance(value, dict):
                    item = copy.deepcopy(value)
                    item.setdefault("page_id", key)
                    item.setdefault("id", key)
                    mapped.append(item)
                elif isinstance(value, str) and value.strip():
                    mapped.append({"page_id": key, "title": value.strip()})
            return mapped
        if isinstance(raw, (list, tuple)):
            items: list[dict[str, Any]] = []
            for item in raw:
                if isinstance(item, dict):
                    items.append(item)
                elif isinstance(item, str) and item.strip():
                    items.append({"page_id": item.strip(), "title": item.strip()})
            return items
        return []

    @staticmethod
    def _policy_page_fields(
        raw: Any, fallback: dict[str, Any] | None = None
    ) -> tuple[str, str, str, str]:
        fallback = fallback or {}
        page = raw if isinstance(raw, dict) else {}
        for wrapper_key in ("data", "response", "result", "payload", "value", "page", "policy"):
            nested = page.get(wrapper_key)
            if (
                isinstance(nested, dict)
                and not any(
                    key in page
                    for key in (
                        "page_id",
                        "id",
                        "key",
                        "slug",
                        "title",
                        "name",
                        "content",
                        "text",
                        "body",
                        "last_updated",
                        "updated_at",
                    )
                )
            ):
                return DiscoveryEngine._policy_page_fields(nested, fallback)
        page_id = str(
            page.get("page_id")
            or page.get("id")
            or page.get("key")
            or page.get("slug")
            or fallback.get("page_id")
            or ""
        ).strip()
        title = str(
            page.get("title")
            or page.get("name")
            or fallback.get("title")
            or page_id
            or "policy page"
        ).strip()
        updated = str(
            page.get("last_updated")
            or page.get("lastUpdated")
            or page.get("updated_at")
            or page.get("updatedAt")
            or page.get("updated")
            or page.get("date")
            or page.get("modified_at")
            or page.get("modified")
            or fallback.get("last_updated")
            or ""
        ).strip()
        text = ""
        for key in ("text", "body", "content", "markdown", "summary", "description"):
            value = page.get(key)
            if isinstance(value, str) and value.strip():
                text = value.strip()
                break
        if not text and isinstance(page.get("page"), dict):
            return DiscoveryEngine._policy_page_fields(page["page"], fallback)
        return page_id, title, updated, text

    async def _call_policy_tool(
        self, client: Any, name: str, arguments: dict[str, Any]
    ) -> Any:
        call_tool = getattr(client, "call_tool", None)
        if callable(call_tool):
            result = call_tool(name, arguments)
            if inspect.isawaitable(result):
                result = await result
            return result
        direct = getattr(client, name, None)
        if callable(direct):
            result = direct(**arguments) if arguments else direct()
            if inspect.isawaitable(result):
                result = await result
            return result
        raise WorldClientError(f"world tool {name} unavailable")

    async def _load_policy_pages(
        self,
        client: Any,
        order: dict[str, Any],
        tools: list[dict[str, Any]] | None,
        warnings: list[str],
    ) -> tuple[list[dict[str, Any]], list[int]]:
        world = order.get("world") if isinstance(order, dict) else None
        if not isinstance(world, dict) or not str(world.get("factory_token") or "").strip():
            return [], []
        tool_names = {
            str(tool.get("name"))
            for tool in (tools or [])
            if isinstance(tool, dict) and tool.get("name")
        }
        if "policy_list" not in tool_names:
            return [], []
        if not callable(getattr(client, "call_tool", None)) and not callable(
            getattr(client, "policy_list", None)
        ):
            return [], []
        try:
            raw_list = await self._call_with_retries(
                "world_policy_list",
                lambda: self._call_policy_tool(client, "policy_list", {}),
            )
        except Exception as exc:
            warnings.append(self._warning(order, f"world_policy_list failed: {exc}"))
            return [], []
        raw_items = self._policy_items(raw_list)
        list_pages: list[dict[str, Any]] = []
        for item in raw_items[:20]:
            page_id, title, updated, text = self._policy_page_fields(item)
            if not page_id and not title:
                continue
            list_pages.append(
                {
                    "page_id": page_id or title,
                    "title": title or page_id,
                    "last_updated": updated,
                    "text": text,
                }
            )
        list_cid = await self._record_event(
            order,
            "world_policy_list",
            data={
                "pages": [
                    {
                        "page_id": page.get("page_id"),
                        "title": page.get("title"),
                        "last_updated": page.get("last_updated"),
                    }
                    for page in list_pages
                ]
            },
        )
        cids: list[int] = [list_cid]
        pages: list[dict[str, Any]] = []
        virtual_now = order.get("virtual_now")
        for item in list_pages[:12]:
            page_id = str(item.get("page_id") or "").strip()
            title = str(item.get("title") or page_id or "policy page").strip()
            updated = str(item.get("last_updated") or "").strip()
            text = str(item.get("text") or "").strip()
            read_cid: int | None = None
            read_ok = False
            if "policy_read" in tool_names and page_id:
                try:
                    raw_page = await self._call_with_retries(
                        "world_policy_read",
                        lambda pid=page_id: self._call_policy_tool(
                            client, "policy_read", {"page_id": pid}
                        ),
                    )
                except Exception as exc:
                    warnings.append(
                        self._warning(
                            order, f"world_policy_read failed for {page_id}: {exc}"
                        )
                    )
                    raw_page = None
                else:
                    read_ok = True
                    nested = self._policy_items(raw_page)
                    source = nested[0] if nested else raw_page
                    raw_id, raw_title, raw_updated, raw_text = self._policy_page_fields(
                        source, item
                    )
                    if raw_title and raw_title != page_id:
                        title = raw_title
                    if raw_updated:
                        updated = raw_updated
                    if raw_text:
                        text = raw_text
                    stale_tmp, _ = self._policy_staleness(updated, virtual_now, order)
                    read_cid = await self._record_event(
                        order,
                        "world_policy_read",
                        data={
                            "page_id": page_id,
                            "title": title,
                            "last_updated": updated,
                            "stale": stale_tmp,
                            "page": raw_page,
                        },
                    )
                    cids.append(read_cid)
            stale, age_days = self._policy_staleness(updated, virtual_now, order)
            page_entry: dict[str, Any] = {
                "page_id": page_id,
                "title": title,
                "last_updated": updated,
                "stale": stale,
                "age_days": age_days,
                "read": read_ok,
                "needs_confirmation": True,
                "list_conversation_id": list_cid,
                "text": text[:500],
            }
            if read_cid is not None:
                page_entry["read_conversation_id"] = read_cid
            pages.append(page_entry)
        return pages, cids

    @staticmethod
    def _normalize_tools(raw: Any) -> list[dict[str, Any]]:
        if isinstance(raw, dict):
            items = raw.get("tools")
        else:
            items = raw
        if not isinstance(items, (list, tuple)):
            return []
        normalized: list[dict[str, Any]] = []
        for tool in items:
            if not isinstance(tool, dict):
                if hasattr(tool, "model_dump"):
                    try:
                        tool = tool.model_dump(by_alias=True)
                    except Exception:
                        continue
                else:
                    continue
            name = tool.get("name") or tool.get("tool") or tool.get("id")
            if not name:
                continue
            schema = tool.get("inputSchema")
            if schema is None:
                schema = tool.get("input_schema")
            if schema is None:
                schema = tool.get("schema", {})
            if schema is None:
                schema = {}
            normalized.append(
                {
                    "name": str(name),
                    "description": str(tool.get("description") or ""),
                    "input_schema": copy.deepcopy(schema),
                }
            )
        return normalized

    async def _ask_world(
        self,
        client: Any,
        order: dict[str, Any],
        *,
        person_id: str,
        question: str,
        event_data: dict[str, Any],
    ) -> tuple[str, int]:
        question_text = str(question or "")
        if len(question_text) > 500:
            question_text = question_text[:500]
        result = await self._call_with_retries(
            "world_ask",
            lambda: self._ask_client(client, person_id, question_text),
            retry_tool_error=False,
        )
        answer_text = self._extract_answer(result)
        conversation_id = await self._record_event(
            order,
            "world_ask",
            data=event_data,
            person_id=person_id,
            question=question_text,
            answer=answer_text,
        )
        return answer_text, conversation_id

    @staticmethod
    def _halden_context_text(order: dict[str, Any], brief: Any) -> str:
        parts: list[str] = []

        def add(value: Any) -> None:
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())

        if isinstance(order, dict):
            for key in ("client_name", "request_text", "scenario_id", "scenario", "title"):
                add(order.get(key))
        if isinstance(brief, dict):
            for key in ("client_name", "request_text"):
                add(brief.get(key))
            scenario = brief.get("scenario")
            if isinstance(scenario, dict):
                for key in ("id", "title", "request_text", "client_name"):
                    add(scenario.get(key))
            else:
                add(scenario)
        return " ".join(parts)

    @staticmethod
    def _is_unknown_persona_error(exc: Exception) -> bool:
        text = str(exc).lower()
        if "persona" not in text and "person" not in text:
            return False
        return any(
            marker in text
            for marker in (
                "unknown",
                "not found",
                "invalid",
                "does not exist",
                "no such",
                "unrecognized",
            )
        )

    async def _fallback_change_stakeholder(
        self,
        client: Any,
        order: dict[str, Any],
        current_stakeholders: list[Stakeholder],
        *,
        role: Any,
        category: Any,
    ) -> Stakeholder | None:
        fresh_by_id = {s.person_id: s for s in current_stakeholders}
        try:
            brief = await self._call_with_retries(
                "world_brief", lambda: self._fetch_brief(client)
            )
        except Exception:
            brief = None
        else:
            if brief is not None:
                await self._record_event(order, "world_brief", data=brief)
                for item in stakeholders_from_brief(brief):
                    fresh_by_id.setdefault(item.person_id, item)
        fresh = list(fresh_by_id.values())
        if not fresh:
            return None
        role_text = str(role or "").lower().replace("-", " ")
        hint: str | None = None
        if any(word in role_text for word in ("financ", "billing", "payment", "account", "approval")):
            hint = "tomas"
        elif any(word in role_text for word in ("support", "service", "care")):
            hint = "ivy"
        elif any(word in role_text for word in ("it", "engineer", "tech", "system", "platform", "data")):
            hint = "sam"
        elif any(
            word in role_text
            for word in ("operation", "head", "manager", "director", "owner", "escalat")
        ):
            hint = "rosa"
        if hint is None and category is not None:
            category_text = str(category)
            if category_text in ("financial_rules", "approvals"):
                hint = "tomas"
            elif category_text in ("communications", "eligibility", "exceptions"):
                hint = "ivy"
            elif category_text in (
                "integrations",
                "failures",
                "duplicate_events",
                "scheduled_work",
            ):
                hint = "sam"
            elif category_text in (
                "business_objectives",
                "escalation",
                "inputs",
                "changes",
            ):
                hint = "rosa"
        if hint and hint in fresh_by_id:
            return fresh_by_id[hint]
        if category is not None:
            routed = route_category(str(category), fresh)
            if routed is not None:
                return routed
        return fresh[0]

    def _ask_failure_warning(
        self, order: dict[str, Any], person_id: str, exc: Exception
    ) -> str:
        return self._warning(order, f"world_ask failed for {person_id}: {exc}")

    @staticmethod
    def _dedupe_defaults(defaults: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        for item in defaults:
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            item_key = item.get("key")
            if item_id is not None and str(item_id) in seen_ids:
                continue
            if item_key is not None and str(item_key) in seen_keys:
                continue
            if item_id is not None:
                seen_ids.add(str(item_id))
            if item_key is not None:
                seen_keys.add(str(item_key))
            result.append(copy.deepcopy(item))
        return result

    @staticmethod
    def _dedupe_objectives(objectives: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in objectives:
            if not isinstance(item, dict):
                continue
            statement = str(item.get("statement") or "").strip()
            normalized = " ".join(statement.lower().split())
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            cloned = copy.deepcopy(item)
            cloned["id"] = f"OBJ{len(result) + 1}"
            result.append(cloned)
        return result

    async def _sync_traceability(
        self,
        mold: dict[str, Any],
        warnings: list[str],
        order: dict[str, Any],
    ) -> None:
        known_ids = {int(row["id"]) for row in await self.db.list_conversations()}
        problems = validate_mold_traceability(mold, known_conversation_ids=known_ids)
        if not problems:
            return
        discovery = mold.get("discovery")
        if not isinstance(discovery, dict):
            discovery = {}
            mold["discovery"] = discovery
        mold_warnings = discovery.get("warnings")
        if not isinstance(mold_warnings, list):
            mold_warnings = []
            discovery["warnings"] = mold_warnings
        for problem in problems:
            message = self._warning(order, f"mold traceability: {problem}")
            if message not in warnings:
                warnings.append(message)
            if message not in mold_warnings:
                mold_warnings.append(message)

    async def _create_client(
        self, order: dict[str, Any]
    ) -> tuple[Any | None, str | None]:
        world = order.get("world") or {}
        mcp_url = world.get("mcp_url") if isinstance(world, dict) else None
        if not mcp_url:
            return None, "no world mcp_url provided"
        try:
            client = self.client_factory(order)
        except Exception as exc:
            return None, f"world client unavailable: {exc}"
        if client is None:
            return None, "world client unavailable"
        return client, None

    # ---------------------------------------------------------- new product

    async def _discover_new(self, order: dict[str, Any]) -> dict[str, Any]:
        order_id = order.get("order_id")
        warnings: list[str] = []
        decision_basis: list[dict[str, Any]] = []
        answer_counts: dict[str, int] = {}
        clock: Any = None
        policy_pages: list[dict[str, Any]] = []
        policy_cids: list[int] = []

        def note_basis(
            decision: str,
            basis: str,
            *,
            category: str | None = None,
            conversation_id: int | None = None,
            person_id: str | None = None,
            **extra: Any,
        ) -> None:
            entry: dict[str, Any] = {
                "decision": str(decision),
                "basis": str(basis),
            }
            if category is not None:
                entry["category"] = category
            if conversation_id is not None:
                entry["conversation_id"] = conversation_id
            if person_id is not None:
                entry["person_id"] = person_id
            for key, value in extra.items():
                if value is not None:
                    entry[key] = value
            decision_basis.append(entry)
            logger.info(
                "discovery_decision order=%s decision=%s category=%s "
                "conversation_id=%s basis=%s",
                order_id,
                decision,
                category,
                conversation_id,
                basis,
                extra={
                    "order_id": order_id,
                    "decision": decision,
                    "category": category,
                    "conversation_id": conversation_id,
                    "person_id": person_id,
                    "basis": str(basis),
                },
            )

        existing_rows = await self.db.list_conversations(order_id)
        existing_ask_rows = [
            row
            for row in existing_rows
            if row.get("person_id") is not None and row.get("question") is not None
        ]
        already_asked: set[tuple[str, str]] = {
            (str(row["person_id"]), self._norm_question(row["question"]))
            for row in existing_ask_rows
        }
        existing_ask_count = len(existing_ask_rows)

        brief: Any = None
        brief_cid: int | None = None
        brief_event = "client_request"
        clock_cid: int | None = None
        tools: list[dict[str, Any]] | None = None
        tools_cid: int | None = None
        client: Any | None = None

        client, client_error = await self._create_client(order)
        if client is None:
            reason_detail = client_error or "world unavailable"
            warnings.append(
                self._warning(order, f"world unavailable: {reason_detail}")
            )
            brief_event = "client_request"
            brief_cid = await self._record_event(
                order,
                "client_request",
                data={
                    "request_text": order.get("request_text"),
                    "reason": "world unavailable",
                },
            )
        else:
            try:
                brief = await self._call_with_retries(
                    "world_brief", lambda: self._fetch_brief(client)
                )
            except Exception as exc:
                message = self._warning(
                    order, f"world unavailable during discovery: {exc}"
                )
                logger.error(
                    "discovery_world_unavailable",
                    extra={"order_id": order_id, "error": message},
                )
                raise WorldClientError(message) from exc
            else:
                brief_event = "world_brief"
                brief_cid = await self._record_event(
                    order, "world_brief", data=brief
                )
                try:
                    clock = await self._call_with_retries(
                        "world_clock",
                        lambda: self._fetch_clock(client, brief=brief, order=order),
                    )
                except Exception as exc:
                    warnings.append(self._warning(order, f"world_clock failed: {exc}"))
                else:
                    if clock:
                        clock_cid = await self._record_event(
                            order, "world_clock", data=clock
                        )
                list_tools = getattr(client, "list_tools", None)
                if callable(list_tools):
                    try:
                        raw_tools = await self._call_with_retries(
                            "world_tools", list_tools
                        )
                    except Exception as exc:
                        warnings.append(
                            self._warning(order, f"world_tools failed: {exc}")
                        )
                    else:
                        tools = self._normalize_tools(raw_tools)
                        tools_cid = await self._record_event(
                            order, "world_tools", data={"tools": tools}
                        )
                try:
                    policy_pages, policy_cids = await self._load_policy_pages(
                        client, order, tools, warnings
                    )
                except Exception as exc:
                    warnings.append(
                        self._warning(order, f"world_policy failed: {exc}")
                    )
                    policy_pages, policy_cids = [], []
                for page in policy_pages:
                    note_basis(
                        "policy_page_checked",
                        (
                            f"public policy page {page.get('page_id')!r} "
                            f"last_updated={page.get('last_updated') or 'missing'} "
                            f"stale={str(bool(page.get('stale'))).lower()} "
                            f"age_days={page.get('age_days')}; "
                            "confirmation with people required before relying on it"
                        ),
                        conversation_id=page.get("read_conversation_id")
                        or page.get("list_conversation_id"),
                    )

        request_text = order.get("request_text")
        if request_text is None and isinstance(brief, dict):
            request_text = brief.get("request_text")
        request_text = str(request_text or "")

        stakeholders = (
            stakeholders_from_brief(brief) if brief is not None else []
        )
        stakeholder_by_id = {s.person_id: s for s in stakeholders}
        coverage = CoverageMatrix()
        budget = QuestionBudget(already_asked=existing_ask_count)
        answers: list[dict[str, Any]] = []
        primary_people: dict[str, str] = {}
        questions_asked = 0
        world_budget_exhausted = False
        halden_context = self._halden_context_text(order, brief)
        targeted_plan_used = uses_targeted_plan(
            stakeholders, context_text=halden_context
        )
        domain_plan_used = uses_domain_role_plan(
            stakeholders, context_text=halden_context
        )
        virtual_now = order.get("virtual_now")
        if not virtual_now and isinstance(clock, dict):
            virtual_now = clock.get("virtual_now")

        async def handle_planned(
            planned: Any,
            *,
            extra_data: dict[str, Any] | None = None,
        ) -> bool:
            nonlocal questions_asked, world_budget_exhausted
            if world_budget_exhausted:
                return False
            if client is None:
                return False
            person_id = str(planned.person_id)
            question = str(planned.question)
            key = (person_id, self._norm_question(question))
            if key in already_asked:
                return True
            stage = planned.stage
            if not budget.can_ask(stage):
                return True
            category = planned.category
            topic = planned.topic if planned.topic is not None else category
            stakeholder = stakeholder_by_id.get(person_id)
            person_name = stakeholder.name if stakeholder is not None else person_id
            role = stakeholder.role if stakeholder is not None else ""
            event_data: dict[str, Any] = {
                "category": category,
                "stage": stage,
                "topic": topic,
                "plan": "targeted" if targeted_plan_used else "generic",
                "person_name": person_name,
                "role": role,
            }
            if planned_basis := getattr(planned, "basis", None):
                event_data["basis"] = str(planned_basis)
            if extra_data:
                event_data.update(extra_data)
            try:
                answer_text, cid = await self._ask_world(
                    client,
                    order,
                    person_id=person_id,
                    question=question,
                    event_data=event_data,
                )
            except Exception as exc:
                warnings.append(self._ask_failure_warning(order, person_id, exc))
                if self._is_budget_error(exc):
                    world_budget_exhausted = True
                    return False
                if category is not None:
                    coverage.record_answer(
                        category,
                        person_id=person_id,
                        question=question,
                        answer="",
                        conversation_id=None,
                        stage=stage,
                    )
                return True

            budget.record(stage)
            questions_asked += 1
            already_asked.add(key)
            normalized_answer = " ".join(str(answer_text).lower().split())
            answer_counts[normalized_answer] = answer_counts.get(normalized_answer, 0) + 1
            repeated_generic = (
                answer_counts[normalized_answer] > 1
                and is_generic_reply(answer_text)
            )
            if category is not None:
                status = coverage.record_answer(
                    category,
                    person_id=person_id,
                    question=question,
                    answer=answer_text,
                    conversation_id=cid,
                    stage=stage,
                )
                reason = non_substantive_reason(answer_text)
                if repeated_generic:
                    reason = reason or "repeated_generic_reply"
                basis_text = (
                    f"answer from {person_id} in conversation #{cid} classified "
                    f"{status} for {category}; reason={reason or 'substantive'}; "
                    f"seen {answer_counts[normalized_answer]} time(s); "
                    f"question_basis={getattr(planned, 'basis', None) or 'generic'}"
                )
                note_basis(
                    "category_answer",
                    basis_text,
                    category=category,
                    conversation_id=cid,
                    person_id=person_id,
                    status=status,
                    reason=reason,
                    repeated_generic=repeated_generic,
                )
            else:
                status = "role"
                covered_categories: list[str] = []
                for cat in list(coverage.categories):
                    if coverage.entries[cat].status not in ("pending", "partial"):
                        continue
                    classified = classify_answer(cat, answer_text)
                    if classified in ("covered", "partial"):
                        coverage.record_answer(
                            cat,
                            person_id=person_id,
                            question=question,
                            answer=answer_text,
                            conversation_id=cid,
                            stage=stage,
                        )
                        covered_categories.append(f"{cat}:{classified}")
                note_basis(
                    "role_answer",
                    (
                        f"answer from {person_id} in conversation #{cid} for "
                        f"{topic}; categories={','.join(covered_categories) or 'none'}; "
                        f"reason={non_substantive_reason(answer_text) or 'substantive'}; "
                        f"question_basis={getattr(planned, 'basis', None) or 'generic'}"
                    ),
                    conversation_id=cid,
                    person_id=person_id,
                    status=", ".join(covered_categories) or "unanswered",
                )
            answers.append(
                {
                    "person_id": person_id,
                    "person_name": person_name,
                    "role": role,
                    "category": category,
                    "stage": stage,
                    "topic": topic,
                    "question": question,
                    "answer": answer_text,
                    "conversation_id": cid,
                    "status": status,
                }
            )
            return True

        if client is not None:
            planned_initial = plan_initial_questions(
                stakeholders,
                budget,
                already_asked=already_asked,
                context_text=halden_context,
                request_text=request_text,
                tools=tools,
                policy_pages=policy_pages,
                virtual_now=str(virtual_now) if virtual_now else None,
            )
            for planned in planned_initial:
                if world_budget_exhausted:
                    break
                if planned.category is not None:
                    primary_people.setdefault(
                        planned.category, str(planned.person_id)
                    )
                if not await handle_planned(planned):
                    break

            if not world_budget_exhausted and not targeted_plan_used:
                uncovered = coverage.uncovered()
                if uncovered and stakeholders:
                    if domain_plan_used:
                        planned_followups = plan_domain_followup_questions(
                            uncovered,
                            stakeholders,
                            budget,
                            already_asked=already_asked,
                            primary_people=primary_people,
                            request_text=request_text,
                            tools=tools,
                            policy_pages=policy_pages,
                        )
                    else:
                        planned_followups = plan_followup_questions(
                            uncovered,
                            stakeholders,
                            budget,
                            already_asked=already_asked,
                            primary_people=primary_people,
                        )
                    for planned in planned_followups:
                        if world_budget_exhausted:
                            break
                        if not await handle_planned(
                            planned,
                            extra_data={"followup_for": planned.category},
                        ):
                            break

        rule_lists: list[list[dict[str, Any]]] = []
        for answer in answers:
            if is_refusal(answer["answer"]):
                note_basis(
                    "rule_extraction_skipped",
                    (
                        f"answer in conversation #{answer['conversation_id']} is "
                        f"unresolved ({non_substantive_reason(answer['answer']) or 'refusal'}); "
                        "no rule retained"
                    ),
                    category=answer.get("category"),
                    conversation_id=answer.get("conversation_id"),
                    person_id=answer.get("person_id"),
                )
                continue
            candidates = extract_rule_candidates(
                answer["answer"],
                conversation_id=answer["conversation_id"],
                person_id=answer["person_id"],
                person_name=answer["person_name"],
                role=answer["role"],
                question=answer["question"],
            )
            if candidates:
                note_basis(
                    "rules_retained",
                    (
                        f"retained {len(candidates)} rule candidate(s) from "
                        f"conversation #{answer['conversation_id']} with source and "
                        f"reason {answer['person_name']}:{answer['question']!r}"
                    ),
                    category=answer.get("category"),
                    conversation_id=answer.get("conversation_id"),
                    person_id=answer.get("person_id"),
                )
            rule_lists.append(candidates)
        merged_rules = merge_rule_lists(rule_lists)

        brief_source = {
            "conversation_id": brief_cid,
            "event": brief_event,
        }
        request_reason = f"Client request recorded in conversation #{brief_cid}"
        objectives: list[dict[str, Any]] = []
        if request_text.strip():
            objectives.extend(
                extract_objectives(
                    request_text,
                    source=copy.deepcopy(brief_source),
                    reason=request_reason,
                )
            )
        for answer in answers:
            if is_refusal(answer["answer"]):
                continue
            answer_source = {
                "person": answer["person_id"],
                "person_name": answer["person_name"],
                "conversation_id": answer["conversation_id"],
                "event": "world_ask",
            }
            objectives.extend(
                extract_objectives(
                    answer["answer"],
                    source=answer_source,
                    reason=(
                        f"Stated by {answer['person_name']} in "
                        f"conversation #{answer['conversation_id']}"
                    ),
                )
            )
        objectives = self._dedupe_objectives(objectives)

        delivery_texts: list[tuple[str, dict[str, Any], str]] = []
        if request_text.strip():
            delivery_texts.append(
                (request_text, copy.deepcopy(brief_source), request_reason)
            )
        if isinstance(brief, dict):
            scenario = brief.get("scenario") if isinstance(brief.get("scenario"), dict) else {}
            instruction = (
                brief.get("instruction_md")
                or scenario.get("instruction_md")
                or scenario.get("instructionMd")
                or ""
            )
            if isinstance(instruction, str) and instruction.strip():
                delivery_texts.append(
                    (
                        instruction,
                        copy.deepcopy(brief_source),
                        f"Scenario instruction recorded in conversation #{brief_cid}",
                    )
                )
            declared = brief.get("delivery_types")
            if isinstance(declared, list):
                for entry in declared:
                    if isinstance(entry, dict):
                        kind = str(entry.get("kind") or entry.get("name") or "").strip()
                        description = str(entry.get("description") or "").strip()
                    elif isinstance(entry, str):
                        kind = entry.strip()
                        description = ""
                    else:
                        continue
                    if kind:
                        text = f"The event kind is {kind}."
                        if description:
                            text += f" {description}"
                        delivery_texts.append(
                            (
                                text,
                                copy.deepcopy(brief_source),
                                f"Declared delivery kind in conversation #{brief_cid}",
                            )
                        )
        for answer in answers:
            if is_refusal(answer["answer"]):
                continue
            delivery_texts.append(
                (
                    answer["answer"],
                    {
                        "person": answer["person_id"],
                        "person_name": answer["person_name"],
                        "conversation_id": answer["conversation_id"],
                        "event": "world_ask",
                    },
                    (
                        f"Stated by {answer['person_name']} in "
                        f"conversation #{answer['conversation_id']}"
                    ),
                )
            )
        delivery_types = extract_delivery_types(delivery_texts)

        defaults: list[dict[str, Any]] = []
        for item in general_defaults():
            defaults.append(item)
        for category in coverage.uncovered():
            default = default_for_category(category)
            entry = coverage.entries.get(category)
            status = entry.status if entry is not None else "pending"
            coverage.mark_defaulted(
                category,
                [default["id"]],
                reason=(
                    f"No stakeholder answer covered {category}; "
                    f"marked default {default['id']}"
                ),
            )
            note_basis(
                "default_applied",
                (
                    f"category {category} was {status} after {questions_asked} "
                    f"question(s); marked {default['id']} with rationale and risk"
                ),
                category=category,
                default_id=default["id"],
            )
            defaults.append(default)
        defaults = self._dedupe_defaults(defaults)
        if not coverage.is_sufficient():
            for category in coverage.uncovered():
                default = default_for_category(category)
                coverage.mark_defaulted(
                    category,
                    [default["id"]],
                    reason=f"No stakeholder answer covered {category}",
                )
                note_basis(
                    "default_applied",
                    (
                        f"category {category} remained unresolved after followups; "
                        f"marked {default['id']} with rationale and risk"
                    ),
                    category=category,
                    default_id=default["id"],
                )
                defaults.append(default)
            defaults = self._dedupe_defaults(defaults)

        version = compute_next_version("new_product", None, None)
        mold = build_initial_mold(
            order=order,
            version=version,
            brief=brief,
            brief_conversation_id=brief_cid,
            tools=tools,
            tools_conversation_id=tools_cid,
            answers=answers,
            rules=merged_rules,
            objectives=objectives,
            delivery_types=delivery_types,
            coverage=coverage.summary(),
            defaults=defaults,
            warnings=warnings,
            now=None,
        )
        refs = set(mold.get("conversation_refs") or [])
        if clock_cid is not None:
            refs.add(clock_cid)
        for policy_cid in policy_cids:
            if policy_cid is not None:
                refs.add(policy_cid)
        mold["conversation_refs"] = sorted(int(cid) for cid in refs)
        discovery = mold.get("discovery")
        if not isinstance(discovery, dict):
            discovery = {}
            mold["discovery"] = discovery
        discovery["decision_basis"] = copy.deepcopy(decision_basis)
        if policy_pages:
            discovery["policy_pages"] = [
                {
                    key: copy.deepcopy(value)
                    for key, value in page.items()
                    if key != "text"
                }
                | {"text_excerpt": str(page.get("text") or "")[:200]}
                for page in policy_pages
            ]
        await self._sync_traceability(mold, warnings, order)
        row = await self.db.save_mold(
            product_id=order["product_id"],
            version=version,
            content=mold,
        )
        details = {
            "mode": "discovery",
            "questions_asked": questions_asked,
            "mold_version": version,
            "mold_id": row.get("id"),
            "rule_count": len(mold.get("rules") or []),
            "default_count": len(mold.get("defaults_and_assumptions") or []),
            "coverage": mold.get("discovery", {}).get("coverage", {}),
            "conversation_ids": list(mold.get("conversation_refs") or []),
            "warnings": list(warnings),
            "policy_pages": [
                {
                    "page_id": page.get("page_id"),
                    "title": page.get("title"),
                    "last_updated": page.get("last_updated"),
                    "stale": page.get("stale"),
                    "read": page.get("read"),
                }
                for page in policy_pages
            ],
            "decision_basis_count": len(decision_basis),
        }
        logger.info(
            "discovery_completed",
            extra={
                "order_id": order_id,
                "version": version,
                "questions_asked": questions_asked,
                "rules": details["rule_count"],
                "defaults": details["default_count"],
                "warnings": len(warnings),
            },
        )
        return details

    # --------------------------------------------------------------- change

    @staticmethod
    def _unresolved_topic_entry(
        meta: dict[str, Any], conversation_id: int | None, role: str | None = None
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "topic": meta.get("topic"),
            "category": meta.get("category"),
            "person_id": meta.get("person_id"),
            "person_name": meta.get("person_name"),
            "question": meta.get("question"),
            "conversation_id": conversation_id,
            "resolution_rule": copy.deepcopy(meta.get("resolution_rule")),
        }
        if role:
            entry["role"] = role
        return entry

    async def _discover_change(self, order: dict[str, Any]) -> dict[str, Any]:
        order_id = order.get("order_id")
        warnings: list[str] = []
        change_text = str(order.get("request_text") or "")

        change_cid = await self._record_event(
            order,
            "change_order_received",
            data={
                "request_text": order.get("request_text"),
                "product_id": order.get("product_id"),
            },
        )

        previous_row = await self.db.get_latest_mold(order["product_id"])
        previous_mold = previous_row.get("content") if previous_row else None
        active = await self.db.get_active_release(order["product_id"])
        active_version = active.get("version") if active else None
        version = compute_next_version("change", previous_mold, active_version)

        existing_rows = await self.db.list_conversations(order_id)
        existing_ask_rows = [
            row
            for row in existing_rows
            if row.get("person_id") is not None and row.get("question") is not None
        ]
        already_asked: set[tuple[str, str]] = {
            (str(row["person_id"]), self._norm_question(row["question"]))
            for row in existing_ask_rows
        }
        existing_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for row in existing_ask_rows:
            key = (str(row["person_id"]), self._norm_question(row["question"]))
            existing_by_key.setdefault(key, row)

        stakeholders: list[Stakeholder] = []
        if isinstance(previous_mold, dict):
            previous_stakeholders = previous_mold.get("stakeholders")
            if isinstance(previous_stakeholders, list) and previous_stakeholders:
                stakeholders = stakeholders_from_brief(
                    {"people": previous_stakeholders}
                )

        client, client_error = await self._create_client(order)

        if not stakeholders and client is not None:
            try:
                brief = await self._call_with_retries(
                    "world_brief", lambda: self._fetch_brief(client)
                )
            except Exception as exc:
                warnings.append(self._warning(order, f"world_brief failed: {exc}"))
            else:
                await self._record_event(order, "world_brief", data=brief)
                stakeholders = stakeholders_from_brief(brief)
        stakeholder_by_id = {s.person_id: s for s in stakeholders}

        metas = plan_change_questions(change_text, previous_mold or {}, stakeholders)
        budget = QuestionBudget(already_asked=len(existing_ask_rows))
        followups: list[dict[str, Any]] = []
        unresolved_topics: list[dict[str, Any]] = []
        change_defaults: list[dict[str, Any]] = []
        questions_asked = 0
        world_budget_exhausted = False
        warned_world_unavailable = False

        if client is None and (metas or not stakeholders):
            detail = client_error or "no world mcp_url provided"
            warnings.append(
                self._warning(order, f"world unavailable: {detail}")
            )
            warned_world_unavailable = True

        for meta in metas:
            person_id = meta.get("person_id")
            if not person_id:
                continue
            person_id_text = str(person_id)
            question = str(meta.get("question") or "")
            category = meta.get("category")
            topic = meta.get("topic") or category or "change"
            stage = meta.get("stage") or "contradictions_followups"
            stakeholder = stakeholder_by_id.get(person_id_text)
            role = stakeholder.role if stakeholder is not None else meta.get("role")
            key = (person_id_text, self._norm_question(question))

            def add_unresolved(
                *, conversation_id: int | None, answer: str | None = None
            ) -> None:
                unresolved_topics.append(
                    self._unresolved_topic_entry(meta, conversation_id, role=role)
                )
                default_meta = dict(meta)
                default_meta["conversation_id"] = conversation_id
                if answer is not None:
                    default_meta["answer"] = answer
                default_entry = default_for_topic(
                    str(topic),
                    default_meta,
                    change_text,
                    previous_mold,
                )
                change_defaults.append(default_entry)
                logger.info(
                    "discovery_decision order=%s decision=%s category=%s "
                    "conversation_id=%s basis=%s",
                    order_id,
                    "change_topic_unresolved",
                    category,
                    conversation_id,
                    (
                        f"topic={topic} had no resolved answer; marked default "
                        f"{default_entry.get('id')} with rationale and risk"
                    ),
                    extra={
                        "order_id": order_id,
                        "decision": "change_topic_unresolved",
                        "category": category,
                        "conversation_id": conversation_id,
                        "basis": (
                            f"topic={topic} had no resolved answer; marked default "
                            f"{default_entry.get('id')}"
                        ),
                    },
                )

            if world_budget_exhausted:
                add_unresolved(conversation_id=None)
                continue

            if key in already_asked:
                existing = existing_by_key.get(key)
                if existing is not None and existing.get("answer") is not None:
                    answer_text = str(existing.get("answer") or "")
                    existing_cid = (
                        int(existing["id"])
                        if existing.get("id") is not None
                        else None
                    )
                    resolution = resolve_followup(meta, answer_text)
                    resolved_flag = bool(resolution) and (
                        resolution.get("resolved", True)
                        if isinstance(resolution, dict)
                        else True
                    )
                    followups.append(
                        {
                            **copy.deepcopy(meta),
                            "role": role,
                            "answer": answer_text,
                            "conversation_id": existing_cid,
                            "resolved": resolved_flag,
                            "resolution": resolution,
                            "status": "covered" if resolved_flag else "unanswered",
                        }
                    )
                    if not resolved_flag:
                        add_unresolved(
                            conversation_id=existing_cid, answer=answer_text
                        )
                else:
                    add_unresolved(conversation_id=None)
                continue

            if client is None:
                if not warned_world_unavailable:
                    detail = client_error or "no world mcp_url provided"
                    warnings.append(
                        self._warning(order, f"world unavailable: {detail}")
                    )
                    warned_world_unavailable = True
                add_unresolved(conversation_id=None)
                continue

            if not budget.can_ask(stage):
                warnings.append(
                    self._warning(
                        order,
                        f"world unavailable: question budget exhausted before {topic}",
                    )
                )
                add_unresolved(conversation_id=None)
                continue

            try:
                answer_text, cid = await self._ask_world(
                    client,
                    order,
                    person_id=person_id_text,
                    question=question,
                    event_data={
                        "category": category,
                        "stage": stage,
                        "topic": meta.get("topic"),
                        "source": "change_order",
                        "person_name": meta.get("person_name"),
                        "role": role,
                    },
                )
            except Exception as exc:
                fallback_used = False
                if client is not None and self._is_unknown_persona_error(exc):
                    fallback = await self._fallback_change_stakeholder(
                        client,
                        order,
                        stakeholders,
                        role=role,
                        category=category,
                    )
                    if fallback is not None and fallback.person_id != person_id_text:
                        try:
                            answer_text, cid = await self._ask_world(
                                client,
                                order,
                                person_id=fallback.person_id,
                                question=question,
                                event_data={
                                    "category": category,
                                    "stage": stage,
                                    "topic": meta.get("topic"),
                                    "source": "change_order",
                                    "person_name": fallback.name,
                                    "role": fallback.role,
                                    "fallback_from": person_id_text,
                                },
                            )
                        except Exception as retry_exc:
                            exc = retry_exc
                        else:
                            fallback_used = True
                            already_asked.add(
                                (fallback.person_id, self._norm_question(question))
                            )
                            person_id_text = fallback.person_id
                            stakeholder = fallback
                            role = fallback.role
                            stakeholder_by_id[person_id_text] = fallback
                            meta = {
                                **meta,
                                "person_id": fallback.person_id,
                                "person_name": fallback.name,
                            }
                if not fallback_used:
                    warnings.append(
                        self._ask_failure_warning(order, person_id_text, exc)
                    )
                    if self._is_budget_error(exc):
                        world_budget_exhausted = True
                    add_unresolved(conversation_id=None)
                    continue

            budget.record(stage)
            questions_asked += 1
            already_asked.add(key)
            resolution = resolve_followup(meta, answer_text)
            resolved_flag = bool(resolution) and (
                resolution.get("resolved", True)
                if isinstance(resolution, dict)
                else True
            )
            logger.info(
                "discovery_decision order=%s decision=%s category=%s "
                "conversation_id=%s basis=%s",
                order_id,
                "change_topic_resolved" if resolved_flag else "change_topic_unresolved",
                category,
                cid,
                (
                    f"topic={topic} answer in conversation #{cid} resolved="
                    f"{resolved_flag}; decision="
                    f"{(resolution or {}).get('decision') if isinstance(resolution, dict) else None}"
                ),
                extra={
                    "order_id": order_id,
                    "decision": "change_topic_resolved" if resolved_flag else "change_topic_unresolved",
                    "category": category,
                    "conversation_id": cid,
                    "basis": f"topic={topic} answer in conversation #{cid} resolved={resolved_flag}",
                },
            )
            followups.append(
                {
                    **copy.deepcopy(meta),
                    "role": role,
                    "answer": answer_text,
                    "conversation_id": cid,
                    "resolved": resolved_flag,
                    "resolution": resolution,
                    "status": "covered" if resolved_flag else "unanswered",
                }
            )
            if not resolved_flag:
                add_unresolved(conversation_id=cid, answer=answer_text)

        if previous_mold is None:
            foundations = list(general_defaults())
            foundations.append(default_for_category("changes"))
            change_defaults = foundations + change_defaults
        change_defaults = self._dedupe_defaults(change_defaults)

        mold = build_change_mold(
            order=order,
            previous_mold=previous_mold,
            version=version,
            change_conversation_id=change_cid,
            change_text=change_text,
            followup_answers=followups,
            unresolved_topics=unresolved_topics,
            defaults=change_defaults,
            now=None,
        )
        await self._sync_traceability(mold, warnings, order)
        row = await self.db.save_mold(
            product_id=order["product_id"],
            version=version,
            content=mold,
        )

        rule_changes = (
            mold.get("rule_changes")
            if isinstance(mold.get("rule_changes"), dict)
            else {}
        )
        modified_items = rule_changes.get("modified") or []
        modified_rule_ids = [
            str(item.get("id"))
            for item in modified_items
            if isinstance(item, dict) and item.get("id") is not None
        ]
        if not modified_rule_ids:
            history = mold.get("change_history") or []
            if history and isinstance(history[-1], dict):
                modified_rule_ids = [
                    str(item)
                    for item in (history[-1].get("modified_rule_ids") or [])
                ]
        preserved_rule_count = len(rule_changes.get("preserved") or [])
        details = {
            "mode": "change",
            "questions_asked": questions_asked,
            "mold_version": version,
            "mold_id": row.get("id"),
            "rule_count": len(mold.get("rules") or []),
            "default_count": len(mold.get("defaults_and_assumptions") or []),
            "modified_rule_ids": modified_rule_ids,
            "preserved_rule_count": preserved_rule_count,
            "coverage": mold.get("discovery", {}).get("coverage", {}),
            "conversation_ids": list(mold.get("conversation_refs") or []),
            "warnings": list(warnings),
        }
        logger.info(
            "change_discovery_completed",
            extra={
                "order_id": order_id,
                "version": version,
                "questions_asked": questions_asked,
                "modified_rule_ids": modified_rule_ids,
                "warnings": len(warnings),
            },
        )
        return details
