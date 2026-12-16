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
import logging
from typing import Any, Callable

from harness.config import Settings
from harness.discovery.coverage import (
    CoverageMatrix,
    QuestionBudget,
    Stakeholder,
    classify_answer,
    is_refusal,
    plan_followup_questions,
    plan_initial_questions,
    route_category,
    stakeholders_from_brief,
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
                    await asyncio.sleep(min(2.0, 0.4 * attempt))
            except Exception as exc:  # transport / protocol / client failure
                last_exc = exc
                if attempt < attempts:
                    await asyncio.sleep(min(2.0, 0.4 * attempt))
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
                warnings.append(self._warning(order, f"world_brief failed: {exc}"))
                brief = None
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
            if category is not None:
                status = coverage.record_answer(
                    category,
                    person_id=person_id,
                    question=question,
                    answer=answer_text,
                    conversation_id=cid,
                    stage=stage,
                )
            else:
                status = "role"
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
                continue
            rule_lists.append(
                extract_rule_candidates(
                    answer["answer"],
                    conversation_id=answer["conversation_id"],
                    person_id=answer["person_id"],
                    person_name=answer["person_name"],
                    role=answer["role"],
                    question=answer["question"],
                )
            )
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
            coverage.mark_defaulted(
                category,
                [default["id"]],
                reason=(
                    f"No stakeholder answer covered {category}; "
                    f"marked default {default['id']}"
                ),
            )
            defaults.append(default)
        defaults = self._dedupe_defaults(defaults)
        if not coverage.is_sufficient():
            # Defensive: any remaining pending/partial category gets a marked default.
            for category in coverage.uncovered():
                default = default_for_category(category)
                coverage.mark_defaulted(
                    category,
                    [default["id"]],
                    reason=f"No stakeholder answer covered {category}",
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
        mold["conversation_refs"] = sorted(int(cid) for cid in refs)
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
                change_defaults.append(
                    default_for_topic(
                        str(topic),
                        default_meta,
                        change_text,
                        previous_mold,
                    )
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
