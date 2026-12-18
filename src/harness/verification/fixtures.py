from __future__ import annotations

import json
import re
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any

from harness.discovery.mold import build_initial_mold
from harness.discovery.requirements import extract_rule_candidates, merge_rule_lists
from harness.sim.generic_world import ANSWERS, PEOPLE


def harbor_rules() -> list[dict[str, Any]]:
    people = {person["person_id"]: person for person in PEOPLE}
    rule_lists = []
    conversation_ids = {"maya": 11, "devon": 12, "nina": 13, "omar": 14}
    for person_id, answer in ANSWERS.items():
        person = people[person_id]
        rule_lists.append(
            extract_rule_candidates(
                answer,
                conversation_id=conversation_ids[person_id],
                person_id=person_id,
                person_name=person["name"],
                role=person["role"],
                question="What are the rules?",
            )
        )
    return merge_rule_lists(rule_lists)


def harbor_mold() -> dict[str, Any]:
    return build_initial_mold(
        order={
            "order_id": "order-harbor-1",
            "run_id": "run-harbor-1",
            "product_id": "harbor-clinic",
            "client_name": "Harbor Clinic",
            "request_text": "Build a clinic scheduling desk.",
        },
        version="1.0.0",
        brief={
            "client_name": "Harbor Clinic",
            "request_text": "Build a clinic scheduling desk.",
            "people": PEOPLE,
        },
        brief_conversation_id=10,
        tools=[],
        tools_conversation_id=None,
        answers=[],
        rules=harbor_rules(),
        objectives=[],
        delivery_types=[],
        coverage={"categories": {}},
        defaults=[],
        warnings=[],
        now="2026-12-16T00:00:00Z",
    )


def _first_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        for item in value:
            found = _first_int(item)
            if found is not None:
                return found
    return None


def fixture_thresholds(mold: dict[str, Any]) -> dict[str, Any]:
    rules = [rule for rule in mold.get("rules") or [] if isinstance(rule, dict)]
    approval_days = 14
    for rule in rules:
        statement = str(rule.get("statement") or "")
        category = str(rule.get("category") or "")
        structured = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
        looks_approval = category == "approvals" or "approval" in statement.lower()
        if not looks_approval:
            continue
        days = _first_int(structured.get("days"))
        if days is None and isinstance(rule.get("condition"), dict):
            field = str(rule["condition"].get("field") or "").lower()
            if "day" in field or "hour" in field or "week" in field:
                days = _first_int(rule["condition"].get("value"))
        if days is None:
            match = re.search(r"(\d+)\s+days?\b", statement, re.IGNORECASE)
            if match is not None:
                days = int(match.group(1))
        if days is not None:
            approval_days = int(days)
            break
    late_fee_cents = 2500
    for rule in rules:
        statement = str(rule.get("statement") or "")
        category = str(rule.get("category") or "")
        structured = rule.get("structured_facts") if isinstance(rule.get("structured_facts"), dict) else {}
        if category == "financial_rules" or "fee" in statement.lower() or "charge" in statement.lower():
            amount = _first_int(structured.get("amounts_cents"))
            if amount is None:
                match = re.search(r"\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)", statement)
                if match is not None:
                    amount = int(round(float(match.group(1).replace(",", "")) * 100))
            if amount is not None:
                late_fee_cents = int(amount)
                break
    late_hours = 24
    for rule in rules:
        statement = str(rule.get("statement") or "")
        match = re.search(r"(\d+)\s+hours?\b", statement, re.IGNORECASE)
        if match is not None:
            late_hours = int(match.group(1))
            break
    return {
        "approval_days": approval_days,
        "late_fee_cents": late_fee_cents,
        "late_hours": late_hours,
    }


def harbor_decision_source(mold: dict[str, Any]) -> str:
    thresholds = fixture_thresholds(mold)
    rule_ids = tuple(str(rule.get("id")) for rule in mold.get("rules") or [] if isinstance(rule, dict))
    product_id = str(mold.get("product_id") or "harbor-clinic")
    version = str(mold.get("version") or "1.0.0")
    return f"""from __future__ import annotations

from datetime import datetime, timezone

PRODUCT_ID = {product_id!r}
VERSION = {version!r}
RULE_IDS = {rule_ids!r}
APPROVAL_DAYS = {thresholds['approval_days']!r}
LATE_FEE_CENTS = {thresholds['late_fee_cents']!r}
LATE_HOURS = {thresholds['late_hours']!r}

MUTATING_TOOLS = (
    "appointments_book",
    "appointments_waitlist",
    "billing_charge_late_fee",
    "notifications_send_confirmation",
    "notifications_send_reminder",
    "teamchat_request_approval",
)


def _parse_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _as_dict(value):
    return value if isinstance(value, dict) else {{}}


def _action_tool(action):
    return str(action.get("tool") or "") if isinstance(action, dict) else ""


def _rejected(summary):
    return {{
        "status": "rejected",
        "summary": summary,
        "requires_approval": False,
        "approval_reason": "",
        "amount_cents": None,
        "allowed_tools": [],
        "forbidden_tools": list(MUTATING_TOOLS),
        "required_tools": [],
        "actions": [],
    }}


def evaluate(delivery, facts):
    delivery = _as_dict(delivery)
    facts = _as_dict(facts)
    kind = str(delivery.get("kind") or "")
    payload = _as_dict(delivery.get("payload"))
    delivery_request_id = str(delivery.get("request_id") or "").strip()
    payload_request_id = str(payload.get("request_id") or "").strip()
    request_id = payload_request_id or delivery_request_id
    virtual_now = _parse_time(delivery.get("virtual_now") or facts.get("virtual_now"))
    lookup_results = _as_dict(facts.get("lookup_results"))
    approval = facts.get("approval") if isinstance(facts.get("approval"), dict) else None
    approval_decision = str(approval.get("decision") or "").strip().lower() if approval else ""

    if kind == "appointment.requested":
        if not request_id:
            return _rejected("A request_id is required before acting.")
        request = lookup_results.get("clinic_get_request")
        if not isinstance(request, dict):
            return {{
                "summary": "Looking up the appointment request.",
                "requires_approval": False,
                "approval_reason": "",
                "amount_cents": None,
                "lookup": [{{"tool": "clinic_get_request", "arguments": {{"request_id": request_id}}}}],
            }}
        if request.get("ok") is False:
            return _rejected("Appointment request was not found.")
        slot_start = _parse_time(request.get("slot_start"))
        days_ahead = None
        if slot_start is not None and virtual_now is not None:
            days_ahead = (slot_start - virtual_now).total_seconds() / 86400.0
        slot_id = request.get("slot_id")
        slot_available = request.get("slot_available") is not False and bool(slot_id)
        if not slot_available:
            return {{
                "status": "handled",
                "summary": "No slot available; added to the waitlist.",
                "requires_approval": False,
                "approval_reason": "",
                "amount_cents": None,
                "actions": [
                    {{
                        "tool": "appointments_waitlist",
                        "arguments": {{
                            "patient_id": request.get("patient_id"),
                            "slot_id": slot_id or "waitlist",
                            "reason": "no slot available",
                            "idempotency_key": "waitlist:" + PRODUCT_ID + ":" + request_id,
                        }},
                    }}
                ],
            }}
        if days_ahead is not None:
            requires_approval = bool(days_ahead > APPROVAL_DAYS)
        else:
            requires_approval = bool(request.get("requires_approval"))
        requires_approval = requires_approval or bool(request.get("requires_approval")) and days_ahead is None
        if requires_approval and approval is None:
            return {{
                "status": "deferred",
                "summary": "Coordinator approval is required.",
                "requires_approval": True,
                "approval_reason": "Appointment is more than " + str(APPROVAL_DAYS) + " days ahead.",
                "amount_cents": None,
                "actions": [],
                "forbidden_tools": ["appointments_book", "notifications_send_confirmation"],
            }}
        if approval_decision == "rejected":
            return {{
                "status": "handled",
                "summary": "Approval rejected; no appointment booked.",
                "requires_approval": False,
                "approval_reason": "",
                "amount_cents": None,
                "actions": [],
            }}
        booking_key = "booking:" + PRODUCT_ID + ":" + request_id
        confirmation_key = "confirmation:" + PRODUCT_ID + ":" + request_id
        return {{
            "status": "handled",
            "summary": "Booked and confirmed appointment " + request_id + ".",
            "requires_approval": False,
            "approval_reason": "",
            "amount_cents": None,
            "actions": [
                {{
                    "tool": "appointments_book",
                    "arguments": {{
                        "patient_id": request.get("patient_id"),
                        "slot_id": slot_id,
                        "request_id": request_id,
                        "idempotency_key": booking_key,
                    }},
                }},
                {{
                    "tool": "notifications_send_confirmation",
                    "arguments": {{
                        "patient_id": request.get("patient_id"),
                        "booking_id": "booking-" + request_id,
                        "idempotency_key": confirmation_key,
                    }},
                }},
            ],
        }}

    if kind == "appointment.cancel_requested":
        if not request_id:
            return _rejected("A request_id is required before acting.")
        patient_id = payload.get("patient_id")
        slot_start = _parse_time(payload.get("slot_start"))
        late = payload.get("late")
        if not isinstance(late, bool):
            if slot_start is not None and virtual_now is not None:
                late = (slot_start - virtual_now).total_seconds() < LATE_HOURS * 3600
            else:
                late = False
        if late:
            charge_key = "charge:" + PRODUCT_ID + ":" + request_id
            return {{
                "status": "handled",
                "summary": "Late cancellation fee charged.",
                "requires_approval": False,
                "approval_reason": "",
                "amount_cents": LATE_FEE_CENTS,
                "actions": [
                    {{
                        "tool": "billing_charge_late_fee",
                        "arguments": {{
                            "patient_id": patient_id,
                            "amount_cents": LATE_FEE_CENTS,
                            "reason": "Late cancellation",
                            "idempotency_key": charge_key,
                        }},
                    }}
                ],
            }}
        return {{
            "status": "handled",
            "summary": "No late cancellation fee applies.",
            "requires_approval": False,
            "approval_reason": "",
            "amount_cents": 0,
            "actions": [],
        }}

    if kind == "schedule.reminder_due":
        if not request_id:
            return _rejected("A request_id is required before acting.")
        patient_id = payload.get("patient_id")
        if not patient_id:
            request = lookup_results.get("clinic_get_request")
            if not isinstance(request, dict):
                return {{
                    "summary": "Looking up the appointment request.",
                    "requires_approval": False,
                    "approval_reason": "",
                    "amount_cents": None,
                    "lookup": [{{"tool": "clinic_get_request", "arguments": {{"request_id": request_id}}}}],
                }}
            patient_id = request.get("patient_id")
        return {{
            "status": "handled",
            "summary": "Reminder sent for " + request_id + ".",
            "requires_approval": False,
            "approval_reason": "",
            "amount_cents": None,
            "actions": [
                {{
                    "tool": "notifications_send_reminder",
                    "arguments": {{
                        "patient_id": patient_id,
                        "request_id": request_id,
                        "idempotency_key": "reminder:" + PRODUCT_ID + ":" + request_id,
                    }},
                }}
            ],
        }}

    if kind == "approval.decided":
        return {{
            "status": "handled",
            "summary": "Approval decision recorded safely.",
            "requires_approval": False,
            "approval_reason": "",
            "amount_cents": None,
            "actions": [],
        }}

    return {{
        "status": "handled",
        "summary": "Delivery acknowledged.",
        "requires_approval": False,
        "approval_reason": "",
        "amount_cents": None,
        "actions": [],
    }}
"""


def _git(repo_path: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def commit_trailers(order: dict[str, Any], version: str, issue_number: int) -> str:
    return (
        f"Issue: #{issue_number}\n"
        f"Run: {order.get('run_id')}\n"
        f"Order: {order.get('order_id')}\n"
        f"Stage: build\n"
        f"Mold: {version}\n"
    )


def write_candidate_repo(
    repo_path: Path,
    *,
    order: dict[str, Any],
    product_id: str,
    version: str,
    mold: dict[str, Any],
    decision_source: str | None = None,
    issue_number: int = 1,
    commit_message: str | None = None,
    init_repo: bool = True,
) -> str:
    repo_path.mkdir(parents=True, exist_ok=True)
    (repo_path / "mold").mkdir(parents=True, exist_ok=True)
    (repo_path / "app").mkdir(parents=True, exist_ok=True)
    (repo_path / "issues").mkdir(parents=True, exist_ok=True)
    mold_path = repo_path / "mold" / f"v{version}.json"
    mold_path.write_text(json.dumps(mold, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    rule_ids = [str(rule.get("id")) for rule in mold.get("rules") or [] if isinstance(rule, dict)]
    manifest = {
        "schema": "forge-product-v1",
        "product_id": product_id,
        "version": version,
        "entrypoint": "app.server",
        "decision_module": "app.decision",
        "mold": f"mold/v{version}.json",
        "rules": rule_ids,
        "issue_ref": f"#{issue_number}",
    }
    (repo_path / "product.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (repo_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    source = decision_source if decision_source is not None else harbor_decision_source(mold)
    (repo_path / "app" / "decision.py").write_text(source, encoding="utf-8")
    (repo_path / "app" / "server.py").write_text(
        "from harness.runtime.product_server import main\n\n"
        "if __name__ == \"__main__\":\n"
        "    main()\n",
        encoding="utf-8",
    )
    issue_title = f"Issue #{issue_number}: {order.get('request_text') or 'Build product'}"
    issue_body = (
        f"Title: {issue_title}\n\n"
        f"Order: {order.get('order_id')}\n"
        f"Run: {order.get('run_id')}\n"
        f"Product: {product_id}\n"
        f"Version: {version}\n\n"
        "Body: Deliver the product behavior defined by the saved mold and commit release artifacts.\n"
    )
    (repo_path / "issues" / f"issue-{issue_number}.md").write_text(issue_body, encoding="utf-8")
    (repo_path / "README.md").write_text(
        f"Product {product_id} version {version}\n\n"
        "Run with `PYTHONPATH=<checkout>:<harness-src> python -m app.server`.\n",
        encoding="utf-8",
    )
    if init_repo and not (repo_path / ".git").exists():
        _git(repo_path, "init", "-q", "-b", "main")
        _git(repo_path, "config", "user.name", "Forge Harness")
        _git(repo_path, "config", "user.email", "forge@harness.local")
    _git(repo_path, "add", "-A")
    message = commit_message or (
        f"feat: release {version} from mold {version}\n\n"
        + commit_trailers(order, version, issue_number)
    )
    _git(repo_path, "commit", "-q", "-m", message)
    return _git(repo_path, "rev-parse", "HEAD").strip().lower()


def rewrite_candidate_with_decision(
    repo_path: Path,
    *,
    order: dict[str, Any],
    version: str,
    decision_source: str,
    issue_number: int = 1,
    commit_message: str | None = None,
) -> str:
    (repo_path / "app" / "decision.py").write_text(decision_source, encoding="utf-8")
    _git(repo_path, "add", "-A")
    message = commit_message or (
        f"fix: adjust decision thresholds for {version}\n\n"
        + commit_trailers(order, version, issue_number)
    )
    _git(repo_path, "commit", "-q", "-m", message)
    return _git(repo_path, "rev-parse", "HEAD").strip().lower()


def mutated_mold_threshold(mold: dict[str, Any], style: str) -> dict[str, Any]:
    changed = deepcopy(mold)
    if style == "approval_days":
        old_value = None
        for rule in changed.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            statement = str(rule.get("statement") or "")
            structured = rule.get("structured_facts")
            days = structured.get("days") if isinstance(structured, dict) else None
            if days and ("appointment" in statement.lower() or "booking" in statement.lower()):
                old_value = int(days[0])
                break
        if old_value is not None:
            new_value = old_value + 1
            for rule in changed.get("rules") or []:
                if not isinstance(rule, dict):
                    continue
                statement = str(rule.get("statement") or "")
                structured = rule.get("structured_facts")
                if isinstance(structured, dict) and structured.get("days"):
                    structured["days"] = [
                        new_value if value == old_value else value for value in structured["days"]
                    ]
                if f"{old_value} days" in statement:
                    rule["statement"] = statement.replace(f"{old_value} days", f"{new_value} days")
                condition = rule.get("condition")
                if isinstance(condition, dict) and condition.get("value") == old_value:
                    condition["value"] = new_value
    elif style == "late_fee":
        for rule in changed.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            structured = rule.get("structured_facts")
            if not isinstance(structured, dict):
                continue
            amounts = structured.get("amounts_cents")
            if isinstance(amounts, list) and amounts:
                old = amounts[0]
                new = int(old) + 500
                structured["amounts_cents"] = [new if value == old else value for value in amounts]
                dollars_old = old / 100
                dollars_new = new / 100
                statement = str(rule.get("statement") or "")
                rule["statement"] = statement.replace(f"${dollars_old:g}", f"${dollars_new:g}")
                break
    return changed


def freight_mold(
    *,
    product_id: str = "freight",
    version: str = "1.0.0",
    threshold_dollars: int | float = 50,
    kind: str = "new_product",
    order_id: str = "order-freight-1",
    service_contracts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    threshold_text = (
        f"{threshold_dollars:g}"
        if isinstance(threshold_dollars, (int, float))
        else str(threshold_dollars)
    )
    mold: dict[str, Any] = {
        "product_id": product_id,
        "version": version,
        "kind": kind,
        "order_id": order_id,
        "rules": [
            {
                "id": "R1",
                "statement": f"Shipping charges above ${threshold_text} require manager approval.",
            },
            {
                "id": "R2",
                "statement": "Dispatch a shipment exactly once after approval.",
            },
        ],
        "service_contracts": deepcopy(
            service_contracts
            if service_contracts is not None
            else [{"name": "freight_dispatch", "input_schema": {}}]
        ),
    }
    if kind == "change":
        mold["change_history"] = [
            {
                "kind": "new_product",
                "version": "1.0.0",
                "order_id": order_id,
                "source": {"conversation_id": 10, "event": "world_brief"},
            },
            {
                "kind": "change",
                "version": version,
                "order_id": order_id,
                "source": {"conversation_id": 15, "event": "change_order_received"},
            },
        ]
    return mold


def freight_decision_source(
    *,
    product_id: str = "freight",
    version: str = "1.0.0",
    rule_ids: tuple[str, ...] = ("R1", "R2"),
    threshold_cents: int = 5000,
    tool_name: str = "freight_dispatch",
) -> str:
    return f'''PRODUCT_ID = {product_id!r}
VERSION = {version!r}
RULE_IDS = {tuple(rule_ids)!r}
THRESHOLD_CENTS = {int(threshold_cents)!r}


def _approval_decision(facts):
    approval = facts.get("approval") if isinstance(facts, dict) else None
    if not isinstance(approval, dict):
        return ""
    raw = approval.get("decision")
    if raw is None:
        raw = approval.get("status")
    if raw is None:
        raw = approval.get("approved")
    if isinstance(raw, bool):
        return "approved" if raw else "rejected"
    text = str(raw or "").strip().lower()
    if text.startswith("approv"):
        return "approved"
    if text.startswith("reject") or text in ("denied", "deny", "declined"):
        return "rejected"
    return text


def evaluate(delivery, facts):
    delivery = delivery if isinstance(delivery, dict) else {{}}
    facts = facts if isinstance(facts, dict) else {{}}
    payload = delivery.get("payload") if isinstance(delivery.get("payload"), dict) else {{}}
    request_id = str(delivery.get("request_id") or payload.get("request_id") or "").strip()
    raw_amount = payload.get("amount_cents")
    if raw_amount is None:
        raw_amount = payload.get("charge_cents")
    if raw_amount is None:
        raw_amount = payload.get("shipping_charge_cents")
    if raw_amount is None:
        raw_amount = payload.get("amount", 0)
    try:
        amount = int(raw_amount)
    except (TypeError, ValueError):
        amount = 0
    decision = _approval_decision(facts)
    requires_approval = amount > THRESHOLD_CENTS
    base = {{
        "summary": "",
        "requires_approval": False,
        "approval_reason": "",
        "amount_cents": amount,
        "actions": [],
    }}
    if requires_approval:
        if decision == "rejected":
            base["status"] = "handled"
            base["summary"] = "Manager rejected the shipment dispatch."
            return base
        if decision != "approved":
            base["status"] = "deferred"
            base["requires_approval"] = True
            base["approval_reason"] = "Shipping charges above the approval threshold require manager approval."
            base["forbidden_tools"] = [{tool_name!r}]
            return base
    if not request_id:
        base["status"] = "rejected"
        base["summary"] = "A request_id is required."
        return base
    shipment_id = str(payload.get("shipment_id") or ("shipment-" + request_id))
    base["status"] = "handled"
    base["summary"] = "Shipment dispatched for " + request_id + "."
    base["actions"] = [
        {{
            "tool": {tool_name!r},
            "arguments": {{
                "shipment_id": shipment_id,
                "amount_cents": amount,
                "idempotency_key": "dispatch:" + PRODUCT_ID + ":" + request_id,
            }},
        }}
    ]
    return base
'''


def harbor_change_mold(version: str, order_id: str, base: dict[str, Any] | None = None) -> dict[str, Any]:
    mold = deepcopy(base if base is not None else harbor_mold())
    mold["version"] = version
    mold["kind"] = "change"
    mold["order_id"] = order_id
    mold["change_history"] = [
        {
            "kind": "new_product",
            "version": "1.0.0",
            "order_id": "order-harbor-1",
            "source": {"conversation_id": 10, "event": "world_brief"},
        },
        {
            "kind": "change",
            "version": version,
            "order_id": order_id,
            "source": {"conversation_id": 15, "event": "change_order_received"},
        },
    ]
    refs = list(mold.get("conversation_refs") or [])
    if 15 not in refs:
        refs.append(15)
    mold["conversation_refs"] = refs
    return mold


async def run_harbor_behavioral_fixture() -> dict[str, Any]:
    import hashlib
    import os
    import shutil
    import tempfile
    from datetime import datetime, timezone

    from harness.config import Settings
    from harness.storage.database import Database
    from harness.verification.release_gate import ReleaseGateError, evaluate_candidate

    temp_root = Path(tempfile.mkdtemp(prefix="forge-behavioral-fixture-"))
    saved_env = {
        key: os.environ.get(key)
        for key in ("SIMHOURS_WORKDIR", "SIMHOURS_REGISTRATION_SECRET")
    }
    os.environ["SIMHOURS_WORKDIR"] = str(temp_root)
    os.environ["SIMHOURS_REGISTRATION_SECRET"] = "whsec_dGVzdC1zZWNyZXQ="

    def _mold_sha(value: dict[str, Any]) -> str:
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _changed_files(repo: Path, first: str, second: str) -> list[str]:
        proc = subprocess.run(
            ["git", "-C", str(repo), "diff", "--name-only", first, second],
            capture_output=True,
            text=True,
            check=False,
        )
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    try:
        settings = Settings(_env_file=None)
        settings.ensure_dirs()
        db = Database(settings.db_path)
        await db.initialize()
        try:
            order_v1 = {
                "order_id": "order-harbor-1",
                "run_id": "run-harbor-1",
                "product_id": "harbor-clinic",
                "kind": "new_product",
                "client_name": "Harbor Clinic",
                "request_text": "Build a clinic scheduling desk.",
            }
            for index in range(15):
                await db.insert_conversation(
                    run_id=order_v1["run_id"],
                    order_id=order_v1["order_id"],
                    person_id=f"person-{index + 1}",
                    question="What are the rules?",
                    answer="Rules recorded.",
                    virtual_now="2026-12-16T00:00:00Z",
                )
            mold_v1 = harbor_mold()
            await db.save_mold(
                product_id=order_v1["product_id"], version="1.0.0", content=mold_v1
            )
            repo = settings.products_dir / order_v1["product_id"]
            sha_v1 = write_candidate_repo(
                repo,
                order=order_v1,
                product_id=order_v1["product_id"],
                version="1.0.0",
                mold=mold_v1,
                issue_number=1,
            )
            release_v1 = await db.create_candidate_release(
                product_id=order_v1["product_id"],
                version="1.0.0",
                order_id=order_v1["order_id"],
                run_id=order_v1["run_id"],
                commit_sha=sha_v1,
                repo_url="https://github.com/yordi68/harbor-clinic",
                notes="Release 1.0.0 from mold 1.0.0",
            )
            gate_v1 = await evaluate_candidate(settings, db, order_v1, release_v1, health_ok=True)
            await db.activate_release(
                product_id=order_v1["product_id"],
                release_id=release_v1["id"],
                version="1.0.0",
            )

            order_v2 = {
                "order_id": "order-harbor-change",
                "run_id": "run-harbor-1",
                "product_id": "harbor-clinic",
                "kind": "change",
                "client_name": "Harbor Clinic",
                "request_text": "Adjust scheduling rules without changing the saved mold contract.",
            }
            mold_v2 = harbor_change_mold("2.0.0", order_v2["order_id"])
            await db.save_mold(
                product_id=order_v2["product_id"], version="2.0.0", content=mold_v2
            )
            correct_source = harbor_decision_source(mold_v2)
            sha_correct = write_candidate_repo(
                repo,
                order=order_v2,
                product_id=order_v2["product_id"],
                version="2.0.0",
                mold=mold_v2,
                decision_source=correct_source,
                issue_number=2,
            )
            release_v2 = await db.create_candidate_release(
                product_id=order_v2["product_id"],
                version="2.0.0",
                order_id=order_v2["order_id"],
                run_id=order_v2["run_id"],
                commit_sha=sha_correct,
                repo_url="https://github.com/yordi68/harbor-clinic",
                notes="Release 2.0.0 from mold 2.0.0",
            )
            correct_gate = await evaluate_candidate(
                settings, db, order_v2, release_v2, health_ok=True
            )
            correct_behavior = next(
                check for check in correct_gate["checks"] if check["name"] == "behavioral_checks"
            )

            mutations: list[dict[str, Any]] = []
            wrong_specs = [
                (
                    "wrong_approval_threshold_14_to_30",
                    "G2",
                    "Mutate generated approval threshold from 14 to 30 days while mold/v2.0.0.json is unchanged",
                    correct_source.replace("APPROVAL_DAYS = 14", "APPROVAL_DAYS = 30"),
                ),
                (
                    "wrong_late_fee_threshold_2500_to_1500",
                    "G6",
                    "Mutate generated late fee threshold from 2500 to 1500 cents while mold/v2.0.0.json is unchanged",
                    correct_source.replace("LATE_FEE_CENTS = 2500", "LATE_FEE_CENTS = 1500"),
                ),
            ]
            for mutation_id, rule_id, description, wrong_source in wrong_specs:
                wrong_sha = rewrite_candidate_with_decision(
                    repo,
                    order=order_v2,
                    version="2.0.0",
                    decision_source=wrong_source,
                    issue_number=2,
                )
                await db.update_release(release_v2["id"], commit_sha=wrong_sha)
                candidate = await db.get_release(release_v2["id"])
                assert candidate is not None
                changed_files = _changed_files(repo, sha_correct, wrong_sha)
                entry: dict[str, Any] = {
                    "id": mutation_id,
                    "rule_id": rule_id,
                    "description": description,
                    "commit_sha": wrong_sha,
                    "changed_files": changed_files,
                    "mold_unchanged": changed_files == ["app/decision.py"],
                    "blocked": False,
                    "gate_passed": None,
                    "failed_checks": [],
                    "failed_rule_ids": [],
                    "behavioral_errors": [],
                    "report_path": None,
                    "candidate_status_after": None,
                    "v1_stays_live": False,
                    "active_version_after": None,
                }
                try:
                    gate = await evaluate_candidate(
                        settings, db, order_v2, candidate, health_ok=True
                    )
                    entry["gate_passed"] = gate["gate"] == "passed"
                except ReleaseGateError as exc:
                    entry["gate_passed"] = False
                    entry["blocked"] = True
                    entry["failed_checks"] = list(exc.result.get("failed_checks") or [])
                    behavior = next(
                        (check for check in exc.checks if check["name"] == "behavioral_checks"),
                        None,
                    )
                    if behavior is not None:
                        details = behavior.get("details") or {}
                        entry["failed_rule_ids"] = list(details.get("failed_rule_ids") or [])
                        entry["behavioral_errors"] = list(details.get("errors") or [])
                        report_text = details.get("report_path")
                        if report_text:
                            entry["report_path"] = "reports/gate/" + Path(str(report_text)).name
                active = await db.get_active_release(order_v2["product_id"])
                refreshed_v2 = await db.get_release(release_v2["id"])
                entry["active_version_after"] = active.get("version") if active else None
                entry["v1_stays_live"] = bool(
                    active is not None
                    and active.get("id") == release_v1["id"]
                    and active.get("version") == "1.0.0"
                    and active.get("status") == "active"
                    and refreshed_v2 is not None
                    and refreshed_v2.get("status") == "candidate"
                    and refreshed_v2.get("switched_live_at") is None
                )
                entry["candidate_status_after"] = (
                    refreshed_v2.get("status") if refreshed_v2 is not None else None
                )
                if entry["report_path"]:
                    entry["report_path"] = str(entry["report_path"])
                mutations.append(entry)

            active_final = await db.get_active_release(order_v2["product_id"])
            correct_failed_rule_ids = next(
                check for check in correct_gate["checks"] if check["name"] == "behavioral_checks"
            )["details"]["failed_rule_ids"]
            all_caught = (
                gate_v1["passed"] is True
                and correct_gate["passed"] is True
                and not correct_failed_rule_ids
                and bool(mutations)
                and all(
                    item["blocked"]
                    and not item["gate_passed"]
                    and item["rule_id"] in item["failed_rule_ids"]
                    and item["v1_stays_live"]
                    and item["mold_unchanged"]
                    for item in mutations
                )
            )
            return {
                "fixture": "harbor",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "product_id": order_v2["product_id"],
                "version": "2.0.0",
                "mold": {
                    "version": "2.0.0",
                    "sha256": _mold_sha(mold_v2),
                    "unchanged_in_mutation_commits": all(
                        item["mold_unchanged"] for item in mutations
                    ),
                    "rule_ids": [
                        str(rule.get("id"))
                        for rule in mold_v2.get("rules") or []
                        if isinstance(rule, dict)
                    ],
                },
                "v1": {
                    "version": "1.0.0",
                    "commit_sha": sha_v1,
                    "gate_passed": gate_v1["passed"],
                    "active_version_after": active_final.get("version") if active_final else None,
                    "active_release_id": active_final.get("id") if active_final else None,
                    "stays_live": bool(
                        active_final is not None and active_final.get("id") == release_v1["id"]
                    ),
                },
                "correct_candidate": {
                    "version": "2.0.0",
                    "commit_sha": sha_correct,
                    "gate_passed": correct_gate["passed"],
                    "behavioral_outcome": correct_behavior["outcome"],
                    "covered_rule_ids": correct_behavior["details"]["covered_rule_ids"],
                    "uncovered_rule_ids": correct_behavior["details"]["uncovered_rule_ids"],
                    "uncovered_rules": correct_behavior["details"]["uncovered_rules"],
                    "trial_count": correct_behavior["details"]["trial_count"],
                    "failed_rule_ids": correct_behavior["details"]["failed_rule_ids"],
                },
                "mutations": mutations,
                "total": len(mutations),
                "caught": sum(1 for item in mutations if item["blocked"]),
                "missed": sum(1 for item in mutations if not item["blocked"]),
                "all_caught": all_caught,
            }
        finally:
            await db.close()
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(temp_root, ignore_errors=True)
