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
from datetime import datetime, timezone
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from harness.builders.product_codegen import derive_mold_policy, generate_decision_source

_COST_USD = 0.0004
_MOLD_MARKER_RE = re.compile(r"(?:Client\s+)?mold\s+JSON\s*:", re.IGNORECASE)
_CODEGEN_TASK_RE = re.compile(
    r"Forge\s+codegen\s+task\s*:\s*app\.decision|app/decision\.py|app\.decision|decision_module|generate_decision_module",
    re.IGNORECASE,
)
_WRAPPER_KEYS = {
    "ok",
    "result",
    "structured_content",
    "structuredContent",
    "content",
    "data",
    "output",
    "is_error",
    "isError",
    "error",
}


def _content_text(content: Any) -> str:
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
    return ""


def _extract_system_text(body: dict[str, Any], messages: list[Any]) -> str:
    parts: list[str] = []
    if body.get("system") is not None:
        text = _content_text(body.get("system"))
        if text:
            parts.append(text)
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "system":
            text = _content_text(message.get("content"))
            if text:
                parts.append(text)
    return "\n\n".join(parts)


def _extract_user_text(messages: list[Any]) -> str:
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            return _content_text(message.get("content"))
    return ""


def _extract_mold(system_text: str) -> dict[str, Any]:
    match = _MOLD_MARKER_RE.search(system_text)
    if match is None:
        return {}
    decoder = json.JSONDecoder()
    index = match.end()
    length = len(system_text)
    while index < length:
        while index < length and system_text[index].isspace():
            index += 1
        if index >= length:
            return {}
        try:
            value, _end = decoder.raw_decode(system_text, index)
        except ValueError:
            next_brace = system_text.find("{", index)
            if next_brace < 0 or next_brace == index:
                return {}
            index = next_brace
            continue
        return value if isinstance(value, dict) else {}
    return {}


def _parse_user_json(text: str) -> dict[str, Any]:
    stripped = text.strip()
    if not stripped:
        return {}
    try:
        value = json.loads(stripped)
    except (TypeError, ValueError):
        start = stripped.find("{")
        if start < 0:
            return {}
        try:
            value, _end = json.JSONDecoder().raw_decode(stripped, start)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _finish(status: str, summary: str) -> dict[str, Any]:
    return {"action": "finish", "status": status, "summary": summary}


def _call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"action": "call_tool", "tool": tool, "arguments": arguments}


def _find_last_step(tool: str, steps: list[Any]) -> dict[str, Any] | None:
    for step in reversed(steps):
        if isinstance(step, dict) and step.get("tool") == tool:
            return step
    return None


def _has_step(tool: str, steps: list[Any]) -> bool:
    return _find_last_step(tool, steps) is not None


def _is_failure(value: dict[str, Any]) -> bool:
    if value.get("ok") is False:
        return True
    if value.get("is_error") is True or value.get("isError") is True:
        return True
    error = value.get("error")
    return error not in (None, False, "", {}, [])


def _decode_json_text(value: str) -> Any:
    stripped = value.strip()
    if not stripped.startswith(("{", "[")):
        return None
    try:
        return json.loads(stripped)
    except ValueError:
        return None


def _unwrap_result(value: Any, depth: int = 0) -> dict[str, Any] | None:
    if depth > 8:
        return None
    if isinstance(value, str):
        parsed = _decode_json_text(value)
        if parsed is None:
            return None
        return _unwrap_result(parsed, depth + 1)
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("is_error") is True or item.get("isError") is True:
                    return None
                if item.get("type") in (None, "text", "output_text"):
                    text = item.get("text")
                    if isinstance(text, str):
                        parts.append(text)
        if not parts:
            return None
        return _unwrap_result("".join(parts), depth + 1)
    if not isinstance(value, dict):
        return None
    if _is_failure(value):
        return None
    for key in ("structured_content", "structuredContent"):
        if key in value and isinstance(value[key], dict):
            nested = _unwrap_result(value[key], depth + 1)
            if nested is not None:
                return nested
            if set(value.keys()) <= _WRAPPER_KEYS:
                return None
    if "result" in value:
        nested = _unwrap_result(value["result"], depth + 1)
        if nested is not None:
            return nested
        if set(value.keys()) <= _WRAPPER_KEYS:
            return None
    if "content" in value and isinstance(value["content"], (list, dict)):
        nested = _unwrap_result(value["content"], depth + 1)
        if nested is not None:
            return nested
        if set(value.keys()) <= _WRAPPER_KEYS:
            return None
    if "content" in value and isinstance(value["content"], str):
        stripped_content = value["content"].strip()
        if stripped_content.startswith("{"):
            nested = _unwrap_result(stripped_content, depth + 1)
            if nested is not None:
                return nested
            if set(value.keys()) <= _WRAPPER_KEYS:
                return None
    for key in ("data", "output"):
        if key in value and isinstance(value[key], dict) and set(value.keys()) <= _WRAPPER_KEYS:
            return _unwrap_result(value[key], depth + 1)
    return value


def _step_result(tool: str, steps: list[Any]) -> dict[str, Any] | None:
    step = _find_last_step(tool, steps)
    if step is None:
        return None
    return _unwrap_result(step.get("result"))


def _delivery_context(user: dict[str, Any]) -> tuple[str, dict[str, Any], Any]:
    delivery = user.get("delivery")
    if not isinstance(delivery, dict):
        delivery = {}
    raw_kind = delivery.get("kind")
    if isinstance(raw_kind, str):
        kind = raw_kind
    elif raw_kind is None:
        kind = ""
    else:
        kind = str(raw_kind)
    payload = delivery.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    request_id = delivery.get("request_id")
    if request_id is None:
        request_id = payload.get("request_id") or payload.get("appointment_id")
    return kind, payload, request_id


def _days_ahead(user: dict[str, Any], request: dict[str, Any]) -> float | None:
    delivery = user.get("delivery") if isinstance(user.get("delivery"), dict) else {}
    start = request.get("slot_start") or request.get("created_at") or request.get("start")
    now_text = delivery.get("virtual_now") or user.get("virtual_now")
    if not start or not now_text:
        return None
    try:
        start_dt = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        now_dt = datetime.fromisoformat(str(now_text).replace("Z", "+00:00"))
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        return (start_dt - now_dt).total_seconds() / 86400.0
    except (TypeError, ValueError):
        return None


def _requires_approval(
    user: dict[str, Any],
    request: dict[str, Any],
    policy: dict[str, Any],
) -> bool:
    policy_required = policy.get("approval_required_over_days")
    if policy_required is False:
        return False
    threshold = policy.get("approval_days")
    flag = bool(request.get("requires_approval"))
    if policy_required is True:
        if flag:
            return True
        days = _days_ahead(user, request)
        if threshold is not None and days is not None and days > float(threshold):
            return True
        amount_threshold = policy.get("approval_amount_cents")
        amount = request.get("amount_cents")
        if isinstance(amount, (int, float)) and isinstance(amount_threshold, (int, float)) and amount > amount_threshold:
            return True
        return False
    return flag


def plan_action(user: dict[str, Any], mold: dict[str, Any]) -> dict[str, Any]:
    policy = derive_mold_policy(mold)
    kind, payload, _request_id = _delivery_context(user)
    steps = user.get("steps")
    if not isinstance(steps, list):
        steps = []
    approval_context = user.get("approval_context")
    approval_present = approval_context is not None
    decision = approval_context.get("decision") if isinstance(approval_context, dict) else None
    decision_text = str(decision).strip().lower() if decision is not None else ""

    if kind == "appointment.requested":
        req_id = str(payload.get("request_id") or payload.get("appointment_id") or "apt-1")
        if not _has_step("clinic_get_request", steps):
            return _call("clinic_get_request", {"request_id": req_id})
        request = _step_result("clinic_get_request", steps)
        if request is None:
            return _finish("handled", "Appointment request not found.")
        request_dict = request if isinstance(request, dict) else {}
        requires_approval = _requires_approval(user, request_dict, policy)
        if requires_approval and not approval_present:
            if not _has_step("teamchat_request_approval", steps):
                patient_label = request_dict.get("patient_name") or request_dict.get("patient_id")
                return _call(
                    "teamchat_request_approval",
                    {
                        "channel": policy.get("approval_channel") or "#scheduling-approvals",
                        "summary": "Approve booking for " + str(patient_label),
                        "amount_cents": 0,
                    },
                )
            return _finish("deferred", "Waiting for coordinator approval.")
        if decision_text in ("rejected", "denied", "declined", "no"):
            return _finish("handled", "Approval rejected; no appointment booked.")
        if not _has_step("appointments_book", steps):
            return _call(
                "appointments_book",
                {
                    "patient_id": request_dict.get("patient_id"),
                    "slot_id": request_dict.get("slot_id"),
                    "request_id": req_id,
                },
            )
        booking = _step_result("appointments_book", steps)
        booking_dict = booking if isinstance(booking, dict) else {}
        booking_id = booking_dict.get("booking_id") or "bk-1"
        if not _has_step("notifications_send_confirmation", steps):
            return _call(
                "notifications_send_confirmation",
                {
                    "patient_id": request_dict.get("patient_id"),
                    "booking_id": booking_id,
                    "message": "Your appointment is confirmed.",
                },
            )
        return _finish("handled", "Booked and confirmed appointment " + req_id + ".")

    if kind == "schedule.reminder_due" or kind.startswith("schedule."):
        req_id = str(payload.get("request_id") or payload.get("appointment_id") or "apt-1")
        patient_id = payload.get("patient_id")
        if not patient_id and not _has_step("clinic_get_request", steps):
            return _call("clinic_get_request", {"request_id": req_id})
        if not patient_id:
            request = _step_result("clinic_get_request", steps)
            if isinstance(request, dict):
                patient_id = request.get("patient_id")
        if not _has_step("notifications_send_reminder", steps):
            return _call(
                "notifications_send_reminder",
                {
                    "patient_id": patient_id,
                    "request_id": req_id,
                    "message": "Appointment reminder.",
                },
            )
        return _finish("handled", "Reminder sent for " + req_id + ".")

    if kind == "appointment.cancel_requested":
        patient_id = payload.get("patient_id") or "pat-1"
        late = bool(payload.get("late", False))
        fee = int(policy.get("late_fee_cents") or 0)
        waived = bool(policy.get("late_fee_waived", False))
        amount_cents = fee if (late and not waived) else 0
        if amount_cents > 0:
            if not _has_step("billing_charge_late_fee", steps):
                return _call(
                    "billing_charge_late_fee",
                    {
                        "patient_id": patient_id,
                        "amount_cents": amount_cents,
                        "reason": "Late cancellation",
                    },
                )
            return _finish("handled", "Late cancellation fee charged.")
        return _finish("handled", "No late cancellation fee applies.")

    return _finish("handled", "Delivery acknowledged by fake model gateway.")


def _default_state() -> dict[str, Any]:
    return {"call_count": 0, "calls": [], "total_cost_usd": 0.0}


def _load_state(state_file: Path) -> dict[str, Any]:
    if state_file.exists():
        try:
            parsed = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("calls"), list):
            state = _default_state()
            state["calls"] = list(parsed["calls"])
            try:
                state["call_count"] = int(parsed.get("call_count", len(state["calls"])))
            except (TypeError, ValueError):
                state["call_count"] = len(state["calls"])
            try:
                state["total_cost_usd"] = float(parsed.get("total_cost_usd", 0.0))
            except (TypeError, ValueError):
                state["total_cost_usd"] = round(len(state["calls"]) * _COST_USD, 6)
            return state
    return _default_state()


def _save_state(state_file: Path, state: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_file.with_name(state_file.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, state_file)


def _authorized(request: Request) -> bool:
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.strip().lower() == "bearer" and token.strip():
        return True
    api_key = request.headers.get("x-api-key", "")
    return bool(api_key.strip())


def build_app(state_file: Path, *, default_model: str = "fake-model") -> Starlette:
    state_file = Path(state_file)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state = _load_state(state_file)
    _save_state(state_file, state)
    state_lock = asyncio.Lock()

    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def handle(request: Request, provider: str) -> JSONResponse:
        if not _authorized(request):
            return JSONResponse({"error": {"message": "missing api key"}}, status_code=401)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": {"message": "invalid json body"}}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse(
                {"error": {"message": "request body must be a JSON object"}},
                status_code=400,
            )
        messages = body.get("messages")
        if not isinstance(messages, list):
            messages = []
        raw_model = body.get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            model = raw_model.strip()
        else:
            model = default_model or "fake-model"
        _max_tokens = body.get("max_tokens")
        _temperature = body.get("temperature")
        system_text = _extract_system_text(body, messages)
        mold = _extract_mold(system_text)
        user = _parse_user_json(_extract_user_text(messages))
        is_codegen = bool(_CODEGEN_TASK_RE.search(system_text))
        if is_codegen:
            if not mold:
                for key in ("mold", "client_mold", "mold_json"):
                    candidate = user.get(key)
                    if isinstance(candidate, dict):
                        mold = candidate
                        break
            if not mold and isinstance(user.get("rules"), list):
                mold = {
                    "product_id": user.get("product_id"),
                    "version": user.get("version"),
                    "rules": user.get("rules"),
                }
            mold_for_codegen = dict(mold)
            if not mold_for_codegen.get("product_id") and isinstance(user.get("product_id"), str):
                mold_for_codegen["product_id"] = user["product_id"]
            if not mold_for_codegen.get("version") and isinstance(user.get("version"), str):
                mold_for_codegen["version"] = user["version"]
            try:
                source = generate_decision_source(mold_for_codegen)
            except ValueError:
                policy = derive_mold_policy(mold_for_codegen)
                mock_product = str(
                    mold_for_codegen.get("product_id") or policy.get("product_id") or ""
                )
                mock_version = str(
                    mold_for_codegen.get("version") or policy.get("version") or ""
                )
                mock_rules = tuple(str(item) for item in policy.get("rule_ids") or [])
                source = (
                    f"PRODUCT_ID = {mock_product!r}\n"
                    f"VERSION = {mock_version!r}\n"
                    f"RULE_IDS = {mock_rules!r}\n"
                    "def evaluate(delivery, facts):\n"
                    "    if not isinstance(delivery, dict):\n"
                    "        delivery = {}\n"
                    "    return {\n"
                    "        'status': 'handled',\n"
                    "        'summary': 'Delivery acknowledged by fake model gateway.',\n"
                    "        'requires_approval': False,\n"
                    "        'amount_cents': None,\n"
                    "        'allowed_tools': None,\n"
                    "        'forbidden_tools': [],\n"
                    "        'required_tools': [],\n"
                    "        'actions': [],\n"
                    "    }\n"
                )
            kind = "codegen"
            request_id = None
            action = {
                "action": "codegen",
                "tool": "app.decision",
                "summary": "Generated decision module source from the supplied mold.",
            }
            response_text = source
        else:
            kind, _payload, request_id = _delivery_context(user)
            action = plan_action(user, mold)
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
            previous_cost = state.get("total_cost_usd")
            try:
                total_cost = float(previous_cost) if previous_cost is not None else 0.0
            except (TypeError, ValueError):
                total_cost = 0.0
            state["total_cost_usd"] = round(total_cost + _COST_USD, 6)
            _save_state(state_file, state)
        if provider == "anthropic":
            response_body = {
                "id": "msg-fake",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": response_text}],
                "usage": {"input_tokens": 120, "output_tokens": 30},
                "cost_usd": _COST_USD,
            }
        else:
            response_body = {
                "id": "chatcmpl-fake",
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
                    "prompt_tokens": 120,
                    "completion_tokens": 30,
                    "total_tokens": 150,
                    "cost_usd": _COST_USD,
                },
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


class FakeGatewayProcess:
    def __init__(
        self,
        *,
        state_file: Path | None = None,
        host: str = "127.0.0.1",
        public_host: str | None = None,
    ) -> None:
        self.api_key = "fake-model-key"
        self.model = "fake-model"
        self.state_file = state_file or (
            Path(tempfile.mkdtemp(prefix="fakegateway-")) / "gateway-state.json"
        )
        self.host = host
        self.public_host = public_host
        self.port = _free_port()
        self.process: subprocess.Popen[Any] | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def external_base_url(self, host: str | None = None) -> str:
        target = host or self.public_host or "127.0.0.1"
        return f"http://{target}:{self.port}/v1"

    @property
    def health_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/health"

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def openai_env(self, public_host: str | None = None) -> dict[str, str]:
        target = public_host or self.public_host
        base_url = self.external_base_url(target) if target else self.base_url
        return {
            "SIMHOURS_MODEL_OPENAI_BASE_URL": base_url,
            "SIMHOURS_MODEL_API_KEY": self.api_key,
            "SIMHOURS_MODEL_NAME": self.model,
            "SIMHOURS_BUDGET_USD": "2.0",
        }

    def anthropic_env(self, public_host: str | None = None) -> dict[str, str]:
        target = public_host or self.public_host
        base_url = self.external_base_url(target) if target else self.base_url
        return {
            "SIMHOURS_MODEL_ANTHROPIC_BASE_URL": base_url,
            "SIMHOURS_MODEL_API_KEY": self.api_key,
            "SIMHOURS_MODEL_NAME": self.model,
            "SIMHOURS_BUDGET_USD": "2.0",
        }

    def order_model_gateway(self, public_host: str | None = None) -> dict[str, Any]:
        target = public_host or self.public_host
        base_url = self.external_base_url(target) if target else self.base_url
        return {
            "openai_base_url": base_url,
            "api_key": self.api_key,
            "model": self.model,
            "budget_usd": 2.0,
        }

    async def __aenter__(self) -> "FakeGatewayProcess":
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
                    "harness.sim.fake_model_gateway",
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
                raise RuntimeError(f"fake model gateway exited early: {tail}")
            try:
                response = httpx.get(self.health_url, timeout=0.5)
                if response.status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
        await self.__aexit__(None, None, None)
        raise RuntimeError("fake model gateway did not become healthy")

    async def __aexit__(self, *exc_info: Any) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                await asyncio.to_thread(self.process.wait, 5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                await asyncio.to_thread(self.process.wait)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4010)
    parser.add_argument(
        "--state-file",
        default=str(Path(tempfile.gettempdir()) / "fake-model-gateway-state.json"),
    )
    parser.add_argument("--api-key", default="fake-model-key")
    parser.add_argument("--model", default="fake-model")
    args = parser.parse_args(argv)
    app = build_app(Path(args.state_file), default_model=args.model)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
