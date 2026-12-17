from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse

import httpx

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

REQUIRED_FILES = (
    "README.md",
    "DESIGN.md",
    "RELEASES.md",
    "RESULTS.md",
    "CLAIMS.md",
    "accounting.json",
)
REQUIRED_DIRS = ("ledger", "conversations", "deliveries")
OPTIONAL_DIRS = ("checks", "molds")
ACCOUNTING_SOURCES = (
    "ledger/stage_runs.jsonl",
    "ledger/model_calls.jsonl",
    "ledger/orders.jsonl",
    "ledger/releases.jsonl",
    "ledger/products.jsonl",
    "deliveries/all_deliveries.jsonl",
)
EXPORTED_SCAN_PATHS = (
    "ledger",
    "conversations",
    "deliveries",
    "checks",
    "molds",
    "RELEASES.md",
    "RESULTS.md",
    "CLAIMS.md",
    "accounting.json",
)
DELIVERY_REQUIRED_FIELDS = (
    "request_id",
    "product_id",
    "run_id",
    "status",
    "served_by_version",
    "received_at",
    "completed_at",
)
UNKNOWN_PRICING_STATUSES = {
    "unknown",
    "unpriced",
    "missing",
    "unavailable",
    "null",
    "none",
}
LIVE_MODEL_STAGES = {"deliver", "delivery", "live", "serve", "serving", "readiness"}
SERVED_DELIVERY_STATUSES = {"handled", "deferred", "rejected"}
FRIDAY_OPEN = datetime(2026, 12, 18, 6, 0, 0, tzinfo=timezone.utc)
SECRET_PATTERNS = (
    ("whsec", re.compile(r"\bwhsec_[A-Za-z0-9+/=_-]{8,}")),
    ("swanrun", re.compile(r"\bswanrun\.[A-Za-z0-9._-]{4,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}")),
    (
        "api_key",
        re.compile(
            r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}\b"
            r"|\bsk_(?:live|test)_[A-Za-z0-9]{16,}\b"
            r"|\bAIza[0-9A-Za-z_-]{20,}\b"
            r"|\bAKIA[0-9A-Z]{16}\b"
            r"|\bgh[pousr]_[A-Za-z0-9]{20,}\b"
            r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
            r"|\bxox[abprs]-[A-Za-z0-9-]{10,}\b"
        ),
    ),
    (
        "bearer",
        re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}={0,2}"),
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|apikey|model_api_key|simhours_model_api_key|"
            r"access_token|auth_token|secret)\b\s*[:=]\s*[\"']?[A-Za-z0-9._~+/-]{12,}"
        ),
    ),
)
FIXTURE_MARKERS = (
    "example",
    "placeholder",
    "dummy",
    "sample",
    "redacted",
    "fixture",
)


def _read_jsonl_records(path: Path, display: str | None = None) -> list[dict[str, Any]]:
    label = display or path.name
    if not path.is_file():
        raise FileNotFoundError(f"missing {label}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OSError(f"could not read {label}: {exc}") from exc
    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"{label}:{lineno}: invalid JSON ({exc})") from exc
        if not isinstance(value, dict):
            raise ValueError(f"{label}:{lineno}: expected a JSON object")
        records.append(value)
    return records


def _label(value: Any) -> str:
    if value is None:
        return "(none)"
    text = str(value)
    return text if text else "(none)"


def _decimal(value: Any) -> Decimal:
    if value is None or isinstance(value, bool):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal("0")


def _int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _cost_text(value: Decimal | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.6f}"


def _avg(values: list[int]) -> Decimal:
    if not values:
        return Decimal("0")
    return Decimal(sum(values)) / Decimal(len(values))


def _cost_is_known(row: dict[str, Any]) -> bool:
    if row.get("cost_usd") is None:
        return False
    status = str(row.get("pricing_status") or "").strip().lower()
    if status in UNKNOWN_PRICING_STATUSES:
        return False
    return True


def _cost_summary(rows: list[dict[str, Any]]) -> tuple[Decimal, int]:
    known = Decimal("0")
    unknown = 0
    for row in rows:
        if _cost_is_known(row):
            known += _decimal(row.get("cost_usd"))
        else:
            unknown += 1
    return known, unknown


def _order_release_version(row: dict[str, Any]) -> str | None:
    for key in ("release_version", "version"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raw_release = row.get("release_json")
    if isinstance(raw_release, str):
        try:
            release = json.loads(raw_release)
        except ValueError:
            release = None
        if isinstance(release, dict):
            version = release.get("version")
            if isinstance(version, str) and version.strip():
                return version.strip()
    return None


def _sorted_deliveries(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda row: (
            str(row.get("received_at") or ""),
            str(row.get("request_id") or ""),
        ),
    )


def _unique_served_deliveries(
    deliveries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    ordered = _sorted_deliveries(deliveries)
    unique: dict[str, dict[str, Any]] = {}
    duplicates = 0
    for row in ordered:
        status = str(row.get("status") or "").strip().lower()
        if status not in SERVED_DELIVERY_STATUSES:
            continue
        raw_request_id = row.get("request_id")
        if raw_request_id is None or str(raw_request_id) == "":
            continue
        key = str(raw_request_id)
        if key in unique:
            duplicates += 1
            continue
        unique[key] = row
    return list(unique.values()), duplicates


def _order_live_evidence(
    order: dict[str, Any],
    releases_for_order: list[dict[str, Any]],
    product: dict[str, Any] | None,
) -> list[str]:
    evidence: list[str] = []
    order_version = _order_release_version(order)
    if releases_for_order:
        for release in releases_for_order:
            version = str(release.get("version") or "")
            prefix = f"{version}:" if version else ""
            if release.get("switched_live_at"):
                evidence.append(prefix + "switched_live_at")
            status = str(release.get("status") or "").strip().lower()
            if status in {"active", "superseded"}:
                evidence.append(prefix + f"release_status_{status}")
            if product is not None:
                product_release_id = product.get("active_release_id")
                if product_release_id is not None and str(product_release_id) == str(release.get("id")):
                    evidence.append(prefix + "product_active_release_id")
                product_version = product.get("active_version")
                if isinstance(product_version, str) and product_version and product_version == version:
                    evidence.append(prefix + "product_active_version")
            if order.get("state") == "live" and isinstance(order_version, str) and order_version == version:
                evidence.append(prefix + "order_live_release_version")
    elif order.get("state") == "live" and isinstance(order_version, str) and order_version:
        evidence.append("order_live_release_version")
    return sorted(dict.fromkeys(evidence))


def _aggregate_change_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "count": len(rows),
        "stage_runs": sum(row["stage_runs"] for row in rows),
        "failed_stage_runs": sum(row["failed_stage_runs"] for row in rows),
        "stage_duration_ms": sum(row["stage_duration_ms"] for row in rows),
        "stage_input_tokens": sum(row["stage_input_tokens"] for row in rows),
        "stage_output_tokens": sum(row["stage_output_tokens"] for row in rows),
        "stage_known_cost_usd": _cost_text(
            sum((Decimal(row["stage_known_cost_usd"]) for row in rows), Decimal("0"))
        ),
        "stage_unknown_cost_rows": sum(row["stage_unknown_cost_rows"] for row in rows),
        "model_calls": sum(row["model_calls"] for row in rows),
        "failed_model_calls": sum(row["failed_model_calls"] for row in rows),
        "model_known_cost_usd": _cost_text(
            sum((Decimal(row["model_known_cost_usd"]) for row in rows), Decimal("0"))
        ),
        "model_unknown_cost_calls": sum(row["model_unknown_cost_calls"] for row in rows),
    }


def _change_accounting(
    orders: list[dict[str, Any]],
    products: list[dict[str, Any]],
    releases: list[dict[str, Any]],
    stage_rows: list[dict[str, Any]],
    model_calls: list[dict[str, Any]],
) -> dict[str, Any]:
    products_by_id = {
        row.get("product_id"): row for row in products if isinstance(row.get("product_id"), str)
    }
    releases_by_order: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    releases_by_product: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for release in sorted(releases, key=lambda row: _int(row.get("id"))):
        if release.get("order_id") is not None:
            releases_by_order[release.get("order_id")].append(release)
        if release.get("product_id") is not None:
            releases_by_product[release.get("product_id")].append(release)
    stages_by_order: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for row in stage_rows:
        if row.get("order_id") is not None:
            stages_by_order[row.get("order_id")].append(row)
    model_by_order: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for row in model_calls:
        if row.get("order_id") is not None:
            model_by_order[row.get("order_id")].append(row)
    change_orders = [row for row in orders if row.get("kind") == "change"]
    change_orders.sort(
        key=lambda row: (str(row.get("created_at") or ""), str(row.get("order_id") or ""))
    )
    rows: list[dict[str, Any]] = []
    preliminary: list[dict[str, Any]] = []
    for order in change_orders:
        order_id = order.get("order_id")
        product_id = order.get("product_id")
        order_version = _order_release_version(order)
        order_releases = list(releases_by_order.get(order_id, []))
        if order_version:
            seen_release_ids = {id(row) for row in order_releases}
            for release in releases_by_product.get(product_id, []):
                if release.get("order_id") is not None:
                    continue
                if id(release) in seen_release_ids:
                    continue
                if str(release.get("version") or "") == order_version:
                    order_releases.append(release)
                    seen_release_ids.add(id(release))
        commit_shas = {
            str(release.get("commit_sha"))
            for release in order_releases
            if isinstance(release.get("commit_sha"), str) and release.get("commit_sha")
        }
        order_stages = list(stages_by_order.get(order_id, []))
        seen_stage_ids = {id(row) for row in order_stages}
        if commit_shas:
            for row in stage_rows:
                if row.get("commit_sha") in commit_shas and id(row) not in seen_stage_ids:
                    order_stages.append(row)
                    seen_stage_ids.add(id(row))
        order_model_calls = list(model_by_order.get(order_id, []))
        evidence = _order_live_evidence(
            order, order_releases, products_by_id.get(product_id)
        )
        accepted = bool(evidence)
        preliminary.append(
            {
                "order": order,
                "order_id": order_id,
                "product_id": product_id,
                "order_releases": order_releases,
                "commit_shas": commit_shas,
                "stages": order_stages,
                "model_calls": order_model_calls,
                "evidence": evidence,
                "accepted": accepted,
                "retry_attempt_order_ids": [],
            }
        )
    accepted_by_product_run: dict[tuple[Any, Any], list[dict[str, Any]]] = defaultdict(list)
    for entry in preliminary:
        if entry["accepted"]:
            order = entry["order"]
            accepted_by_product_run[
                (entry["product_id"], order.get("run_id"))
            ].append(entry)
    for accepted_list in accepted_by_product_run.values():
        accepted_list.sort(
            key=lambda item: (str(item["order"].get("created_at") or ""), str(item["order_id"] or ""))
        )
        for entry in preliminary:
            if entry["accepted"]:
                continue
            order = entry["order"]
            key = (entry["product_id"], order.get("run_id"))
            candidates = accepted_by_product_run.get(key, [])
            if not candidates:
                candidates = [
                    item
                    for (product, _run), items in accepted_by_product_run.items()
                    if product == entry["product_id"]
                    for item in items
                ]
                candidates.sort(
                    key=lambda item: (
                        str(item["order"].get("created_at") or ""),
                        str(item["order_id"] or ""),
                    )
                )
            created = str(order.get("created_at") or "")
            target = next(
                (
                    item
                    for item in candidates
                    if str(item["order"].get("created_at") or "") >= created
                ),
                None,
            )
            if target is None:
                continue
            target["retry_attempt_order_ids"].append(entry["order_id"])
            seen_stage_ids = {id(row) for row in target["stages"]}
            for row in entry["stages"]:
                if id(row) not in seen_stage_ids:
                    target["stages"].append(row)
                    seen_stage_ids.add(id(row))
            seen_call_ids = {id(row) for row in target["model_calls"]}
            for row in entry["model_calls"]:
                if id(row) not in seen_call_ids:
                    target["model_calls"].append(row)
                    seen_call_ids.add(id(row))
    for entry in preliminary:
        order = entry["order"]
        order_id = entry["order_id"]
        product_id = entry["product_id"]
        order_releases = entry["order_releases"]
        commit_shas = entry["commit_shas"]
        order_stage_records = entry["stages"]
        order_model_calls = entry["model_calls"]
        evidence = entry["evidence"]
        accepted = entry["accepted"]
        stage_cost, stage_unknown = _cost_summary(order_stage_records)
        model_cost, model_unknown = _cost_summary(order_model_calls)
        failed_stages = sum(
            1
            for row in order_stage_records
            if str(row.get("outcome") or "").strip().lower().startswith("failed")
        )
        failed_calls = sum(
            1
            for row in order_model_calls
            if str(row.get("outcome") or "").strip().lower().startswith("failed")
        )
        rows.append(
            {
                "order_id": order_id,
                "product_id": product_id,
                "run_id": order.get("run_id"),
                "state": order.get("state"),
                "accepted": accepted,
                "live_evidence": evidence,
                "release_versions": [
                    str(release.get("version"))
                    for release in order_releases
                    if release.get("version") is not None
                ],
                "release_statuses": [
                    str(release.get("status"))
                    for release in order_releases
                    if release.get("status") is not None
                ],
                "commit_shas": sorted(commit_shas),
                "stage_runs": len(order_stage_records),
                "failed_stage_runs": failed_stages,
                "stage_duration_ms": sum(
                    _int(row.get("duration_ms"))
                    for row in order_stage_records
                    if row.get("duration_ms") is not None
                ),
                "stage_input_tokens": sum(_int(row.get("input_tokens")) for row in order_stage_records),
                "stage_output_tokens": sum(_int(row.get("output_tokens")) for row in order_stage_records),
                "stage_known_cost_usd": _cost_text(stage_cost),
                "stage_unknown_cost_rows": stage_unknown,
                "model_calls": len(order_model_calls),
                "failed_model_calls": failed_calls,
                "model_known_cost_usd": _cost_text(model_cost),
                "model_unknown_cost_calls": model_unknown,
                "retry_attempt_order_ids": sorted(entry["retry_attempt_order_ids"]),
            }
        )
    accepted_rows = [row for row in rows if row["accepted"]]
    unaccepted_rows = [row for row in rows if not row["accepted"]]
    return {
        "orders": rows,
        "accepted_orders": [row["order_id"] for row in accepted_rows],
        "unaccepted_orders": [row["order_id"] for row in unaccepted_rows],
        "accepted": _aggregate_change_rows(accepted_rows),
        "unaccepted": _aggregate_change_rows(unaccepted_rows),
        "all_attempts": _aggregate_change_rows(rows),
    }


def _is_live_model_call(row: dict[str, Any], delivery_request_ids: set[str]) -> bool:
    stage = str(row.get("stage") or "").strip().lower()
    if stage in LIVE_MODEL_STAGES:
        return True
    raw_request_id = row.get("request_id")
    if raw_request_id is not None and str(raw_request_id) in delivery_request_ids:
        return True
    return False


def _live_accounting(
    deliveries: list[dict[str, Any]],
    model_calls: list[dict[str, Any]],
) -> dict[str, Any]:
    served_all, duplicate_total = _unique_served_deliveries(deliveries)
    all_delivery_request_ids = {
        str(row.get("request_id"))
        for row in deliveries
        if row.get("request_id") is not None and str(row.get("request_id")) != ""
    }
    deliveries_by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in deliveries:
        deliveries_by_run[_label(row.get("run_id"))].append(row)
    calls_by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in model_calls:
        calls_by_run[_label(row.get("run_id"))].append(row)

    def _run_row(run_key: str) -> dict[str, Any]:
        run_served, run_duplicates = _unique_served_deliveries(deliveries_by_run.get(run_key, []))
        run_calls = calls_by_run.get(run_key, [])
        live_calls = [
            row for row in run_calls if _is_live_model_call(row, all_delivery_request_ids)
        ]
        live_cost, live_unknown = _cost_summary(live_calls)
        allocated_cost, allocated_unknown = _cost_summary(run_calls)
        unique_count = len(run_served)
        per_live = live_cost / Decimal(unique_count) if unique_count else None
        per_allocated = allocated_cost / Decimal(unique_count) if unique_count else None
        durations = [
            _int(row.get("duration_ms")) for row in run_served if row.get("duration_ms") is not None
        ]
        live_latencies = [
            _int(row.get("latency_ms")) for row in live_calls if row.get("latency_ms") is not None
        ]
        status_counts = Counter(str(row.get("status") or "").strip().lower() for row in run_served)
        products = sorted(
            {
                _label(row.get("product_id"))
                for row in [*deliveries_by_run.get(run_key, []), *run_calls]
                if row.get("product_id") is not None
            }
        )
        return {
            "run_id": run_key,
            "products": products,
            "unique_served_requests": unique_count,
            "duplicate_delivery_rows_ignored": run_duplicates,
            "handled": status_counts.get("handled", 0),
            "deferred": status_counts.get("deferred", 0),
            "rejected": status_counts.get("rejected", 0),
            "delivery_duration_ms_total": sum(durations),
            "delivery_latency_samples": len(durations),
            "avg_delivery_latency_ms": f"{_avg(durations):.1f}",
            "max_delivery_latency_ms": max(durations) if durations else 0,
            "live_model_calls": len(live_calls),
            "live_known_cost_usd": _cost_text(live_cost),
            "live_unknown_cost_calls": live_unknown,
            "live_known_cost_per_unique_served_request_usd": _cost_text(per_live),
            "fully_allocated_model_calls": len(run_calls),
            "fully_allocated_known_cost_usd": _cost_text(allocated_cost),
            "fully_allocated_unknown_cost_calls": allocated_unknown,
            "fully_allocated_known_cost_per_unique_served_request_usd": _cost_text(per_allocated),
            "live_model_latency_samples": len(live_latencies),
            "avg_live_model_latency_ms": f"{_avg(live_latencies):.1f}",
        }

    run_keys = sorted(
        {key for key in deliveries_by_run}
        | {
            key
            for key, rows in calls_by_run.items()
            if any(_is_live_model_call(row, all_delivery_request_ids) for row in rows)
        }
    )
    by_run: dict[str, dict[str, Any]] = {}
    for run_key in run_keys:
        by_run[run_key] = _run_row(run_key)
    overall_served = len(served_all)
    live_cost_total, live_unknown_total = _cost_summary(
        [row for row in model_calls if _is_live_model_call(row, all_delivery_request_ids)]
    )
    allocated_cost_total, allocated_unknown_total = _cost_summary(model_calls)
    status_counts_all = Counter(
        str(row.get("status") or "").strip().lower() for row in served_all
    )
    all_durations = [
        _int(row.get("duration_ms")) for row in served_all if row.get("duration_ms") is not None
    ]
    all_live_latencies = [
        _int(row.get("latency_ms"))
        for row in model_calls
        if _is_live_model_call(row, all_delivery_request_ids) and row.get("latency_ms") is not None
    ]
    totals = {
        "run_ids": run_keys,
        "unique_served_requests": overall_served,
        "duplicate_delivery_rows_ignored": duplicate_total,
        "handled": status_counts_all.get("handled", 0),
        "deferred": status_counts_all.get("deferred", 0),
        "rejected": status_counts_all.get("rejected", 0),
        "delivery_duration_ms_total": sum(all_durations),
        "delivery_latency_samples": len(all_durations),
        "avg_delivery_latency_ms": f"{_avg(all_durations):.1f}",
        "max_delivery_latency_ms": max(all_durations) if all_durations else 0,
        "live_model_calls": sum(row["live_model_calls"] for row in by_run.values()),
        "live_known_cost_usd": _cost_text(live_cost_total),
        "live_unknown_cost_calls": live_unknown_total,
        "live_known_cost_per_unique_served_request_usd": _cost_text(
            live_cost_total / Decimal(overall_served) if overall_served else None
        ),
        "fully_allocated_model_calls": len(model_calls),
        "fully_allocated_known_cost_usd": _cost_text(allocated_cost_total),
        "fully_allocated_unknown_cost_calls": allocated_unknown_total,
        "fully_allocated_known_cost_per_unique_served_request_usd": _cost_text(
            allocated_cost_total / Decimal(overall_served) if overall_served else None
        ),
        "live_model_latency_samples": len(all_live_latencies),
        "avg_live_model_latency_ms": f"{_avg(all_live_latencies):.1f}",
    }
    return {"by_run": by_run, "totals": totals}


def _stage_stats(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = _label(row.get("stage"))
        entry = stats.setdefault(
            key,
            {
                "count": 0,
                "duration": 0,
                "duration_count": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": Decimal("0"),
                "unknown_cost_rows": 0,
                "outcomes": Counter(),
            },
        )
        entry["count"] += 1
        if row.get("duration_ms") is not None:
            entry["duration"] += _int(row.get("duration_ms"))
            entry["duration_count"] += 1
        entry["input_tokens"] += _int(row.get("input_tokens"))
        entry["output_tokens"] += _int(row.get("output_tokens"))
        if _cost_is_known(row):
            entry["cost"] += _decimal(row.get("cost_usd"))
        else:
            entry["unknown_cost_rows"] += 1
        entry["outcomes"][_label(row.get("outcome"))] += 1
    return stats


def _stage_accounting(stage_rows: list[dict[str, Any]]) -> dict[str, Any]:
    stats = _stage_stats(stage_rows)
    by_stage: dict[str, Any] = {}
    total_count = 0
    total_duration = 0
    total_duration_count = 0
    total_input = 0
    total_output = 0
    total_cost = Decimal("0")
    total_unknown = 0
    total_outcomes: Counter[str] = Counter()
    for stage in sorted(stats):
        entry = stats[stage]
        avg = (
            Decimal(entry["duration"]) / Decimal(entry["duration_count"])
            if entry["duration_count"]
            else Decimal("0")
        )
        by_stage[stage] = {
            "count": entry["count"],
            "duration_ms": entry["duration"],
            "duration_samples": entry["duration_count"],
            "avg_duration_ms": f"{avg:.1f}",
            "input_tokens": entry["input_tokens"],
            "output_tokens": entry["output_tokens"],
            "known_cost_usd": _cost_text(entry["cost"]),
            "unknown_cost_rows": entry["unknown_cost_rows"],
            "outcomes": dict(sorted(entry["outcomes"].items())),
        }
        total_count += entry["count"]
        total_duration += entry["duration"]
        total_duration_count += entry["duration_count"]
        total_input += entry["input_tokens"]
        total_output += entry["output_tokens"]
        total_cost += entry["cost"]
        total_unknown += entry["unknown_cost_rows"]
        total_outcomes.update(entry["outcomes"])
    total_avg = (
        Decimal(total_duration) / Decimal(total_duration_count)
        if total_duration_count
        else Decimal("0")
    )
    return {
        "by_stage": by_stage,
        "totals": {
            "count": total_count,
            "duration_ms": total_duration,
            "duration_samples": total_duration_count,
            "avg_duration_ms": f"{total_avg:.1f}",
            "input_tokens": total_input,
            "output_tokens": total_output,
            "known_cost_usd": _cost_text(total_cost),
            "unknown_cost_rows": total_unknown,
            "outcomes": dict(sorted(total_outcomes.items())),
        },
    }


def _model_accounting(model_calls: list[dict[str, Any]]) -> dict[str, Any]:
    known_cost, unknown_calls = _cost_summary(model_calls)
    latencies = [
        _int(row.get("latency_ms")) for row in model_calls if row.get("latency_ms") is not None
    ]
    return {
        "count": len(model_calls),
        "input_tokens": sum(_int(row.get("input_tokens")) for row in model_calls),
        "output_tokens": sum(_int(row.get("output_tokens")) for row in model_calls),
        "known_cost_usd": _cost_text(known_cost),
        "unknown_cost_calls": unknown_calls,
        "avg_latency_ms": f"{_avg(latencies):.1f}",
    }


def _compute_accounting(
    *,
    stage_rows: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    products: list[dict[str, Any]],
    releases: list[dict[str, Any]],
    deliveries: list[dict[str, Any]],
    model_calls: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "stage": _stage_accounting(stage_rows),
        "changes": _change_accounting(orders, products, releases, stage_rows, model_calls),
        "live": _live_accounting(deliveries, model_calls),
        "model_calls": _model_accounting(model_calls),
    }


def _collect_diffs(
    actual: Any,
    computed: Any,
    path: str,
    out: list[str],
    limit: int = 100,
) -> None:
    if len(out) >= limit:
        return
    if isinstance(computed, dict):
        if not isinstance(actual, dict):
            out.append(f"{path}: expected object, found {type(actual).__name__}")
            return
        for key in sorted(set(actual) | set(computed)):
            if len(out) >= limit:
                return
            child = f"{path}.{key}" if path else str(key)
            if key not in computed:
                out.append(f"{child}: unexpected in accounting.json")
            elif key not in actual:
                out.append(f"{child}: missing from accounting.json (computed {computed[key]!r})")
            else:
                _collect_diffs(actual[key], computed[key], child, out, limit)
        return
    if isinstance(computed, list):
        if not isinstance(actual, list):
            out.append(f"{path}: expected list, found {type(actual).__name__}")
            return
        if len(actual) != len(computed):
            out.append(f"{path}: expected {len(computed)} item(s), found {len(actual)}")
        for index in range(min(len(actual), len(computed))):
            if len(out) >= limit:
                return
            _collect_diffs(actual[index], computed[index], f"{path}[{index}]", out, limit)
        return
    if actual != computed:
        out.append(f"{path}: expected {computed!r}, found {actual!r}")


def check_required_paths(repo_root: Path) -> dict[str, Any]:
    missing: list[str] = []
    for name in REQUIRED_FILES:
        if not (repo_root / name).is_file():
            missing.append(name)
    for name in REQUIRED_DIRS:
        if not (repo_root / name).is_dir():
            missing.append(name + "/")
    optional = {name: (repo_root / name).is_dir() for name in OPTIONAL_DIRS}
    present_optional = [name for name, present in optional.items() if present]
    absent_optional = [name for name, present in optional.items() if not present]
    ok = not missing
    if ok:
        detail = "all required files and directories present"
    else:
        detail = "missing required paths: " + ", ".join(missing)
    if present_optional:
        detail += "; optional present: " + ", ".join(present_optional)
    if absent_optional:
        detail += "; optional absent: " + ", ".join(absent_optional)
    return {
        "name": "required_files",
        "ok": ok,
        "detail": detail,
        "data": {
            "required_files": list(REQUIRED_FILES),
            "required_dirs": list(REQUIRED_DIRS),
            "optional_dirs": optional,
            "missing": missing,
        },
    }


def check_accounting_recompute(repo_root: Path) -> dict[str, Any]:
    try:
        rows = {
            name: _read_jsonl_records(repo_root / name, name)
            for name in ACCOUNTING_SOURCES
        }
        accounting_path = repo_root / "accounting.json"
        if not accounting_path.is_file():
            raise FileNotFoundError("missing accounting.json")
        actual = json.loads(accounting_path.read_text(encoding="utf-8"))
        if not isinstance(actual, dict):
            raise ValueError("accounting.json must contain a JSON object")
    except Exception as exc:
        return {
            "name": "accounting_recompute",
            "ok": False,
            "detail": f"could not recompute accounting: {exc}",
            "data": {"mismatches": [], "error": str(exc)},
        }
    computed = _compute_accounting(
        stage_rows=rows["ledger/stage_runs.jsonl"],
        orders=rows["ledger/orders.jsonl"],
        products=rows["ledger/products.jsonl"],
        releases=rows["ledger/releases.jsonl"],
        deliveries=rows["deliveries/all_deliveries.jsonl"],
        model_calls=rows["ledger/model_calls.jsonl"],
    )
    mismatches: list[str] = []
    for section in ("stage", "changes", "live", "model_calls"):
        _collect_diffs(actual.get(section), computed.get(section), section, mismatches)
    ok = not mismatches
    if ok:
        detail = "recomputed accounting matches accounting.json for stage, changes, live and model_calls"
    else:
        detail = f"accounting mismatch ({len(mismatches)}): " + "; ".join(mismatches[:10])
    return {
        "name": "accounting_recompute",
        "ok": ok,
        "detail": detail,
        "data": {
            "mismatch_count": len(mismatches),
            "mismatches": mismatches,
            "sources": list(ACCOUNTING_SOURCES),
            "computed_sections": list(computed.keys()),
        },
    }


def _looks_like_claim_path(token: str) -> bool:
    text = token.strip()
    if not text:
        return False
    if any(character.isspace() for character in text):
        return False
    if text.startswith(("http://", "https://", "-")):
        return False
    if "=" in text or "'" in text or '"' in text:
        return False
    if "/" in text:
        return True
    return text.lower().endswith(
        (".md", ".json", ".jsonl", ".txt", ".csv", ".db", ".py", ".sh", ".yaml", ".yml", ".toml", ".lock")
    )


def check_claims_backing(repo_root: Path) -> dict[str, Any]:
    claims_path = repo_root / "CLAIMS.md"
    if not claims_path.is_file():
        return {
            "name": "claims_files",
            "ok": False,
            "detail": "missing CLAIMS.md",
            "data": {"checked": [], "missing": ["CLAIMS.md"]},
        }
    try:
        text = claims_path.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "name": "claims_files",
            "ok": False,
            "detail": f"could not read CLAIMS.md: {exc}",
            "data": {"checked": [], "missing": [], "error": str(exc)},
        }
    paths: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r"`([^`\n]+)`", text):
        token = match.group(1).strip()
        if not _looks_like_claim_path(token):
            continue
        if token not in seen:
            seen.add(token)
            paths.append(token)
    missing: list[str] = []
    for token in paths:
        candidate = repo_root / token
        if not candidate.exists():
            missing.append(token)
    ok = not missing
    if ok:
        detail = f"{len(paths)} backticked claim path(s) checked; all exist"
    else:
        detail = f"missing claim backing file(s) ({len(missing)}): " + ", ".join(missing)
    return {
        "name": "claims_files",
        "ok": ok,
        "detail": detail,
        "data": {
            "checked": paths,
            "missing": missing,
        },
    }


def _is_fixture_match(match_text: str) -> bool:
    lower = match_text.lower()
    if any(marker in lower for marker in FIXTURE_MARKERS):
        return True
    if "..." in match_text:
        return True
    return False


def _iter_scan_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for target in EXPORTED_SCAN_PATHS:
        path = repo_root / target
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(sorted(item for item in path.rglob("*") if item.is_file()))
    return files


def check_secret_scan(repo_root: Path) -> dict[str, Any]:
    hits: list[dict[str, Any]] = []
    scanned_files = 0
    for path in _iter_scan_files(repo_root):
        try:
            relative = path.relative_to(repo_root).as_posix()
        except ValueError:
            relative = str(path)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned_files += 1
        for lineno, line in enumerate(text.splitlines(), 1):
            for pattern_name, pattern in SECRET_PATTERNS:
                for match in pattern.finditer(line):
                    if _is_fixture_match(match.group(0)):
                        continue
                    hits.append(
                        {
                            "path": relative,
                            "line": lineno,
                            "pattern": pattern_name,
                        }
                    )
    ok = not hits
    if ok:
        detail = f"no secret-like values found in {scanned_files} scanned exported file(s)"
    else:
        locations = ", ".join(
            f"{hit['pattern']} at {hit['path']}:{hit['line']}" for hit in hits[:10]
        )
        detail = f"{len(hits)} secret-like hit(s) in exported artifacts: {locations}"
        if len(hits) > 10:
            detail += f" (and {len(hits) - 10} more)"
    return {
        "name": "secret_scan",
        "ok": ok,
        "detail": detail,
        "data": {
            "scanned_files": scanned_files,
            "hit_count": len(hits),
            "hits": hits,
        },
    }


def _split_markdown_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]
    cells: list[str] = []
    current: list[str] = []
    escaped = False
    for character in stripped:
        if escaped:
            if character == "|":
                current.append("|")
            else:
                current.append("\\")
                current.append(character)
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == "|":
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(character)
    if escaped:
        current.append("\\")
    cells.append("".join(current).strip())
    return cells


def _parse_releases_md(path: Path) -> tuple[list[dict[str, str]], list[str]]:
    if not path.is_file():
        raise FileNotFoundError("missing RELEASES.md")
    lines = path.read_text(encoding="utf-8").splitlines()
    columns: dict[str, int] | None = None
    rows: list[dict[str, str]] = []
    problems: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("|"):
            columns = None
            continue
        cells = _split_markdown_row(stripped)
        lowered = [cell.strip().lower() for cell in cells]
        if (
            "product" in lowered
            and "version" in lowered
            and "commit sha" in lowered
            and "repo url" in lowered
        ):
            columns = {
                name: lowered.index(name)
                for name in ("product", "version", "commit sha", "repo url")
            }
            continue
        if columns is None:
            continue
        if any(cell for cell in cells) and all(
            set(cell) <= set("-: ") for cell in cells if cell
        ):
            continue

        def _cell(name: str) -> str:
            index = columns.get(name)
            if index is None or index >= len(cells):
                return ""
            return cells[index].strip()

        row = {
            "product": _cell("product"),
            "version": _cell("version"),
            "commit_sha": _cell("commit sha"),
            "repo_url": _cell("repo url"),
        }
        if not any(row.values()):
            columns = None
            continue
        missing_fields = [key for key, value in row.items() if not value]
        if missing_fields:
            problems.append(
                f"release row {len(rows) + 1} missing field(s): "
                + ", ".join(missing_fields)
            )
        rows.append(row)
    return rows, problems


def _is_halden_product(product_id: str) -> bool:
    return "halden" in str(product_id or "").lower()


def _parse_iso_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _git_environment() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "true"
    env["GCM_INTERACTIVE"] = "never"
    return env


def _run_git(args: list[str], *, timeout: float) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_git_environment(),
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"git timed out after {timeout} seconds"
    except OSError as exc:
        return 127, "", f"git could not be executed: {exc}"
    return completed.returncode, completed.stdout, completed.stderr


def _check_commit_exists(repo_url: str, commit_sha: str, timeout: float) -> dict[str, Any]:
    result: dict[str, Any] = {
        "exists": False,
        "author_name": None,
        "author_email": None,
        "author_date": None,
        "committer_date": None,
        "error": None,
    }
    with tempfile.TemporaryDirectory(prefix="forge-verify-") as temp_dir:
        bare_path = Path(temp_dir) / "repo.git"
        code, _stdout, stderr = _run_git(["init", "--bare", str(bare_path)], timeout=timeout)
        if code != 0:
            result["error"] = f"git init --bare failed: {stderr.strip()[:300]}"
            return result
        git_dir = str(bare_path)
        code, _stdout, stderr = _run_git(
            [
                "--git-dir",
                git_dir,
                "-c",
                "credential.helper=",
                "fetch",
                "--depth=1",
                "--no-tags",
                repo_url,
                commit_sha,
            ],
            timeout=timeout,
        )
        if code != 0:
            result["error"] = f"git fetch failed: {stderr.strip()[:300]}"
            return result
        code, _stdout, stderr = _run_git(
            ["--git-dir", git_dir, "cat-file", "-e", f"{commit_sha}^{{commit}}"],
            timeout=timeout,
        )
        if code != 0:
            result["error"] = f"commit not present after fetch: {stderr.strip()[:300]}"
            return result
        result["exists"] = True
        code, stdout, stderr = _run_git(
            [
                "--git-dir",
                git_dir,
                "show",
                "-s",
                "--format=%an%x00%ae%x00%aI%x00%cI",
                commit_sha,
            ],
            timeout=timeout,
        )
        if code != 0:
            result["error"] = f"could not read commit metadata: {stderr.strip()[:300]}"
            return result
        parts = stdout.rstrip("\n").split("\x00")
        if len(parts) >= 4:
            result["author_name"] = parts[0]
            result["author_email"] = parts[1]
            result["author_date"] = parts[2]
            result["committer_date"] = parts[3]
        else:
            result["error"] = "commit metadata output was incomplete"
    return result


def _check_repo_reachable(repo_url: str, timeout: float) -> tuple[bool, str]:
    lowered = str(repo_url or "").lower()
    if not lowered.startswith(("http://", "https://")):
        return False, f"repository URL is not http(s): {repo_url}"
    try:
        response = httpx.get(
            repo_url,
            follow_redirects=True,
            timeout=timeout,
            headers={"User-Agent": "forge-submission-verifier"},
        )
    except Exception as exc:
        return False, f"HTTP GET failed: {type(exc).__name__}: {exc}"[:300]
    if 200 <= response.status_code < 400:
        return True, f"HTTP {response.status_code}"
    return False, f"HTTP {response.status_code}"


def _github_repo_endpoint(repo_url: str) -> tuple[str | None, str | None]:
    parsed = urlparse(str(repo_url or ""))
    if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() not in {
        "github.com",
        "www.github.com",
    }:
        return None, "not a GitHub repository URL"
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 2:
        return None, "could not parse GitHub owner and repository"
    owner = parts[0]
    repo = parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        return None, "could not parse GitHub owner and repository"
    return f"https://api.github.com/repos/{quote(owner)}/{quote(repo)}", None


def _check_github_issues(repo_url: str, timeout: float) -> dict[str, Any]:
    endpoint, error = _github_repo_endpoint(repo_url)
    if endpoint is None:
        return {"available": False, "count": None, "reason": error}
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "forge-submission-verifier",
    }
    try:
        metadata_response = httpx.get(
            endpoint,
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
        )
    except Exception as exc:
        return {
            "available": False,
            "count": None,
            "reason": f"GitHub API request failed: {type(exc).__name__}: {exc}"[:300],
        }
    if metadata_response.status_code != 200:
        return {
            "available": False,
            "count": None,
            "status": metadata_response.status_code,
            "reason": f"GitHub repository API returned HTTP {metadata_response.status_code}",
        }
    try:
        metadata = metadata_response.json()
    except ValueError:
        metadata = {}
    result: dict[str, Any] = {
        "available": True,
        "count": None,
        "has_issues": metadata.get("has_issues") if isinstance(metadata, dict) else None,
        "open_issues_count": metadata.get("open_issues_count") if isinstance(metadata, dict) else None,
    }
    try:
        issues_response = httpx.get(
            endpoint + "/issues?state=all&per_page=100",
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
        )
    except Exception as exc:
        result["reason"] = f"GitHub issues API request failed: {type(exc).__name__}: {exc}"[:300]
        return result
    if issues_response.status_code != 200:
        result["reason"] = f"GitHub issues API returned HTTP {issues_response.status_code}"
        return result
    try:
        payload = issues_response.json()
    except ValueError:
        result["reason"] = "GitHub issues API returned invalid JSON"
        return result
    if not isinstance(payload, list):
        result["reason"] = "GitHub issues API returned an unexpected payload"
        return result
    issues = [
        item
        for item in payload
        if isinstance(item, dict) and "pull_request" not in item
    ]
    result["count"] = len(issues)
    result["truncated"] = len(payload) >= 100
    return result


def check_release_verification(
    repo_root: Path,
    *,
    offline: bool,
    timeout: float,
    reachability_fn: Callable[[str, float], tuple[bool, str]] | None = None,
    commit_fn: Callable[[str, str, float], dict[str, Any]] | None = None,
    issues_fn: Callable[[str, float], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    releases_path = repo_root / "RELEASES.md"
    try:
        rows, parse_problems = _parse_releases_md(releases_path)
    except Exception as exc:
        return {
            "name": "release_verification",
            "ok": False,
            "detail": f"could not parse RELEASES.md: {exc}",
            "data": {"rows": [], "problems": [str(exc)]},
        }
    problems = list(parse_problems)
    if not rows:
        problems.append("no release table rows found in RELEASES.md")
    for index, row in enumerate(rows, 1):
        sha = row.get("commit_sha", "")
        if sha and not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", sha):
            problems.append(
                f"release row {index} ({row.get('product')} {row.get('version')}) "
                f"commit SHA is not a full 40 or 64 hex SHA: {sha!r}"
            )
        url = row.get("repo_url", "")
        if url and not url.lower().startswith(("http://", "https://", "file://", "git@")):
            problems.append(
                f"release row {index} ({row.get('product')} {row.get('version')}) "
                f"has unsupported repo URL: {url!r}"
            )
    if problems:
        detail = f"release table validation failed ({len(problems)}): " + "; ".join(problems[:10])
        return {
            "name": "release_verification",
            "ok": False,
            "detail": detail,
            "data": {"rows": rows, "problems": problems},
        }
    structural_rows = [
        {
            "product": row["product"],
            "version": row["version"],
            "commit_sha": row["commit_sha"],
            "repo_url": row["repo_url"],
            "halden": _is_halden_product(row["product"]),
        }
        for row in rows
    ]
    if offline:
        detail = (
            f"skipped: offline network checks skipped for {len(rows)} release row(s); "
            "release table structurally valid"
        )
        return {
            "name": "release_verification",
            "ok": True,
            "skipped": True,
            "detail": detail,
            "data": {
                "offline": True,
                "skipped": True,
                "rows": structural_rows,
                "problems": [],
            },
        }
    check_reach = reachability_fn or _check_repo_reachable
    check_commit = commit_fn or _check_commit_exists
    check_issues = issues_fn or _check_github_issues
    reach_cache: dict[str, tuple[bool, str]] = {}
    commit_cache: dict[tuple[str, str], dict[str, Any]] = {}
    issues_cache: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    verified_rows: list[dict[str, Any]] = []
    for row in rows:
        product = row["product"]
        version = row["version"]
        sha = row["commit_sha"]
        repo_url = row["repo_url"]
        if repo_url not in reach_cache:
            reach_cache[repo_url] = check_reach(repo_url, timeout)
        reachable, reach_detail = reach_cache[repo_url]
        commit_key = (repo_url, sha)
        if commit_key not in commit_cache:
            commit_cache[commit_key] = check_commit(repo_url, sha, timeout)
        commit_info = commit_cache[commit_key]
        author_name = commit_info.get("author_name")
        author_email = commit_info.get("author_email")
        author_date = commit_info.get("author_date")
        committer_date = commit_info.get("committer_date")
        commit_exists = commit_info.get("exists") is True
        commit_error = commit_info.get("error")
        halden = _is_halden_product(product)
        date_ok = True
        date_rule = "halden_exempt" if halden else "after_friday_open"
        date_problem: str | None = None
        if commit_exists:
            parsed_dates = [
                parsed
                for parsed in (
                    _parse_iso_datetime(author_date),
                    _parse_iso_datetime(committer_date),
                )
                if parsed is not None
            ]
            if not parsed_dates:
                date_ok = False
                date_rule = "date_unavailable"
                date_problem = f"{product} {version}: commit date unavailable"
            elif not halden and min(parsed_dates) < FRIDAY_OPEN:
                date_ok = False
                date_rule = "before_friday_open"
                date_problem = (
                    f"{product} {version} non-Halden commit date "
                    f"{min(parsed_dates).isoformat()} is before 2026-12-18T06:00:00Z"
                )
        if not reachable:
            failures.append(f"{product} {version} repo not publicly reachable: {reach_detail}")
        if not commit_exists:
            failures.append(
                f"{product} {version} commit {sha} not verified in {repo_url}: {commit_error}"
            )
        if date_problem:
            failures.append(date_problem)
        row_result = {
            "product": product,
            "version": version,
            "commit_sha": sha,
            "repo_url": repo_url,
            "halden": halden,
            "reachable": reachable,
            "reachability_detail": reach_detail,
            "commit_exists": commit_exists,
            "commit_error": commit_error,
            "author_name": author_name,
            "author_email": author_email,
            "author_date": author_date,
            "committer_date": committer_date,
            "date_ok": date_ok,
            "date_rule": date_rule,
            "date_problem": date_problem,
        }
        verified_rows.append(row_result)
    for repo_url in sorted(reach_cache):
        if repo_url not in issues_cache:
            issues_cache[repo_url] = check_issues(repo_url, timeout)
    ok = not failures
    if ok:
        summaries = []
        for row in verified_rows:
            summaries.append(
                f"{row['product']} {row['version']} {row['commit_sha']} exists "
                f"(author {row['author_name']} <{row['author_email']}>, "
                f"date {row['author_date']}, rule {row['date_rule']}); repo reachable"
            )
        detail = f"{len(verified_rows)} release row(s) verified: " + "; ".join(summaries)
    else:
        detail = f"release verification failed ({len(failures)}): " + "; ".join(failures[:10])
    return {
        "name": "release_verification",
        "ok": ok,
        "detail": detail,
        "data": {
            "offline": False,
            "rows": verified_rows,
            "failures": failures,
            "issues": issues_cache,
        },
    }


def check_deliveries_integrity(repo_root: Path) -> dict[str, Any]:
    path = repo_root / "deliveries" / "all_deliveries.jsonl"
    if not path.is_file():
        return {
            "name": "deliveries_integrity",
            "ok": False,
            "detail": "missing deliveries/all_deliveries.jsonl",
            "data": {"rows": 0, "missing_fields": [], "duplicate_request_ids": {}},
        }
    try:
        rows = _read_jsonl_records(path, "deliveries/all_deliveries.jsonl")
    except Exception as exc:
        return {
            "name": "deliveries_integrity",
            "ok": False,
            "detail": f"could not parse deliveries/all_deliveries.jsonl: {exc}",
            "data": {"rows": 0, "missing_fields": [], "duplicate_request_ids": {}},
        }
    missing_fields: list[dict[str, Any]] = []
    request_counts: Counter[str] = Counter()
    for index, row in enumerate(rows, 1):
        missing = []
        for field in DELIVERY_REQUIRED_FIELDS:
            if field not in row:
                missing.append(field)
                continue
            value = row.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                missing.append(field)
        if missing:
            missing_fields.append({"row": index, "request_id": row.get("request_id"), "fields": missing})
        raw_request_id = row.get("request_id")
        if raw_request_id is not None and str(raw_request_id).strip():
            request_counts[str(raw_request_id)] += 1
    duplicate_ids = {
        request_id: count for request_id, count in sorted(request_counts.items()) if count > 1
    }
    duplicate_rows = sum(count - 1 for count in duplicate_ids.values())
    ok = not missing_fields
    if ok:
        detail = f"{len(rows)} delivery row(s) have all required fields"
    else:
        sample = "; ".join(
            f"row {item['row']} missing {', '.join(item['fields'])}" for item in missing_fields[:10]
        )
        detail = f"{len(missing_fields)} delivery row(s) missing required fields: {sample}"
    if duplicate_ids:
        detail += f"; duplicate request_id rows: {duplicate_rows} across {len(duplicate_ids)} request_id(s)"
    else:
        detail += "; duplicate request_id rows: 0"
    return {
        "name": "deliveries_integrity",
        "ok": ok,
        "detail": detail,
        "data": {
            "rows": len(rows),
            "required_fields": list(DELIVERY_REQUIRED_FIELDS),
            "missing_fields": missing_fields,
            "duplicate_request_id_rows": duplicate_rows,
            "duplicate_request_ids": duplicate_ids,
        },
    }


def _safe_check(name: str, func: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        result = func()
        if not isinstance(result, dict):
            return {"name": name, "ok": False, "detail": "check returned an invalid result"}
        result.setdefault("name", name)
        result.setdefault("ok", False)
        result.setdefault("detail", "")
        return result
    except Exception as exc:
        return {
            "name": name,
            "ok": False,
            "detail": f"internal error: {type(exc).__name__}: {exc}",
        }


def verify_submission(
    repo_root: Path | str,
    *,
    offline: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    root = Path(repo_root).expanduser().resolve()
    checks = [
        _safe_check("required_files", lambda: check_required_paths(root)),
        _safe_check("accounting_recompute", lambda: check_accounting_recompute(root)),
        _safe_check("claims_files", lambda: check_claims_backing(root)),
        _safe_check("secret_scan", lambda: check_secret_scan(root)),
        _safe_check(
            "release_verification",
            lambda: check_release_verification(root, offline=offline, timeout=timeout),
        ),
        _safe_check("deliveries_integrity", lambda: check_deliveries_integrity(root)),
    ]
    return {
        "ok": all(check.get("ok") is True for check in checks),
        "repo_root": str(root),
        "offline": offline,
        "checks": checks,
    }


def _format_summary(result: dict[str, Any]) -> str:
    lines = [f"Submission verification: {result['repo_root']}"]
    passed = 0
    failed = 0
    skipped = 0
    for check in result["checks"]:
        if check.get("skipped"):
            status = "SKIP"
            skipped += 1
        elif check.get("ok"):
            status = "PASS"
            passed += 1
        else:
            status = "FAIL"
            failed += 1
        lines.append(f"[{status}] {check['name']}: {check.get('detail', '')}")
    overall = "PASS" if result.get("ok") else "FAIL"
    lines.append(
        f"Overall: {overall} ({passed} passed, {failed} failed, {skipped} skipped)"
    )
    return "\n".join(lines)


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a positive number") from exc
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise argparse.ArgumentTypeError("timeout must be a positive number")
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify final submission files, accounting, claims, secrets and release commits."
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Submission repository root (default: .).",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional path to write the JSON verification result.",
    )
    parser.add_argument(
        "--offline",
        "--skip-network",
        dest="offline",
        action="store_true",
        help="Skip network reachability, commit fetch and GitHub issues checks.",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=30.0,
        help="Per-network-command timeout in seconds (default: 30).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    result = verify_submission(
        args.repo_root,
        offline=args.offline,
        timeout=args.timeout,
    )
    payload = json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False)
    if args.json_out:
        out_path = Path(args.json_out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    print(_format_summary(result), file=sys.stderr)
    print(payload)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
