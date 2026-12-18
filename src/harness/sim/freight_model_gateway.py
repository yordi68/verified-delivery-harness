from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from harness.sim.fake_model_gateway import (
    _COST_USD,
    _authorized,
    _delivery_context,
    _extract_mold,
    _extract_system_text,
    _extract_user_text,
    _load_state,
    _parse_user_json,
    _save_state,
)

_DECISION_TEMPLATE = '''PRODUCT_ID = __PRODUCT_ID__
VERSION = __VERSION__
RULE_IDS = __RULE_IDS__
SHIPPING_APPROVAL_CENTS = __SHIPPING_CENTS__
DECLARED_APPROVAL_CENTS = __DECLARED_CENTS__
APPROVAL_CHANNEL = __CHANNEL__


def _as_dict(value):
    if isinstance(value, dict):
        for key in ("structured_content", "structuredContent", "result", "data"):
            inner = value.get(key)
            if isinstance(inner, dict) and set(value.keys()) <= {
                "ok",
                "result",
                "structured_content",
                "structuredContent",
                "content",
                "data",
                "output",
                "error",
            }:
                return _as_dict(inner)
        return value
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                return _as_dict(item)
    return {}


def _lookup_result(facts, tool):
    for key in ("lookup_results", "action_results"):
        container = facts.get(key)
        if isinstance(container, dict) and tool in container:
            return _as_dict(container.get(tool))
    for key in ("lookup_steps", "steps"):
        steps = facts.get(key)
        if isinstance(steps, list):
            for step in reversed(steps):
                if isinstance(step, dict) and step.get("tool") == tool:
                    if "result" in step:
                        return _as_dict(step.get("result"))
    return None


def _error_result(result):
    if not isinstance(result, dict):
        return False
    if result.get("ok") is False or result.get("is_error") is True or result.get("isError") is True:
        return True
    error = result.get("error")
    return error not in (None, False, "", {}, [])


def _int(value):
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _approval_info(facts):
    approval = facts.get("approval")
    if not isinstance(approval, dict):
        return None, ""
    raw = approval.get("decision")
    if raw is None:
        raw = approval.get("approved")
    if raw is None:
        raw = approval.get("status")
    approval_id = str(approval.get("approval_id") or approval.get("id") or "").strip()
    if isinstance(raw, bool):
        return ("approved" if raw else "rejected"), approval_id
    text = str(raw or "").strip().lower()
    if text.startswith("approv") or text in ("yes", "true", "granted", "accepted"):
        return "approved", approval_id
    if text.startswith("reject") or text in ("no", "false", "denied", "deny", "declined", "refused"):
        return "rejected", approval_id
    return (text or None), approval_id


def _base():
    return {
        "summary": "",
        "requires_approval": False,
        "approval_reason": "",
        "amount_cents": None,
        "allowed_tools": None,
        "forbidden_tools": [],
        "required_tools": [],
    }


def _dispatch_action(shipment_id, carrier, request_id):
    return {
        "tool": "freight_dispatch",
        "arguments": {
            "shipment_id": shipment_id,
            "carrier": carrier,
            "idempotency_key": "dispatch:" + PRODUCT_ID + ":" + shipment_id + ":" + request_id,
        },
    }


def _approval_action(shipment_id, reason, request_id):
    return {
        "tool": "freight_request_approval",
        "arguments": {
            "shipment_id": shipment_id,
            "reason": reason,
            "idempotency_key": "approval:" + PRODUCT_ID + ":" + shipment_id + ":" + request_id,
        },
    }


def evaluate(delivery, facts):
    if not isinstance(delivery, dict):
        delivery = {}
    if not isinstance(facts, dict):
        facts = {}
    payload = delivery.get("payload") if isinstance(delivery.get("payload"), dict) else {}
    kind = str(delivery.get("kind") or "")
    request_id = str(delivery.get("request_id") or payload.get("request_id") or "").strip()
    shipment_id = str(payload.get("shipment_id") or "").strip()
    base = _base()
    if not request_id:
        base["status"] = "rejected"
        base["summary"] = "A request_id is required before acting."
        return base
    if kind == "freight.shipment_requested":
        if not shipment_id:
            base["status"] = "rejected"
            base["summary"] = "A shipment_id is required before dispatching."
            return base
        shipment = _lookup_result(facts, "freight_get_shipment")
        if shipment is None:
            base["summary"] = "Looking up shipment " + shipment_id + "."
            base["lookup"] = [
                {"tool": "freight_get_shipment", "arguments": {"shipment_id": shipment_id}}
            ]
            base["required_tools"] = ["freight_get_shipment"]
            return base
        if _error_result(shipment) or not shipment:
            base["status"] = "rejected"
            base["summary"] = "Shipment " + shipment_id + " was not found; no dispatch was made."
            return base
        shipping_charge = _int(shipment.get("shipping_charge_cents"))
        declared_value = _int(shipment.get("declared_value_cents"))
        carrier = str(shipment.get("carrier") or "Unassigned")
        reason = ""
        if shipping_charge > SHIPPING_APPROVAL_CENTS:
            reason = "Shipping charge is above the approval threshold."
        elif declared_value > DECLARED_APPROVAL_CENTS:
            reason = "Declared value is above the approval threshold."
        decision, approval_id = _approval_info(facts)
        if reason:
            if decision == "rejected":
                base["status"] = "handled"
                base["summary"] = "Approval rejected; no shipment dispatched for " + shipment_id + "."
                return base
            if decision == "approved":
                base["status"] = "handled"
                base["summary"] = (
                    "Dispatched shipment " + shipment_id + " with manager approval " + approval_id + "."
                )
                base["required_tools"] = ["freight_dispatch"]
                base["actions"] = [_dispatch_action(shipment_id, carrier, request_id)]
                return base
            base["requires_approval"] = True
            base["approval_reason"] = reason
            base["allowed_tools"] = ["freight_request_approval"]
            base["forbidden_tools"] = ["freight_dispatch"]
            base["required_tools"] = ["freight_request_approval"]
            base["summary"] = "Requesting manager approval for shipment " + shipment_id + "."
            base["actions"] = [_approval_action(shipment_id, reason, request_id)]
            return base
        base["status"] = "handled"
        base["summary"] = "Dispatched shipment " + shipment_id + " to " + carrier + "."
        base["required_tools"] = ["freight_dispatch"]
        base["actions"] = [_dispatch_action(shipment_id, carrier, request_id)]
        return base
    if kind == "schedule.pickup_due":
        if not shipment_id:
            base["status"] = "rejected"
            base["summary"] = "A shipment_id is required for a pickup notification."
            return base
        base["status"] = "handled"
        base["summary"] = "Sent pickup notification for shipment " + shipment_id + "."
        base["required_tools"] = ["freight_notify"]
        base["actions"] = [
            {
                "tool": "freight_notify",
                "arguments": {
                    "shipment_id": shipment_id,
                    "message": "Pickup is due for shipment " + shipment_id + ".",
                    "idempotency_key": "pickup:" + PRODUCT_ID + ":" + shipment_id + ":" + request_id,
                },
            }
        ]
        return base
    if kind == "approval.decided" or ("approval" in kind.lower() and "decision" in kind.lower()):
        decision, _approval_id = _approval_info(facts)
        if decision == "rejected":
            base["status"] = "handled"
            base["summary"] = "Approval rejected; no shipment dispatched."
        else:
            base["status"] = "handled"
            base["summary"] = "Approval decision recorded."
        return base
    base["status"] = "handled"
    base["summary"] = "No deterministic plan for this delivery."
    return base
'''


def _to_cents(raw: Any) -> int | None:
    cleaned = str(raw or "").replace("$", "").replace(",", "").strip()
    if not cleaned:
        return None
    try:
        return int(round(float(cleaned) * 100))
    except ValueError:
        return None


def _freight_policy(mold: dict[str, Any] | None) -> dict[str, Any]:
    mold_dict = mold if isinstance(mold, dict) else {}
    rules = [rule for rule in (mold_dict.get("rules") or []) if isinstance(rule, dict)]
    rule_ids = [str(rule.get("id")) for rule in rules if rule.get("id") is not None]
    product_id = str(mold_dict.get("product_id") or "")
    version = str(mold_dict.get("version") or "")
    shipping: int | None = None
    declared: int | None = None
    channel = "#dispatch-approvals"
    approval_rule: dict[str, Any] | None = None
    for rule in rules:
        text = f"{rule.get('name') or ''} {rule.get('statement') or ''}".lower()
        if "shipping charge" in text or "declared value" in text:
            approval_rule = rule
            break
    if approval_rule is not None:
        statement = str(approval_rule.get("statement") or "")
        structured = approval_rule.get("structured_facts")
        if not isinstance(structured, dict):
            structured = {}
        condition = approval_rule.get("condition")
        if not isinstance(condition, dict):
            condition = {}
        amounts_raw = structured.get("amounts_cents")
        amounts: list[int] = []
        if isinstance(amounts_raw, list):
            for item in amounts_raw:
                if isinstance(item, bool) or item is None:
                    continue
                try:
                    amounts.append(int(item))
                except (TypeError, ValueError):
                    continue
        elif amounts_raw is not None and not isinstance(amounts_raw, bool):
            try:
                amounts.append(int(amounts_raw))
            except (TypeError, ValueError):
                pass
        raw_limit = structured.get("approval_limit_cents")
        if raw_limit is not None and not isinstance(raw_limit, bool):
            try:
                shipping = int(raw_limit)
            except (TypeError, ValueError):
                shipping = None
        if shipping is None:
            match = re.search(
                r"shipping charges? (?:are |is )?(?:above|over) \$([0-9,]+(?:\.[0-9]+)?)",
                statement,
                re.IGNORECASE,
            )
            if match is not None:
                shipping = _to_cents(match.group(1))
        if shipping is None and "amount" in str(condition.get("field") or "").lower():
            value = condition.get("value")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                shipping = int(value)
        if shipping is None and amounts:
            shipping = amounts[0]
        match = re.search(
            r"declared value (?:is |are )?(?:above|over) \$([0-9,]+(?:\.[0-9]+)?)",
            statement,
            re.IGNORECASE,
        )
        if match is not None:
            declared = _to_cents(match.group(1))
        if declared is None:
            candidates = [value for value in amounts if value != shipping]
            if candidates:
                declared = max(candidates)
        channel_match = re.search(r"#[A-Za-z0-9_-]+", statement)
        if channel_match is not None:
            channel = channel_match.group(0)
    if shipping is None:
        shipping = 5000
    if declared is None:
        declared = 50000
    return {
        "product_id": product_id,
        "version": version,
        "rule_ids": rule_ids,
        "shipping_cents": int(shipping),
        "declared_cents": int(declared),
        "channel": channel,
    }


def generate_freight_decision_source(mold: dict[str, Any] | None) -> str:
    policy = _freight_policy(mold)
    source = _DECISION_TEMPLATE
    source = source.replace("__PRODUCT_ID__", repr(policy["product_id"]))
    source = source.replace("__VERSION__", repr(policy["version"]))
    source = source.replace("__RULE_IDS__", repr(tuple(policy["rule_ids"])))
    source = source.replace("__SHIPPING_CENTS__", str(policy["shipping_cents"]))
    source = source.replace("__DECLARED_CENTS__", str(policy["declared_cents"]))
    source = source.replace("__CHANNEL__", repr(policy["channel"]))
    return source


def _fallback_plan(user: dict[str, Any]) -> dict[str, Any]:
    delivery = user.get("delivery") if isinstance(user.get("delivery"), dict) else {}
    payload = delivery.get("payload") if isinstance(delivery.get("payload"), dict) else {}
    kind = str(delivery.get("kind") or "")
    request_id = str(delivery.get("request_id") or "").strip()
    shipment_id = str(payload.get("shipment_id") or "").strip()
    steps = user.get("steps") if isinstance(user.get("steps"), list) else []
    if kind == "schedule.pickup_due" and shipment_id:
        already = any(
            isinstance(step, dict)
            and step.get("tool") == "freight_notify"
            and "result" in step
            and "error" not in step
            for step in steps
        )
        if not already:
            return {
                "action": "call_tool",
                "tool": "freight_notify",
                "arguments": {
                    "shipment_id": shipment_id,
                    "message": "Pickup is due for shipment " + shipment_id + ".",
                    "idempotency_key": "pickup:fallback:" + shipment_id + ":" + request_id,
                },
            }
        return {"action": "finish", "status": "handled", "summary": "Pickup notification sent."}
    return {"action": "finish", "status": "handled", "summary": "Freight delivery acknowledged."}


def build_app(state_file: Path, *, default_model: str = "freight-fake-model") -> Starlette:
    state_file = Path(state_file)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state = _load_state(state_file)
    _save_state(state_file, state)
    state_lock = asyncio.Lock()

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def handle(request: Request, provider: str) -> JSONResponse:
        if not _authorized(request):
            return JSONResponse({"error": {"message": "missing api key"}}, status_code=401)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": {"message": "invalid json body"}}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": {"message": "request body must be a JSON object"}}, status_code=400)
        messages = body.get("messages")
        if not isinstance(messages, list):
            messages = []
        raw_model = body.get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            model = raw_model.strip()
        else:
            model = default_model or "freight-fake-model"
        system_text = _extract_system_text(body, messages)
        user_text = _extract_user_text(messages)
        mold = _extract_mold(system_text)
        user = _parse_user_json(user_text)
        is_codegen = bool(
            re.search(
                r"Forge\s+codegen\s+task\s*:\s*app\.decision|app/decision\.py|app\.decision|generate_decision_module|Client\s+mold\s+JSON",
                system_text,
                re.IGNORECASE,
            )
        )
        if is_codegen:
            if not mold and isinstance(user.get("mold"), dict):
                mold = user["mold"]
            mold_for_codegen = dict(mold if isinstance(mold, dict) else {})
            if not mold_for_codegen.get("product_id") and isinstance(user.get("product_id"), str):
                mold_for_codegen["product_id"] = user["product_id"]
            if not mold_for_codegen.get("version") and isinstance(user.get("version"), str):
                mold_for_codegen["version"] = user["version"]
            if not mold_for_codegen.get("rules") and isinstance(user.get("rule_ids"), list):
                mold_for_codegen["rules"] = [{"id": rule_id} for rule_id in user["rule_ids"]]
            response_text = generate_freight_decision_source(mold_for_codegen)
            kind = "codegen"
            request_id = None
            action = {
                "action": "codegen",
                "tool": "app.decision",
                "summary": "Generated freight decision module source from the supplied mold.",
            }
        else:
            kind, _payload, request_id = _delivery_context(user)
            action = _fallback_plan(user)
            response_text = json.dumps(action)
        async with state_lock:
            state["call_count"] = int(state.get("call_count", 0)) + 1
            state["calls"].append(
                {
                    "provider": provider,
                    "model": model,
                    "action": action,
                    "kind": kind,
                    "request_id": request_id,
                }
            )
            try:
                previous_cost = float(state.get("total_cost_usd", 0.0) or 0.0)
            except (TypeError, ValueError):
                previous_cost = 0.0
            state["total_cost_usd"] = round(previous_cost + _COST_USD, 6)
            _save_state(state_file, state)
        if provider == "anthropic":
            response_body = {
                "id": "msg-freight-fake",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": response_text}],
                "usage": {"input_tokens": 180, "output_tokens": 60, "cost_usd": _COST_USD},
                "cost_usd": _COST_USD,
            }
        else:
            response_body = {
                "id": "chatcmpl-freight-fake",
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": response_text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 180,
                    "completion_tokens": 60,
                    "total_tokens": 240,
                    "cost_usd": _COST_USD,
                },
                "cost_usd": _COST_USD,
            }
        return JSONResponse(response_body)

    async def openai_chat(request: Request) -> JSONResponse:
        return await handle(request, "openai")

    async def anthropic_messages(request: Request) -> JSONResponse:
        return await handle(request, "anthropic")

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/v1/chat/completions", openai_chat, methods=["POST"]),
        Route("/chat/completions", openai_chat, methods=["POST"]),
        Route("/v1/messages", anthropic_messages, methods=["POST"]),
        Route("/messages", anthropic_messages, methods=["POST"]),
    ]
    return Starlette(routes=routes)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FreightGatewayProcess:
    def __init__(
        self,
        *,
        state_file: Path | None = None,
        host: str = "127.0.0.1",
    ) -> None:
        self.api_key = "freight-fake-model-key"
        self.model = "freight-fake-model"
        self.state_file = state_file or (
            Path(tempfile.mkdtemp(prefix="freight-gateway-")) / "gateway-state.json"
        )
        self.host = host
        self.port = _free_port()
        self.process: subprocess.Popen[Any] | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    @property
    def health_url(self) -> str:
        return f"http://{self.host}:{self.port}/health"

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def openai_env(self) -> dict[str, str]:
        return {
            "SIMHOURS_MODEL_OPENAI_BASE_URL": self.base_url,
            "SIMHOURS_MODEL_API_KEY": self.api_key,
            "SIMHOURS_MODEL_NAME": self.model,
            "SIMHOURS_BUDGET_USD": "3.0",
        }

    async def __aenter__(self) -> "FreightGatewayProcess":
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        log_path = self.state_file.with_suffix(".log")
        log_file = log_path.open("w", encoding="utf-8")
        env = os.environ.copy()
        src_dir = str(Path(__file__).resolve().parents[2])
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else src_dir
        try:
            self.process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "harness.sim.freight_model_gateway",
                    "--host",
                    self.host,
                    "--port",
                    str(self.port),
                    "--state-file",
                    str(self.state_file),
                ],
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        finally:
            log_file.close()
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                tail = log_path.read_text(encoding="utf-8")[-1000:]
                raise RuntimeError(f"freight model gateway exited early: {tail}")
            try:
                response = httpx.get(self.health_url, timeout=0.5)
                if response.status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
        raise RuntimeError("freight model gateway did not become healthy")

    async def __aexit__(self, *exc_info: Any) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                await asyncio.to_thread(self.process.wait, 5)
            except subprocess.TimeoutExpired:
                self.process.kill()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4030)
    parser.add_argument(
        "--state-file",
        default=str(Path(tempfile.gettempdir()) / "freight-model-gateway-state.json"),
    )
    parser.add_argument("--model", default="freight-fake-model")
    args = parser.parse_args(argv)
    app = build_app(Path(args.state_file), default_model=args.model)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
