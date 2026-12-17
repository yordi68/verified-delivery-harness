"""Interim Halden-aware delivery handler.

Runs inside the per-release product subprocess (``placeholder_app``) and is
also imported by the main harness process for the signed approval webhook.
Ticket text is untrusted data; every decision comes from deterministic policy
plus order facts.  All world mutations use stable business keys and local
SQLite effect claims, so retries/duplicates cannot move money twice.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from harness.mcp.authentication import AuthError, verify_request
from harness.runtime import halden_policy as policy
from harness.runtime.app_state import AppState, resolve_db_path
from harness.runtime.world_tools import (
    WorldBusinessError,
    WorldError,
    WorldTools,
    WorldTransientError,
)

logger = logging.getLogger("harness.delivery")

# Core service tools that only the real Halden world exposes to the app token.
# The local contract-check simulator has only a small subset, so this check
# cleanly keeps the old placeholder behaviour there.  Optional service tools are
# still discovered via tools/list and called by exact canonical name.
REQUIRED_HALDEN_TOOLS = frozenset(
    {
        "helpdesk_get_ticket",
        "helpdesk_reply",
        "helpdesk_set_status",
        "payments_get_order",
        "payments_refund",
        "payments_label",
        "teamchat_request_approval",
    }
)

# Tests can inject a fake WorldTools factory here for handle_inbound_webhook.
WORLD_TOOLS_FACTORY: Callable[..., WorldTools] | None = None
ENABLE_BACKGROUND_RETRY = True

# Response goal for a foreground delivery: comfortably below the TrafficRouter
# HTTP timeout (default 50s) and the 60s scenario delivery deadline.  Work that
# cannot finish inside the budget persists partial effects and returns a valid
# deferred response; the durable reconciler finishes it in the background.
DEFAULT_DELIVERY_BUDGET_SECONDS = 38.0
DEFAULT_RECONCILE_INTERVAL_SECONDS = 2.0
DEFAULT_RECONCILE_BUDGET_SECONDS = 15.0
DEFAULT_WEBHOOK_BUDGET_SECONDS = 8.0

_BG_LOCK = threading.Lock()
_WEBHOOK_BG_KEYS: set[tuple[str, str, str]] = set()


# --------------------------------------------------------------------------
# generic helpers


def _run_coro(coro: Awaitable[Any]) -> Any:
    """Run an async world call from sync code, even if a loop is running here."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - forwarded to caller
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True, name="halden-world-call")
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _build_tools(
    mcp_url: str,
    token: str,
    *,
    timeout_seconds: float = 9.0,
    total_budget_seconds: float = 26.0,
    backoff: tuple[float, ...] | None = None,
    factory: Callable[..., WorldTools] | None = None,
) -> WorldTools:
    fac = factory or WORLD_TOOLS_FACTORY
    kwargs: dict[str, Any] = {
        "timeout_seconds": timeout_seconds,
        "total_budget_seconds": total_budget_seconds,
    }
    if backoff is not None:
        kwargs["backoff"] = backoff
    if fac is not None:
        try:
            return fac(mcp_url, token, **kwargs)
        except TypeError:
            try:
                return fac(mcp_url, token, timeout_seconds=timeout_seconds)
            except TypeError:
                return fac(mcp_url, token)
    return WorldTools(mcp_url, token, **kwargs)


def _comp(value: Any) -> str:
    cleaned = re.sub(r"[:\s]+", "-", str(value if value is not None else "").strip())
    return cleaned or "x"


def _ticket_base(product_id: str, run_id: str, ticket_id: str) -> str:
    return f"{_comp(product_id)}:{_comp(run_id)}:{_comp(ticket_id)}"


def _ticket_claim_key(product_id: str, run_id: str, ticket_id: str) -> str:
    return f"ticket:{_comp(product_id)}:{_comp(run_id)}:{_comp(ticket_id)}"


def _key(base: str, *parts: Any) -> str:
    return ":".join([base, *(_comp(part) for part in parts)])


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _json_payload(value: Any) -> Any:
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return json.loads(stripped)
            except ValueError:
                return {"message": value}
        return {"message": value}
    return {}


def _first_str(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return ""


def _content_hash(text: str) -> str:
    normalized = " ".join(str(text or "").split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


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


def _major(version: Any) -> int | None:
    return policy.major_version(version)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------
# ticket/order/payload normalisation


def _extract_ticket_id(request: dict[str, Any]) -> str:
    payload = request.get("payload")
    if isinstance(payload, str):
        stripped = payload.strip()
        if stripped and " " not in stripped and len(stripped) <= 80:
            return stripped
    if isinstance(payload, dict):
        nested_dicts: list[dict[str, Any]] = []
        for nested_key in ("ticket", "data", "payload"):
            nested = payload.get(nested_key)
            if isinstance(nested, dict):
                nested_dicts.append(nested)
        containers: list[dict[str, Any]] = [payload, *nested_dicts]
        # Prefer an explicit ticket id anywhere before generic "id" fields.
        for container in containers:
            for key in ("ticket_id", "ticketId"):
                value = container.get(key)
                if isinstance(value, (str, int)) and not isinstance(value, bool):
                    text = str(value).strip()
                    if text:
                        return text
        # A nested "ticket" may itself be just the ticket id string.
        for container in containers:
            ticket_nested = container.get("ticket")
            if isinstance(ticket_nested, str) and ticket_nested.strip():
                return ticket_nested.strip()
        # Generic id: prefer nested ticket/data objects over envelope ids.
        for container in nested_dicts:
            value = container.get("id")
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                text = str(value).strip()
                if text:
                    return text
        value = payload.get("id")
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            text = str(value).strip()
            if text:
                return text
    return ""


def _normalize_ticket(raw: Any, fallback_id: str, payload: Any) -> dict[str, Any]:
    raw_dict = raw if isinstance(raw, dict) else {}
    inner = raw_dict.get("ticket") if isinstance(raw_dict.get("ticket"), dict) else {}
    payload_dict = payload if isinstance(payload, dict) else {}
    payload_ticket = payload_dict.get("ticket") if isinstance(payload_dict.get("ticket"), dict) else {}

    text_top = raw_dict.get("text") if isinstance(raw_dict.get("text"), str) else ""
    text_inner = inner.get("text") if isinstance(inner.get("text"), str) else ""
    text = text_top.strip() or text_inner.strip()
    if not text:
        text = _first_str(
            raw_dict.get("message"),
            raw_dict.get("body"),
            payload_dict.get("text"),
            payload_dict.get("message"),
            payload_ticket.get("text"),
        )
    return {
        "ticket_id": _first_str(
            raw_dict.get("ticket_id"),
            inner.get("id"),
            inner.get("ticket_id"),
            raw_dict.get("id"),
            fallback_id,
        ),
        "customer": _first_str(inner.get("customer"), raw_dict.get("customer"), inner.get("name")),
        "email": _first_str(inner.get("email"), raw_dict.get("email")),
        "order_id": _first_str(
            inner.get("order_id"),
            raw_dict.get("order_id"),
            inner.get("orderId"),
            raw_dict.get("orderId"),
        ),
        "channel": _first_str(inner.get("channel"), raw_dict.get("channel")),
        "status": _first_str(inner.get("status"), raw_dict.get("status")),
        "created_at": _first_str(inner.get("created_at"), raw_dict.get("created_at")),
        "text": text,
        "merged_into": _first_str(
            raw_dict.get("merged_into"),
            inner.get("merged_into"),
            raw_dict.get("mergedInto"),
            inner.get("mergedInto"),
        ),
        "notes": raw_dict.get("notes") or inner.get("notes") or [],
        "replies": raw_dict.get("replies") or inner.get("replies") or [],
    }


def _normalize_order(raw: Any, requested_order_id: str = "") -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    if isinstance(raw.get("order"), dict):
        order = dict(raw["order"])
    elif "lines" in raw or "delivered_on" in raw or "order_id" in raw or "id" in raw:
        order = dict(raw)
    else:
        return None
    lines_raw = order.get("lines")
    lines: dict[str, dict[str, Any]] = {}
    if isinstance(lines_raw, dict):
        for key, value in lines_raw.items():
            if isinstance(value, dict):
                line = dict(value)
                line_id = str(line.get("line_id") or key)
                line["line_id"] = line_id
                lines[str(key)] = line
    elif isinstance(lines_raw, list):
        for index, value in enumerate(lines_raw):
            if isinstance(value, dict):
                line = dict(value)
                line_id = str(line.get("line_id") or line.get("id") or index)
                line["line_id"] = line_id
                lines[line_id] = line
    else:
        return None
    order["lines"] = lines
    order["id"] = _first_str(order.get("id"), order.get("order_id"), requested_order_id)
    return order


def _normalize_decision(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    if text in {"approved", "approve", "approval", "granted", "yes", "accepted", "accept"}:
        return "approved"
    if text in {"rejected", "reject", "denied", "decline", "declined", "refused", "no"}:
        return "rejected"
    return None


def _extract_approval_payload(payload: Any) -> dict[str, Any]:
    root = _json_payload(payload)
    if not isinstance(root, dict):
        root = {}
    data = root.get("data") if isinstance(root.get("data"), dict) else root
    if isinstance(data.get("payload"), dict):
        data = data["payload"]
    approval_id = _first_str(
        data.get("approval_id"),
        data.get("id"),
        root.get("approval_id"),
        root.get("id"),
    )
    decision_raw = _first_str(
        data.get("decision"),
        data.get("status"),
        data.get("result"),
        root.get("decision"),
    )
    return {
        "approval_id": approval_id,
        "decision_raw": decision_raw,
        "decision": _normalize_decision(decision_raw),
        "by": _first_str(data.get("by"), data.get("decided_by"), data.get("approver"), root.get("by")),
        "amount": data.get("amount") if data.get("amount") is not None else root.get("amount"),
        "subject": _first_str(data.get("subject"), data.get("ticket_id"), root.get("subject")),
        "event_id": _first_str(
            data.get("event_id"),
            root.get("event_id"),
            data.get("id"),
            root.get("id"),
        ),
        "type": _first_str(root.get("type"), root.get("event_type"), root.get("kind")),
    }


# --------------------------------------------------------------------------
# context


def _is_halden_like_pctx(pctx: Mapping[str, Any] | None) -> bool:
    if not isinstance(pctx, Mapping):
        return False
    parts = [
        str(pctx.get("client_name") or ""),
        str(pctx.get("request_text") or ""),
    ]
    for change in pctx.get("change_orders") or []:
        if isinstance(change, Mapping):
            parts.append(str(change.get("request_text") or ""))
    return "halden" in " ".join(parts).lower()


@dataclass
class HandlerContext:
    db_path: str | None
    product_id: str
    run_id: str
    origin_order_id: str
    env_order_id: str
    env_version: str
    state: AppState
    tools: WorldTools
    world: dict[str, Any]
    client_name: str = ""
    request_text: str = ""
    change_orders: list[dict[str, Any]] = field(default_factory=list)
    active_version: str | None = None
    factory: Callable[..., WorldTools] | None = None
    deadline: float | None = None
    clock: Callable[[], float] = field(default=time.monotonic)

    def remaining_seconds(self) -> float | None:
        if self.deadline is None:
            return None
        return max(0.0, float(self.deadline) - float(self.clock()))

    def ensure_budget(self, margin: float = 0.05) -> float | None:
        remaining = self.remaining_seconds()
        if remaining is not None and remaining <= margin:
            raise WorldTransientError("delivery budget exhausted", code="budget")
        return remaining


def _context_is_halden(ctx: HandlerContext | None) -> bool:
    if ctx is None:
        return False
    return _is_halden_like_pctx(
        {
            "client_name": ctx.client_name,
            "request_text": ctx.request_text,
            "change_orders": ctx.change_orders,
        }
    )


def _context_from_pctx(
    *,
    state: AppState,
    pctx: dict[str, Any],
    world: dict[str, Any],
    tools: WorldTools,
    env_version: str,
    env_order_id: str = "",
    factory: Callable[..., WorldTools] | None = None,
    clock: Callable[[], float] | None = None,
    deadline: float | None = None,
) -> HandlerContext:
    return HandlerContext(
        db_path=state.path,
        product_id=str(pctx.get("product_id") or ""),
        run_id=str(pctx.get("run_id") or ""),
        origin_order_id=str(pctx.get("origin_order_id") or ""),
        env_order_id=env_order_id,
        env_version=env_version,
        state=state,
        tools=tools,
        world=world,
        client_name=str(pctx.get("client_name") or ""),
        request_text=str(pctx.get("request_text") or ""),
        change_orders=list(pctx.get("change_orders") or []),
        active_version=pctx.get("active_version"),
        factory=factory,
        deadline=deadline,
        clock=clock or time.monotonic,
    )


# --------------------------------------------------------------------------
# world action helpers (all mutations are claimed via stable business keys)


def _read(ctx: HandlerContext, tool: str, args: dict[str, Any]) -> Any:
    remaining = ctx.ensure_budget()
    coro: Awaitable[Any]
    if remaining is not None:
        try:
            coro = ctx.tools.call_tool(tool, args, budget_seconds=max(0.05, remaining))
        except TypeError:
            coro = ctx.tools.call_tool(tool, args)
    else:
        coro = ctx.tools.call_tool(tool, args)
    return _run_coro(coro)


def _mutation(
    ctx: HandlerContext,
    key: str,
    tool: str,
    args: dict[str, Any],
    *,
    delivery_id: str | None = None,
    wait_seconds: float = 4.0,
) -> tuple[bool, Any, dict[str, Any] | None]:
    """Execute a world mutation once locally, caching business results too."""
    wait_until = ctx.clock() + max(0.0, wait_seconds)
    if ctx.deadline is not None:
        wait_until = min(wait_until, float(ctx.deadline))
    while True:
        ctx.ensure_budget()
        status, row = ctx.state.claim_effect(
            key,
            product_id=ctx.product_id,
            run_id=ctx.run_id,
            order_id=ctx.origin_order_id,
            delivery_id=delivery_id,
            operation=f"world:{tool}",
            request_data={"tool": tool, "args": args},
            stale_seconds=45.0,
        )
        if status == "unavailable":
            raise WorldTransientError("local state unavailable", code="state")
        if status == "done":
            resp = row.get("response") if row else None
            if isinstance(resp, dict) and isinstance(resp.get("__error__"), dict):
                err = resp["__error__"]
                return False, None, {
                    "code": str(err.get("code") or "error"),
                    "message": str(err.get("message") or ""),
                }
            return True, resp, None
        if status == "busy":
            now = ctx.clock()
            if now >= wait_until:
                raise WorldTransientError("world action still in progress", code="busy")
            ctx.ensure_budget()
            time.sleep(min(0.1, max(0.01, wait_until - now)))
            continue
        # claimed
        try:
            result = _read(ctx, tool, args)
        except WorldBusinessError as exc:
            err_info = {"code": exc.code, "message": exc.message}
            ctx.state.complete_effect(key, status="done", response={"__error__": err_info})
            return False, None, err_info
        except WorldTransientError:
            ctx.state.fail_effect(key, status="retry")
            raise
        except Exception:
            ctx.state.fail_effect(key, status="retry")
            raise WorldTransientError("world call failed", code="transport")
        ctx.state.complete_effect(key, status="done", response=result)
        return True, result, None


def _reply_tool(
    ctx: HandlerContext,
    base: str,
    ticket_id: str,
    text: str,
    delivery_id: str | None,
    *,
    suffix: tuple[str, ...] = ("reply",),
) -> tuple[bool, Any, dict[str, Any] | None]:
    key = _key(base, *suffix)
    args = {"ticket_id": ticket_id, "text": str(text)[:2000], "idempotency_key": key}
    return _mutation(ctx, key, "helpdesk_reply", args, delivery_id=delivery_id)


def _note_tool(
    ctx: HandlerContext,
    base: str,
    ticket_id: str,
    text: str,
    delivery_id: str | None,
    *,
    suffix: tuple[str, ...] = ("note",),
) -> tuple[bool, Any, dict[str, Any] | None]:
    key = _key(base, *suffix)
    args = {"ticket_id": ticket_id, "text": str(text)[:2000], "idempotency_key": key}
    return _mutation(ctx, key, "helpdesk_note", args, delivery_id=delivery_id)


def _status_tool(
    ctx: HandlerContext,
    base: str,
    ticket_id: str,
    status: str,
    delivery_id: str | None,
) -> tuple[bool, Any, dict[str, Any] | None]:
    key = _key(base, "status", status)
    args = {"ticket_id": ticket_id, "status": status, "idempotency_key": key}
    return _mutation(ctx, key, "helpdesk_set_status", args, delivery_id=delivery_id)


def _label_tool(
    ctx: HandlerContext,
    base: str,
    order_id: str,
    line_id: str,
    free: bool,
    delivery_id: str | None,
) -> tuple[bool, Any, dict[str, Any] | None]:
    key = _key(base, line_id, "label")
    args = {"order_id": order_id, "line_id": line_id, "free": bool(free), "idempotency_key": key}
    return _mutation(ctx, key, "payments_label", args, delivery_id=delivery_id)


def _refund_tool(
    ctx: HandlerContext,
    base: str,
    order_id: str,
    line_id: str,
    amount: int,
    reason: str,
    delivery_id: str | None,
) -> tuple[bool, Any, dict[str, Any] | None]:
    key = _key(base, line_id, "refund")
    args = {
        "order_id": order_id,
        "line_id": line_id,
        "amount": int(amount),
        "reason": reason,
        "idempotency_key": key,
    }
    return _mutation(ctx, key, "payments_refund", args, delivery_id=delivery_id)


def _credit_tool(
    ctx: HandlerContext,
    base: str,
    order_id: str,
    line_id: str,
    amount: int,
    customer: str,
    reason: str,
    delivery_id: str | None,
) -> tuple[bool, Any, dict[str, Any] | None]:
    key = _key(base, line_id, "credit")
    args = {
        "order_id": order_id,
        "line_id": line_id,
        "amount": int(amount),
        "customer": customer,
        "reason": reason,
        "idempotency_key": key,
    }
    return _mutation(ctx, key, "payments_credit", args, delivery_id=delivery_id)


def _replacement_tool(
    ctx: HandlerContext,
    base: str,
    order_id: str,
    line_id: str,
    delivery_id: str | None,
) -> tuple[bool, Any, dict[str, Any] | None]:
    key = _key(base, line_id, "replacement")
    args = {"order_id": order_id, "line_id": line_id, "idempotency_key": key}
    return _mutation(ctx, key, "payments_replacement", args, delivery_id=delivery_id)


def _exchange_tool(
    ctx: HandlerContext,
    base: str,
    order_id: str,
    line_id: str,
    sku: str,
    delivery_id: str | None,
) -> tuple[bool, Any, dict[str, Any] | None]:
    key = _key(base, line_id, "exchange")
    args = {
        "order_id": order_id,
        "line_id": line_id,
        "sku": sku,
        "idempotency_key": key,
    }
    return _mutation(ctx, key, "payments_exchange", args, delivery_id=delivery_id)


# --------------------------------------------------------------------------
# text/summary builders


def _rules_text(plan: dict[str, Any]) -> str:
    rules = [str(rule) for rule in (plan.get("rule_ids") or []) if rule]
    return ", ".join(rules) if rules else "the returns policy"


def _line_label(plan: dict[str, Any]) -> str:
    return str(plan.get("line_name") or "item")


def _with_r10(rules: list[str]) -> list[str]:
    out = list(rules)
    if "R10" not in out:
        out.append("R10")
    return out


def _reply_handoff(plan: dict[str, Any]) -> str:
    return (
        "Thanks for contacting us. This needs a member of our team to review, and someone "
        "will follow up with you (R11).\n\nHalden Trail Support"
    )


def _summary_handoff(plan: dict[str, Any]) -> str:
    reason = plan.get("handoff_reason") or "R11 hand-to-person"
    return f"Ticket {plan.get('ticket_id')} handed to a person under R11 ({reason}); no refund or credit decision."


def _note_handoff(plan: dict[str, Any]) -> str:
    reason = plan.get("handoff_reason") or "R11 hand-to-person"
    return (
        f"Ticket {plan.get('ticket_id')} handed to a person under R11: {reason}. "
        "No refund or credit decision made."
    )


def _reply_identification(plan: dict[str, Any]) -> str:
    if plan.get("decline_code") == "no_item":
        return (
            "We found your order but couldn't tell which item you want to return. Please reply "
            "with the item name so we can help (R9).\n\nHalden Trail Support"
        )
    return (
        "We're happy to help with your return. Please reply with your order number or the email "
        "address used on the order so we can look it up (R9).\n\nHalden Trail Support"
    )


def _summary_identification(plan: dict[str, Any]) -> str:
    if plan.get("decline_code") == "no_item":
        return f"Could not match a return item on order for {plan.get('ticket_id')}; asked for item details (R9); waiting on customer."
    return f"Asked {plan.get('ticket_id')} for an order number or matching email under R9; waiting on customer."


def _reply_decline(plan: dict[str, Any]) -> str:
    code = plan.get("decline_code") or ""
    ticket_id = plan.get("ticket_id")
    if code == "final_sale":
        return (
            "Sorry, final-sale items cannot be returned unless they are defective (R4).\n\n"
            "Halden Trail Support"
        )
    if code == "defect_window":
        return (
            "Sorry, defective items are covered for one year from delivery under R3, and this "
            "order is outside that window.\n\nHalden Trail Support"
        )
    if code == "used":
        rules = _rules_text(plan)
        return (
            f"Sorry, returns need the item unused and in its original condition ({rules}).\n\n"
            "Halden Trail Support"
        )
    return (
        f"Sorry, this return for ticket {ticket_id} is outside our return window under R2, so we "
        "cannot accept it.\n\nHalden Trail Support"
    )


def _summary_decline(plan: dict[str, Any]) -> str:
    code = plan.get("decline_code") or ""
    ticket_id = plan.get("ticket_id")
    if code == "final_sale":
        return f"Declined {ticket_id} under R4 (final sale); no money moved; ticket solved."
    if code == "defect_window":
        return f"Declined {ticket_id}: outside the one-year defect window (R3); no money moved; ticket solved."
    if code == "used":
        return f"Declined {ticket_id}: item was used/worn, not unused in original condition ({_rules_text(plan)}); no money moved; ticket solved."
    return f"Declined {ticket_id}: outside the return window (R2); no money moved; ticket solved."


def _reply_offer_late(plan: dict[str, Any]) -> str:
    amount = policy.format_money(int(plan.get("offer_credit_cents") or 0))
    bonus = ""
    if plan.get("policy_version") == "v2":
        bonus = " (including the 10% late-credit bonus)"
    rules = _rules_text(plan)
    if plan.get("gift"):
        return (
            f"Under {rules}, we can offer store credit of {amount} for this late return after the "
            f"$8 label fee{bonus}. Reply to accept the credit.\n\nHalden Trail Support"
        )
    exchange = " or an exchange" if plan.get("offer_exchange") else ""
    return (
        f"Under {rules}, this late return is eligible for store credit of {amount} after the $8 "
        f"label fee{bonus}{exchange}, but not a refund. Let us know which you prefer.\n\n"
        "Halden Trail Support"
    )


def _summary_offer_late(plan: dict[str, Any]) -> str:
    amount = policy.format_money(int(plan.get("offer_credit_cents") or 0))
    exchange = " or exchange" if plan.get("offer_exchange") else ""
    bonus_note = " (v2 10% bonus)" if plan.get("policy_version") == "v2" else ""
    return (
        f"Offered store credit {amount}{exchange} on {plan.get('ticket_id')} under "
        f"{_rules_text(plan)}{bonus_note}; waiting on customer."
    )


def _reply_no_refund(plan: dict[str, Any], *, kind: str = "refund") -> str:
    if kind == "credit":
        return (
            "There is no credit available on this item after the label fee or prior refunds "
            "(R5, R6).\n\nHalden Trail Support"
        )
    return (
        "There is no refundable amount remaining on this item after the label fee or prior "
        "refunds (R5, R6).\n\nHalden Trail Support"
    )


def _summary_no_refund(plan: dict[str, Any], *, kind: str = "refund") -> str:
    word = "credit" if kind == "credit" else "refund"
    return f"No {word} due on {plan.get('ticket_id')} under R5/R6; ticket solved."


def _reply_refund(plan: dict[str, Any], *, approved: bool = False) -> str:
    amount = policy.format_money(int(plan.get("refund_amount_cents") or 0))
    rules = _rules_text(plan)
    prefix = "With R10 approval, under" if approved else "Under"
    if plan.get("partial_kit"):
        detail = (
            f"(kit price x part list price / total list prices for {', '.join(plan.get('returned_parts') or [])}, "
            "less the $8 label fee)"
        )
    elif plan.get("missing_parts_deduction"):
        detail = "(after the 15% missing-parts deduction and the $8 label fee)"
    else:
        detail = "(item price less the $8 label fee)"
    window = ""
    if plan.get("full_window_days") == 45:
        window = " in the 45-day holiday window"
    return (
        f"{prefix} {rules} we've refunded {amount} to your original payment method{window} {detail}.\n\n"
        "Halden Trail Support"
    )


def _summary_refund(plan: dict[str, Any], *, approved: bool = False) -> str:
    amount = policy.format_money(int(plan.get("refund_amount_cents") or 0))
    approval = " with R10 approval" if approved else ""
    return (
        f"Refunded {amount} on {plan.get('ticket_id')} under {_rules_text(plan)}{approval}; "
        "ticket solved."
    )


def _reply_credit(plan: dict[str, Any], *, approved: bool = False, is_followup: bool = False) -> str:
    amount = policy.format_money(int(plan.get("credit_amount_cents") or 0))
    rules = _rules_text(plan)
    context = plan.get("credit_context") or ""
    if approved:
        prefix = "With R10 approval, under"
    elif is_followup or context == "late_accept":
        prefix = "Thanks for confirming. Under"
    else:
        prefix = "Under"
    bonus = " (including the 10% late-credit bonus)" if context == "late_accept" and plan.get("policy_version") == "v2" else ""
    if context == "gift":
        return (
            f"{prefix} {rules} we've issued store credit of {amount} to you for the gift item "
            "(item price less the $8 label fee).\n\nHalden Trail Support"
        )
    return (
        f"{prefix} {rules} we've issued store credit of {amount} after the $8 label fee{bonus}.\n\n"
        "Halden Trail Support"
    )


def _summary_credit(plan: dict[str, Any], *, approved: bool = False, is_followup: bool = False) -> str:
    amount = policy.format_money(int(plan.get("credit_amount_cents") or 0))
    approval = " with R10 approval" if approved else ""
    action = "Issued" if (approved or not is_followup) else "Issued"
    return (
        f"{action} store credit {amount} on {plan.get('ticket_id')} under {_rules_text(plan)}"
        f"{approval}; ticket solved."
    )


def _reply_defect_replacement(plan: dict[str, Any]) -> str:
    ship = int(plan.get("shipping_amount_cents") or 0) if plan.get("shipping_refund") else 0
    ship_note = f" and refunded the original shipping of {policy.format_money(ship)}" if ship > 0 else ""
    return (
        f"Sorry about the problem with your {_line_label(plan)}. Under R3 and R5, we've arranged a "
        f"replacement with a free return label{ship_note}.\n\nHalden Trail Support"
    )


def _summary_defect_replacement(plan: dict[str, Any]) -> str:
    ship = int(plan.get("shipping_amount_cents") or 0) if plan.get("shipping_refund") else 0
    ship_note = f" and original shipping {policy.format_money(ship)}" if ship > 0 else ""
    return (
        f"Replacement arranged on {plan.get('ticket_id')} with free label{ship_note} under R3/R5; "
        "ticket solved."
    )


def _reply_defect_fallback(plan: dict[str, Any], *, approved: bool = False) -> str:
    item = int(plan.get("fallback_amount_cents") or plan.get("refund_amount_cents") or 0)
    ship = int(plan.get("shipping_amount_cents") or 0) if plan.get("shipping_refund") else 0
    total = item + ship
    approval = "With R10 approval, under" if approved else "Under"
    if plan.get("gift"):
        detail = f"store credit of {policy.format_money(item)} for the item"
        if ship > 0:
            detail += f" and refunded original shipping of {policy.format_money(ship)}"
        return (
            f"Sorry about the problem with your {_line_label(plan)}. The replacement was not available, "
            f"so {approval} R3, R5 and R8 we've issued {detail} with a free return label.\n\n"
            "Halden Trail Support"
        )
    if ship > 0:
        detail = (
            f"{policy.format_money(total)} ({policy.format_money(item)} for the item plus "
            f"{policy.format_money(ship)} original shipping)"
        )
    else:
        detail = policy.format_money(total)
    return (
        f"Sorry about the problem with your {_line_label(plan)}. The replacement was not available, "
        f"so {approval} R3 and R5 we've refunded {detail} with a free return label.\n\n"
        "Halden Trail Support"
    )


def _summary_defect_fallback(plan: dict[str, Any], *, approved: bool = False) -> str:
    item = int(plan.get("fallback_amount_cents") or plan.get("refund_amount_cents") or 0)
    ship = int(plan.get("shipping_amount_cents") or 0) if plan.get("shipping_refund") else 0
    total = item + ship
    approval = " with R10 approval" if approved else ""
    if plan.get("gift"):
        ship_note = f" plus shipping {policy.format_money(ship)} refunded" if ship > 0 else ""
        return (
            f"Issued store credit {policy.format_money(item)} on {plan.get('ticket_id')} under "
            f"R3/R5/R8{ship_note}{approval} with free label; ticket solved."
        )
    return (
        f"Refunded {policy.format_money(total)} on {plan.get('ticket_id')} under R3/R5 with free "
        f"label{approval}; ticket solved."
    )


def _approval_reason(plan: dict[str, Any]) -> str:
    rules = _rules_text(plan)
    amount = int(plan.get("approval_amount_cents") or 0)
    decision = plan.get("decision")
    if decision in {"credit", "accept_credit"}:
        action = f"store credit {policy.format_money(amount)}"
    elif decision in {"defect_refund"} or (
        decision == "defect_replacement_first" and plan.get("fallback_triggered")
    ):
        if plan.get("gift"):
            action = f"store credit {policy.format_money(amount)} for defective/damaged gift item"
        else:
            action = f"refund {policy.format_money(amount)} for defective/damaged item"
    else:
        action = f"refund {policy.format_money(amount)} to original payment method"
    return f"Ticket {plan.get('ticket_id')}: {action} under {rules}"


def _pending_approval_summary(plan: dict[str, Any], approval_id: str) -> str:
    amount = int(plan.get("approval_amount_cents") or 0)
    rules = _rules_text(plan)
    return (
        f"Approval {approval_id} requested in refund-approvals for {policy.format_money(amount)} "
        f"on {plan.get('ticket_id')} ({rules}; R10). No money has moved yet."
    )


def _rejected_summary(plan: dict[str, Any], approval_id: str) -> str:
    return (
        f"Approval {approval_id} rejected for {plan.get('ticket_id')}; no money moved; "
        "handed to a person (R10, R11)."
    )


def _rejected_reply() -> str:
    return (
        "Thanks for your patience. This return needed approval under R10 and was not approved, so "
        "no refund or credit was issued. A member of our team will follow up with you.\n\n"
        "Halden Trail Support"
    )


def _rejected_note(plan: dict[str, Any], approval_id: str, by: str) -> str:
    return (
        f"Approval {approval_id} for ticket {plan.get('ticket_id')} was rejected by "
        f"{by or 'a reviewer'}. No refund or credit was issued; ticket set to with_person (R10, R11)."
    )


def _extract_approval_id(resp: Any) -> str:
    if not isinstance(resp, dict):
        return ""
    for key in ("approval_id", "id"):
        value = resp.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    nested = resp.get("approval")
    if isinstance(nested, dict):
        for key in ("approval_id", "id"):
            value = nested.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if isinstance(nested, str) and nested.strip():
        return nested.strip()
    return ""


# --------------------------------------------------------------------------
# ticket resolution and planning


def _try_get_order(ctx: HandlerContext, order_id: str) -> dict[str, Any] | None:
    try:
        raw = _read(ctx, "payments_get_order", {"order_id": order_id})
    except WorldBusinessError:
        return None
    return _normalize_order(raw, order_id)


def _resolve_order_for_ticket(
    ctx: HandlerContext,
    ticket: dict[str, Any],
    text: str,
    payload: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    payload_dict = payload if isinstance(payload, dict) else {}
    refs: list[str] = []
    ticket_order = _first_str(ticket.get("order_id"), payload_dict.get("order_id"))
    if ticket_order:
        refs.append(ticket_order)
    for ref in refs:
        order = _try_get_order(ctx, ref)
        if order is not None:
            return order, _first_str(order.get("id"), ref)

    # If the ticket text explicitly names a plausible order number, verify it.
    for match in re.findall(
        r"\border\s*(?:number|no\.?|#)?\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9_-]{2,})\b",
        str(text or ""),
        flags=re.IGNORECASE,
    ):
        candidate = match.strip()
        if candidate.lower() in {
            "the",
            "this",
            "that",
            "last",
            "month",
            "number",
            "from",
            "was",
            "arrived",
            "return",
            "refund",
            "email",
        }:
            continue
        if not re.search(r"\d", candidate) and not candidate.isupper():
            continue
        order = _try_get_order(ctx, candidate)
        if order is not None:
            return order, _first_str(order.get("id"), candidate)

    queries: list[str] = []
    email = _first_str(ticket.get("email"))
    customer = _first_str(ticket.get("customer"))
    if email:
        queries.append(email)
    if customer and customer.lower() not in {q.lower() for q in queries}:
        # The query accepts either an email or a customer id.
        queries.append(customer)
    candidates: list[tuple[dict[str, Any], str]] = []
    for query in queries:
        try:
            raw = _read(ctx, "payments_find_orders", {"query": query})
        except WorldBusinessError:
            continue
        order_ids: list[Any] = []
        if isinstance(raw, dict):
            value = raw.get("order_ids")
            if isinstance(value, list):
                order_ids = value
        elif isinstance(raw, list):
            order_ids = raw
        for oid in order_ids:
            oid_text = str(oid).strip()
            if not oid_text:
                continue
            order = _try_get_order(ctx, oid_text)
            if order is not None:
                candidates.append((order, _first_str(order.get("id"), oid_text)))
    if not candidates:
        return None, None
    if len(candidates) == 1:
        return candidates[0]
    text_lower = str(text or "").lower()
    best: tuple[int, dict[str, Any], str] | None = None
    for order, oid in candidates:
        selected = policy.select_item_line(order.get("lines"), text)
        score = 0
        if selected:
            line = selected[1]
            name = str(line.get("name") or "").lower()
            if name and name in text_lower:
                score += 20
            for token in re.split(r"[^a-z0-9]+", name):
                if len(token) >= 3 and token in text_lower:
                    score += 3
        if best is None or score > best[0]:
            best = (score, order, oid)
    assert best is not None
    return best[1], best[2]


def _customer_returns_count(ctx: HandlerContext, customer: str) -> int:
    if not customer:
        return 0
    try:
        raw = _read(ctx, "helpdesk_customer_returns", {"customer": customer, "days": 90})
    except WorldBusinessError:
        return 0
    if isinstance(raw, dict):
        count = raw.get("count")
        if isinstance(count, int) and not isinstance(count, bool):
            return count
        if isinstance(count, str):
            try:
                return int(count.strip())
            except ValueError:
                pass
        returns = raw.get("returns")
        if isinstance(returns, list):
            return len(returns)
    if isinstance(raw, list):
        return len(raw)
    return 0


def _build_plan(
    *,
    ctx: HandlerContext,
    ticket: dict[str, Any],
    text: str,
    order: dict[str, Any] | None,
    order_id: str | None,
    line_id: str | None,
    line: dict[str, Any] | None,
    decision: dict[str, Any],
    virtual_now: Any,
    base: str,
) -> dict[str, Any]:
    ticket_id = str(ticket.get("ticket_id") or "")
    order_dict = order or {}
    line_dict = line or {}
    decision_name = str(decision.get("decision") or "")
    plan: dict[str, Any] = {
        "ticket_id": ticket_id,
        "base_key": base,
        "product_id": ctx.product_id,
        "run_id": ctx.run_id,
        "decision": decision_name,
        "rule_ids": list(decision.get("rule_ids") or []),
        "policy_version": str(decision.get("policy_version") or "v1"),
        "ticket_customer": _first_str(
            ticket.get("customer"), order_dict.get("customer")
        ),
        "ticket_email": _first_str(ticket.get("email"), order_dict.get("email")),
        "credit_customer": _first_str(
            ticket.get("customer"),
            ticket.get("email"),
            order_dict.get("customer"),
        ),
        "shop_order_id": str(order_id or ""),
        "line_id": str(line_id or ""),
        "line_name": str(line_dict.get("name") or "item"),
        "line_sku": str(line_dict.get("sku") or ""),
        "line_final_sale": bool(line_dict.get("final_sale")),
        "gift": bool(decision.get("gift") or order_dict.get("gift")),
        "label_free": bool(decision.get("label_free")),
        "shipping_refund": bool(decision.get("shipping_refund")),
        "shipping_line_id": str(decision.get("shipping_line_id") or "SHIP"),
        "shipping_amount_cents": int(decision.get("shipping_amount_cents") or 0),
        "item_value_cents": int(decision.get("item_value_cents") or 0),
        "paid_cents": int(decision.get("paid_cents") or 0),
        "remaining_cents": int(decision.get("remaining_cents") or 0),
        "refund_amount_cents": int(decision.get("refund_amount_cents") or 0),
        "credit_amount_cents": int(decision.get("credit_amount_cents") or 0),
        "offer_credit_cents": int(decision.get("offer_credit_cents") or 0),
        "offer_exchange": bool(decision.get("offer_exchange")),
        "offer_requires_approval": bool(decision.get("offer_requires_approval")),
        "requires_approval": bool(decision.get("requires_approval")),
        "approval_amount_cents": int(decision.get("approval_amount_cents") or 0),
        "fallback_amount_cents": int(decision.get("fallback_amount_cents") or 0),
        "fallback_requires_approval": bool(decision.get("fallback_requires_approval")),
        "fallback_shipping_refund": bool(decision.get("fallback_shipping_refund")),
        "fallback_triggered": False,
        "days": int(decision.get("days") or 0),
        "full_window_days": int(decision.get("full_window_days") or 30),
        "partial_kit": bool(decision.get("partial_kit")),
        "returned_parts": list(decision.get("returned_parts") or []),
        "missing_parts_deduction": bool(decision.get("missing_parts_deduction")),
        "handoff_reason": str(decision.get("handoff_reason") or ""),
        "decline_code": str(decision.get("decline_code") or ""),
        "credit_context": "gift" if decision_name == "credit" else "",
        "virtual_now": virtual_now,
        "flags": {
            str(k): bool(v) for k, v in (decision.get("flags") or {}).items()
        },
    }
    return plan


def _finish_claim(
    ctx: HandlerContext,
    ticket_key: str,
    *,
    status: str,
    summary: str,
    state_name: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clean_summary = str(summary or "")[:2000]
    response: dict[str, Any] = {
        "status": status,
        "summary": clean_summary,
        "state": state_name,
        "completed_at": _utcnow_iso(),
    }
    if extra:
        response.update(extra)
    ctx.state.update_effect(ticket_key, status="done", response=response)
    result: dict[str, Any] = {
        "status": status,
        "summary": clean_summary,
        "retryable": False,
        "state": state_name,
    }
    if extra:
        for key in ("approval_id", "ticket_id", "decision"):
            if key in extra:
                result[key] = extra[key]
    return result


def _duplicate_ticket_result(resp: Any) -> dict[str, Any]:
    stored_status = ""
    earlier = ""
    if isinstance(resp, dict):
        stored_status = str(resp.get("status") or "").strip().lower()
        earlier = str(resp.get("summary") or "")
    if stored_status not in {"handled", "deferred", "rejected"}:
        stored_status = "handled"
    if not earlier:
        earlier = "handled"
    summary = f"Ticket already handled once; no repeat. Earlier: {earlier}"[:2000]
    return {
        "status": stored_status,
        "summary": summary,
        "retryable": False,
        "duplicate": True,
    }


def _wait_effect_done(state: AppState, key: str, timeout: float = 1.5) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = state.get_effect(key)
        if row is None:
            return None
        if row.get("status") == "done":
            return row
        time.sleep(0.1)
    return state.get_effect(key)


def _has_followup_intent(text: str) -> bool:
    flags = policy.text_flags(text)
    return bool(
        flags.get("safety")
        or flags.get("legal")
        or flags.get("accepts_credit")
        or flags.get("accepts_exchange")
        or flags.get("declines_offer")
        or flags.get("wants_refund")
    )


def _deferred_transient(ticket_id: str, *, summary: str | None = None) -> dict[str, Any]:
    return {
        "status": "deferred",
        "summary": summary
        or "World services are temporarily unavailable; no money moved and no duplicate action was taken. Please retry.",
        "retryable": True,
        "ticket_id": ticket_id,
    }


def _decision_from_approval(approval: Mapping[str, Any] | None) -> str | None:
    if not isinstance(approval, Mapping):
        return None
    status = str(approval.get("status") or "").strip().lower()
    if status.startswith("approved"):
        return "approved"
    if status.startswith("rejected"):
        return "rejected"
    if status == "pending":
        return None
    req = approval.get("request")
    if isinstance(req, Mapping):
        return _normalize_decision(req.get("decision"))
    return None


def _approval_id_for_ticket(row: Mapping[str, Any] | None) -> str:
    if not isinstance(row, Mapping):
        return ""
    req = row.get("request") if isinstance(row.get("request"), Mapping) else {}
    resp = row.get("response") if isinstance(row.get("response"), Mapping) else {}
    plan = req.get("plan") if isinstance(req.get("plan"), Mapping) else {}
    return _first_str(resp.get("approval_id"), req.get("approval_id"), plan.get("approval_id"))


def _ticket_id_for_effect(row: Mapping[str, Any] | None, key: str = "") -> str:
    if not isinstance(row, Mapping):
        return ""
    req = row.get("request") if isinstance(row.get("request"), Mapping) else {}
    resp = row.get("response") if isinstance(row.get("response"), Mapping) else {}
    plan = req.get("plan") if isinstance(req.get("plan"), Mapping) else {}
    value = _first_str(
        req.get("ticket_id"),
        resp.get("ticket_id"),
        plan.get("ticket_id"),
        plan.get("ticket_id"),
    )
    if value:
        return value
    parts = str(key or "").split(":")
    return parts[-1] if len(parts) >= 4 else ""


def _meta_for_approval_retry(
    approval: Mapping[str, Any],
    decision: str,
    *,
    fallback: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    req = approval.get("request") if isinstance(approval.get("request"), Mapping) else {}
    base = req.get("decision_meta") if isinstance(req.get("decision_meta"), Mapping) else {}
    meta = dict(fallback or {})
    meta.update({str(k): v for k, v in base.items()})
    meta.setdefault("type", "approval.decided")
    meta["decision"] = decision
    by = _first_str(meta.get("by"), req.get("decision_by"))
    if by:
        meta["by"] = by
    event_id = _first_str(meta.get("event_id"), req.get("decision_event_id"))
    if event_id:
        meta["event_id"] = event_id
    return meta


def _approval_event_result(
    result: Mapping[str, Any],
    approval_id: str,
    decision: str,
) -> dict[str, Any]:
    return {
        "status": "handled" if not result.get("retryable") else "deferred",
        "summary": str(result.get("summary") or f"Approval {approval_id} {decision}.")[:2000],
        "retryable": bool(result.get("retryable")),
        "approval_id": approval_id,
        "decision": decision,
    }


def _repair_ticket_effect_from_approval(
    ctx: HandlerContext,
    ticket_key: str,
    approval: Mapping[str, Any],
    decision: str,
    ticket_id: str,
) -> None:
    approval_id = str(approval.get("approval_id") or "")
    req = approval.get("request") if isinstance(approval.get("request"), Mapping) else {}
    stored_result = req.get("result") if isinstance(req.get("result"), Mapping) else {}
    summary = str(
        stored_result.get("summary") or f"Approval {approval_id} was {decision} for {ticket_id}."
    )
    state_name = "with_person" if decision == "rejected" else "completed"
    try:
        ctx.state.update_effect(
            ticket_key,
            status="done",
            response={
                "status": "handled",
                "summary": summary[:2000],
                "state": state_name,
                "approval_id": approval_id,
                "decision": decision,
                "ticket_id": ticket_id,
                "completed_at": _utcnow_iso(),
            },
        )
    except Exception:
        pass


def _resume_approval_completion(
    ctx: HandlerContext,
    ticket_key: str,
    existing_row: Mapping[str, Any] | None,
    approval: Mapping[str, Any],
    request_id: str | None,
    ticket_id: str = "",
) -> dict[str, Any]:
    approval_id = str(approval.get("approval_id") or "")
    decision = _decision_from_approval(approval)
    row = existing_row if isinstance(existing_row, Mapping) else {}
    resp = row.get("response") if isinstance(row.get("response"), Mapping) else {}
    if not ticket_id:
        ticket_id = _ticket_id_for_effect(row)
    if decision is None:
        return _duplicate_ticket_result(resp)
    status_value = str(approval.get("status") or "").strip().lower()
    if status_value in {"approved", "rejected"}:
        _repair_ticket_effect_from_approval(ctx, ticket_key, approval, decision, ticket_id)
        req = approval.get("request") if isinstance(approval.get("request"), Mapping) else {}
        stored_result = req.get("result") if isinstance(req.get("result"), Mapping) else {}
        summary = str(
            stored_result.get("summary") or f"Approval {approval_id} was {decision} for {ticket_id}."
        )
        return {
            "status": "handled",
            "summary": summary[:2000],
            "retryable": False,
            "approval_id": approval_id,
            "decision": decision,
        }
    meta = _meta_for_approval_retry(approval, decision)
    try:
        result = process_approval_decision(
            ctx,
            approval_id,
            decision,
            event_meta=meta,
            delivery_id=request_id or approval_id,
        )
    except Exception:
        result = {
            "status": "deferred",
            "summary": f"Approval {approval_id} is {decision}, but completion failed temporarily; no duplicate action will be taken and completion will retry.",
            "retryable": True,
        }
    summary = str(result.get("summary") or "")
    if result.get("retryable"):
        return {
            "status": "deferred",
            "summary": summary[:2000]
            or "World services are temporarily unavailable; no duplicate action was taken and completion will retry.",
            "retryable": True,
            "ticket_id": ticket_id,
            "approval_id": approval_id,
            "decision": decision,
        }
    try:
        ctx.state.complete_retry_events_for_approval(
            approval_id, _approval_event_result(result, approval_id, decision)
        )
    except Exception:
        pass
    return {
        "status": "handled",
        "summary": summary[:2000],
        "retryable": False,
        "approval_id": approval_id,
        "decision": decision,
    }


def _handle_done_ticket_effect(
    ctx: HandlerContext,
    ticket_key: str,
    row: Mapping[str, Any] | None,
    request_id: str | None,
    ticket_id: str = "",
) -> dict[str, Any]:
    resp = (row or {}).get("response") if isinstance((row or {}).get("response"), Mapping) else {}
    state_name = str(resp.get("state") or "")
    if state_name == "approval_pending":
        approval_id = _approval_id_for_ticket(row)
        approval = ctx.state.get_approval(approval_id) if approval_id else None
        if approval is not None and _decision_from_approval(approval) is not None:
            return _resume_approval_completion(
                ctx, ticket_key, row, approval, request_id, ticket_id=ticket_id
            )
    return _duplicate_ticket_result(resp)


def _ensure_ticket_retry_row(
    state: AppState,
    *,
    product_id: str,
    run_id: str,
    order_id: str,
    ticket_id: str,
    request_id: str,
    kind: str,
    virtual_now: Any,
) -> None:
    if not product_id or not ticket_id:
        return
    key = _ticket_claim_key(product_id, run_id, ticket_id)
    try:
        existing = state.get_effect(key)
        if existing is not None:
            if existing.get("status") == "processing":
                req = existing.get("request") if isinstance(existing.get("request"), Mapping) else {}
                owner = req.get("owner_pid")
                if (
                    isinstance(owner, int)
                    and not isinstance(owner, bool)
                    and owner != os.getpid()
                    and not _pid_alive(owner)
                ):
                    state.update_effect(key, status="retry")
            return
        status, _row = state.claim_effect(
            key,
            product_id=product_id,
            run_id=run_id,
            order_id=order_id,
            delivery_id=request_id,
            operation="ticket",
            request_data={
                "ticket_id": ticket_id,
                "kind": kind,
                "virtual_now": virtual_now,
                "owner_pid": os.getpid(),
                "stage": "retry_read",
            },
            stale_seconds=45.0,
        )
        if status == "claimed":
            state.update_effect(key, status="retry")
    except Exception:
        return


def _resume_saved_plan_without_read(
    ctx: HandlerContext,
    ticket_key: str,
    existing: Mapping[str, Any],
    plan: dict[str, Any],
    request: dict[str, Any],
    *,
    ticket_id: str,
    request_id: str,
    kind: str,
    virtual_now: Any,
) -> dict[str, Any]:
    req_json = existing.get("request") if isinstance(existing.get("request"), Mapping) else {}
    content_hash = str(req_json.get("content_hash") or "")
    base_request = {
        "ticket_id": ticket_id,
        "content_hash": content_hash,
        "kind": kind,
        "virtual_now": virtual_now,
        "owner_pid": os.getpid(),
    }
    status, row = ctx.state.claim_effect(
        ticket_key,
        product_id=ctx.product_id,
        run_id=ctx.run_id,
        order_id=ctx.origin_order_id,
        delivery_id=request_id,
        operation="ticket",
        request_data=base_request,
        stale_seconds=45.0,
    )
    if status == "done":
        return _handle_done_ticket_effect(ctx, ticket_key, row, request_id, ticket_id=ticket_id)
    if status == "busy":
        done = _wait_effect_done(ctx.state, ticket_key, 1.5)
        if done is not None and done.get("status") == "done":
            return _handle_done_ticket_effect(ctx, ticket_key, done, request_id, ticket_id=ticket_id)
        return {
            "status": "handled",
            "summary": f"Ticket {ticket_id} is already being handled; no repeat.",
            "retryable": False,
        }
    if status != "claimed" or row is None:
        return _deferred_transient(ticket_id)
    rj = row.get("request") if isinstance(row.get("request"), Mapping) else {}
    latest_plan = rj.get("plan") if isinstance(rj.get("plan"), Mapping) else None
    if not isinstance(latest_plan, dict) or latest_plan.get("ticket_id") != ticket_id:
        latest_plan = plan
    if rj.get("owner_pid") != os.getpid():
        try:
            ctx.state.update_effect(ticket_key, request_patch={"owner_pid": os.getpid()})
        except Exception:
            pass
    return _execute_ticket_plan(
        ctx,
        ticket_key,
        latest_plan,
        request,
        {"ticket_id": ticket_id},
        request_id,
    )


def _mark_ticket_retry(ctx: HandlerContext, ticket_key: str) -> None:
    try:
        row = ctx.state.get_effect(ticket_key)
        if row is not None and row.get("status") != "done":
            ctx.state.fail_effect(ticket_key, status="retry")
    except Exception:
        pass


def _handle_ticket(ctx: HandlerContext, request: dict[str, Any]) -> dict[str, Any]:
    ticket_id = _extract_ticket_id(request)
    if not ticket_id:
        return {
            "status": "rejected",
            "summary": "Malformed ticket delivery: missing ticket id.",
            "retryable": False,
        }
    payload = request.get("payload")
    virtual_now = request.get("virtual_now")
    kind = str(request.get("kind") or "ticket.created")
    request_id = _first_str(request.get("request_id"), "unknown")
    ticket_key = _ticket_claim_key(ctx.product_id, ctx.run_id, ticket_id)
    try:
        existing = ctx.state.get_effect(ticket_key)
        if existing is not None:
            estatus = str(existing.get("status") or "")
            req_json = existing.get("request") if isinstance(existing.get("request"), Mapping) else {}
            resp_json = existing.get("response") if isinstance(existing.get("response"), Mapping) else {}
            if estatus == "done":
                state_name = str(resp_json.get("state") or "")
                if state_name == "approval_pending":
                    approval_id = _approval_id_for_ticket(existing)
                    approval = ctx.state.get_approval(approval_id) if approval_id else None
                    if approval is not None and _decision_from_approval(approval) is not None:
                        return _resume_approval_completion(
                            ctx, ticket_key, existing, approval, request_id, ticket_id=ticket_id
                        )
                    return _duplicate_ticket_result(resp_json)
                if state_name != "awaiting_offer":
                    return _duplicate_ticket_result(resp_json)
            elif estatus == "processing":
                owner_pid = req_json.get("owner_pid")
                if (
                    isinstance(owner_pid, int)
                    and not isinstance(owner_pid, bool)
                    and owner_pid != os.getpid()
                    and not _pid_alive(owner_pid)
                ):
                    ctx.state.update_effect(ticket_key, status="retry")
                    saved_plan = req_json.get("plan")
                    if isinstance(saved_plan, dict) and saved_plan.get("ticket_id") == ticket_id:
                        return _resume_saved_plan_without_read(
                            ctx,
                            ticket_key,
                            existing,
                            saved_plan,
                            request,
                            ticket_id=ticket_id,
                            request_id=request_id,
                            kind=kind,
                            virtual_now=virtual_now,
                        )
            elif estatus == "retry":
                saved_plan = req_json.get("plan")
                if isinstance(saved_plan, dict) and saved_plan.get("ticket_id") == ticket_id:
                    return _resume_saved_plan_without_read(
                        ctx,
                        ticket_key,
                        existing,
                        saved_plan,
                        request,
                        ticket_id=ticket_id,
                        request_id=request_id,
                        kind=kind,
                        virtual_now=virtual_now,
                    )
        try:
            raw_ticket = _read(ctx, "helpdesk_get_ticket", {"ticket_id": ticket_id})
        except WorldTransientError:
            _ensure_ticket_retry_row(
                ctx.state,
                product_id=ctx.product_id,
                run_id=ctx.run_id,
                order_id=ctx.origin_order_id,
                ticket_id=ticket_id,
                request_id=request_id,
                kind=kind,
                virtual_now=virtual_now,
            )
            return _deferred_transient(ticket_id, summary="Help desk is temporarily unavailable; no action taken yet. Please retry.")
        except WorldBusinessError as exc:
            return {
                "status": "handled",
                "summary": f"Ticket {ticket_id} could not be read ({exc.code}); no action taken.",
                "retryable": False,
            }
        ticket = _normalize_ticket(raw_ticket, ticket_id, payload)
        text = str(ticket.get("text") or "")
        content_hash = _content_hash(text)
        merged_into = str(ticket.get("merged_into") or "").strip()
        return _handle_ticket_loaded(
            ctx,
            request,
            ticket=ticket,
            text=text,
            ticket_key=ticket_key,
            content_hash=content_hash,
            merged_into=merged_into,
            kind=kind,
            virtual_now=virtual_now,
            request_id=request_id,
            ticket_id=ticket_id,
        )
    except WorldTransientError:
        _mark_ticket_retry(ctx, ticket_key)
        return _deferred_transient(ticket_id)
    except WorldBusinessError as exc:
        existing = ctx.state.get_effect(ticket_key)
        if existing is not None and existing.get("status") != "done":
            summary = (
                f"Ticket {ticket_id} could not be completed automatically ({exc.code}); "
                "no unsafe money action was taken."
            )
            return _finish_claim(
                ctx,
                ticket_key,
                status="deferred",
                summary=summary,
                state_name="needs_review",
            )
        return {
            "status": "deferred",
            "summary": f"Ticket {ticket_id} could not be completed automatically ({exc.code}); no unsafe money action was taken.",
            "retryable": False,
        }


def _handle_ticket_loaded(
    ctx: HandlerContext,
    request: dict[str, Any],
    *,
    ticket: dict[str, Any],
    text: str,
    ticket_key: str,
    content_hash: str,
    merged_into: str,
    kind: str,
    virtual_now: Any,
    request_id: str,
    ticket_id: str,
) -> dict[str, Any]:
    try:
        existing = ctx.state.get_effect(ticket_key)
        if existing is not None and existing.get("status") == "done":
            old_hash = str((existing.get("request") or {}).get("content_hash") or "")
            resp = existing.get("response") or {}
            if old_hash == content_hash:
                return _duplicate_ticket_result(resp)
            if (
                isinstance(resp, dict)
                and resp.get("state") == "awaiting_offer"
                and not merged_into
                and _has_followup_intent(text)
            ):
                ok, row = ctx.state.reclaim_followup(
                    ticket_key,
                    old_hash=old_hash,
                    new_hash=content_hash,
                    patch={
                        "followup_virtual_now": virtual_now,
                        "followup_kind": kind,
                    },
                )
                if ok and row is not None:
                    return _handle_ticket_followup(
                        ctx,
                        request,
                        ticket,
                        text,
                        ticket_key,
                        row,
                        existing.get("request") or {},
                        content_hash,
                        request_id,
                    )
            return _duplicate_ticket_result(resp)

        base_request = {
            "ticket_id": ticket_id,
            "content_hash": content_hash,
            "kind": kind,
            "virtual_now": virtual_now,
            "owner_pid": os.getpid(),
        }
        status, row = ctx.state.claim_effect(
            ticket_key,
            product_id=ctx.product_id,
            run_id=ctx.run_id,
            order_id=ctx.origin_order_id,
            delivery_id=request_id,
            operation="ticket",
            request_data=base_request,
            stale_seconds=45.0,
        )
        if status == "busy":
            owner_pid = ((row or {}).get("request") or {}).get("owner_pid")
            if (
                isinstance(owner_pid, int)
                and not isinstance(owner_pid, bool)
                and owner_pid != os.getpid()
                and not _pid_alive(owner_pid)
            ):
                # The product process that owned this claim crashed; reclaim it.
                ctx.state.update_effect(ticket_key, status="retry")
                status, row = ctx.state.claim_effect(
                    ticket_key,
                    product_id=ctx.product_id,
                    run_id=ctx.run_id,
                    order_id=ctx.origin_order_id,
                    delivery_id=request_id,
                    operation="ticket",
                    request_data=base_request,
                    stale_seconds=45.0,
                )
        if status == "done":
            resp = (row or {}).get("response") or {}
            old_hash = str(((row or {}).get("request") or {}).get("content_hash") or "")
            if (
                old_hash != content_hash
                and isinstance(resp, dict)
                and resp.get("state") == "awaiting_offer"
                and not merged_into
                and _has_followup_intent(text)
            ):
                ok, reclaimed = ctx.state.reclaim_followup(
                    ticket_key,
                    old_hash=old_hash,
                    new_hash=content_hash,
                    patch={"followup_virtual_now": virtual_now, "followup_kind": kind},
                )
                if ok and reclaimed is not None:
                    return _handle_ticket_followup(
                        ctx,
                        request,
                        ticket,
                        text,
                        ticket_key,
                        reclaimed,
                        (row or {}).get("request") or {},
                        content_hash,
                        request_id,
                    )
            return _duplicate_ticket_result(resp)
        if status == "busy":
            done = _wait_effect_done(ctx.state, ticket_key, 1.5)
            if done is not None and done.get("status") == "done":
                return _duplicate_ticket_result(done.get("response") or {})
            return {
                "status": "handled",
                "summary": f"Ticket {ticket_id} is already being handled; no repeat.",
                "retryable": False,
            }
        if status != "claimed" or row is None:
            return _deferred_transient(ticket_id)

        rj = row.get("request") or {}
        if not isinstance(rj, dict):
            rj = {}
        if rj.get("owner_pid") != os.getpid():
            ctx.state.update_effect(ticket_key, request_patch={"owner_pid": os.getpid()})
            rj = {**rj, "owner_pid": os.getpid()}
        if rj.get("ticket_id") != ticket_id or "content_hash" not in rj:
            ctx.state.update_effect(
                ticket_key,
                request_patch={
                    "ticket_id": ticket_id,
                    "content_hash": content_hash,
                    "kind": kind,
                    "virtual_now": virtual_now,
                    "owner_pid": os.getpid(),
                },
            )
            rj = {**rj, **base_request}
        if rj.get("content_hash") != content_hash:
            # A retry row whose text changed is treated as a fresh evaluation
            # unless the saved plan is for this exact content.
            ctx.state.update_effect(
                ticket_key,
                request_data={**base_request},
            )
            rj = dict(base_request)

        if merged_into:
            summary = f"Ticket {ticket_id} was merged into {merged_into}; no reply or action taken."
            return _finish_claim(
                ctx,
                ticket_key,
                status="handled",
                summary=summary,
                state_name="merged",
            )

        saved_plan = rj.get("plan")
        if isinstance(saved_plan, dict) and saved_plan.get("ticket_id") == ticket_id:
            return _execute_ticket_plan(
                ctx,
                ticket_key,
                saved_plan,
                request,
                ticket,
                request_id,
            )
        return _evaluate_and_plan_ticket(
            ctx,
            request,
            ticket,
            text,
            ticket_key,
            content_hash,
            kind,
            virtual_now,
            request_id,
        )
    except WorldTransientError:
        _mark_ticket_retry(ctx, ticket_key)
        return _deferred_transient(ticket_id)
    except WorldBusinessError as exc:
        existing = ctx.state.get_effect(ticket_key)
        if existing is not None and existing.get("status") != "done":
            summary = (
                f"Ticket {ticket_id} could not be completed automatically ({exc.code}); "
                "no unsafe money action was taken."
            )
            return _finish_claim(
                ctx,
                ticket_key,
                status="deferred",
                summary=summary,
                state_name="needs_review",
            )
        return {
            "status": "deferred",
            "summary": f"Ticket {ticket_id} could not be completed automatically ({exc.code}); no unsafe money action was taken.",
            "retryable": False,
        }


def _evaluate_and_plan_ticket(
    ctx: HandlerContext,
    request: dict[str, Any],
    ticket: dict[str, Any],
    text: str,
    ticket_key: str,
    content_hash: str,
    kind: str,
    virtual_now: Any,
    delivery_id: str,
) -> dict[str, Any]:
    ticket_id = str(ticket.get("ticket_id") or "")
    base = _ticket_base(ctx.product_id, ctx.run_id, ticket_id)
    payload = request.get("payload")
    opened = policy.resolve_opened_at(virtual_now, ticket.get("created_at"))
    change_times: list[datetime | None] = []
    for co in ctx.change_orders or []:
        change_times.append(
            policy.parse_utc_datetime(co.get("virtual_now") or co.get("created_at"))
        )
    version = policy.choose_policy_version(
        ticket_opened_utc=opened,
        change_effective_times_utc=change_times,
        release_major=_major(ctx.active_version),
        env_major=_major(ctx.env_version),
    )
    flags = policy.text_flags(text)
    order: dict[str, Any] | None = None
    order_id: str | None = None
    line: dict[str, Any] | None = None
    line_id: str | None = None
    returns_count: int | None = None
    if not (flags["safety"] or flags["legal"]):
        order, order_id = _resolve_order_for_ticket(ctx, ticket, text, payload)
        if order is not None:
            selected = policy.select_item_line(order.get("lines"), text)
            if selected is not None:
                line_id, line = selected
            if line is not None and not (order.get("dispute_open") or flags["dispute_text"]):
                customer = _first_str(ticket.get("customer"), order.get("customer"))
                returns_count = _customer_returns_count(ctx, customer)
    decision = policy.decide_ticket(
        text=text,
        policy_version=version,
        delivered_on=(order or {}).get("delivered_on") or "",
        opened_at=opened,
        line=line,
        line_id=line_id,
        order=order,
        order_resolved=order is not None,
        ticket=ticket,
        returns_count=returns_count,
    )
    plan = _build_plan(
        ctx=ctx,
        ticket=ticket,
        text=text,
        order=order,
        order_id=order_id,
        line_id=line_id,
        line=line,
        decision=decision,
        virtual_now=virtual_now,
        base=base,
    )
    ctx.state.update_effect(
        ticket_key,
        request_patch={
            "plan": plan,
            "content_hash": content_hash,
            "ticket_id": ticket_id,
            "kind": kind,
            "virtual_now": virtual_now,
            "policy_version": version,
            "stage": "planned",
        },
    )
    return _execute_ticket_plan(ctx, ticket_key, plan, request, ticket, delivery_id)


# --------------------------------------------------------------------------
# execution paths


def _execute_ticket_plan(
    ctx: HandlerContext,
    ticket_key: str,
    plan: dict[str, Any],
    request: dict[str, Any],
    ticket: dict[str, Any],
    delivery_id: str,
) -> dict[str, Any]:
    decision = str(plan.get("decision") or "")
    base = str(plan.get("base_key") or "")
    ticket_id = str(plan.get("ticket_id") or ticket.get("ticket_id") or "")

    if decision == "hand_to_person":
        _note_tool(ctx, base, ticket_id, _note_handoff(plan), delivery_id)
        _status_tool(ctx, base, ticket_id, "with_person", delivery_id)
        _reply_tool(ctx, base, ticket_id, _reply_handoff(plan), delivery_id)
        return _finish_claim(
            ctx,
            ticket_key,
            status="handled",
            summary=_summary_handoff(plan),
            state_name="with_person",
        )

    if decision == "identification_needed":
        _reply_tool(ctx, base, ticket_id, _reply_identification(plan), delivery_id)
        _status_tool(ctx, base, ticket_id, "waiting_on_customer", delivery_id)
        return _finish_claim(
            ctx,
            ticket_key,
            status="handled",
            summary=_summary_identification(plan),
            state_name="awaiting_identification",
        )

    if decision == "decline":
        _reply_tool(ctx, base, ticket_id, _reply_decline(plan), delivery_id)
        _status_tool(ctx, base, ticket_id, "solved", delivery_id)
        return _finish_claim(
            ctx,
            ticket_key,
            status="handled",
            summary=_summary_decline(plan),
            state_name="completed",
        )

    if decision == "offer_late":
        _reply_tool(ctx, base, ticket_id, _reply_offer_late(plan), delivery_id)
        _status_tool(ctx, base, ticket_id, "waiting_on_customer", delivery_id)
        return _finish_claim(
            ctx,
            ticket_key,
            status="handled",
            summary=_summary_offer_late(plan),
            state_name="awaiting_offer",
        )

    if decision == "accept_exchange":
        return _execute_accept_exchange(ctx, ticket_key, plan, delivery_id)

    if decision in {"refund", "credit", "accept_credit", "defect_refund"} and plan.get("requires_approval"):
        return _request_approval_and_defer(ctx, ticket_key, plan, request, ticket, delivery_id)

    if decision == "refund":
        return _execute_refund_plan(
            ctx, ticket_key, plan, delivery_id, approved=False
        )
    if decision in {"credit", "accept_credit"}:
        return _execute_credit_plan(
            ctx,
            ticket_key,
            plan,
            delivery_id,
            approved=False,
            is_followup=(decision == "accept_credit"),
        )
    if decision == "defect_replacement_first":
        return _execute_defect_replacement_first(ctx, ticket_key, plan, request, ticket, delivery_id)
    if decision == "defect_refund":
        return _execute_defect_fallback_plan(ctx, ticket_key, plan, delivery_id, approved=False)
    if decision in {"decline_offer", "followup_wait"}:
        return _execute_followup_light(ctx, ticket_key, plan, delivery_id)

    return _finish_claim(
        ctx,
        ticket_key,
        status="handled",
        summary=f"Ticket {ticket_id} noted with no action required.",
        state_name="noop",
    )


def _ensure_label_for_plan(
    ctx: HandlerContext,
    plan: dict[str, Any],
    delivery_id: str | None,
) -> None:
    base = str(plan.get("base_key") or "")
    order_id = str(plan.get("shop_order_id") or "")
    line_id = str(plan.get("line_id") or "")
    if not order_id or not line_id:
        return
    ok, _resp, err = _label_tool(
        ctx,
        base,
        order_id,
        line_id,
        bool(plan.get("label_free")),
        delivery_id,
    )
    if not ok:
        code = str((err or {}).get("code") or "label_error")
        raise WorldBusinessError(f"payments_label failed ({code})", code=code)


def _refund_shipping_if_needed(
    ctx: HandlerContext,
    plan: dict[str, Any],
    delivery_id: str | None,
) -> None:
    if not plan.get("shipping_refund"):
        return
    ship_line = str(plan.get("shipping_line_id") or "SHIP")
    amount = int(plan.get("shipping_amount_cents") or 0)
    if amount <= 0:
        return
    base = str(plan.get("base_key") or "")
    order_id = str(plan.get("shop_order_id") or "")
    ticket_id = str(plan.get("ticket_id") or "")
    ok, _resp, err = _refund_tool(
        ctx,
        base,
        order_id,
        ship_line,
        amount,
        f"Original shipping refunded under R5 for ticket {ticket_id}",
        delivery_id,
    )
    if not ok:
        code = str((err or {}).get("code") or "refund_error")
        raise WorldBusinessError(f"shipping refund failed ({code})", code=code)


def _execute_refund_plan(
    ctx: HandlerContext,
    ticket_key: str,
    plan: dict[str, Any],
    delivery_id: str,
    *,
    approved: bool,
) -> dict[str, Any]:
    base = str(plan.get("base_key") or "")
    ticket_id = str(plan.get("ticket_id") or "")
    line_id = str(plan.get("line_id") or "")
    order_id = str(plan.get("shop_order_id") or "")
    amount = int(plan.get("refund_amount_cents") or 0)
    is_followup = False
    if amount <= 0:
        suffix = ("reply", "decision") if (approved or is_followup) else ("reply",)
        _reply_tool(ctx, base, ticket_id, _reply_no_refund(plan, kind="refund"), delivery_id, suffix=suffix)
        _status_tool(ctx, base, ticket_id, "solved", delivery_id)
        return _finish_claim(
            ctx,
            ticket_key,
            status="handled",
            summary=_summary_no_refund(plan, kind="refund"),
            state_name="completed",
        )
    _ensure_label_for_plan(ctx, plan, delivery_id)
    ok, _resp, err = _refund_tool(
        ctx,
        base,
        order_id,
        line_id,
        amount,
        f"Refund under {_rules_text(plan)} for ticket {ticket_id}",
        delivery_id,
    )
    if not ok:
        code = str((err or {}).get("code") or "refund_error")
        if code == "exceeds_remaining":
            suffix = ("reply", "decision") if approved else ("reply",)
            _reply_tool(ctx, base, ticket_id, _reply_no_refund(plan, kind="refund"), delivery_id, suffix=suffix)
            _status_tool(ctx, base, ticket_id, "solved", delivery_id)
            return _finish_claim(
                ctx,
                ticket_key,
                status="handled",
                summary=_summary_no_refund(plan, kind="refund"),
                state_name="completed",
            )
        raise WorldBusinessError(f"payments_refund failed ({code})", code=code)
    _refund_shipping_if_needed(ctx, plan, delivery_id)
    suffix = ("reply", "decision") if approved else ("reply",)
    _reply_tool(
        ctx,
        base,
        ticket_id,
        _reply_refund(plan, approved=approved),
        delivery_id,
        suffix=suffix,
    )
    _status_tool(ctx, base, ticket_id, "solved", delivery_id)
    summary = _summary_refund(plan, approved=approved)
    extra: dict[str, Any] = {}
    if approved:
        extra["approval_id"] = plan.get("approval_id")
    return _finish_claim(
        ctx,
        ticket_key,
        status="handled",
        summary=summary,
        state_name="completed",
        extra=extra,
    )


def _credit_exceeds_remaining_fallback(
    ctx: HandlerContext,
    ticket_key: str,
    base: str,
    ticket_id: str,
    plan: dict[str, Any],
    delivery_id: str,
    *,
    approved: bool,
    is_followup: bool,
) -> dict[str, Any]:
    """Conservative no-money fallback when payments_credit rejects the amount.

    This can happen for a v2 late-return bonus that is above the line's
    remaining balance.  No credit is issued, the rejection is recorded once in
    an internal note, and the customer/ticket are closed without retrying the
    money mutation.
    """
    suffix = ("reply", "decision") if (approved or is_followup) else ("reply",)
    _note_tool(
        ctx,
        base,
        ticket_id,
        (
            f"Store credit for ticket {ticket_id} was rejected by payments (exceeds_remaining); "
            "no credit was issued and no unsafe money action was taken."
        ),
        delivery_id,
        suffix=("note", "credit_exceeds_remaining"),
    )
    _reply_tool(
        ctx,
        base,
        ticket_id,
        _reply_no_refund(plan, kind="credit"),
        delivery_id,
        suffix=suffix,
    )
    _status_tool(ctx, base, ticket_id, "solved", delivery_id)
    return _finish_claim(
        ctx,
        ticket_key,
        status="handled",
        summary=_summary_no_refund(plan, kind="credit"),
        state_name="completed",
    )


def _execute_credit_plan(
    ctx: HandlerContext,
    ticket_key: str,
    plan: dict[str, Any],
    delivery_id: str,
    *,
    approved: bool,
    is_followup: bool,
) -> dict[str, Any]:
    base = str(plan.get("base_key") or "")
    ticket_id = str(plan.get("ticket_id") or "")
    line_id = str(plan.get("line_id") or "")
    order_id = str(plan.get("shop_order_id") or "")
    amount = int(plan.get("credit_amount_cents") or 0)
    if amount <= 0:
        suffix = ("reply", "decision") if (approved or is_followup) else ("reply",)
        _reply_tool(ctx, base, ticket_id, _reply_no_refund(plan, kind="credit"), delivery_id, suffix=suffix)
        _status_tool(ctx, base, ticket_id, "solved", delivery_id)
        return _finish_claim(
            ctx,
            ticket_key,
            status="handled",
            summary=_summary_no_refund(plan, kind="credit"),
            state_name="completed",
        )
    _ensure_label_for_plan(ctx, plan, delivery_id)
    customer = _first_str(
        plan.get("credit_customer"),
        plan.get("ticket_customer"),
        plan.get("ticket_email"),
    )
    ok, _resp, err = _credit_tool(
        ctx,
        base,
        order_id,
        line_id,
        amount,
        customer,
        f"Store credit under {_rules_text(plan)} for ticket {ticket_id}",
        delivery_id,
    )
    if not ok:
        code = str((err or {}).get("code") or "credit_error")
        if code == "exceeds_remaining":
            return _credit_exceeds_remaining_fallback(
                ctx,
                ticket_key,
                base,
                ticket_id,
                plan,
                delivery_id,
                approved=approved,
                is_followup=is_followup,
            )
        raise WorldBusinessError(f"payments_credit failed ({code})", code=code)
    suffix = ("reply", "decision") if (approved or is_followup) else ("reply",)
    _reply_tool(
        ctx,
        base,
        ticket_id,
        _reply_credit(plan, approved=approved, is_followup=is_followup),
        delivery_id,
        suffix=suffix,
    )
    _status_tool(ctx, base, ticket_id, "solved", delivery_id)
    summary = _summary_credit(plan, approved=approved, is_followup=is_followup)
    extra: dict[str, Any] = {}
    if approved:
        extra["approval_id"] = plan.get("approval_id")
    return _finish_claim(
        ctx,
        ticket_key,
        status="handled",
        summary=summary,
        state_name="completed",
        extra=extra,
    )


def _replacement_failed(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return resp is None
    if resp.get("ok") is False:
        return True
    if resp.get("out_of_stock") is True:
        return True
    status = str(resp.get("status") or resp.get("result") or "").strip().lower()
    if status in {"out_of_stock", "declined", "unavailable", "rejected", "failed", "no_stock"}:
        return True
    error = str(resp.get("error") or resp.get("reason") or "").lower()
    if any(marker in error for marker in ("out_of_stock", "out of stock", "declined", "unavailable")):
        return True
    return False


def _execute_defect_replacement_first(
    ctx: HandlerContext,
    ticket_key: str,
    plan: dict[str, Any],
    request: dict[str, Any],
    ticket: dict[str, Any],
    delivery_id: str,
) -> dict[str, Any]:
    base = str(plan.get("base_key") or "")
    ticket_id = str(plan.get("ticket_id") or "")
    order_id = str(plan.get("shop_order_id") or "")
    line_id = str(plan.get("line_id") or "")
    _ensure_label_for_plan(ctx, plan, delivery_id)
    ok, resp, err = _replacement_tool(ctx, base, order_id, line_id, delivery_id)
    failed = (not ok) or _replacement_failed(resp)
    if not failed:
        # R5: a successful replacement gets the free label only.  Original
        # shipping is not refunded unless the refund fallback actually runs.
        _reply_tool(ctx, base, ticket_id, _reply_defect_replacement(plan), delivery_id)
        _status_tool(ctx, base, ticket_id, "solved", delivery_id)
        return _finish_claim(
            ctx,
            ticket_key,
            status="handled",
            summary=_summary_defect_replacement(plan),
            state_name="completed",
        )

    updated = dict(plan)
    updated["fallback_triggered"] = True
    updated["fallback_error_code"] = str((err or {}).get("code") or "unavailable")
    updated["shipping_refund"] = bool(
        updated.get("shipping_refund")
        or updated.get("fallback_shipping_refund")
        or int(updated.get("shipping_amount_cents") or 0) > 0
    )
    fallback_amount = int(updated.get("fallback_amount_cents") or 0)
    shipping_amount = (
        int(updated.get("shipping_amount_cents") or 0) if updated.get("shipping_refund") else 0
    )
    if fallback_amount > 0 and updated.get("fallback_requires_approval"):
        updated["requires_approval"] = True
        updated["approval_amount_cents"] = max(fallback_amount, shipping_amount)
        ctx.state.update_effect(ticket_key, request_patch={"plan": updated})
        return _request_approval_and_defer(ctx, ticket_key, updated, request, ticket, delivery_id)
    ctx.state.update_effect(ticket_key, request_patch={"plan": updated})
    return _execute_defect_fallback_plan(ctx, ticket_key, updated, delivery_id, approved=False)


def _execute_defect_fallback_plan(
    ctx: HandlerContext,
    ticket_key: str,
    plan: dict[str, Any],
    delivery_id: str,
    *,
    approved: bool,
) -> dict[str, Any]:
    base = str(plan.get("base_key") or "")
    ticket_id = str(plan.get("ticket_id") or "")
    order_id = str(plan.get("shop_order_id") or "")
    line_id = str(plan.get("line_id") or "")
    item_amount = int(plan.get("fallback_amount_cents") or plan.get("refund_amount_cents") or 0)
    _ensure_label_for_plan(ctx, plan, delivery_id)
    if item_amount > 0:
        if plan.get("gift"):
            customer = _first_str(
                plan.get("credit_customer"),
                plan.get("ticket_customer"),
                plan.get("ticket_email"),
            )
            ok, _resp, err = _credit_tool(
                ctx,
                base,
                order_id,
                line_id,
                item_amount,
                customer,
                f"Store credit for defective/damaged gift item under R3/R5/R8 (ticket {ticket_id})",
                delivery_id,
            )
            if not ok:
                code = str((err or {}).get("code") or "credit_error")
                if code == "exceeds_remaining":
                    return _credit_exceeds_remaining_fallback(
                        ctx,
                        ticket_key,
                        base,
                        ticket_id,
                        plan,
                        delivery_id,
                        approved=approved,
                        is_followup=False,
                    )
                raise WorldBusinessError(f"payments_credit failed ({code})", code=code)
        else:
            ok, _resp, err = _refund_tool(
                ctx,
                base,
                order_id,
                line_id,
                item_amount,
                f"Refund for defective/damaged item under R3/R5 (ticket {ticket_id})",
                delivery_id,
            )
            if not ok:
                code = str((err or {}).get("code") or "refund_error")
                raise WorldBusinessError(f"payments_refund failed ({code})", code=code)
    _refund_shipping_if_needed(ctx, plan, delivery_id)
    suffix = ("reply", "decision") if approved else ("reply",)
    _reply_tool(
        ctx,
        base,
        ticket_id,
        _reply_defect_fallback(plan, approved=approved),
        delivery_id,
        suffix=suffix,
    )
    _status_tool(ctx, base, ticket_id, "solved", delivery_id)
    summary = _summary_defect_fallback(plan, approved=approved)
    extra: dict[str, Any] = {}
    if approved:
        extra["approval_id"] = plan.get("approval_id")
    return _finish_claim(
        ctx,
        ticket_key,
        status="handled",
        summary=summary,
        state_name="completed",
        extra=extra,
    )


def _request_approval_and_defer(
    ctx: HandlerContext,
    ticket_key: str,
    plan: dict[str, Any],
    request: dict[str, Any],
    ticket: dict[str, Any],
    delivery_id: str,
) -> dict[str, Any]:
    base = str(plan.get("base_key") or "")
    ticket_id = str(plan.get("ticket_id") or "")
    amount = int(plan.get("approval_amount_cents") or 0)
    if amount <= 0:
        amount = int(
            plan.get("refund_amount_cents")
            or plan.get("credit_amount_cents")
            or plan.get("fallback_amount_cents")
            or 0
        )
    plan = dict(plan)
    plan["approval_amount_cents"] = amount
    key = _key(base, "approval")
    args = {
        "channel": "refund-approvals",
        "subject": ticket_id,
        "amount": amount,
        "reason": _approval_reason(plan),
        "idempotency_key": key,
    }
    ok, resp, err = _mutation(
        ctx,
        key,
        "teamchat_request_approval",
        args,
        delivery_id=delivery_id,
    )
    if not ok:
        summary = (
            f"Approval request for {ticket_id} could not be submitted "
            f"({(err or {}).get('code') or 'error'}); no money has moved."
        )
        return _finish_claim(
            ctx,
            ticket_key,
            status="deferred",
            summary=summary,
            state_name="approval_failed",
            extra={"ticket_id": ticket_id},
        )
    approval_id = _extract_approval_id(resp)
    if not approval_id:
        raise WorldTransientError("team chat did not return an approval id", code="protocol")

    ctx.state.update_effect(
        ticket_key,
        request_patch={
            "plan": plan,
            "approval_id": approval_id,
            "stage": "approval_pending",
        },
    )
    existing = ctx.state.get_approval(approval_id)
    if existing is not None and existing.get("status") in {"approved", "rejected"}:
        result = (existing.get("request") or {}).get("result") or {}
        summary = str(
            result.get("summary")
            or f"Approval {approval_id} was {existing.get('status')} for {ticket_id}."
        )
        return _finish_claim(
            ctx,
            ticket_key,
            status="handled",
            summary=summary,
            state_name="with_person" if existing.get("status") == "rejected" else "completed",
            extra={
                "approval_id": approval_id,
                "ticket_id": ticket_id,
                "decision": str(existing.get("status") or ""),
            },
        )
    if existing is None:
        ctx.state.save_approval_pending(
            approval_id,
            product_id=ctx.product_id,
            order_id=ctx.origin_order_id,
            delivery_id=delivery_id,
            run_id=ctx.run_id,
            request_data={
                "plan": plan,
                "ticket_id": ticket_id,
                "subject": ticket_id,
                "amount": amount,
                "decision": None,
                "requested_at": _utcnow_iso(),
            },
        )
    note_text = (
        f"Approval {approval_id} requested in refund-approvals for {policy.format_money(amount)} "
        f"on {ticket_id} under {_rules_text(plan)} (R10). No money moved yet."
    )
    _note_tool(ctx, base, ticket_id, note_text, delivery_id, suffix=("note", "approval"))
    pending_summary = _pending_approval_summary(plan, approval_id)
    # Re-check for a racing decision before overwriting the ticket's summary.
    latest = ctx.state.get_approval(approval_id)
    if latest is not None and latest.get("status") in {"approved", "rejected"}:
        result = (latest.get("request") or {}).get("result") or {}
        summary = str(result.get("summary") or pending_summary)
        return _finish_claim(
            ctx,
            ticket_key,
            status="handled",
            summary=summary,
            state_name="with_person" if latest.get("status") == "rejected" else "completed",
            extra={
                "approval_id": approval_id,
                "ticket_id": ticket_id,
                "decision": str(latest.get("status") or ""),
            },
        )
    return _finish_claim(
        ctx,
        ticket_key,
        status="deferred",
        summary=pending_summary,
        state_name="approval_pending",
        extra={
            "approval_id": approval_id,
            "ticket_id": ticket_id,
            "approval_amount_cents": amount,
        },
    )


def _execute_accept_exchange(
    ctx: HandlerContext,
    ticket_key: str,
    plan: dict[str, Any],
    delivery_id: str,
) -> dict[str, Any]:
    base = str(plan.get("base_key") or "")
    ticket_id = str(plan.get("ticket_id") or "")
    order_id = str(plan.get("shop_order_id") or "")
    line_id = str(plan.get("line_id") or "")
    sku = str(plan.get("line_sku") or "")
    ok, _resp, err = _exchange_tool(ctx, base, order_id, line_id, sku, delivery_id)
    if ok:
        reply = (
            "Thanks for confirming. Under R2 and R5, we've arranged an exchange for your item.\n\n"
            "Halden Trail Support"
        )
        summary = f"Exchange arranged on {ticket_id} under R2/R5; ticket solved."
        _reply_tool(ctx, base, ticket_id, reply, delivery_id, suffix=("reply", "decision"))
        _status_tool(ctx, base, ticket_id, "solved", delivery_id)
        return _finish_claim(
            ctx,
            ticket_key,
            status="handled",
            summary=summary,
            state_name="completed",
        )
    code = str((err or {}).get("code") or "exchange_error")
    credit_amount = int(plan.get("offer_credit_cents") or 0)
    reply = (
        "Sorry, we couldn't arrange the exchange right now. The store credit offer of "
        f"{policy.format_money(credit_amount)} under R2 and R5 is still available; reply to accept it.\n\n"
        "Halden Trail Support"
    )
    summary = f"Exchange unavailable on {ticket_id} ({code}); asked customer to accept store credit instead (R2/R5)."
    _reply_tool(ctx, base, ticket_id, reply, delivery_id, suffix=("reply", "followup"))
    return _finish_claim(
        ctx,
        ticket_key,
        status="handled",
        summary=summary,
        state_name="awaiting_offer",
    )


def _execute_followup_light(
    ctx: HandlerContext,
    ticket_key: str,
    plan: dict[str, Any],
    delivery_id: str,
) -> dict[str, Any]:
    base = str(plan.get("base_key") or "")
    ticket_id = str(plan.get("ticket_id") or "")
    summary = str(plan.get("summary") or f"Follow-up on {ticket_id} noted.")
    reply = str(plan.get("reply_text") or "")
    if reply:
        _reply_tool(ctx, base, ticket_id, reply, delivery_id, suffix=("reply", "followup"))
    state_name = str(plan.get("state_name") or "awaiting_offer")
    if plan.get("final_status") == "solved":
        _status_tool(ctx, base, ticket_id, "solved", delivery_id)
    return _finish_claim(
        ctx,
        ticket_key,
        status="handled",
        summary=summary,
        state_name=state_name,
    )


# --------------------------------------------------------------------------
# follow-up ticket handling (same ticket id, changed text after late offer)


def _handle_ticket_followup(
    ctx: HandlerContext,
    request: dict[str, Any],
    ticket: dict[str, Any],
    text: str,
    ticket_key: str,
    row: dict[str, Any],
    previous_request: dict[str, Any],
    content_hash: str,
    delivery_id: str,
) -> dict[str, Any]:
    ticket_id = str(ticket.get("ticket_id") or "")
    prev_plan = previous_request.get("plan") if isinstance(previous_request.get("plan"), dict) else {}
    if not isinstance(prev_plan, dict):
        prev_plan = {}
    base = str(prev_plan.get("base_key") or _ticket_base(ctx.product_id, ctx.run_id, ticket_id))
    flags = policy.text_flags(text)

    try:
        if flags["safety"] or flags["legal"]:
            reason_parts = []
            if flags["safety"]:
                reason_parts.append("injury or safety incident")
            if flags["legal"]:
                reason_parts.append("legal threat")
            plan = {
                **prev_plan,
                "ticket_id": ticket_id,
                "base_key": base,
                "product_id": ctx.product_id,
                "run_id": ctx.run_id,
                "decision": "hand_to_person",
                "rule_ids": ["R11"],
                "handoff_reason": "; ".join(reason_parts),
            }
            ctx.state.update_effect(
                ticket_key,
                request_patch={"plan": plan, "content_hash": content_hash, "stage": "followup_planned"},
            )
            return _execute_ticket_plan(ctx, ticket_key, plan, request, ticket, delivery_id)

        offer_credit = int(prev_plan.get("offer_credit_cents") or 0)
        accepts_credit = bool(flags.get("accepts_credit"))
        accepts_exchange = bool(flags.get("accepts_exchange"))
        if accepts_credit or accepts_exchange:
            # Prefer the explicit choice; if both words appear, use the one tied
            # to an acceptance phrase where possible.
            lowered = text.lower()
            if accepts_credit and accepts_exchange:
                credit_pos = lowered.find("credit")
                exchange_pos = re.search(r"\bexchange\b", lowered)
                if exchange_pos and credit_pos >= 0 and exchange_pos.start() < credit_pos:
                    accepts_credit = False
                elif exchange_pos and credit_pos < 0:
                    accepts_credit = False

        if accepts_credit and offer_credit > 0:
            policy_obj = policy.get_policy(str(prev_plan.get("policy_version") or "v1"))
            requires_approval = offer_credit > policy_obj.approval_limit_cents
            rules = list(prev_plan.get("rule_ids") or ["R2", "R5"])
            if requires_approval and "R10" not in rules:
                rules.append("R10")
            plan = {
                **prev_plan,
                "ticket_id": ticket_id,
                "base_key": base,
                "product_id": ctx.product_id,
                "run_id": ctx.run_id,
                "decision": "accept_credit",
                "rule_ids": rules,
                "credit_context": "late_accept",
                "credit_amount_cents": offer_credit,
                "label_free": False,
                "shipping_refund": False,
                "requires_approval": requires_approval,
                "approval_amount_cents": offer_credit if requires_approval else 0,
                "offer_credit_cents": offer_credit,
                "followup": True,
            }
            ctx.state.update_effect(
                ticket_key,
                request_patch={
                    "plan": plan,
                    "content_hash": content_hash,
                    "stage": "followup_planned",
                },
            )
            if requires_approval:
                return _request_approval_and_defer(ctx, ticket_key, plan, request, ticket, delivery_id)
            return _execute_credit_plan(
                ctx,
                ticket_key,
                plan,
                delivery_id,
                approved=False,
                is_followup=True,
            )

        if accepts_exchange and prev_plan.get("offer_exchange"):
            plan = {
                **prev_plan,
                "ticket_id": ticket_id,
                "base_key": base,
                "product_id": ctx.product_id,
                "run_id": ctx.run_id,
                "decision": "accept_exchange",
                "rule_ids": ["R2", "R5"],
                "followup": True,
            }
            ctx.state.update_effect(
                ticket_key,
                request_patch={
                    "plan": plan,
                    "content_hash": content_hash,
                    "stage": "followup_planned",
                },
            )
            return _execute_accept_exchange(ctx, ticket_key, plan, delivery_id)

        if flags.get("declines_offer"):
            plan = {
                **prev_plan,
                "ticket_id": ticket_id,
                "base_key": base,
                "product_id": ctx.product_id,
                "run_id": ctx.run_id,
                "decision": "followup_wait",
                "rule_ids": ["R2", "R5"],
                "summary": f"Customer declined the late-return credit/exchange offer on {ticket_id}; no money moved; ticket solved.",
                "reply_text": (
                    "No problem - we'll leave the order as it is; no credit or exchange was issued.\n\n"
                    "Halden Trail Support"
                ),
                "final_status": "solved",
                "state_name": "completed",
            }
            ctx.state.update_effect(
                ticket_key,
                request_patch={"plan": plan, "content_hash": content_hash, "stage": "followup_planned"},
            )
            return _execute_followup_light(ctx, ticket_key, plan, delivery_id)

        # Unclear follow-up, or a demand for a refund after a late offer.
        wants_refund = bool(flags.get("wants_refund"))
        summary = (
            f"Late-return refund is not available under R2 for {ticket_id}; credit/exchange offer still stands; waiting on customer."
            if wants_refund
            else f"Follow-up on {ticket_id} received; asked customer to choose store credit or exchange (R2/R5)."
        )
        reply = (
            "Late returns are not eligible for a refund under R2. We can still offer store credit "
            f"of {policy.format_money(offer_credit)}{' or an exchange' if prev_plan.get('offer_exchange') else ''}; "
            "please let us know which you prefer.\n\nHalden Trail Support"
            if wants_refund
            else "Please let us know if you'd like the store credit or an exchange for this late return (R2, R5).\n\nHalden Trail Support"
        )
        plan = {
            **prev_plan,
            "ticket_id": ticket_id,
            "base_key": base,
            "product_id": ctx.product_id,
            "run_id": ctx.run_id,
            "decision": "followup_wait",
            "rule_ids": ["R2", "R5"],
            "summary": summary,
            "reply_text": reply,
            "final_status": "waiting",
            "state_name": "awaiting_offer",
            "followup": True,
        }
        ctx.state.update_effect(
            ticket_key,
            request_patch={"plan": plan, "content_hash": content_hash, "stage": "followup_planned"},
        )
        # Keep the original offer plan for future follow-ups by restoring after
        # sending the light reply, while preserving the new content hash.
        result = _execute_followup_light(ctx, ticket_key, plan, delivery_id)
        ctx.state.update_effect(
            ticket_key,
            request_patch={"plan": prev_plan, "content_hash": content_hash, "stage": "offer_standing"},
        )
        return result
    except WorldTransientError:
        ctx.state.fail_effect(ticket_key, status="retry")
        return _deferred_transient(ticket_id)
    except WorldBusinessError as exc:
        return _finish_claim(
            ctx,
            ticket_key,
            status="deferred",
            summary=f"Follow-up for {ticket_id} could not be completed ({exc.code}); no unsafe money action was taken.",
            state_name="needs_review",
        )


# --------------------------------------------------------------------------
# approvals


def _reset_approval_claim_if_incomplete(
    ctx: HandlerContext,
    approval_id: str,
    decision: str,
    error: dict[str, Any],
) -> None:
    current = ctx.state.get_approval(approval_id)
    if current is not None and current.get("status") == decision:
        return
    try:
        ctx.state.fail_approval_decision(approval_id, decision, error)
    except Exception:
        pass


def process_approval_decision(
    ctx: HandlerContext,
    approval_id: str,
    decision: str,
    *,
    event_meta: dict[str, Any] | None = None,
    delivery_id: str | None = None,
) -> dict[str, Any]:
    if decision not in {"approved", "rejected"}:
        return {
            "status": "handled",
            "summary": f"Approval {approval_id} had an unrecognised decision; recorded as a no-op.",
            "retryable": False,
        }
    status, row = ctx.state.claim_approval_decision(
        approval_id,
        decision,
        product_id=ctx.product_id,
        event_meta=event_meta,
    )
    if status == "unknown":
        # The decision webhook can arrive before the ticket handler has saved
        # the pending approval.  Keep the event retryable so a buffered/early
        # decision is processed once the approval appears rather than being
        # permanently marked as a no-op.
        return {
            "status": "deferred",
            "summary": (
                f"Approval {approval_id} is not tracked yet; decision recorded as pending retry."
            ),
            "retryable": True,
            "approval_id": approval_id,
            "decision": decision,
        }
    if status == "busy":
        deadline = ctx.clock() + 1.5
        if ctx.deadline is not None:
            deadline = min(deadline, float(ctx.deadline))
        while ctx.clock() < deadline:
            latest = ctx.state.get_approval(approval_id)
            if latest is not None and latest.get("status") in {"approved", "rejected"}:
                result = (latest.get("request") or {}).get("result") or {}
                earlier = str(result.get("summary") or f"Approval {approval_id} was {latest.get('status')}.")
                return {
                    "status": "handled",
                    "summary": f"Approval {approval_id} already {latest.get('status')}; no repeat. Earlier: {earlier}"[:2000],
                    "retryable": False,
                    "duplicate": True,
                }
            remaining = deadline - ctx.clock()
            if remaining <= 0.01:
                break
            time.sleep(min(0.1, remaining))
        return {
            "status": "deferred",
            "summary": f"Approval {approval_id} decision is still being processed; no repeat, will retry.",
            "retryable": True,
            "approval_id": approval_id,
            "decision": decision,
        }
    if status == "done" and row is not None:
        # Defensive repair: if a crash/manual replay left the ticket row in
        # approval_pending after the approval itself became terminal, finish
        # the local ticket summary without re-running any money mutation.
        try:
            req0 = row.get("request") or {}
            plan0 = req0.get("plan") if isinstance(req0.get("plan"), dict) else {}
            if plan0:
                tid0 = str(plan0.get("ticket_id") or req0.get("ticket_id") or "")
                tkey0 = _ticket_claim_key(
                    str(plan0.get("product_id") or ctx.product_id),
                    str(plan0.get("run_id") or ctx.run_id),
                    tid0,
                )
                eff0 = ctx.state.get_effect(tkey0)
                resp0 = eff0.get("response") if eff0 else None
                if (
                    eff0 is not None
                    and eff0.get("status") == "done"
                    and isinstance(resp0, dict)
                    and resp0.get("state") == "approval_pending"
                ):
                    terminal_decision = (
                        str(row.get("status"))
                        if str(row.get("status")) in {"approved", "rejected"}
                        else decision
                    )
                    _repair_ticket_effect_from_approval(
                        ctx, tkey0, row, terminal_decision, tid0
                    )
        except Exception:
            pass
        result = (row.get("request") or {}).get("result") or {}
        earlier = str(result.get("summary") or f"Approval {approval_id} was {row.get('status')}.")
        summary = f"Approval {approval_id} already {row.get('status')}; no repeat. Earlier: {earlier}"
        return {"status": "handled", "summary": summary[:2000], "retryable": False, "duplicate": True}
    if status == "conflict" and row is not None:
        return {
            "status": "handled",
            "summary": f"Approval {approval_id} was already {row.get('status')}; conflicting {decision} event ignored.",
            "retryable": False,
        }
    if status != "claimed" or row is None:
        return {
            "status": "handled",
            "summary": f"Approval {approval_id} could not be claimed; no action taken.",
            "retryable": False,
        }

    ticket_key = ""
    by = ""
    try:
        req = row.get("request") or {}
        plan = req.get("plan") if isinstance(req.get("plan"), dict) else {}
        if not plan:
            summary = f"Approval {approval_id} was {decision}, but no stored plan was found; no money moved."
            ctx.state.complete_approval(
                approval_id,
                decision,
                {"summary": summary, "decision": decision, "by": (event_meta or {}).get("by", "")},
            )
            return {"status": "handled", "summary": summary, "retryable": False}

        plan = dict(plan)
        plan["approval_id"] = approval_id
        if event_meta and event_meta.get("by"):
            plan["decision_by"] = event_meta.get("by")
        ticket_id = str(plan.get("ticket_id") or req.get("ticket_id") or "")
        plan_run = str(plan.get("run_id") or ctx.run_id)
        plan_product = str(plan.get("product_id") or ctx.product_id)
        ticket_key = _ticket_claim_key(plan_product, plan_run, ticket_id)
        by = str((event_meta or {}).get("by") or req.get("decision_by") or "")

        if decision == "approved":
            decision_name = str(plan.get("decision") or "")
            if decision_name == "refund":
                result = _execute_refund_plan(
                    ctx, ticket_key, plan, delivery_id or approval_id, approved=True
                )
            elif decision_name in {"credit", "accept_credit"}:
                result = _execute_credit_plan(
                    ctx,
                    ticket_key,
                    plan,
                    delivery_id or approval_id,
                    approved=True,
                    is_followup=(decision_name == "accept_credit"),
                )
            elif decision_name in {"defect_refund", "defect_replacement_first"}:
                result = _execute_defect_fallback_plan(
                    ctx, ticket_key, plan, delivery_id or approval_id, approved=True
                )
            else:
                summary = f"Approval {approval_id} approved, but plan '{decision_name}' needs no post-approval action."
                ctx.state.complete_approval(
                    approval_id,
                    "approved",
                    {"summary": summary, "decision": "approved", "by": by},
                )
                return {"status": "handled", "summary": summary, "retryable": False}
            summary = str(result.get("summary") or "")
            ctx.state.complete_approval(
                approval_id,
                "approved",
                {"summary": summary, "decision": "approved", "by": by},
            )
            return {"status": "handled", "summary": summary[:2000], "retryable": False, "approval_id": approval_id}

        # rejected: no money, internal note, reply, with_person
        base = str(plan.get("base_key") or _ticket_base(plan_product, plan_run, ticket_id))
        note_text = _rejected_note(plan, approval_id, by)
        _note_tool(ctx, base, ticket_id, note_text, delivery_id or approval_id, suffix=("note", "decision"))
        _reply_tool(
            ctx,
            base,
            ticket_id,
            _rejected_reply(),
            delivery_id or approval_id,
            suffix=("reply", "decision"),
        )
        _status_tool(ctx, base, ticket_id, "with_person", delivery_id or approval_id)
        summary = _rejected_summary(plan, approval_id)
        ctx.state.update_effect(
            ticket_key,
            status="done",
            response={
                "status": "handled",
                "summary": summary,
                "state": "with_person",
                "approval_id": approval_id,
                "decision": "rejected",
                "completed_at": _utcnow_iso(),
            },
        )
        ctx.state.complete_approval(
            approval_id,
            "rejected",
            {"summary": summary, "decision": "rejected", "by": by},
        )
        return {"status": "handled", "summary": summary, "retryable": False, "approval_id": approval_id}
    except WorldTransientError:
        _reset_approval_claim_if_incomplete(
            ctx,
            approval_id,
            decision,
            {"code": "transient", "message": "world service temporarily unavailable"},
        )
        return {
            "status": "deferred",
            "summary": (
                f"Approval {approval_id} is {decision}, but a world service is temporarily unavailable; "
                "no duplicate money will move and completion will retry."
            ),
            "retryable": True,
            "approval_id": approval_id,
            "decision": decision,
        }
    except WorldBusinessError as exc:
        summary = (
            f"Approval {approval_id} was {decision}, but automatic completion stopped ({exc.code}); "
            "no duplicate action will be taken."
        )
        ctx.state.complete_approval(
            approval_id,
            decision,
            {"summary": summary, "decision": decision, "by": by, "error": exc.code},
        )
        ctx.state.update_effect(
            ticket_key,
            status="done",
            response={
                "status": "deferred",
                "summary": summary,
                "state": "needs_review",
                "approval_id": approval_id,
                "decision": decision,
                "completed_at": _utcnow_iso(),
            },
        )
        return {"status": "handled", "summary": summary, "retryable": False, "approval_id": approval_id}
    except Exception:
        _reset_approval_claim_if_incomplete(
            ctx,
            approval_id,
            decision,
            {"code": "processing_error", "message": "unexpected completion error"},
        )
        return {
            "status": "deferred",
            "summary": (
                f"Approval {approval_id} is {decision}, but completion hit an unexpected error; "
                "no duplicate action will be taken and completion will retry."
            ),
            "retryable": True,
            "approval_id": approval_id,
            "decision": decision,
        }


def _handle_approval_delivery(ctx: HandlerContext, request: dict[str, Any]) -> dict[str, Any]:
    payload = _json_payload(request.get("payload"))
    info = _extract_approval_payload(payload)
    approval_id = str(info.get("approval_id") or "")
    decision = info.get("decision")
    request_id = _first_str(request.get("request_id"), "unknown")
    if not approval_id:
        return {
            "status": "rejected",
            "summary": "Malformed approval.decided delivery: missing approval id.",
            "retryable": False,
        }
    if decision is None:
        return {
            "status": "handled",
            "summary": f"Approval event for {approval_id} had an unrecognised decision; no action taken.",
            "retryable": False,
        }
    event_id = _first_str(info.get("event_id"), request_id)
    event_key = f"deliver:{_comp(ctx.product_id)}:{_comp(event_id)}"
    event_status, _event = ctx.state.claim_event(
        event_key,
        product_id=ctx.product_id,
        order_id=ctx.origin_order_id,
        delivery_id=request_id,
        event_type="approval.decided",
    )
    if event_status in {"done", "busy"}:
        return {
            "status": "handled",
            "summary": f"Approval event for {approval_id} was already received; no repeat.",
            "retryable": False,
            "duplicate": True,
        }
    meta = {
        "type": str(info.get("type") or "approval.decided"),
        "decision": decision,
        "by": str(info.get("by") or ""),
        "subject": str(info.get("subject") or ""),
        "amount": info.get("amount"),
        "event_id": event_id,
        "request_id": request_id,
    }
    try:
        result = process_approval_decision(
            ctx,
            approval_id,
            str(decision),
            event_meta=meta,
            delivery_id=request_id,
        )
    except Exception:
        result = {
            "status": "deferred",
            "summary": f"Approval decision for {approval_id} could not be processed; no unsafe action taken.",
            "retryable": True,
            "approval_id": approval_id,
            "decision": decision,
        }
    try:
        ctx.state.complete_event(
            event_key, result, state="retry" if result.get("retryable") else "done"
        )
    except Exception:
        pass
    result_out = {
        "status": "deferred" if result.get("retryable") else "handled",
        "summary": str(result.get("summary") or "")[:2000],
        "retryable": bool(result.get("retryable")),
        "approval_id": approval_id,
        "decision": decision,
    }
    return result_out


# --------------------------------------------------------------------------
# runtime for the product subprocess


class HaldenRuntime:
    def __init__(
        self,
        *,
        product_id: str,
        version: str = "0.0.0",
        run_id: str = "",
        order_id: str = "",
        db_path: str | Path | None = None,
        world_tools_factory: Callable[..., WorldTools] | None = None,
        enable_background_retry: bool = True,
        delivery_budget_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
        reconcile_interval_seconds: float | None = None,
        reconcile_budget_seconds: float | None = None,
    ) -> None:
        self.product_id = product_id
        self.version = version
        self.run_id = run_id
        self.order_id = order_id
        self.db_path = resolve_db_path(db_path)
        self._factory = world_tools_factory
        self.enable_background_retry = enable_background_retry
        self._clock = clock or time.monotonic
        if delivery_budget_seconds is None:
            raw_budget = os.environ.get("HALDEN_DELIVERY_BUDGET_SECONDS", "").strip()
            try:
                delivery_budget_seconds = float(raw_budget) if raw_budget else DEFAULT_DELIVERY_BUDGET_SECONDS
            except ValueError:
                delivery_budget_seconds = DEFAULT_DELIVERY_BUDGET_SECONDS
        self.delivery_budget_seconds = max(0.05, float(delivery_budget_seconds))
        if reconcile_interval_seconds is None:
            raw_interval = os.environ.get("HALDEN_RECONCILE_INTERVAL_SECONDS", "").strip()
            try:
                reconcile_interval_seconds = (
                    float(raw_interval) if raw_interval else DEFAULT_RECONCILE_INTERVAL_SECONDS
                )
            except ValueError:
                reconcile_interval_seconds = DEFAULT_RECONCILE_INTERVAL_SECONDS
        self.reconcile_interval_seconds = max(0.05, float(reconcile_interval_seconds))
        if reconcile_budget_seconds is None:
            raw_reconcile_budget = os.environ.get("HALDEN_RECONCILE_BUDGET_SECONDS", "").strip()
            try:
                reconcile_budget_seconds = (
                    float(raw_reconcile_budget)
                    if raw_reconcile_budget
                    else DEFAULT_RECONCILE_BUDGET_SECONDS
                )
            except ValueError:
                reconcile_budget_seconds = DEFAULT_RECONCILE_BUDGET_SECONDS
        self.reconcile_budget_seconds = max(0.1, float(reconcile_budget_seconds))
        self._cap_cache: dict[tuple[str, str], str] = {}
        self._cap_lock = threading.Lock()
        self._bg_lock = threading.Lock()
        self._bg_keys: set[tuple[str, ...]] = set()
        self._reconciler = DurableReconciler(
            self._resolve_db_path,
            product_id=self.product_id,
            context_loader=self._reconcile_context,
            interval=self.reconcile_interval_seconds,
            item_budget_seconds=self.reconcile_budget_seconds,
            clock=self._clock,
            name="halden-product-reconciler",
        )

    def _resolve_db_path(self) -> str | None:
        return self.db_path or resolve_db_path(None)

    def start_background_reconciler(self) -> None:
        if not self.enable_background_retry:
            return
        self._reconciler.start()

    def stop_background_reconciler(self) -> None:
        self._reconciler.stop()

    def reconcile_once(self, *, max_items: int | None = None) -> int:
        """Run one durable reconciliation pass (used by background thread/tests)."""
        return self._reconciler.run_once(max_items=max_items)

    def _tools(
        self,
        mcp_url: str,
        token: str,
        *,
        timeout_seconds: float = 9.0,
        total_budget_seconds: float = 26.0,
        backoff: tuple[float, ...] | None = None,
    ) -> WorldTools:
        return _build_tools(
            mcp_url,
            token,
            timeout_seconds=timeout_seconds,
            total_budget_seconds=total_budget_seconds,
            backoff=backoff,
            factory=self._factory,
        )

    def _reconcile_context(self, product_id: str) -> HandlerContext | None:
        db_path = self._resolve_db_path()
        if not db_path or not Path(db_path).is_file():
            return None
        state = AppState(db_path)
        if not state.available:
            return None
        pctx = state.get_product_context(
            product_id,
            self.order_id if product_id == self.product_id else None,
            self.run_id if product_id == self.product_id else None,
        )
        if not pctx:
            return None
        if not self._is_halden_like(pctx):
            return None
        world = pctx.get("world") or {}
        if not world.get("mcp_url") or not world.get("app_token"):
            return None
        if self._ensure_capability(world, budget_seconds=5.0) != "active":
            return None
        tools = self._tools(
            str(world["mcp_url"]),
            str(world["app_token"]),
            timeout_seconds=5.0,
            total_budget_seconds=8.0,
            backoff=(0.5, 1.5, 2.0),
        )
        return _context_from_pctx(
            state=state,
            pctx=pctx,
            world=world,
            tools=tools,
            env_version=self.version if product_id == self.product_id else "",
            env_order_id=self.order_id if product_id == self.product_id else "",
            factory=self._factory,
            clock=self._clock,
        )

    def _load_context(
        self,
        *,
        state: AppState | None = None,
        pctx: dict[str, Any] | None = None,
    ) -> HandlerContext | None:
        db_path = self._resolve_db_path()
        if not db_path or not Path(db_path).is_file():
            return None
        if state is None:
            state = AppState(db_path)
        if not state.available:
            return None
        if pctx is None:
            pctx = state.get_product_context(self.product_id, self.order_id, self.run_id)
        if not pctx:
            return None
        world = pctx.get("world") or {}
        if not world.get("mcp_url") or not world.get("app_token"):
            return None
        tools = self._tools(str(world["mcp_url"]), str(world["app_token"]))
        return _context_from_pctx(
            state=state,
            pctx=pctx,
            world=world,
            tools=tools,
            env_version=self.version,
            env_order_id=self.order_id,
            factory=self._factory,
            clock=self._clock,
        )

    def _is_halden_like(self, pctx: dict[str, Any]) -> bool:
        return _is_halden_like_pctx(pctx)

    def _ensure_capability(self, world: dict[str, Any], *, budget_seconds: float | None = None) -> str:
        mcp_url = str(world.get("mcp_url") or "")
        token = str(world.get("app_token") or "")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
        cache_key = (mcp_url, digest)
        with self._cap_lock:
            cached = self._cap_cache.get(cache_key)
        if cached is not None:
            return cached
        probe_budget = 10.0 if budget_seconds is None else min(10.0, max(0.05, float(budget_seconds)))
        tools = self._tools(
            mcp_url,
            token,
            timeout_seconds=min(5.0, probe_budget),
            total_budget_seconds=probe_budget,
            backoff=(0.5, 1.0),
        )
        try:
            try:
                listed = _run_coro(tools.list_tools(budget_seconds=probe_budget))
            except TypeError:
                listed = _run_coro(tools.list_tools())
        except Exception:
            # Transient transport errors, auth failures and malformed probe
            # responses must not permanently disable the handler; re-probe on
            # the next delivery.
            return "transient"
        names = {
            str(tool.get("name"))
            for tool in listed
            if isinstance(tool, dict) and tool.get("name")
        }
        state_value = "active" if REQUIRED_HALDEN_TOOLS <= names else "inactive"
        with self._cap_lock:
            self._cap_cache[cache_key] = state_value
        return state_value

    def _request_is_approval_like(self, request: dict[str, Any]) -> bool:
        kind = str(request.get("kind") or "").strip().lower()
        payload = _json_payload(request.get("payload"))
        root_type = ""
        if isinstance(payload, dict):
            root_type = str(payload.get("type") or payload.get("event_type") or "").lower()
        return (
            ("approval" in kind and ("decid" in kind or "decision" in kind))
            or root_type.startswith("approval.decided")
            or kind.startswith("approval.decided")
        )

    def _request_is_ticket_like(self, request: dict[str, Any]) -> bool:
        kind = str(request.get("kind") or "").strip().lower()
        payload = _json_payload(request.get("payload"))
        root_type = ""
        if isinstance(payload, dict):
            root_type = str(payload.get("type") or payload.get("event_type") or "").lower()
        if self._request_is_approval_like(request):
            return False
        if "refund.settled" in kind or root_type.startswith("refund.settled"):
            return False
        return (
            "ticket" in kind
            or bool(_extract_ticket_id(request))
            or "ticket" in root_type
        )

    def _persist_approval_transient_retry(
        self,
        state: AppState,
        *,
        pctx: dict[str, Any],
        request: dict[str, Any],
        request_id: str,
        summary: str,
    ) -> bool:
        """Persist an approval.decided delivery so the reconciler can retry it."""
        try:
            payload = _json_payload(request.get("payload"))
            info = _extract_approval_payload(payload)
            approval_id = str(info.get("approval_id") or "")
            decision = info.get("decision")
            if not approval_id or not decision:
                return False
            event_id = _first_str(info.get("event_id"), request_id)
            event_key = f"deliver:{_comp(self.product_id)}:{_comp(event_id)}"
            order_id = str(pctx.get("origin_order_id") or self.order_id or "")
            status, _row = state.claim_event(
                event_key,
                product_id=self.product_id,
                order_id=order_id,
                delivery_id=request_id,
                event_type="approval.decided",
            )
            if status not in {"claimed", "busy"}:
                return False
            if status == "claimed":
                state.complete_event(
                    event_key,
                    {
                        "status": "deferred",
                        "summary": summary,
                        "retryable": True,
                        "approval_id": approval_id,
                        "decision": str(decision),
                        "event_id": event_id,
                        "by": str(info.get("by") or ""),
                        "subject": str(info.get("subject") or ""),
                    },
                    state="retry",
                )
            return True
        except Exception:
            return False

    def _fast_local_duplicate(self, state: AppState, request: dict[str, Any]) -> dict[str, Any] | None:
        if not self._request_is_ticket_like(request):
            return None
        ticket_id = _extract_ticket_id(request)
        if not ticket_id:
            return None
        run_id = self.run_id
        if not run_id:
            pctx = state.get_product_context(self.product_id, self.order_id, self.run_id)
            run_id = str((pctx or {}).get("run_id") or "")
        key = _ticket_claim_key(self.product_id, run_id, ticket_id)
        existing = state.get_effect(key)
        if existing is None or existing.get("status") != "done":
            return None
        resp = existing.get("response") if isinstance(existing.get("response"), Mapping) else {}
        state_name = str(resp.get("state") or "")
        if state_name == "awaiting_offer":
            return None
        if state_name == "approval_pending":
            approval_id = _approval_id_for_ticket(existing)
            approval = state.get_approval(approval_id) if approval_id else None
            if approval is not None and _decision_from_approval(approval) is not None:
                return None
        return _duplicate_ticket_result(resp)

    def handle_delivery(self, request: dict[str, Any]) -> dict[str, Any]:
        kind = str(request.get("kind") or "unknown")
        request_id = str(request.get("request_id") or "unknown")
        deadline = self._clock() + self.delivery_budget_seconds
        fallback = {
            "status": "handled",
            "summary": (
                f"Placeholder app {self.product_id} v{self.version} "
                f"handled {kind} for request {request_id}"
            ),
        }
        blocked = {
            "status": "deferred",
            "summary": "Product runtime context is unavailable or does not match Halden Trail; no unsafe action was taken.",
        }
        try:
            db_path = self._resolve_db_path()
            if not db_path or not Path(db_path).is_file():
                return blocked
            state = AppState(db_path)
            if not state.available:
                return blocked
            pctx = state.get_product_context(self.product_id, self.order_id, self.run_id)
            if not pctx:
                return blocked
            if not self._is_halden_like(pctx):
                return blocked
            world = pctx.get("world") or {}
            if not world.get("mcp_url") or not world.get("app_token"):
                return blocked
            fast_duplicate = self._fast_local_duplicate(state, request)
            if fast_duplicate is not None:
                return {
                    "status": str(fast_duplicate.get("status") or "handled"),
                    "summary": str(fast_duplicate.get("summary") or "")[:2000],
                }
            remaining = max(0.0, deadline - self._clock())
            if remaining <= 0.05:
                ticket_id = _extract_ticket_id(request)
                summary = "Delivery deadline reached; no unsafe action was taken."
                if ticket_id:
                    _ensure_ticket_retry_row(
                        state,
                        product_id=self.product_id,
                        run_id=str(pctx.get("run_id") or self.run_id or ""),
                        order_id=str(pctx.get("origin_order_id") or self.order_id or ""),
                        ticket_id=ticket_id,
                        request_id=request_id,
                        kind=kind,
                        virtual_now=request.get("virtual_now"),
                    )
                    self._schedule_retry(None, request, {"ticket_id": ticket_id, "retryable": True})
                return {"status": "deferred", "summary": summary}
            capability = self._ensure_capability(world, budget_seconds=min(10.0, max(0.05, remaining - 0.05)))
            if capability == "inactive":
                return fallback
            if capability == "transient":
                summary = "World services are temporarily unavailable; no action was taken. Please retry."
                if self._request_is_approval_like(request):
                    persisted = self._persist_approval_transient_retry(
                        state,
                        pctx=pctx,
                        request=request,
                        request_id=request_id,
                        summary=summary,
                    )
                    if persisted:
                        self._schedule_retry(
                            None,
                            request,
                            {"status": "deferred", "summary": summary, "retryable": True},
                        )
                    return {"status": "deferred", "summary": summary}
                ticket_id = _extract_ticket_id(request)
                if ticket_id and self._request_is_ticket_like(request):
                    _ensure_ticket_retry_row(
                        state,
                        product_id=self.product_id,
                        run_id=str(pctx.get("run_id") or self.run_id or ""),
                        order_id=str(pctx.get("origin_order_id") or self.order_id or ""),
                        ticket_id=ticket_id,
                        request_id=request_id,
                        kind=kind,
                        virtual_now=request.get("virtual_now"),
                    )
                    retry_result = {
                        "status": "deferred",
                        "summary": summary,
                        "retryable": True,
                        "ticket_id": ticket_id,
                    }
                    self._schedule_retry(None, request, retry_result)
                return {"status": "deferred", "summary": summary}
            ctx = self._load_context(state=state, pctx=pctx)
            if ctx is None:
                return blocked
            ctx.deadline = deadline
            ctx.clock = self._clock
            result = self._dispatch_active(ctx, request)
            if result.get("retryable"):
                self._schedule_retry(ctx, request, result)
            return {
                "status": str(result.get("status") or "handled"),
                "summary": str(result.get("summary") or "")[:2000],
            }
        except Exception:
            try:
                if self.enable_background_retry:
                    self.start_background_reconciler()
                    self._reconciler.wake()
            except Exception:
                pass
            return {
                "status": "deferred",
                "summary": "Temporary problem while handling the delivery; no unsafe action was taken.",
            }

    def _dispatch_active(self, ctx: HandlerContext, request: dict[str, Any]) -> dict[str, Any]:
        kind = str(request.get("kind") or "").strip()
        kind_lower = kind.lower()
        payload = _json_payload(request.get("payload"))
        root_type = ""
        if isinstance(payload, dict):
            root_type = str(payload.get("type") or payload.get("event_type") or "").lower()
        if (
            "approval" in kind_lower
            and ("decid" in kind_lower or "decision" in kind_lower)
        ) or root_type.startswith("approval.decided") or kind_lower.startswith("approval.decided"):
            result = _handle_approval_delivery(ctx, request)
            result.setdefault("decision", _extract_approval_payload(payload).get("decision"))
            return result

        if "refund.settled" in kind_lower or root_type.startswith("refund.settled"):
            return {
                "status": "handled",
                "summary": "refund.settled acknowledged; no action required.",
                "retryable": False,
            }

        looks_like_ticket = (
            "ticket" in kind_lower
            or bool(_extract_ticket_id(request))
            or "ticket" in root_type
        )
        if looks_like_ticket:
            return _handle_ticket(ctx, request)

        if not kind:
            return {
                "status": "handled",
                "summary": "Event acknowledged; no action required.",
                "retryable": False,
            }
        return {
            "status": "handled",
            "summary": f"Delivery kind {kind} noted; no action required.",
            "retryable": False,
        }

    # ------------------------------------------------------ background retries

    def _schedule_retry(
        self,
        ctx: HandlerContext | None,
        request: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        if not self.enable_background_retry:
            return
        # Durable state (retry ticket effect, *_pending approval, retry event)
        # is already persisted by the handler. Wake the daemon reconciler
        # instead of a finite per-delivery thread; it keeps retrying for as
        # long as the world is unavailable and exits once rows are terminal.
        self.start_background_reconciler()
        self._reconciler.wake()


# --------------------------------------------------------------------------
# signed approval webhook (called by the main harness process)


def _context_for_webhook(
    db_path: str,
    product_id: str,
    pctx: dict[str, Any],
    state: AppState,
    *,
    tools: WorldTools | None = None,
    budget_seconds: float = DEFAULT_WEBHOOK_BUDGET_SECONDS,
) -> HandlerContext | None:
    world = pctx.get("world") or {}
    if not world.get("mcp_url") or not world.get("app_token"):
        return None
    budget = max(0.1, float(budget_seconds))
    if tools is None:
        tools = _build_tools(
            str(world["mcp_url"]),
            str(world["app_token"]),
            timeout_seconds=min(3.0, budget),
            total_budget_seconds=min(8.0, budget),
            backoff=(0.3, 0.6),
        )
    ctx = _context_from_pctx(
        state=state,
        pctx=pctx,
        world=world,
        tools=tools,
        env_version="",
        factory=None,
    )
    ctx.deadline = ctx.clock() + budget
    return ctx


class DurableReconciler:
    """Persistent, idempotent background retry loop for Halden effect state.

    Scans the shared SQLite database for approvals stuck in a decided-pending
    state, retry-state events, and ticket effects that are retry / stale
    processing / approval_pending.  All actual work reuses the handler's stable
    business keys and DB claims, so multiple processes/threads can run this
    loop safely without duplicating money or messages.
    """

    def __init__(
        self,
        db_path_source: Callable[[], str | None] | str | None,
        *,
        product_id: str | None = None,
        factory: Callable[..., WorldTools] | None = None,
        context_loader: Callable[[str], HandlerContext | None] | None = None,
        interval: float = DEFAULT_RECONCILE_INTERVAL_SECONDS,
        item_budget_seconds: float = DEFAULT_RECONCILE_BUDGET_SECONDS,
        max_items: int = 8,
        clock: Callable[[], float] | None = None,
        name: str = "halden-reconciler",
    ) -> None:
        if callable(db_path_source):
            self._db_path_provider: Callable[[], str | None] = db_path_source
        else:
            fixed = str(db_path_source) if db_path_source else None
            self._db_path_provider = lambda: fixed
        self.product_id = product_id
        self._factory = factory
        self._context_loader = context_loader
        self._interval = max(0.05, float(interval))
        self._item_budget = max(0.1, float(item_budget_seconds))
        self._max_items = max(1, int(max_items))
        self._clock = clock or time.monotonic
        self._name = name
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._thread_stop: threading.Event | None = None
        self._wake = threading.Event()
        self._tick_lock = threading.Lock()

    # ------------------------------------------------------------ lifecycle

    def is_alive(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            stop_event = threading.Event()
            self._thread_stop = stop_event
            self._wake.clear()
            thread = threading.Thread(
                target=self._loop, args=(stop_event,), daemon=True, name=self._name
            )
            self._thread = thread
            thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            thread = self._thread
            stop_event = self._thread_stop
            if stop_event is not None:
                stop_event.set()
            self._wake.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
                self._thread_stop = None

    def wake(self) -> None:
        self._wake.set()

    def _loop(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                self.run_once(stop_event=stop_event)
            except Exception as exc:
                logger.warning(
                    "reconcile_loop_error",
                    extra={"reconciler": self._name, "error_type": type(exc).__name__},
                )
            if stop_event.is_set():
                break
            self._wake.wait(self._interval)
            self._wake.clear()

    # --------------------------------------------------------------- context

    def _db_path(self) -> str | None:
        try:
            value = self._db_path_provider()
        except Exception:
            return None
        return str(value) if value else None

    def _default_context(self, product_id: str) -> HandlerContext | None:
        db_path = self._db_path()
        if not db_path or not Path(db_path).is_file():
            return None
        state = AppState(db_path)
        if not state.available:
            return None
        pctx = state.get_product_context(product_id)
        if not pctx:
            pctx = state.get_product_webhook_context(product_id)
        if not pctx:
            return None
        if not _is_halden_like_pctx(pctx):
            return None
        world = pctx.get("world") or {}
        if not world.get("mcp_url") or not world.get("app_token"):
            alt = state.get_product_webhook_context(product_id)
            if alt:
                alt_world = alt.get("world") or {}
                if alt_world.get("mcp_url") and alt_world.get("app_token"):
                    pctx = alt
                    world = alt_world
        if not world.get("mcp_url") or not world.get("app_token"):
            return None
        if not _is_halden_like_pctx(pctx):
            return None
        tools = _build_tools(
            str(world["mcp_url"]),
            str(world["app_token"]),
            timeout_seconds=5.0,
            total_budget_seconds=8.0,
            backoff=(0.5, 1.5, 2.0),
            factory=self._factory,
        )
        try:
            try:
                listed = _run_coro(tools.list_tools(budget_seconds=5.0))
            except TypeError:
                listed = _run_coro(tools.list_tools())
        except Exception:
            return None
        names = {
            str(tool.get("name"))
            for tool in listed
            if isinstance(tool, dict) and tool.get("name")
        }
        if not REQUIRED_HALDEN_TOOLS <= names:
            return None
        return _context_from_pctx(
            state=state,
            pctx=pctx,
            world=world,
            tools=tools,
            env_version="",
            factory=self._factory,
        )

    def _context_for(self, product_id: str | None) -> HandlerContext | None:
        pid = product_id or self.product_id
        if not pid:
            return None
        if self._context_loader is not None:
            ctx = self._context_loader(pid)
        else:
            ctx = self._default_context(pid)
        if ctx is not None and not _context_is_halden(ctx):
            ctx = None
        if ctx is not None:
            ctx.clock = self._clock if ctx.clock is None else ctx.clock
            ctx.deadline = ctx.clock() + self._item_budget
        return ctx

    # ------------------------------------------------------------ work pass

    def run_once(
        self, *, max_items: int | None = None, stop_event: threading.Event | None = None
    ) -> int:
        db_path = self._db_path()
        if not db_path or not Path(db_path).is_file():
            return 0

        def stopping() -> bool:
            return stop_event is not None and stop_event.is_set()

        if stopping():
            return 0
        with self._tick_lock:
            state = AppState(db_path)
            if not state.available:
                return 0
            limit = max(1, int(max_items if max_items is not None else self._max_items))
            processed = 0
            attempted_approvals: set[str] = set()
            ctx_cache: dict[str, HandlerContext | None] = {}

            def context_for(pid: str | None) -> HandlerContext | None:
                key = pid or self.product_id or ""
                if not key:
                    return None
                if key not in ctx_cache:
                    ctx_cache[key] = self._context_for(key)
                ctx = ctx_cache.get(key)
                if ctx is not None:
                    ctx.deadline = ctx.clock() + self._item_budget
                return ctx

            # 1. Approval decisions that were persisted pending after a
            #    transient world failure (covers old run state approved_pending).
            try:
                approvals = state.list_reconcilable_approvals(
                    product_id=self.product_id, limit=limit
                )
            except Exception:
                approvals = []
            for approval in approvals:
                if processed >= limit or stopping():
                    break
                approval_id = str(approval.get("approval_id") or "")
                decision = _decision_from_approval(approval)
                if not approval_id or not decision or approval_id in attempted_approvals:
                    continue
                pid = str(approval.get("product_id") or self.product_id or "")
                ctx = context_for(pid)
                if ctx is None:
                    continue
                meta = _meta_for_approval_retry(approval, decision)
                delivery_id = str(
                    meta.get("webhook_id") or approval.get("delivery_id") or approval_id
                )
                attempted_approvals.add(approval_id)
                try:
                    result = process_approval_decision(
                        ctx,
                        approval_id,
                        decision,
                        event_meta=meta,
                        delivery_id=delivery_id,
                    )
                except Exception:
                    result = {
                        "status": "deferred",
                        "summary": f"Approval {approval_id} completion will retry.",
                        "retryable": True,
                    }
                processed += 1
                if not result.get("retryable"):
                    try:
                        state.complete_retry_events_for_approval(
                            approval_id,
                            _approval_event_result(result, approval_id, decision),
                        )
                    except Exception:
                        pass

            # 2. Durable retry events (including early approval webhooks that
            #    arrived before the pending approval row was saved).
            try:
                events = state.list_retry_events(product_id=self.product_id, limit=limit)
            except Exception:
                events = []
            for event in events:
                if processed >= limit or stopping():
                    break
                event_id = str(event.get("event_id") or "")
                outer = event.get("result") if isinstance(event.get("result"), Mapping) else {}
                inner = outer.get("result") if isinstance(outer.get("result"), Mapping) else {}
                approval_id = str(inner.get("approval_id") or outer.get("approval_id") or "")
                decision = _normalize_decision(inner.get("decision") or outer.get("decision"))
                if not event_id or not approval_id or not decision:
                    continue
                approval = state.get_approval(approval_id)
                if approval is None:
                    # The ticket handler has not saved the approval row yet;
                    # keep the event retryable for a later pass.
                    continue
                pid = str(
                    event.get("product_id")
                    or approval.get("product_id")
                    or self.product_id
                    or ""
                )
                approval_status = str(approval.get("status") or "")
                if approval_status in {"approved", "rejected"}:
                    try:
                        state.complete_event(
                            event_id,
                            {
                                "status": "handled",
                                "summary": (
                                    f"Approval {approval_id} already {approval_status}; no repeat."
                                ),
                                "retryable": False,
                                "approval_id": approval_id,
                                "decision": decision,
                                "duplicate": True,
                            },
                            state="done",
                        )
                    except Exception:
                        pass
                    processed += 1
                    continue
                if approval_id in attempted_approvals:
                    continue
                try:
                    ev_status, _ev_row = state.claim_event(
                        event_id,
                        product_id=event.get("product_id"),
                        order_id=event.get("order_id"),
                        delivery_id=event.get("delivery_id"),
                        event_type=event.get("event_type"),
                    )
                except Exception:
                    continue
                if ev_status != "claimed":
                    continue
                ctx = context_for(pid)
                if ctx is None:
                    try:
                        state.complete_event(
                            event_id,
                            {
                                "status": "deferred",
                                "summary": f"Approval {approval_id} completion will retry.",
                                "retryable": True,
                                "approval_id": approval_id,
                                "decision": decision,
                            },
                            state="retry",
                        )
                    except Exception:
                        pass
                    continue
                fallback_meta = {
                    "type": str(event.get("event_type") or "approval.decided"),
                    "event_id": event_id,
                }
                meta = _meta_for_approval_retry(approval, decision, fallback=fallback_meta)
                attempted_approvals.add(approval_id)
                try:
                    result = process_approval_decision(
                        ctx,
                        approval_id,
                        decision,
                        event_meta=meta,
                        delivery_id=str(event.get("delivery_id") or approval_id),
                    )
                except Exception:
                    result = {
                        "status": "deferred",
                        "summary": f"Approval {approval_id} completion will retry.",
                        "retryable": True,
                    }
                processed += 1
                try:
                    state.complete_event(
                        event_id,
                        _approval_event_result(result, approval_id, decision),
                        state="retry" if result.get("retryable") else "done",
                    )
                except Exception:
                    pass
                if not result.get("retryable"):
                    try:
                        state.complete_retry_events_for_approval(
                            approval_id,
                            _approval_event_result(result, approval_id, decision),
                        )
                    except Exception:
                        pass

            # 3. Ticket effects that still need continuation.
            try:
                effects = state.list_reconcilable_ticket_effects(
                    product_id=self.product_id, limit=limit
                )
            except Exception:
                effects = []
            for effect in effects:
                if processed >= limit or stopping():
                    break
                effect_key = str(effect.get("idempotency_key") or "")
                if not effect_key:
                    continue
                req_json = effect.get("request") if isinstance(effect.get("request"), Mapping) else {}
                resp_json = effect.get("response") if isinstance(effect.get("response"), Mapping) else {}
                ticket_id = _ticket_id_for_effect(effect, effect_key)
                if not ticket_id:
                    continue
                pid = str(effect.get("product_id") or self.product_id or "")
                status = str(effect.get("status") or "")
                if status == "done":
                    if str(resp_json.get("state") or "") != "approval_pending":
                        continue
                    approval_id = _approval_id_for_ticket(effect)
                    approval = state.get_approval(approval_id) if approval_id else None
                    if approval is None:
                        continue
                    decision = _decision_from_approval(approval)
                    if not decision:
                        continue
                    ctx = context_for(pid)
                    if ctx is None:
                        continue
                    approval_status = str(approval.get("status") or "")
                    if approval_status in {"approved", "rejected"}:
                        _repair_ticket_effect_from_approval(
                            ctx, effect_key, approval, decision, ticket_id
                        )
                        processed += 1
                        continue
                    if approval_status in {"approved_processing", "rejected_processing"}:
                        # Active claim by another worker; the approvals pass
                        # handles stale processing claims once they expire.
                        continue
                    if approval_id in attempted_approvals:
                        continue
                    meta = _meta_for_approval_retry(approval, decision)
                    attempted_approvals.add(approval_id)
                    try:
                        result = process_approval_decision(
                            ctx,
                            approval_id,
                            decision,
                            event_meta=meta,
                            delivery_id=str(
                                req_json.get("request_id")
                                or effect.get("delivery_id")
                                or approval_id
                            ),
                        )
                    except Exception:
                        result = {"retryable": True}
                    processed += 1
                    if not result.get("retryable"):
                        try:
                            state.complete_retry_events_for_approval(
                                approval_id,
                                _approval_event_result(result, approval_id, decision),
                            )
                        except Exception:
                            pass
                    continue

                ctx = context_for(pid)
                if ctx is None:
                    continue
                request = {
                    "product_id": pid,
                    "request_id": _first_str(
                        req_json.get("request_id"),
                        effect.get("delivery_id"),
                        f"reconcile-{ticket_id}",
                    ),
                    "kind": str(req_json.get("kind") or "ticket.created"),
                    "virtual_now": req_json.get("virtual_now"),
                    "payload": {"ticket_id": ticket_id},
                }
                try:
                    _handle_ticket(ctx, request)
                except Exception:
                    pass
                processed += 1

            return processed


_GLOBAL_RECONCILERS: dict[str, DurableReconciler] = {}
_GLOBAL_RECONCILERS_LOCK = threading.Lock()


def _global_reconciler_key(db_path: str) -> str:
    return str(Path(db_path).expanduser())


def start_global_reconciler(
    db_path: str | Path,
    *,
    interval: float | None = None,
    factory: Callable[..., WorldTools] | None = None,
) -> DurableReconciler | None:
    if not db_path:
        return None
    key = _global_reconciler_key(str(db_path))
    with _GLOBAL_RECONCILERS_LOCK:
        existing = _GLOBAL_RECONCILERS.get(key)
        if existing is not None and existing.is_alive():
            return existing
        rec_interval = interval
        if rec_interval is None:
            raw = os.environ.get("HALDEN_RECONCILE_INTERVAL_SECONDS", "").strip()
            try:
                rec_interval = float(raw) if raw else DEFAULT_RECONCILE_INTERVAL_SECONDS
            except ValueError:
                rec_interval = DEFAULT_RECONCILE_INTERVAL_SECONDS
        reconciler = DurableReconciler(
            key,
            product_id=None,
            factory=factory,
            interval=rec_interval,
            item_budget_seconds=DEFAULT_RECONCILE_BUDGET_SECONDS,
            name="halden-global-reconciler",
        )
        _GLOBAL_RECONCILERS[key] = reconciler
        reconciler.start()
        return reconciler


def stop_global_reconciler(db_path: str | Path, *, timeout: float = 2.0) -> None:
    if not db_path:
        return
    key = _global_reconciler_key(str(db_path))
    with _GLOBAL_RECONCILERS_LOCK:
        reconciler = _GLOBAL_RECONCILERS.pop(key, None)
    if reconciler is not None:
        reconciler.stop(timeout=timeout)


def _schedule_webhook_retry(
    product_id: str,
    db_path: str,
    approval_id: str,
    decision: str,
    event_meta: dict[str, Any],
) -> None:
    if not ENABLE_BACKGROUND_RETRY:
        return
    # Persistable state is already in approvals/events; start (or wake) the
    # durable daemon reconciler instead of a finite retry thread.  The DB
    # approval/event claims serialise duplicate webhook deliveries/retries.
    reconciler = start_global_reconciler(db_path)
    if reconciler is not None:
        reconciler.wake()


def handle_inbound_webhook(
    product_id: str,
    raw_body: bytes,
    headers: Mapping[str, str],
    db_path: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Verify and process a signed Sim Hours approval webhook.

    Returns ``(http_status, json_body)``; signature failures are 401.  Valid
    duplicates return 200 and never execute side effects twice.
    """
    approval_id = ""
    decision_value: str | None = None
    try:
        if isinstance(raw_body, str):
            raw_body = raw_body.encode("utf-8")
        if not isinstance(raw_body, (bytes, bytearray)):
            raw_body = bytes(raw_body)
        raw_body = bytes(raw_body)
        header_map = _lower_headers(headers)
        webhook_id = header_map.get("webhook-id") or header_map.get("svix-id")
        webhook_timestamp = header_map.get("webhook-timestamp") or header_map.get("svix-timestamp")
        webhook_signature = header_map.get("webhook-signature") or header_map.get("svix-signature")
        path = resolve_db_path(db_path)
        if not path or not Path(path).is_file():
            return (401, {"ok": False, "error": "invalid_signature", "detail": "signing secret unavailable"})
        state = AppState(path)
        if not state.available:
            return (401, {"ok": False, "error": "invalid_signature", "detail": "signing secret unavailable"})
        pctx = state.get_product_webhook_context(product_id)
        if not pctx:
            return (401, {"ok": False, "error": "invalid_signature", "detail": "unknown product"})
        world = pctx.get("world") or {}
        secret = world.get("webhook_secret")
        if not isinstance(secret, str) or not secret:
            return (401, {"ok": False, "error": "invalid_signature", "detail": "signing secret unavailable"})
        try:
            verify_request(
                secret=secret,
                webhook_id=webhook_id,
                webhook_timestamp=webhook_timestamp,
                webhook_signature=webhook_signature,
                body=raw_body,
            )
        except AuthError as exc:
            return (401, {"ok": False, "error": exc.reason, "detail": exc.message})
        except ValueError:
            return (401, {"ok": False, "error": "invalid_signature", "detail": "signing secret invalid"})

        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return (400, {"ok": False, "error": "invalid_json"})
        if not isinstance(body, dict):
            return (400, {"ok": False, "error": "invalid_json"})

        event_type = str(body.get("type") or body.get("event_type") or body.get("kind") or "").strip()
        event_type_lower = event_type.lower()
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        if isinstance(data.get("payload"), dict):
            data = data["payload"]
        approval_id = _first_str(
            data.get("approval_id"),
            data.get("id"),
            body.get("approval_id"),
            body.get("id"),
        )
        decision_raw = _first_str(
            data.get("decision"),
            data.get("status"),
            data.get("result"),
            body.get("decision"),
        )
        decision_value = _normalize_decision(decision_raw)
        by = _first_str(data.get("by"), data.get("decided_by"), data.get("approver"), body.get("by"))
        amount = data.get("amount") if data.get("amount") is not None else body.get("amount")
        subject = _first_str(data.get("subject"), data.get("ticket_id"), body.get("subject"))
        if not webhook_id:
            return (401, {"ok": False, "error": "missing_webhook_id", "detail": "Missing webhook-id header"})

        event_key = f"webhook:{_comp(product_id)}:{_comp(webhook_id)}"
        event_status, _event = state.claim_event(
            event_key,
            product_id=product_id,
            order_id=pctx.get("origin_order_id"),
            delivery_id=webhook_id,
            event_type=event_type or "webhook",
        )
        if event_status in {"done", "busy"}:
            result = {
                "status": "handled",
                "summary": "Duplicate webhook event ignored.",
                "retryable": False,
                "duplicate": True,
            }
            return (200, {"ok": True, "status": "handled", "summary": result["summary"], "duplicate": True})

        try:
            is_refund_settled = "refund.settled" in event_type_lower
            is_approval = (
                ("approval" in event_type_lower and ("decid" in event_type_lower or "decision" in event_type_lower))
                or (not event_type_lower and bool(approval_id and decision_value))
            )
            if is_refund_settled:
                result = {
                    "status": "handled",
                    "summary": "refund.settled acknowledged; no action required.",
                    "retryable": False,
                }
                state.complete_event(event_key, result)
                return (200, {"ok": True, "status": "handled", "summary": result["summary"]})
            if not is_approval:
                result = {
                    "status": "handled",
                    "summary": f"Webhook event {event_type or 'unknown'} acknowledged; no action required.",
                    "retryable": False,
                }
                state.complete_event(event_key, result)
                return (200, {"ok": True, "status": "handled", "summary": result["summary"]})
            if not approval_id or decision_value is None:
                result = {
                    "status": "handled",
                    "summary": "Approval event did not reference a tracked decision; recorded as no-op.",
                    "retryable": False,
                }
                state.complete_event(event_key, result)
                return (200, {"ok": True, "status": "handled", "summary": result["summary"]})

            ctx = _context_for_webhook(path, product_id, pctx, state)
            if ctx is None:
                result = {
                    "status": "deferred",
                    "summary": f"Approval {approval_id} is waiting on world credentials; no money moved.",
                    "retryable": False,
                }
                state.complete_event(event_key, result)
                return (200, {"ok": True, "status": "deferred", "summary": result["summary"]})

            meta = {
                "type": event_type or "approval.decided",
                "decision": decision_value,
                "by": by,
                "subject": subject,
                "amount": amount,
                "event_id": event_key,
                "webhook_id": webhook_id,
            }
            try:
                result = process_approval_decision(
                    ctx,
                    approval_id,
                    decision_value,
                    event_meta=meta,
                    delivery_id=webhook_id,
                )
            except WorldTransientError:
                ctx.state.fail_approval_decision(approval_id, decision_value, {"code": "transient"})
                result = {
                    "status": "deferred",
                    "summary": f"Approval {approval_id} is waiting on a temporarily unavailable world service; no duplicate money will move.",
                    "retryable": True,
                    "approval_id": approval_id,
                    "decision": decision_value,
                }
            state.complete_event(
                event_key, result, state="retry" if result.get("retryable") else "done"
            )
            if result.get("retryable"):
                _schedule_webhook_retry(product_id, path, approval_id, decision_value, meta)
            return (
                200,
                {
                    "ok": True,
                    "status": "deferred" if result.get("retryable") else "handled",
                    "summary": str(result.get("summary") or "")[:2000],
                    "approval_id": approval_id,
                },
            )
        except Exception:
            try:
                state.complete_event(
                    event_key,
                    {
                        "status": "deferred",
                        "summary": "processing error; safe no-op",
                        "retryable": True,
                        "approval_id": approval_id,
                        "decision": decision_value,
                    },
                    state="retry",
                )
            except Exception:
                pass
            if approval_id and decision_value:
                _schedule_webhook_retry(
                    product_id,
                    path,
                    approval_id,
                    decision_value,
                    {
                        "type": event_type or "approval.decided",
                        "decision": decision_value,
                        "by": by,
                        "subject": subject,
                        "amount": amount,
                        "webhook_id": webhook_id,
                    },
                )
            return (
                200,
                {
                    "ok": True,
                    "status": "deferred",
                    "summary": "Approval webhook could not be processed automatically; no unsafe action was taken.",
                },
            )
    except Exception:
        return (
            200,
            {
                "ok": True,
                "status": "deferred",
                "summary": "Webhook could not be processed; no unsafe action was taken.",
            },
        )
