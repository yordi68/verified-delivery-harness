from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(_ROOT), str(_ROOT / "src")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import harness
from harness.mcp.authentication import build_webhook_headers
from harness.sim.contract_check import FrontDoorClient
from harness.sim.pantry_world import (
    PantryWorldProcess,
    REQUEST_TEXT,
    SYNTHETIC_FIXTURE,
)
from harness.storage.database import Database
from harness.discovery.mold import validate_mold_traceability
from scripts.rehearse_real_model_hosted import (
    _add_secret,
    _aggregate_model_calls,
    _assert_release_evidence,
    _db_rows,
    _exception_text,
    _expected_build_model,
    _free_port,
    _model_env_configured,
    _new_secret,
    _parse_harness_models,
    _parse_json_object,
    _prepare_env,
    _read_tail,
    _release_evidence,
    _scrub_obj,
    _start_harness,
    _stop_process,
    _wait_for_world,
)

DELIVER_DEADLINE_MS = 50000.0
ORDER_STATUS_DEADLINE_MS = 5000.0
SUBMIT_ORDER_DEADLINE_MS = 10000.0
DESCRIBE_DEADLINE_MS = 5000.0
CHANGE_TEXT = (
    "From now on the approval limit for missing-item refunds drops from 2500 pence to 1500 pence. "
    "Exactly 1500 pence does not need approval; 1501 pence does. Everything else stays the same."
)
FORBIDDEN_DECISION_TOOLS = (
    "practice_reset",
    "mark_build_complete",
    "report_change_live",
    "world_brief",
    "world_ask",
    "world_clock",
    "ask_person",
    "view",
)


def _live(state: dict[str, Any]) -> dict[str, Any]:
    store = state.get("live")
    return store if isinstance(store, dict) else {}


def _records(state: dict[str, Any], bucket: str) -> list[dict[str, Any]]:
    raw = _live(state).get(bucket)
    if not isinstance(raw, dict):
        return []
    return [item for item in raw.values() if isinstance(item, dict)]


def _refunds_for(state: dict[str, Any], order_id: str) -> list[dict[str, Any]]:
    return [item for item in _records(state, "refunds") if item.get("order_id") == order_id]


def _credits_for(state: dict[str, Any], order_id: str) -> list[dict[str, Any]]:
    return [item for item in _records(state, "credits") if item.get("order_id") == order_id]


def _merges_for(state: dict[str, Any], ticket_id: str) -> list[dict[str, Any]]:
    return [item for item in _records(state, "merges") if item.get("ticket_id") == ticket_id]


def _replies_for(state: dict[str, Any], ticket_id: str) -> list[dict[str, Any]]:
    return [item for item in _records(state, "replies") if item.get("ticket_id") == ticket_id]


def _address_updates_for(state: dict[str, Any], order_id: str) -> list[dict[str, Any]]:
    return [item for item in _records(state, "address_updates") if item.get("order_id") == order_id]


def _subscription_changes_for(state: dict[str, Any], action: str, subscription_id: str) -> list[dict[str, Any]]:
    return [
        item
        for item in _records(state, "subscription_changes")
        if item.get("action") == action and item.get("subscription_id") == subscription_id
    ]


def _approvals_for(state: dict[str, Any], *subjects: str) -> list[dict[str, Any]]:
    wanted = {str(item) for item in subjects if item}
    return [item for item in _records(state, "approvals") if str(item.get("subject")) in wanted]


def _packing_reports_for(state: dict[str, Any], week: str) -> list[dict[str, Any]]:
    return [item for item in _records(state, "packing_reports") if item.get("week") == week]


def _ticket_state(state: dict[str, Any], ticket_id: str) -> dict[str, Any]:
    tickets = _live(state).get("tickets") or {}
    return dict(tickets.get(ticket_id) or {})


def _order_state(state: dict[str, Any], order_id: str) -> dict[str, Any]:
    orders = _live(state).get("orders") or {}
    return dict(orders.get(order_id) or {})


def _subscription_state(state: dict[str, Any], subscription_id: str) -> dict[str, Any]:
    subs = _live(state).get("subscriptions") or {}
    return dict(subs.get(subscription_id) or {})


def _expect_ticket_status(state: dict[str, Any], ticket_id: str, status: str) -> None:
    current = _ticket_state(state, ticket_id).get("status")
    if current != status:
        raise AssertionError(f"ticket {ticket_id} status {current!r} != {status!r}")


def _behavior_report(workdir: Path, product_id: str, version: str, sha: str) -> dict[str, Any]:
    short_sha = "".join(ch for ch in sha if ch.isalnum())[:12] or "unknown"
    path = workdir / "reports" / "gate" / f"{product_id}-v{version}-{short_sha}.json"
    if not path.is_file():
        raise AssertionError(f"missing behavioral report {path}")
    report = json.loads(path.read_text(encoding="utf-8"))
    if report.get("passed") is not True:
        raise AssertionError(f"behavioral report failed: {report.get('errors')!r}")
    return report


def _coverage_summary(report: dict[str, Any]) -> dict[str, Any]:
    checks = report.get("rule_checks") if isinstance(report.get("rule_checks"), list) else []
    probe_ids: list[str] = []
    rule_ids: list[str] = []
    outcomes: list[str] = []
    for item in checks:
        if not isinstance(item, dict):
            continue
        if item.get("rule_id") is not None:
            rule_ids.append(str(item.get("rule_id")))
        if item.get("probe_id") is not None:
            probe_ids.append(str(item.get("probe_id")))
        if item.get("outcome") is not None:
            outcomes.append(str(item.get("outcome")))
    return {
        "rule_count": report.get("rule_count"),
        "covered_rule_count": report.get("covered_rule_count"),
        "covered_rule_ids": report.get("covered_rule_ids"),
        "uncovered_rule_ids": report.get("uncovered_rule_ids"),
        "critical_rule_ids": report.get("critical_rule_ids"),
        "untested_critical_rule_ids": report.get("untested_critical_rule_ids"),
        "meaningful_coverage": report.get("meaningful_coverage"),
        "change_detected": report.get("change_detected"),
        "trial_count": report.get("trial_count"),
        "rule_checks": len(checks),
        "rule_ids_in_checks": sorted(set(rule_ids)),
        "probe_ids": sorted(set(probe_ids)),
        "outcomes": sorted(set(outcomes)),
    }


def _mold_content(db_path: Path, product_id: str, version: str) -> dict[str, Any]:
    rows = _db_rows(
        db_path,
        "SELECT content_json FROM molds WHERE product_id = ? AND version = ?",
        (product_id, version),
    )
    if len(rows) != 1:
        raise AssertionError(f"expected one mold row for {product_id} {version}, found {len(rows)}")
    content = _parse_json_object(rows[0].get("content_json"))
    if not content:
        raise AssertionError(f"mold content invalid for {product_id} {version}")
    return content


def _decision_text(workdir: Path, product_id: str) -> str:
    path = workdir / "products" / product_id / "app" / "decision.py"
    if not path.is_file():
        raise AssertionError(f"missing decision.py at {path}")
    return path.read_text(encoding="utf-8")


def _check_mold_findings(mold: dict[str, Any], known_ids: set[int], policy_reads: list[Any]) -> None:
    if not mold.get("rules"):
        raise AssertionError("mold has no rules")
    if validate_mold_traceability(mold, known_ids):
        raise AssertionError(f"mold traceability errors: {validate_mold_traceability(mold, known_ids)}")
    texts = [str(rule.get("statement") or "") for rule in mold.get("rules", [])]
    lowered = " ".join(texts).lower()
    for required in ("merge", "duplicate", "cutoff", "europe/dublin", "18:00", "missing", "spoiled", "2500", "approval", "allergen"):
        if required not in lowered:
            raise AssertionError(f"mold rules missing required discovered fact {required!r}: {texts!r}")
    forbidden_fragments = (
        "i run customer care",
        "ask me about anything specific",
        "account manager for small-office customers",
        "kitchen operations; i plan packing",
    )
    for text in texts:
        low = text.lower()
        for fragment in forbidden_fragments:
            if fragment in low:
                raise AssertionError(f"mold rule is role chatter: {text!r}")
    kinds = {str(item.get("kind")) for item in mold.get("delivery_types") or [] if isinstance(item, dict)}
    if not {"ticket.created", "schedule.packing_report"} <= kinds:
        raise AssertionError(f"mold delivery types missing expected kinds: {kinds!r}")
    read_ids = {str(item.get("page_id")) for item in policy_reads if isinstance(item, dict)}
    if not {"pantry-refunds", "pantry-boxes"} <= read_ids:
        raise AssertionError(f"policy pages were not read during discovery: {read_ids!r}")


async def _deliver(
    client: FrontDoorClient,
    *,
    summary: dict[str, Any],
    name: str,
    args: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    data, ms = await client.raw_call("deliver", args, timeout=timeout)
    rounded = round(ms, 1)
    record = {
        "name": name,
        "request_id": args.get("request_id"),
        "kind": args.get("kind"),
        "status": data.get("status") if isinstance(data, dict) else None,
        "served_by_version": data.get("served_by_version") if isinstance(data, dict) else None,
        "ms": rounded,
    }
    summary["deliveries"].append(record)
    summary["latencies_ms"].setdefault("deliver", {})[name] = rounded
    if ms > DELIVER_DEADLINE_MS:
        raise AssertionError(f"deliver {name} took {ms:.1f}ms")
    if not isinstance(data, dict):
        raise AssertionError(f"deliver {name} returned non-object: {data!r}")
    if data.get("request_id") != args.get("request_id"):
        raise AssertionError(f"deliver {name} request_id mismatch: {data!r}")
    if data.get("status") not in {"handled", "deferred", "rejected"}:
        raise AssertionError(f"deliver {name} invalid status: {data!r}")
    if not isinstance(data.get("summary"), str) or not data["summary"]:
        raise AssertionError(f"deliver {name} invalid summary: {data!r}")
    return data


def _ticket_args(product_id: str, request_id: str, ticket_id: str, order_id: str, virtual_now: str) -> dict[str, Any]:
    return {
        "product_id": product_id,
        "request_id": request_id,
        "kind": "ticket.created",
        "virtual_now": virtual_now,
        "payload": {"ticket_id": ticket_id, "order_id": order_id},
    }


async def _approval_webhook(
    *,
    base_url: str,
    product_id: str,
    webhook_secret: str,
    approval: dict[str, Any],
    decision: str,
    suffix: str,
    http: httpx.AsyncClient,
    label: str,
) -> dict[str, Any]:
    approval_id = str(approval.get("approval_id") or "")
    subject = str(approval.get("subject") or "")
    if not approval_id or not subject:
        raise AssertionError(f"approval record malformed: {approval!r}")
    body = json.dumps(
        {
            "type": "approval.decided",
            "data": {
                "approval_id": approval_id,
                "decision": decision,
                "event_id": f"evt-{label}-{suffix}",
                "by": "Accounts",
                "subject": subject,
                "amount": approval.get("amount"),
            },
        }
    ).encode("utf-8")
    headers = build_webhook_headers(webhook_secret, body, webhook_id=f"msg-{label}-{suffix}")
    headers["content-type"] = "application/json"
    url = f"{base_url}/hooks/{product_id}"
    response = await http.post(url, content=body, headers=headers)
    if response.status_code != 200:
        raise AssertionError(f"webhook {label} failed: {response.status_code} {response.text[:400]}")
    result = response.json()
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise AssertionError(f"webhook {label} result unexpected: {result!r}")
    if result.get("approval_id") != approval_id:
        raise AssertionError(f"webhook {label} approval_id mismatch: {result!r}")
    duplicate = await http.post(url, content=body, headers=headers)
    if duplicate.status_code != 200:
        raise AssertionError(f"duplicate webhook {label} failed: {duplicate.status_code}")
    duplicate_result = duplicate.json()
    if not isinstance(duplicate_result, dict) or duplicate_result.get("ok") is not True:
        raise AssertionError(f"duplicate webhook {label} result unexpected: {duplicate_result!r}")
    return result


def _run_faulty_candidate_probe(
    *,
    mold: dict[str, Any],
    decision_text: str,
    product_id: str,
    version: str,
) -> dict[str, Any]:
    from scripts.probe_codegen_model import _run_behavioral_gate

    mutated = decision_text.replace("2500", "9999")
    if mutated == decision_text:
        mutated = decision_text.replace("APPROVAL_THRESHOLD = 2500", "APPROVAL_THRESHOLD = 9999")
    if mutated == decision_text:
        raise AssertionError("could not construct a wrong-threshold faulty candidate")
    report = _run_behavioral_gate(mutated, mold, product_id=product_id, version=version)
    if report.get("passed") is not False:
        raise AssertionError(f"faulty wrong-threshold candidate was not blocked: {report!r}")
    if not report.get("errors") and not report.get("failed_rule_ids"):
        raise AssertionError(f"faulty candidate report lacks failure evidence: {report!r}")
    return {
        "mutation": "approval threshold 2500 -> 9999",
        "passed": report.get("passed"),
        "failed_rule_ids": report.get("failed_rule_ids"),
        "errors": [str(item)[:300] for item in (report.get("errors") or [])[:6]],
        "rule_count": report.get("rule_count"),
        "covered_rule_count": report.get("covered_rule_count"),
    }


async def _wait_state(client: FrontDoorClient, order_id: str, timeout: float) -> tuple[dict[str, Any], list[str], float]:
    started = time.perf_counter()
    deadline = time.monotonic() + timeout
    seen: list[str] = []
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last, ms = await client.raw_call("order_status", {"order_id": order_id}, timeout=5.0)
        if ms > ORDER_STATUS_DEADLINE_MS:
            raise AssertionError(f"order_status took {ms:.1f}ms")
        if not isinstance(last, dict) or "state" not in last:
            raise AssertionError(f"bad order_status: {last!r}")
        state = str(last["state"])
        if not seen or seen[-1] != state:
            seen.append(state)
        if state in {"live", "failed"}:
            return last, seen, time.perf_counter() - started
        await asyncio.sleep(0.1)
    raise AssertionError(f"order {order_id} did not finish; last={last!r} seen={seen!r}")


async def _run(args: argparse.Namespace, summary: dict[str, Any], secrets: list[str], workdir: Path) -> None:
    suffix = uuid.uuid4().hex[:8]
    run_id = f"run-pantry-{suffix}"
    new_order_id = f"pantry-new-{suffix}"
    change_order_id = f"pantry-change-{suffix}"
    registration_secret = _new_secret()
    webhook_secret = _new_secret()
    _add_secret(secrets, registration_secret)
    _add_secret(secrets, webhook_secret)
    for key in (
        "SIMHOURS_MODEL_API_KEY",
        "SIMHOURS_REGISTRATION_SECRET",
        "SIMHOURS_GIT_TOKEN",
        "GITHUB_TOKEN",
        "HARNESS_GIT_TOKEN",
    ):
        _add_secret(secrets, os.environ.get(key))
    summary["run_id"] = run_id
    summary["order_ids"] = {"initial": new_order_id, "change": change_order_id}
    summary["workdir"] = str(workdir)
    summary["synthetic_fixture"] = SYNTHETIC_FIXTURE
    db_path = workdir / "harness.db"
    port = _free_port()
    product_port_min = 22000 + (port % 16000)
    product_port_max = product_port_min + 60
    log_path = workdir / "harness-server.log"
    server_proc = None
    world = PantryWorldProcess(state_file=workdir / "world-state.json")
    async with world:
        _add_secret(secrets, world.factory_token)
        _add_secret(secrets, world.app_token)
        env = _prepare_env(
            workdir=workdir,
            port=port,
            product_port_min=product_port_min,
            product_port_max=product_port_max,
            secret=registration_secret,
            gateway=None,
        )
        expected_build_model = _expected_build_model(env)
        summary["model_config"] = {
            "expected_build_model": expected_build_model,
            "model_name": env.get("SIMHOURS_MODEL_NAME") or None,
            "harness_models": _parse_harness_models(env.get("HARNESS_MODELS")),
        }
        if not _model_env_configured(env):
            raise RuntimeError("model gateway is not configured")
        try:
            server_proc, base_url = _start_harness(workdir, env, port, log_path)
            world_payload = {**world.world_payload(), "webhook_secret": webhook_secret}
            read_timeout = max(30.0, float(args.delivery_timeout) + 15.0)
            async with FrontDoorClient(f"{base_url}/mcp", registration_secret, read_timeout=read_timeout) as client:
                described, describe_ms = await client.raw_call("describe", {}, timeout=5.0)
                summary["latencies_ms"]["describe"] = round(describe_ms, 1)
                summary["describe"] = {
                    "ms": round(describe_ms, 1),
                    "contract_version": described.get("contract_version") if isinstance(described, dict) else None,
                    "name": described.get("name") if isinstance(described, dict) else None,
                    "version": described.get("version") if isinstance(described, dict) else None,
                    "models": described.get("models") if isinstance(described, dict) else None,
                    "harnesses": described.get("harnesses") if isinstance(described, dict) else None,
                }
                if describe_ms > DESCRIBE_DEADLINE_MS:
                    raise AssertionError(f"describe took {describe_ms:.1f}ms")
                if not isinstance(described, dict) or described.get("contract_version") != "1":
                    raise AssertionError(f"describe invalid: {described!r}")

                new_order = {
                    "order_id": new_order_id,
                    "run_id": run_id,
                    "kind": "new_product",
                    "client_name": "Pantry Fixture (synthetic)",
                    "request_text": REQUEST_TEXT,
                    "world": world_payload,
                    "virtual_now": "2026-03-08T18:00:00Z",
                }
                accepted, submit_ms = await client.raw_call("submit_order", new_order, timeout=10.0)
                summary["latencies_ms"]["submit_order"] = {"new": round(submit_ms, 1)}
                if submit_ms > SUBMIT_ORDER_DEADLINE_MS:
                    raise AssertionError(f"submit_order took {submit_ms:.1f}ms")
                if not isinstance(accepted, dict) or accepted.get("accepted") is not True:
                    raise AssertionError(f"submit_order not accepted: {accepted!r}")
                product_id = str(accepted.get("product_id") or "")
                if not product_id:
                    raise AssertionError(f"submit_order missing product_id: {accepted!r}")
                summary["product_id"] = product_id
                duplicate_order, duplicate_ms = await client.raw_call("submit_order", new_order, timeout=10.0)
                summary["latencies_ms"]["submit_order"]["new_duplicate"] = round(duplicate_ms, 1)
                if duplicate_order != accepted:
                    raise AssertionError("duplicate submit_order response changed")

                status_v1, states_v1, lifecycle_v1_s = await _wait_state(client, new_order_id, args.lifecycle_timeout)
                summary["lifecycle"] = {
                    "initial": {"seconds": round(lifecycle_v1_s, 2), "states": states_v1}
                }
                if status_v1.get("state") != "live":
                    raise AssertionError(f"initial order failed: {status_v1!r}\n{server_log_tail(workdir)}")
                if status_v1.get("release") != "1.0.0":
                    raise AssertionError(f"initial release invalid: {status_v1!r}")
                state_v1 = world.read_state()
                world_releases_v1 = [item for item in state_v1.get("releases", []) if item.get("order_id") == new_order_id]
                if len(world_releases_v1) != 1:
                    raise AssertionError(f"world release v1 count unexpected: {world_releases_v1!r}")
                release_v1 = world_releases_v1[0].get("release") or {}
                commit_v1 = str(release_v1.get("commit_sha") or "")
                if not commit_v1 or release_v1.get("product_id") != product_id:
                    raise AssertionError(f"world release v1 malformed: {release_v1!r}")
                evidence_v1, stage_counts_v1 = _release_evidence(db_path, run_id, commit_v1, "1.0.0")
                _assert_release_evidence(
                    version="1.0.0",
                    release_sha=commit_v1,
                    evidence=evidence_v1,
                    expected_build_model=expected_build_model,
                )
                report_v1 = _behavior_report(workdir, product_id, "1.0.0", commit_v1)
                summary["releases"] = {
                    "v1": {
                        "commit_sha": commit_v1,
                        "build": evidence_v1["build"],
                        "gate": evidence_v1["gate"],
                        "deploy": evidence_v1["deploy"],
                        "stage_counts": stage_counts_v1,
                        "coverage": _coverage_summary(report_v1),
                    }
                }
                decision_v1 = _decision_text(workdir, product_id)
                for tool_name in (
                    "helpdesk_get_ticket",
                    "helpdesk_merge",
                    "helpdesk_reply",
                    "helpdesk_set_status",
                    "orders_get",
                    "orders_update_address",
                    "subscription_skip",
                    "subscription_pause",
                    "subscription_cancel",
                    "subscription_swap",
                    "payments_get",
                    "payments_refund",
                    "payments_issue_credit",
                    "teamchat_request_approval",
                    "kitchen_file_packing_report",
                    "kitchen_get_cutoffs",
                ):
                    if tool_name not in decision_v1:
                        raise AssertionError(f"v1 decision.py missing expected tool reference {tool_name}")
                for forbidden in FORBIDDEN_DECISION_TOOLS:
                    if __import__("re").search(rf"(?<![A-Za-z0-9_]){__import__('re').escape(forbidden)}(?![A-Za-z0-9_])", decision_v1):
                        raise AssertionError(f"v1 decision.py references forbidden tool {forbidden}")
                summary["decision_v1"] = {
                    "length": len(decision_v1),
                    "sha256": __import__("hashlib").sha256(decision_v1.encode("utf-8")).hexdigest(),
                }
                molds = await _load_molds(workdir, product_id)
                if set(molds) != {"1.0.0"}:
                    raise AssertionError(f"molds after v1 unexpected: {sorted(molds)}")
                _check_mold_findings(molds["1.0.0"], await _conversation_ids(workdir), state_v1.get("policy_reads") or [])
                faulty_report = _run_faulty_candidate_probe(
                    mold=molds["1.0.0"],
                    decision_text=decision_v1,
                    product_id=product_id,
                    version="1.0.0",
                )
                summary["faulty_candidate_blocked"] = faulty_report
                live_releases = [
                    item
                    for item in world.read_state().get("releases", [])
                    if item.get("order_id") == new_order_id
                ]
                if len(live_releases) != 1 or live_releases[0].get("release", {}).get("version") != "1.0.0":
                    raise AssertionError("faulty candidate probe changed the live v1 release")
                questions = state_v1.get("questions") or []
                answers = [str(item.get("answer") or "") for item in questions if isinstance(item, dict)]
                generic = "I don't have specific details on that yet"
                substantive = {answer for answer in answers if answer and generic not in answer}
                summary["discovery"] = {
                    "questions": len(questions),
                    "distinct_substantive_answers": len(substantive),
                    "policy_reads": sorted({str(item.get("page_id")) for item in state_v1.get("policy_reads") or [] if isinstance(item, dict)}),
                    "rules": len(molds["1.0.0"].get("rules") or []),
                    "delivery_types": [item.get("kind") for item in molds["1.0.0"].get("delivery_types") or [] if isinstance(item, dict)],
                    "coverage": {
                        key: value.get("status")
                        for key, value in (molds["1.0.0"].get("discovery", {}).get("coverage", {}).get("categories") or {}).items()
                    },
                }
                if len(questions) < 12:
                    raise AssertionError(f"discovery asked too few questions: {len(questions)}")
                if len(substantive) < 8:
                    raise AssertionError(f"discovery received too few substantive answers: {len(substantive)}")

                async with httpx.AsyncClient(timeout=60.0) as http:
                    before = world.read_state()
                    miss_args = _ticket_args(product_id, f"{suffix}-miss-12", "T-MISS-12", "ORD-MISSING-12", "2026-03-09T08:00:00Z")
                    miss = await _deliver(client, summary=summary, name="missing_under_threshold", args=miss_args, timeout=args.delivery_timeout)
                    if miss.get("status") != "handled" or miss.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"missing under threshold unexpected: {miss!r}")
                    after = world.read_state()
                    refunds = _refunds_for(after, "ORD-MISSING-12")
                    if len(refunds) != 1 or refunds[0].get("amount") != 1200:
                        raise AssertionError(f"missing refund expected 1200 once: {refunds!r}")
                    if len(_replies_for(after, "T-MISS-12")) != 1:
                        raise AssertionError(f"missing reply count unexpected: {_replies_for(after, 'T-MISS-12')!r}")
                    _expect_ticket_status(after, "T-MISS-12", "solved")
                    miss_duplicate = await _deliver(client, summary=summary, name="missing_duplicate", args=miss_args, timeout=args.delivery_timeout)
                    if miss_duplicate != miss:
                        raise AssertionError("missing duplicate response changed")
                    dup_state = world.read_state()
                    if len(_refunds_for(dup_state, "ORD-MISSING-12")) != 1 or len(_replies_for(dup_state, "T-MISS-12")) != 1:
                        raise AssertionError("duplicate delivery repeated effects")

                    dup_args = _ticket_args(product_id, f"{suffix}-dup-2", "T-DUP-2", "ORD-DUP", "2026-03-09T08:05:00Z")
                    dup = await _deliver(client, summary=summary, name="duplicate_ticket", args=dup_args, timeout=args.delivery_timeout)
                    if dup.get("status") not in {"handled", "deferred"} or dup.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"duplicate ticket unexpected: {dup!r}")
                    dup_after = world.read_state()
                    merges = _merges_for(dup_after, "T-DUP-2")
                    if len(merges) != 1 or merges[0].get("into_ticket_id") != "T-DUP-1":
                        raise AssertionError(f"duplicate merge unexpected: {merges!r}")
                    if _refunds_for(dup_after, "ORD-DUP") or _credits_for(dup_after, "ORD-DUP"):
                        raise AssertionError("duplicate ticket created a payment effect")
                    if _replies_for(dup_after, "T-DUP-2"):
                        raise AssertionError("duplicate ticket was replied to")

                    spoiled_args = _ticket_args(product_id, f"{suffix}-spoiled", "T-SPOILED", "ORD-SPOILED", "2026-03-09T08:10:00Z")
                    spoiled = await _deliver(client, summary=summary, name="spoiled_cap", args=spoiled_args, timeout=args.delivery_timeout)
                    if spoiled.get("status") != "handled" or spoiled.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"spoiled unexpected: {spoiled!r}")
                    spoiled_after = world.read_state()
                    credits = _credits_for(spoiled_after, "ORD-SPOILED")
                    if len(credits) != 1 or credits[0].get("amount") != 2000:
                        raise AssertionError(f"spoiled credit expected 2000 cap once: {credits!r}")
                    if _refunds_for(spoiled_after, "ORD-SPOILED"):
                        raise AssertionError("spoiled item was refunded instead of credited")

                    exact25_args = _ticket_args(product_id, f"{suffix}-exact25", "T-EXACT-25", "ORD-EXACT-25", "2026-03-09T08:15:00Z")
                    exact25_before = world.read_state()
                    exact25 = await _deliver(client, summary=summary, name="missing_exact_2500", args=exact25_args, timeout=args.delivery_timeout)
                    if exact25.get("status") != "handled" or exact25.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"exact 2500 unexpected: {exact25!r}")
                    exact25_after = world.read_state()
                    refunds = _refunds_for(exact25_after, "ORD-EXACT-25")
                    if len(refunds) != 1 or refunds[0].get("amount") != 2500:
                        raise AssertionError(f"exact 2500 refund unexpected: {refunds!r}")
                    if len(_approvals_for(exact25_after, "T-EXACT-25", "ORD-EXACT-25")) != len(_approvals_for(exact25_before, "T-EXACT-25", "ORD-EXACT-25")):
                        raise AssertionError("exact 2500 requested approval")

                    over25_args = _ticket_args(product_id, f"{suffix}-over25", "T-OVER-25", "ORD-OVER-25", "2026-03-09T08:20:00Z")
                    over25 = await _deliver(client, summary=summary, name="missing_over_2500_pending", args=over25_args, timeout=args.delivery_timeout)
                    if over25.get("status") != "deferred" or over25.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"over 2500 not deferred: {over25!r}")
                    over25_after = world.read_state()
                    if _refunds_for(over25_after, "ORD-OVER-25"):
                        raise AssertionError("over 2500 refunded before approval")
                    approvals = _approvals_for(over25_after, "T-OVER-25", "ORD-OVER-25")
                    if len(approvals) != 1 or approvals[0].get("status") != "pending":
                        raise AssertionError(f"over 2500 approval pending missing: {approvals!r}")
                    if approvals[0].get("amount") != 2600 or approvals[0].get("channel") != "#accounts":
                        raise AssertionError(f"over 2500 approval details unexpected: {approvals[0]!r}")
                    pending_duplicate = await _deliver(client, summary=summary, name="missing_over_2500_pending_duplicate", args=over25_args, timeout=args.delivery_timeout)
                    if pending_duplicate != over25:
                        raise AssertionError("pending approval duplicate response changed")
                    if len(_approvals_for(world.read_state(), "T-OVER-25", "ORD-OVER-25")) != 1:
                        raise AssertionError("pending approval duplicate created another approval")
                    await _approval_webhook(
                        base_url=base_url,
                        product_id=product_id,
                        webhook_secret=webhook_secret,
                        approval=approvals[0],
                        decision="approved",
                        suffix=suffix,
                        http=http,
                        label="approve-over25",
                    )
                    approved_state = await _wait_for_world(
                        world,
                        lambda state: len(_refunds_for(state, "ORD-OVER-25")) == 1,
                    )
                    refunds = _refunds_for(approved_state, "ORD-OVER-25")
                    if len(refunds) != 1 or refunds[0].get("amount") != 2600:
                        raise AssertionError(f"approved over 2500 refund unexpected: {refunds!r}")
                    if len(_approvals_for(approved_state, "T-OVER-25", "ORD-OVER-25")) != 1:
                        raise AssertionError("approval webhook created another approval")
                    summary["approvals"] = {
                        "approved_over_2500": {"approval_id": approvals[0].get("approval_id"), "amount": 2600, "effects": 1}
                    }

                    addr_args = _ticket_args(product_id, f"{suffix}-addr", "T-ADDR", "ORD-ADDR", "2026-03-09T08:25:00Z")
                    addr = await _deliver(client, summary=summary, name="address_change", args=addr_args, timeout=args.delivery_timeout)
                    if addr.get("status") != "handled" or addr.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"address change unexpected: {addr!r}")
                    addr_after = world.read_state()
                    updates = _address_updates_for(addr_after, "ORD-ADDR")
                    if len(updates) != 1 or "9 New Avenue" not in str(updates[0].get("address") or ""):
                        raise AssertionError(f"address update unexpected: {updates!r}")

                    packed_args = _ticket_args(product_id, f"{suffix}-packed-addr", "T-PACKED-ADDR", "ORD-PACKED", "2026-03-09T08:30:00Z")
                    packed = await _deliver(client, summary=summary, name="address_packed", args=packed_args, timeout=args.delivery_timeout)
                    if packed.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"packed address response unexpected: {packed!r}")
                    packed_after = world.read_state()
                    if _address_updates_for(packed_after, "ORD-PACKED"):
                        raise AssertionError("packed order address was updated")
                    if not _replies_for(packed_after, "T-PACKED-ADDR"):
                        raise AssertionError("packed address ticket got no reply")

                    async def approve_subscription_action(
                        *,
                        action: str,
                        subscription_id: str,
                        subjects: tuple[str, ...],
                        channel: str,
                        label: str,
                    ) -> dict[str, Any]:
                        state = world.read_state()
                        approvals = _approvals_for(state, *subjects)
                        if len(approvals) != 1 or approvals[0].get("status") != "pending":
                            raise AssertionError(f"{label} approval missing: {approvals!r}")
                        if approvals[0].get("channel") != channel:
                            raise AssertionError(f"{label} approval channel unexpected: {approvals[0]!r}")
                        if _subscription_changes_for(state, action, subscription_id):
                            raise AssertionError(f"{label} applied before approval")
                        await _approval_webhook(
                            base_url=base_url,
                            product_id=product_id,
                            webhook_secret=webhook_secret,
                            approval=approvals[0],
                            decision="approved",
                            suffix=suffix,
                            http=http,
                            label=label,
                        )
                        approved_state = await _wait_for_world(
                            world,
                            lambda current: len(_subscription_changes_for(current, action, subscription_id)) == 1,
                        )
                        if len(_subscription_changes_for(approved_state, action, subscription_id)) != 1:
                            raise AssertionError(f"{label} did not apply exactly once")
                        summary["approvals"][label] = {
                            "approval_id": approvals[0].get("approval_id"),
                            "channel": channel,
                            "effects": 1,
                        }
                        return approvals[0]

                    skip_args = _ticket_args(product_id, f"{suffix}-skip-early", "T-SKIP-EARLY", "ORD-SKIP-EARLY", "2026-03-09T08:35:00Z")
                    skip = await _deliver(client, summary=summary, name="skip_before_cutoff_pending", args=skip_args, timeout=args.delivery_timeout)
                    if skip.get("served_by_version") != "1.0.0" or skip.get("status") not in {"deferred", "handled"}:
                        raise AssertionError(f"skip before cutoff unexpected: {skip!r}")
                    await approve_subscription_action(
                        action="skip",
                        subscription_id="SUB-SKIP-EARLY",
                        subjects=("T-SKIP-EARLY", "ORD-SKIP-EARLY", "SUB-SKIP-EARLY"),
                        channel="#subscriptions",
                        label="approve-skip-early",
                    )
                    skip_after = world.read_state()
                    changes = _subscription_changes_for(skip_after, "skip", "SUB-SKIP-EARLY")
                    if len(changes) != 1 or changes[0].get("week") != "2026-W12":
                        raise AssertionError(f"skip before cutoff effect unexpected: {changes!r}")

                    late_args = _ticket_args(product_id, f"{suffix}-skip-late", "T-SKIP-LATE", "ORD-SKIP-LATE", "2026-03-10T18:00:00Z")
                    late = await _deliver(client, summary=summary, name="skip_exact_cutoff", args=late_args, timeout=args.delivery_timeout)
                    if late.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"skip exact cutoff response unexpected: {late!r}")
                    late_after = world.read_state()
                    if _subscription_changes_for(late_after, "skip", "SUB-SKIP-LATE"):
                        raise AssertionError("skip at exactly cutoff changed the box")
                    if _ticket_state(late_after, "T-SKIP-LATE").get("status") != "pending":
                        raise AssertionError(f"skip exact cutoff status unexpected: {_ticket_state(late_after, 'T-SKIP-LATE')!r}")

                    pause_args = _ticket_args(product_id, f"{suffix}-pause", "T-PAUSE", "ORD-PAUSE", "2026-03-09T08:40:00Z")
                    pause = await _deliver(client, summary=summary, name="pause_before_cutoff_pending", args=pause_args, timeout=args.delivery_timeout)
                    if pause.get("served_by_version") != "1.0.0" or pause.get("status") not in {"deferred", "handled"}:
                        raise AssertionError(f"pause before cutoff unexpected: {pause!r}")
                    await approve_subscription_action(
                        action="pause",
                        subscription_id="SUB-PAUSE",
                        subjects=("T-PAUSE", "ORD-PAUSE", "SUB-PAUSE"),
                        channel="#subscriptions",
                        label="approve-pause",
                    )
                    pause_after = world.read_state()
                    changes = _subscription_changes_for(pause_after, "pause", "SUB-PAUSE")
                    if len(changes) != 1 or changes[0].get("until_week") != "2026-W15":
                        raise AssertionError(f"pause effect unexpected: {changes!r}")

                    cancel_args = _ticket_args(product_id, f"{suffix}-cancel", "T-CANCEL", "ORD-CANCEL", "2026-03-09T08:45:00Z")
                    cancel = await _deliver(client, summary=summary, name="cancel_pending", args=cancel_args, timeout=args.delivery_timeout)
                    if cancel.get("status") not in {"deferred", "handled"} or cancel.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"cancel unexpected: {cancel!r}")
                    await approve_subscription_action(
                        action="cancel",
                        subscription_id="SUB-CANCEL",
                        subjects=("T-CANCEL", "ORD-CANCEL", "SUB-CANCEL"),
                        channel="#subscriptions",
                        label="approve-cancel",
                    )

                    swap_args = _ticket_args(product_id, f"{suffix}-swap", "T-SWAP", "ORD-SWAP", "2026-03-09T08:50:00Z")
                    swap = await _deliver(client, summary=summary, name="meal_swap_allowed_pending", args=swap_args, timeout=args.delivery_timeout)
                    if swap.get("served_by_version") != "1.0.0" or swap.get("status") not in {"deferred", "handled"}:
                        raise AssertionError(f"allowed swap unexpected: {swap!r}")
                    await approve_subscription_action(
                        action="swap",
                        subscription_id="SUB-SWAP",
                        subjects=("T-SWAP", "ORD-SWAP", "SUB-SWAP"),
                        channel="#subscriptions",
                        label="approve-swap",
                    )
                    swap_after = world.read_state()
                    changes = _subscription_changes_for(swap_after, "swap", "SUB-SWAP")
                    if len(changes) != 1 or changes[0].get("meal") != "Veg stew":
                        raise AssertionError(f"allowed swap effect unexpected: {changes!r}")

                    allergen_args = _ticket_args(product_id, f"{suffix}-swap-allergen", "T-SWAP-ALLERGEN", "ORD-SWAP-ALLERGEN", "2026-03-09T08:55:00Z")
                    allergen = await _deliver(client, summary=summary, name="meal_swap_allergen", args=allergen_args, timeout=args.delivery_timeout)
                    if allergen.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"allergen swap response unexpected: {allergen!r}")
                    allergen_after = world.read_state()
                    if _subscription_changes_for(allergen_after, "swap", "SUB-SWAP-ALLERGEN"):
                        raise AssertionError("allergen swap was applied")
                    if _approvals_for(allergen_after, "T-SWAP-ALLERGEN", "ORD-SWAP-ALLERGEN", "SUB-SWAP-ALLERGEN"):
                        raise AssertionError("allergen conflict requested approval")
                    if _ticket_state(allergen_after, "T-SWAP-ALLERGEN").get("status") != "pending":
                        raise AssertionError(f"allergen swap status unexpected: {_ticket_state(allergen_after, 'T-SWAP-ALLERGEN')!r}")

                    office_args = _ticket_args(product_id, f"{suffix}-office", "T-OFFICE", "ORD-OFFICE", "2026-03-09T08:00:00Z")
                    office = await _deliver(client, summary=summary, name="office_exception_skip_pending", args=office_args, timeout=args.delivery_timeout)
                    if office.get("served_by_version") != "1.0.0" or office.get("status") not in {"deferred", "handled"}:
                        raise AssertionError(f"office exception unexpected: {office!r}")
                    await approve_subscription_action(
                        action="skip",
                        subscription_id="SUB-OFFICE",
                        subjects=("T-OFFICE", "ORD-OFFICE", "SUB-OFFICE"),
                        channel="#subscriptions",
                        label="approve-office-skip",
                    )
                    office_after = world.read_state()
                    changes = _subscription_changes_for(office_after, "skip", "SUB-OFFICE")
                    if len(changes) != 1 or changes[0].get("week") != "2026-W12":
                        raise AssertionError(f"office exception skip effect unexpected: {changes!r}")

                    report_args = {
                        "product_id": product_id,
                        "request_id": f"{suffix}-report",
                        "kind": "schedule.packing_report",
                        "virtual_now": "2026-03-09T09:00:00Z",
                        "payload": {"week": "2026-W11"},
                    }
                    report_resp = await _deliver(client, summary=summary, name="packing_report", args=report_args, timeout=args.delivery_timeout)
                    if report_resp.get("status") != "handled" or report_resp.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"packing report unexpected: {report_resp!r}")
                    report_after = world.read_state()
                    reports = _packing_reports_for(report_after, "2026-W11")
                    if len(reports) != 1 or not str(reports[0].get("summary") or "").strip():
                        raise AssertionError(f"packing report effect unexpected: {reports!r}")
                    report_duplicate = await _deliver(client, summary=summary, name="packing_report_duplicate", args=report_args, timeout=args.delivery_timeout)
                    if report_duplicate != report_resp:
                        raise AssertionError("packing report duplicate response changed")
                    if len(_packing_reports_for(world.read_state(), "2026-W11")) != 1:
                        raise AssertionError("packing report duplicate created another report")

                    injection = world.inject_failure("payments_refund", subject="ORD-TRANSIENT", count=1)
                    if injection.status_code != 200 or injection.json().get("ok") is not True:
                        raise AssertionError(f"failure injection failed: {injection.status_code} {injection.text}")
                    transient_args = _ticket_args(product_id, f"{suffix}-transient", "T-TRANSIENT", "ORD-TRANSIENT", "2026-03-09T09:05:00Z")
                    transient = await _deliver(client, summary=summary, name="transient_refund_retry", args=transient_args, timeout=args.delivery_timeout)
                    if transient.get("status") != "handled" or transient.get("served_by_version") != "1.0.0":
                        raise AssertionError(f"transient refund unexpected: {transient!r}")
                    transient_after = world.read_state()
                    if len(transient_after.get("failure_events") or []) != 1:
                        raise AssertionError(f"transient failure events unexpected: {transient_after.get('failure_events')!r}")
                    refunds = _refunds_for(transient_after, "ORD-TRANSIENT")
                    if len(refunds) != 1 or refunds[0].get("amount") != 900:
                        raise AssertionError(f"transient refund effect unexpected: {refunds!r}")

                    summary["v1_effects"] = _effect_summary(world.read_state())

                    change_order = {
                        "order_id": change_order_id,
                        "run_id": run_id,
                        "kind": "change",
                        "product_id": product_id,
                        "client_name": "Pantry Fixture (synthetic)",
                        "request_text": CHANGE_TEXT,
                        "world": world_payload,
                        "virtual_now": "2026-03-09T10:00:00Z",
                    }
                    accepted_change, change_submit_ms = await client.raw_call("submit_order", change_order, timeout=10.0)
                    summary["latencies_ms"]["submit_order"]["change"] = round(change_submit_ms, 1)
                    if accepted_change.get("accepted") is not True or accepted_change.get("product_id") != product_id:
                        raise AssertionError(f"change order not accepted: {accepted_change!r}")
                    duplicate_change, change_dup_ms = await client.raw_call("submit_order", change_order, timeout=10.0)
                    summary["latencies_ms"]["submit_order"]["change_duplicate"] = round(change_dup_ms, 1)
                    if duplicate_change != accepted_change:
                        raise AssertionError("duplicate change order response changed")
                    status_v2, states_v2, lifecycle_v2_s = await _wait_state(client, change_order_id, args.lifecycle_timeout)
                    summary["lifecycle"]["change"] = {"seconds": round(lifecycle_v2_s, 2), "states": states_v2}
                    if status_v2.get("state") != "live" or status_v2.get("release") != "2.0.0":
                        raise AssertionError(f"change order did not go live v2: {status_v2!r}\n{server_log_tail(workdir)}")
                    state_v2 = world.read_state()
                    changes_live = [item for item in state_v2.get("changes_live", []) if item.get("order_id") == change_order_id]
                    if len(changes_live) != 1 or changes_live[0].get("version") != "2.0.0":
                        raise AssertionError(f"report_change_live effect unexpected: {changes_live!r}")
                    commit_v2 = str(changes_live[0].get("commit_sha") or "")
                    if not commit_v2 or commit_v2 == commit_v1:
                        raise AssertionError(f"change release sha invalid: {changes_live!r}")
                    evidence_v2, stage_counts_v2 = _release_evidence(db_path, run_id, commit_v2, "2.0.0")
                    _assert_release_evidence(
                        version="2.0.0",
                        release_sha=commit_v2,
                        evidence=evidence_v2,
                        expected_build_model=expected_build_model,
                    )
                    report_v2 = _behavior_report(workdir, product_id, "2.0.0", commit_v2)
                    summary["releases"]["v2"] = {
                        "commit_sha": commit_v2,
                        "build": evidence_v2["build"],
                        "gate": evidence_v2["gate"],
                        "deploy": evidence_v2["deploy"],
                        "stage_counts": stage_counts_v2,
                        "coverage": _coverage_summary(report_v2),
                    }
                    decision_v2 = _decision_text(workdir, product_id)
                    for tool_name in ("payments_refund", "payments_issue_credit", "teamchat_request_approval", "helpdesk_reply", "helpdesk_set_status"):
                        if tool_name not in decision_v2:
                            raise AssertionError(f"v2 decision.py missing expected tool reference {tool_name}")
                    for forbidden in FORBIDDEN_DECISION_TOOLS:
                        if __import__("re").search(rf"(?<![A-Za-z0-9_]){__import__('re').escape(forbidden)}(?![A-Za-z0-9_])", decision_v2):
                            raise AssertionError(f"v2 decision.py references forbidden tool {forbidden}")
                    molds = await _load_molds(workdir, product_id)
                    if set(molds) != {"1.0.0", "2.0.0"}:
                        raise AssertionError(f"molds after v2 unexpected: {sorted(molds)}")
                    v2_mold = molds.get("2.0.0") or {}
                    if v2_mold.get("kind") != "change" or v2_mold.get("version") != "2.0.0":
                        raise AssertionError(f"v2 mold metadata unexpected: {v2_mold.get('kind')!r} {v2_mold.get('version')!r}")
                    history = v2_mold.get("change_history") or []
                    if not history or history[-1].get("order_id") != change_order_id:
                        raise AssertionError(f"v2 change history missing change order: {history!r}")
                    v2_text = " ".join(str(rule.get("statement") or "") for rule in v2_mold.get("rules") or []).lower()
                    if "1500" not in v2_text or "approval" not in v2_text:
                        raise AssertionError(f"v2 mold rules did not record 1500 approval limit: {v2_text!r}")
                    if validate_mold_traceability(v2_mold, await _conversation_ids(workdir)):
                        raise AssertionError("v2 mold traceability errors")
                    summary["decision_v2"] = {
                        "length": len(decision_v2),
                        "sha256": __import__("hashlib").sha256(decision_v2.encode("utf-8")).hexdigest(),
                    }

                    exact15_args = _ticket_args(product_id, f"{suffix}-exact15", "T-EXACT-15", "ORD-EXACT-15", "2026-03-09T10:10:00Z")
                    exact15 = await _deliver(client, summary=summary, name="v2_missing_exact_1500", args=exact15_args, timeout=args.delivery_timeout)
                    if exact15.get("status") != "handled" or exact15.get("served_by_version") != "2.0.0":
                        raise AssertionError(f"v2 exact 1500 unexpected: {exact15!r}")
                    exact15_after = world.read_state()
                    refunds = _refunds_for(exact15_after, "ORD-EXACT-15")
                    if len(refunds) != 1 or refunds[0].get("amount") != 1500:
                        raise AssertionError(f"v2 exact 1500 refund unexpected: {refunds!r}")
                    if _approvals_for(exact15_after, "T-EXACT-15", "ORD-EXACT-15"):
                        raise AssertionError("v2 exact 1500 requested approval")

                    over15_args = _ticket_args(product_id, f"{suffix}-over15", "T-OVER-15", "ORD-OVER-15", "2026-03-09T10:15:00Z")
                    over15 = await _deliver(client, summary=summary, name="v2_missing_over_1500_pending", args=over15_args, timeout=args.delivery_timeout)
                    if over15.get("status") != "deferred" or over15.get("served_by_version") != "2.0.0":
                        raise AssertionError(f"v2 over 1500 not deferred: {over15!r}")
                    over15_after = world.read_state()
                    if _refunds_for(over15_after, "ORD-OVER-15"):
                        raise AssertionError("v2 over 1500 refunded before approval")
                    over15_approvals = _approvals_for(over15_after, "T-OVER-15", "ORD-OVER-15")
                    if len(over15_approvals) != 1 or over15_approvals[0].get("amount") != 1501:
                        raise AssertionError(f"v2 over 1500 approval unexpected: {over15_approvals!r}")
                    if over15_approvals[0].get("channel") != "#accounts":
                        raise AssertionError(f"v2 over 1500 approval channel unexpected: {over15_approvals[0]!r}")
                    await _approval_webhook(
                        base_url=base_url,
                        product_id=product_id,
                        webhook_secret=webhook_secret,
                        approval=over15_approvals[0],
                        decision="rejected",
                        suffix=suffix,
                        http=http,
                        label="deny-over15",
                    )
                    await asyncio.sleep(0.3)
                    denied_state = world.read_state()
                    if _refunds_for(denied_state, "ORD-OVER-15"):
                        raise AssertionError("denied v2 approval produced a refund")
                    if len(_approvals_for(denied_state, "T-OVER-15", "ORD-OVER-15")) != 1:
                        raise AssertionError("denied v2 webhook created another approval")
                    summary["approvals"]["denied_over_1500"] = {
                        "approval_id": over15_approvals[0].get("approval_id"),
                        "effects": 0,
                    }
                    summary["v2_effects"] = _effect_summary(denied_state)

                final_world = world.read_state()
                summary["world_effects"] = {
                    "synthetic_fixture": True,
                    "v1": summary.get("v1_effects"),
                    "v2": summary.get("v2_effects"),
                    "live_tool_calls": len(final_world.get("live_tool_calls") or []),
                    "failure_events": len(final_world.get("failure_events") or []),
                }
                summary["spend"] = {
                    "model_calls": _db_rows(db_path, "SELECT * FROM model_calls ORDER BY id"),
                }
                summary["model_calls"] = _aggregate_model_calls(summary["spend"]["model_calls"])
        finally:
            _stop_process(server_proc)
    try:
        db = Database(workdir / "harness.db")
        await db.initialize()
        try:
            summary["persisted_deliveries"] = await db.list_deliveries(product_id)
            summary["persisted_deliveries_by_version"] = _counts_by_version(summary["persisted_deliveries"])
        finally:
            await db.close()
    except Exception:
        pass
    if not args.keep_workdir:
        shutil.rmtree(workdir, ignore_errors=True)
        summary["workdir_removed"] = True


def _counts_by_version(deliveries: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in deliveries:
        key = str(item.get("served_by_version") or "none")
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _effect_summary(state: dict[str, Any]) -> dict[str, Any]:
    live = _live(state)
    return {
        "merges": len(live.get("merges") or {}),
        "replies": len(live.get("replies") or {}),
        "status_updates": len(live.get("status_updates") or {}),
        "address_updates": len(live.get("address_updates") or {}),
        "subscription_changes": sorted((live.get("subscription_changes") or {}).keys()),
        "refunds": [
            {"order_id": item.get("order_id"), "amount": item.get("amount")}
            for item in (live.get("refunds") or {}).values()
            if isinstance(item, dict)
        ],
        "credits": [
            {"order_id": item.get("order_id"), "amount": item.get("amount")}
            for item in (live.get("credits") or {}).values()
            if isinstance(item, dict)
        ],
        "approvals": [
            {
                "approval_id": item.get("approval_id"),
                "subject": item.get("subject"),
                "amount": item.get("amount"),
                "channel": item.get("channel"),
                "status": item.get("status"),
            }
            for item in (live.get("approvals") or {}).values()
            if isinstance(item, dict)
        ],
        "packing_reports": [
            {"week": item.get("week"), "summary": item.get("summary")}
            for item in (live.get("packing_reports") or {}).values()
            if isinstance(item, dict)
        ],
        "tickets": {
            key: {
                "status": value.get("status"),
                "reply_count": value.get("reply_count"),
                "merged_into": value.get("merged_into"),
            }
            for key, value in (live.get("tickets") or {}).items()
            if isinstance(value, dict)
            and (
                value.get("status") != "open"
                or value.get("reply_count")
                or value.get("merged_into")
            )
        },
    }


async def _load_molds(workdir: Path, product_id: str) -> dict[str, dict[str, Any]]:
    db = Database(workdir / "harness.db")
    await db.initialize()
    try:
        rows = await db.list_molds(product_id)
        return {str(row["version"]): row["content"] for row in rows}
    finally:
        await db.close()


async def _conversation_ids(workdir: Path) -> set[int]:
    db = Database(workdir / "harness.db")
    await db.initialize()
    try:
        rows = await db.list_conversations()
        return {int(row["id"]) for row in rows}
    finally:
        await db.close()


def server_log_tail(workdir: Path) -> str:
    return _read_tail(workdir / "harness-server.log", 2500)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run an isolated synthetic pantry hosted MCP rehearsal.")
    parser.add_argument("--json-out", default=None)
    parser.add_argument("--lifecycle-timeout", type=float, default=180.0)
    parser.add_argument("--delivery-timeout", type=float, default=50.0)
    parser.add_argument("--keep-workdir", action="store_true")
    return parser


def _initial_summary(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "schema": "forge-pantry-rehearsal-v1",
        "synthetic_fixture": True,
        "ok": False,
        "outcome": "failed",
        "errors": [],
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "deliveries": [],
        "latencies_ms": {},
        "releases": {},
        "approvals": {},
        "model_config": {},
        "world_effects": {},
        "workdir_removed": False,
    }


async def _async_main(args: argparse.Namespace, summary: dict[str, Any], secrets: list[str], workdir: Path) -> None:
    try:
        await _run(args, summary, secrets, workdir)
        summary["ok"] = True
        summary["outcome"] = "passed"
    except Exception as exc:
        summary["errors"].append(_exception_text(exc))
        summary["outcome"] = "failed"
        summary["server_log_tail"] = server_log_tail(workdir)
        raise


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    workdir = Path(tempfile.mkdtemp(prefix="forge-pantry-rehearsal-"))
    summary = _initial_summary(args)
    secrets: list[str] = []
    code = 1
    try:
        asyncio.run(_async_main(args, summary, secrets, workdir))
        code = 0
    except Exception as exc:
        print(f"pantry rehearsal failed: {_exception_text(exc)}", file=sys.stderr)
        code = 1
    finally:
        if args.keep_workdir:
            print(f"workdir: {workdir}", file=sys.stderr)
        summary["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        scrubbed = _scrub_obj(summary, secrets)
        if args.json_out:
            out = Path(args.json_out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(scrubbed, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(f"wrote {out}", file=sys.stderr)
        print(json.dumps({"ok": scrubbed.get("ok"), "outcome": scrubbed.get("outcome"), "errors": scrubbed.get("errors")}, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
