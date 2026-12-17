from __future__ import annotations

import json
import sqlite3
import shutil
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

from harness.redaction import redact_obj

TABLES = [
    "runs",
    "products",
    "orders",
    "molds",
    "conversations",
    "stage_runs",
    "releases",
    "deliveries",
    "checks",
    "model_calls",
]

STAGE_RECORD_FIELDS = [
    "ts",
    "run_id",
    "product_id",
    "order_id",
    "stage",
    "harness",
    "model",
    "issue_id",
    "input_tokens",
    "output_tokens",
    "cost_usd",
    "duration_ms",
    "outcome",
    "commit_sha",
    "details",
]

DELIVERY_RECORD_FIELDS = [
    "request_id",
    "product_id",
    "run_id",
    "order_id",
    "kind",
    "virtual_now",
    "status",
    "served_by_version",
    "summary",
    "response",
    "received_at",
    "completed_at",
    "duration_ms",
]


def _resolve_workdir(settings_or_workdir: Any) -> Path:
    if hasattr(settings_or_workdir, "data_dir"):
        return Path(settings_or_workdir.data_dir).expanduser().resolve()
    if hasattr(settings_or_workdir, "workdir"):
        return Path(settings_or_workdir.workdir).expanduser().resolve()
    return Path(settings_or_workdir).expanduser().resolve()


def _load_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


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


def _cost(value: Any) -> str:
    return f"{_decimal(value):.6f}"


_UNKNOWN_PRICING_STATUSES = {
    "unknown",
    "unpriced",
    "missing",
    "unavailable",
    "null",
    "none",
}


def _cost_is_known(row: dict[str, Any]) -> bool:
    if row.get("cost_usd") is None:
        return False
    status = str(row.get("pricing_status") or "").strip().lower()
    if status in _UNKNOWN_PRICING_STATUSES:
        return False
    return True


def _known_cost(row: dict[str, Any]) -> Decimal:
    if not _cost_is_known(row):
        return Decimal("0")
    return _decimal(row.get("cost_usd"))


def _cost_summary(rows: list[dict[str, Any]]) -> tuple[Decimal, int]:
    known = Decimal("0")
    unknown = 0
    for row in rows:
        if _cost_is_known(row):
            known += _decimal(row.get("cost_usd"))
        else:
            unknown += 1
    return known, unknown


def _cost_text(value: Decimal | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.6f}"


def _avg(values: list[int]) -> Decimal:
    if not values:
        return Decimal("0")
    return Decimal(sum(values)) / Decimal(len(values))


def _md_cell(value: Any) -> str:
    if value is None:
        text = ""
    elif isinstance(value, (dict, list, tuple)):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    else:
        text = str(value)
    return text.replace("\r", "").replace("\n", "<br>").replace("|", "\\|")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    if records:
        lines = [json.dumps(record, ensure_ascii=False, default=str) for record in records]
        text = "\n".join(lines) + "\n"
    else:
        text = ""
    _write_text(path, text)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return records
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def _read_db(db_path: Path) -> tuple[dict[str, list[dict[str, Any]]], list[str], bool]:
    data: dict[str, list[dict[str, Any]]] = {table: [] for table in TABLES}
    notes: list[str] = []
    if not db_path.exists():
        notes.append("harness.db was not found; no database rows were exported.")
        return data, notes, False
    if not db_path.is_file():
        notes.append("harness.db is not a regular file; no database rows were exported.")
        return data, notes, True
    quoted = quote(str(db_path), safe="/:")
    try:
        conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        notes.append(f"harness.db could not be opened read-only: {exc}")
        return data, notes, True
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        existing_rows = conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()
        existing = {str(row[0]) for row in existing_rows}
        missing = [table for table in TABLES if table not in existing]
        if missing:
            notes.append("harness.db is missing tables: " + ", ".join(missing) + ".")
        for table in TABLES:
            if table not in existing:
                continue
            try:
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()
                data[table] = [dict(row) for row in rows]
            except sqlite3.Error as exc:
                notes.append(f"harness.db table {table} could not be read: {exc}")
    except sqlite3.Error as exc:
        notes.append(f"harness.db could not be read: {exc}")
    finally:
        conn.close()
    return data, notes, True


def _filter_rows(
    data: dict[str, list[dict[str, Any]]],
    products: list[str] | None,
    runs: list[str] | None,
) -> dict[str, list[dict[str, Any]]]:
    pset = set(products) if products else None
    rset = set(runs) if runs else None
    if pset is None and rset is None:
        return {table: list(rows) for table, rows in data.items()}

    def keep_by_run(row: dict[str, Any], key: str = "run_id") -> bool:
        return rset is None or row.get(key) in rset

    def keep_by_product(row: dict[str, Any], key: str = "product_id") -> bool:
        return pset is None or row.get(key) in pset

    filtered: dict[str, list[dict[str, Any]]] = {}
    filtered["runs"] = [
        row for row in data["runs"] if rset is None or row.get("run_id") in rset
    ]
    filtered["products"] = [
        row
        for row in data["products"]
        if keep_by_product(row) and keep_by_run(row)
    ]
    filtered["orders"] = [
        row
        for row in data["orders"]
        if keep_by_product(row) and keep_by_run(row)
    ]
    selected_products = set(pset) if pset is not None else None
    if selected_products is None and rset is not None:
        selected_products = set()
        for table in ("products", "orders", "releases", "stage_runs", "deliveries", "checks", "model_calls"):
            for row in filtered.get(table, []):
                if row.get("product_id") is not None:
                    selected_products.add(row["product_id"])
        for row in data["molds"]:
            if row.get("product_id") is not None:
                selected_products.add(row["product_id"])
    if selected_products is not None:
        filtered["molds"] = [
            row for row in data["molds"] if row.get("product_id") in selected_products
        ]
    else:
        filtered["molds"] = list(data["molds"])
    filtered["conversations"] = []
    filtered["stage_runs"] = [
        row
        for row in data["stage_runs"]
        if keep_by_product(row) and keep_by_run(row)
    ]
    filtered["releases"] = [
        row
        for row in data["releases"]
        if keep_by_product(row) and keep_by_run(row)
    ]
    filtered["deliveries"] = [
        row
        for row in data["deliveries"]
        if keep_by_product(row) and keep_by_run(row)
    ]
    filtered["checks"] = [
        row
        for row in data["checks"]
        if keep_by_product(row) and keep_by_run(row)
    ]
    filtered["model_calls"] = [
        row
        for row in data["model_calls"]
        if keep_by_product(row) and keep_by_run(row)
    ]
    order_map = {row.get("order_id"): row for row in filtered["orders"]}
    for row in data["conversations"]:
        if not keep_by_run(row):
            continue
        if selected_products is not None:
            order = order_map.get(row.get("order_id"))
            if order is None or order.get("product_id") not in selected_products:
                continue
        filtered["conversations"].append(row)
    return filtered


def _copy_file(src: Path, target: Path, preserve_existing: bool) -> bool:
    try:
        same = src.resolve() == target.resolve()
    except OSError:
        same = False
    if same:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    if preserve_existing and target.exists():
        return False
    if src.suffix.lower() == ".jsonl":
        try:
            original_text = src.read_text(encoding="utf-8")
        except OSError:
            return False
        sanitized_lines: list[str] = []
        for line in original_text.splitlines():
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                sanitized_lines.append(redact_obj(line) if isinstance(redact_obj(line), str) else str(redact_obj(line)))
                continue
            redacted = redact_obj(parsed)
            if redacted == parsed:
                sanitized_lines.append(line)
            else:
                sanitized_lines.append(json.dumps(redacted, ensure_ascii=False, default=str))
        text = ("\n".join(sanitized_lines) + "\n") if sanitized_lines else ""
        _write_text(target, text)
        return True
    shutil.copyfile(src, target)
    return True


def _jsonl_matches_product(path: Path, pset: set[str]) -> bool:
    records = _read_jsonl(path)
    if not records:
        return False
    return any(record.get("product_id") in pset for record in records)


def _copy_raw_evidence(
    workdir: Path,
    out_dir: Path,
    products: set[str] | None,
    runs: set[str] | None,
) -> dict[str, list[str]]:
    copied: dict[str, list[str]] = {"ledger": [], "deliveries": []}
    preserve = workdir.resolve() == out_dir.resolve()
    for kind in ("ledger", "deliveries"):
        src_root = workdir / kind
        dst_root = out_dir / kind / "raw"
        if not src_root.is_dir():
            continue
        files = sorted(path for path in src_root.rglob("*") if path.is_file())
        for src in files:
            try:
                rel = src.relative_to(src_root)
            except ValueError:
                continue
            if not rel.parts:
                continue
            if rel.parts[0] == "raw":
                continue
            rel_posix = rel.as_posix()
            if len(rel.parts) == 1 and rel.name in {"stage_runs.jsonl", "model_calls.jsonl", "all_deliveries.jsonl"}:
                continue
            if runs is not None and len(rel.parts) > 1 and rel.parts[0] not in runs:
                continue
            if products is not None and src.suffix == ".jsonl" and not _jsonl_matches_product(src, products):
                continue
            target = dst_root / rel
            if _copy_file(src, target, preserve):
                copied[kind].append(rel_posix)
    return copied


def _select_conversation_sources(
    workdir: Path,
    products: set[str] | None,
    runs: set[str] | None,
    orders_by_id: dict[Any, dict[str, Any]],
) -> list[dict[str, Any]]:
    root = workdir / "conversations"
    sources: list[dict[str, Any]] = []
    if not root.is_dir():
        return sources
    for src in sorted(root.rglob("*.jsonl")):
        if not src.is_file():
            continue
        if src.name == "db_conversations.jsonl":
            continue
        try:
            rel = src.relative_to(root)
        except ValueError:
            continue
        if not rel.parts:
            continue
        if runs is not None:
            if len(rel.parts) < 2 or rel.parts[0] not in runs:
                continue
        if products is not None:
            order_id = Path(rel.name).stem
            order = orders_by_id.get(order_id)
            if order is None or order.get("product_id") not in products:
                continue
        records = _read_jsonl(src)
        sources.append(
            {
                "path": src,
                "rel": rel,
                "records": records,
            }
        )
    return sources


def _stage_record(row: dict[str, Any]) -> dict[str, Any]:
    details = _load_json(row.get("details_json"), {})
    if details is None:
        details = {}
    return {
        "ts": row.get("created_at"),
        "run_id": row.get("run_id"),
        "product_id": row.get("product_id"),
        "order_id": row.get("order_id"),
        "stage": row.get("stage"),
        "harness": row.get("harness"),
        "model": row.get("model"),
        "issue_id": row.get("issue_id"),
        "input_tokens": row.get("input_tokens"),
        "output_tokens": row.get("output_tokens"),
        "cost_usd": row.get("cost_usd"),
        "duration_ms": row.get("duration_ms"),
        "outcome": row.get("outcome"),
        "commit_sha": row.get("commit_sha"),
        "details": details,
    }


def _model_call_record(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "run_id": row.get("run_id"),
        "product_id": row.get("product_id"),
        "order_id": row.get("order_id"),
        "stage": row.get("stage"),
        "request_id": row.get("request_id"),
        "model": row.get("model"),
        "provider": row.get("provider"),
        "input_tokens": row.get("input_tokens"),
        "output_tokens": row.get("output_tokens"),
        "cost_usd": row.get("cost_usd"),
        "pricing_status": row.get("pricing_status"),
        "latency_ms": row.get("latency_ms"),
        "outcome": row.get("outcome"),
        "created_at": row.get("created_at"),
    }


def _delivery_record(row: dict[str, Any]) -> dict[str, Any]:
    response = _load_json(row.get("response_json"), None)
    return {
        "request_id": row.get("request_id"),
        "product_id": row.get("product_id"),
        "run_id": row.get("run_id"),
        "order_id": row.get("order_id"),
        "kind": row.get("kind"),
        "virtual_now": row.get("virtual_now"),
        "status": row.get("status"),
        "served_by_version": row.get("served_by_version"),
        "summary": row.get("summary"),
        "response": response,
        "received_at": row.get("received_at"),
        "completed_at": row.get("completed_at"),
        "duration_ms": row.get("duration_ms"),
    }


def _check_record(row: dict[str, Any]) -> dict[str, Any]:
    details = _load_json(row.get("details_json"), {})
    if details is None:
        details = {}
    return {
        "id": row.get("id"),
        "product_id": row.get("product_id"),
        "version": row.get("version"),
        "run_id": row.get("run_id"),
        "order_id": row.get("order_id"),
        "rule_id": row.get("rule_id"),
        "check_name": row.get("check_name"),
        "outcome": row.get("outcome"),
        "details": details,
        "created_at": row.get("created_at"),
    }


def _mold_record(row: dict[str, Any]) -> dict[str, Any]:
    content = _load_json(row.get("content_json"), {})
    refs: list[Any] = []
    if isinstance(content, dict):
        raw_refs = content.get("conversation_refs")
        if isinstance(raw_refs, list):
            refs = list(raw_refs)
    return {
        "id": row.get("id"),
        "product_id": row.get("product_id"),
        "version": row.get("version"),
        "created_at": row.get("created_at"),
        "conversation_refs": refs,
        "content": content,
    }


def _order_release_version(row: dict[str, Any]) -> str | None:
    release = _load_json(row.get("release_json"), None)
    if isinstance(release, dict):
        version = release.get("version")
        if isinstance(version, str) and version.strip():
            return version.strip()
    return None


def _order_record(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "order_id": row.get("order_id"),
        "run_id": row.get("run_id"),
        "kind": row.get("kind"),
        "product_id": row.get("product_id"),
        "state": row.get("state"),
        "stage": row.get("stage"),
        "release_version": _order_release_version(row),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _release_record(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "product_id": row.get("product_id"),
        "version": row.get("version"),
        "order_id": row.get("order_id"),
        "run_id": row.get("run_id"),
        "status": row.get("status"),
        "commit_sha": row.get("commit_sha"),
        "repo_url": row.get("repo_url"),
        "image_digest": row.get("image_digest"),
        "notes": row.get("notes"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "switched_live_at": row.get("switched_live_at"),
    }


def _product_record(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "product_id": row.get("product_id"),
        "run_id": row.get("run_id"),
        "origin_order_id": row.get("origin_order_id"),
        "active_release_id": row.get("active_release_id"),
        "active_version": row.get("active_version"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _sorted_stage_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: (_int(row.get("id")), str(row.get("created_at") or "")))


def _sorted_deliveries(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda row: (
            str(row.get("received_at") or ""),
            str(row.get("request_id") or ""),
        ),
    )


def _discover_reports(roots: list[Path], patterns: list[str]) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for root in roots:
        reports = root / "reports"
        if not reports.is_dir():
            continue
        for pattern in patterns:
            for path in sorted(reports.glob(pattern)):
                if not path.is_file():
                    continue
                display = f"reports/{path.name}"
                if display in seen:
                    continue
                seen.add(display)
                found.append((display, path))
    return found


def _contract_report_status(
    reports: list[tuple[str, Path]],
) -> tuple[list[str], list[str]]:
    passing: list[str] = []
    failing: list[str] = []
    for display, path in reports:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            failing.append(display)
            continue
        if isinstance(payload, dict) and payload.get("ok") is True:
            passing.append(display)
        else:
            failing.append(display)
    return passing, failing


def _load_routing_changes(
    roots: list[Path],
) -> dict[str, Any]:
    source_path: Path | None = None
    for root in roots:
        candidate = root / "routing_changes.json"
        if candidate.is_file():
            source_path = candidate
            break
    if source_path is None:
        return {
            "present": False,
            "valid": False,
            "entries": [],
            "path": None,
            "error": None,
        }
    try:
        payload = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "present": True,
            "valid": False,
            "entries": [],
            "path": str(source_path),
            "error": str(exc),
        }
    entries: Any = payload
    if isinstance(payload, dict):
        entries = payload.get("routing_changes")
    if not isinstance(entries, list):
        return {
            "present": True,
            "valid": False,
            "entries": [],
            "path": str(source_path),
            "error": "expected a JSON list of routing change objects",
        }
    clean_entries = [entry if isinstance(entry, dict) else {"reason": str(entry)} for entry in entries]
    return {
        "present": True,
        "valid": True,
        "entries": clean_entries,
        "path": str(source_path),
        "error": None,
    }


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


def _model_stats(
    rows: list[dict[str, Any]],
    dimension: str,
) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = _label(row.get(dimension))
        entry = stats.setdefault(
            key,
            {
                "count": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": Decimal("0"),
                "unknown_cost_calls": 0,
                "latencies": [],
            },
        )
        entry["count"] += 1
        entry["input_tokens"] += _int(row.get("input_tokens"))
        entry["output_tokens"] += _int(row.get("output_tokens"))
        if _cost_is_known(row):
            entry["cost"] += _decimal(row.get("cost_usd"))
        else:
            entry["unknown_cost_calls"] += 1
        if row.get("latency_ms") is not None:
            entry["latencies"].append(_int(row.get("latency_ms")))
    return stats


def _outcome_text(counter: Counter[str]) -> str:
    return "; ".join(f"{key}={counter[key]}" for key in sorted(counter))


LIVE_MODEL_STAGES = {"deliver", "delivery", "live", "serve", "serving", "readiness"}
SERVED_DELIVERY_STATUSES = {"handled", "deferred", "rejected"}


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
        order_stage_records = order_stages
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
                "stages": order_stage_records,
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
        accepted_list.sort(key=lambda item: (str(item["order"].get("created_at") or ""), str(item["order_id"] or "")))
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
                candidates.sort(key=lambda item: (str(item["order"].get("created_at") or ""), str(item["order_id"] or "")))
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
        "schema": "forge-accounting-v1",
        "definitions": {
            "known_cost": "cost_usd is not NULL and pricing_status is not unknown/unpriced/missing/unavailable/null/none",
            "unknown_cost": "rows with NULL cost_usd or pricing_status='unknown' are excluded from known cost sums and reported as unknown counts, never as zero",
            "stage_cost": "sum of known cost_usd over every stage_runs row, including failed outcomes; unknown rows counted separately",
            "accepted_change": "order.kind='change' with live evidence on a linked release: switched_live_at, release status active/superseded, product active_release_id/active_version, or order state live with matching release_version; failed stage_runs and model_calls with the same order_id (or candidate commit when order_id is absent) are included; earlier failed change orders for the same product/run are attributed to the next accepted change order and included in its totals via retry_attempt_order_ids",
            "live_model_cost": "sum of known cost_usd over model_calls rows once per row for the run, where stage is deliver/delivery/live/serve/serving/readiness or request_id matches a delivery request_id; includes cached/uncached readiness probes only when recorded as model_calls rows; replayed deliveries do not multiply this total",
            "stage_vs_model_cost_overlap": "stage_runs.cost_usd and model_calls.cost_usd can describe the same model call (for example build codegen); the two totals are reported separately to avoid double-counting and must not be added together; fully_allocated_model_cost uses model_calls only",
            "unique_served_requests": "distinct deliveries.request_id among rows with status handled/deferred/rejected; duplicate rows with the same request_id are counted once",
            "live_cost_per_unique_request": "live_model_cost / unique_served_requests, rounded to 6 decimals; n/a when unique_served_requests is 0",
            "fully_allocated_model_cost": "sum of known cost_usd over all model_calls rows for the run once per row, including failed attempts and discovery/build/test/deploy/change calls",
            "fully_allocated_cost_per_unique_request": "fully_allocated_model_cost / unique_served_requests, rounded to 6 decimals; n/a when unique_served_requests is 0",
            "latency": "delivery duration_ms avg/max over unique served request ids; live model latency avg over live model_calls rows",
        },
        "stage": _stage_accounting(stage_rows),
        "changes": _change_accounting(orders, products, releases, stage_rows, model_calls),
        "live": _live_accounting(deliveries, model_calls),
        "model_calls": _model_accounting(model_calls),
        "sources": [
            "ledger/stage_runs.jsonl",
            "ledger/model_calls.jsonl",
            "ledger/orders.jsonl",
            "ledger/releases.jsonl",
            "ledger/products.jsonl",
            "deliveries/all_deliveries.jsonl",
        ],
    }


def _render_stage_table(stage_rows: list[dict[str, Any]]) -> list[str]:
    lines = [
        "Source: `harness.db` table `stage_runs`, exported to `ledger/stage_runs.jsonl`. Known cost sums exclude rows whose cost_usd is NULL or pricing_status is unknown; unknown rows are counted separately.",
        "",
        "| Stage | Stage runs | Total duration ms | Avg duration ms | Input tokens | Output tokens | Known cost USD | Unknown cost rows | Outcomes |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    stats = _stage_stats(stage_rows)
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
        lines.append(
            "| "
            + " | ".join(
                [
                    _md_cell(stage),
                    str(entry["count"]),
                    str(entry["duration"]),
                    f"{avg:.1f}",
                    str(entry["input_tokens"]),
                    str(entry["output_tokens"]),
                    f"{entry['cost']:.6f}",
                    str(entry["unknown_cost_rows"]),
                    _md_cell(_outcome_text(entry["outcomes"])),
                ]
            )
            + " |"
        )
        total_count += entry["count"]
        total_duration += entry["duration"]
        total_duration_count += entry["duration_count"]
        total_input += entry["input_tokens"]
        total_output += entry["output_tokens"]
        total_cost += entry["cost"]
        total_unknown += entry["unknown_cost_rows"]
        total_outcomes.update(entry["outcomes"])
    if not stats:
        lines.append("| No stage runs recorded | 0 | 0 | 0.0 | 0 | 0 | 0.000000 | 0 |  |")
    total_avg = (
        Decimal(total_duration) / Decimal(total_duration_count) if total_duration_count else Decimal("0")
    )
    lines.append(
        "| "
        + " | ".join(
            [
                "**Totals**",
                str(total_count),
                str(total_duration),
                f"{total_avg:.1f}",
                str(total_input),
                str(total_output),
                f"{total_cost:.6f}",
                str(total_unknown),
                _md_cell(_outcome_text(total_outcomes)),
            ]
        )
        + " |"
    )
    return lines


def _render_change_table(changes: dict[str, Any]) -> list[str]:
    lines = [
        "Source: `harness.db` tables `orders`, `products`, `releases`, `stage_runs` and `model_calls`, exported to `ledger/orders.jsonl`, `ledger/products.jsonl`, `ledger/releases.jsonl`, `ledger/stage_runs.jsonl` and `ledger/model_calls.jsonl`. A change is accepted only with live evidence on a linked release (switched_live_at, release status active/superseded, product active pointer, or order state live with matching release_version); a candidate release row alone is not accepted. Failed stage_runs and model_calls tied to the change order are included in cost and time. Known cost sums exclude unknown-priced rows, which are counted separately.",
        "",
        "Stage and model cost columns describe the same underlying calls (for example build codegen) and must not be added together. Accepted rows include earlier failed change attempts attributed to them (listed in `retry_attempt_order_ids` in accounting.json).",
        "",
        "| Change order | Product | Run ID | State | Accepted | Live evidence | Stage runs | Failed stage runs | Total duration ms | Input tokens | Output tokens | Stage known cost USD | Stage unknown rows | Model calls | Failed model calls | Model known cost USD | Model unknown calls | Release versions | Release statuses | Commit SHA |",
        "| --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |",
    ]

    def _row(entry: dict[str, Any], label: Any) -> str:
        return (
            "| "
            + " | ".join(
                [
                    _md_cell(label),
                    _md_cell(entry.get("product_id")),
                    _md_cell(entry.get("run_id")),
                    _md_cell(entry.get("state")),
                    "yes" if entry.get("accepted") else "no",
                    _md_cell("; ".join(entry.get("live_evidence") or [])),
                    str(entry.get("stage_runs")),
                    str(entry.get("failed_stage_runs")),
                    str(entry.get("stage_duration_ms")),
                    str(entry.get("stage_input_tokens")),
                    str(entry.get("stage_output_tokens")),
                    _md_cell(entry.get("stage_known_cost_usd")),
                    str(entry.get("stage_unknown_cost_rows")),
                    str(entry.get("model_calls")),
                    str(entry.get("failed_model_calls")),
                    _md_cell(entry.get("model_known_cost_usd")),
                    str(entry.get("model_unknown_cost_calls")),
                    _md_cell(", ".join(entry.get("release_versions") or [])),
                    _md_cell(", ".join(entry.get("release_statuses") or [])),
                    _md_cell(", ".join(entry.get("commit_shas") or [])),
                ]
            )
            + " |"
        )

    rows = changes.get("orders") or []
    for entry in rows:
        lines.append(_row(entry, entry.get("order_id")))
    if not rows:
        lines.append("| No change orders recorded |  |  |  |  |  | 0 | 0 | 0 | 0 | 0 | 0.000000 | 0 | 0 | 0 | 0.000000 | 0 |  |  |  |")

    def _total(label: str, summary: dict[str, Any]) -> str:
        return (
            "| "
            + " | ".join(
                [
                    label,
                    "",
                    "",
                    "",
                    "",
                    "",
                    str(summary.get("stage_runs")),
                    str(summary.get("failed_stage_runs")),
                    str(summary.get("stage_duration_ms")),
                    str(summary.get("stage_input_tokens")),
                    str(summary.get("stage_output_tokens")),
                    _md_cell(summary.get("stage_known_cost_usd")),
                    str(summary.get("stage_unknown_cost_rows")),
                    str(summary.get("model_calls")),
                    str(summary.get("failed_model_calls")),
                    _md_cell(summary.get("model_known_cost_usd")),
                    str(summary.get("model_unknown_cost_calls")),
                    "",
                    "",
                    "",
                ]
            )
            + " |"
        )

    accepted = changes.get("accepted") or {}
    all_attempts = changes.get("all_attempts") or {}
    lines.append(_total(f"**Accepted totals** ({accepted.get('count', 0)} accepted changes)", accepted))
    lines.append(_total(f"**All change attempts totals** ({all_attempts.get('count', 0)} attempts)", all_attempts))
    return lines


def _delivery_duration_values(rows: list[dict[str, Any]]) -> list[int]:
    return [_int(row.get("duration_ms")) for row in rows if row.get("duration_ms") is not None]


def _render_delivery_tables(deliveries: list[dict[str, Any]]) -> list[str]:
    lines = [
        "Source: `harness.db` table `deliveries`, exported to `deliveries/all_deliveries.jsonl` and `deliveries/<run_id>/deliveries.jsonl`.",
        "",
    ]
    all_durations = _delivery_duration_values(deliveries)
    total_avg = _avg(all_durations)
    total_max = max(all_durations) if all_durations else 0

    lines.extend(
        [
            "### By status",
            "",
            "| Status | Count | Avg duration ms | Max duration ms |",
            "| --- | ---: | ---: | ---: |",
        ]
    )
    by_status: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in deliveries:
        by_status[_label(row.get("status"))].append(row)
    for status in sorted(by_status):
        rows = by_status[status]
        durations = _delivery_duration_values(rows)
        lines.append(
            f"| {_md_cell(status)} | {len(rows)} | {_avg(durations):.1f} | {max(durations) if durations else 0} |"
        )
    if not by_status:
        lines.append("| No deliveries recorded | 0 | 0.0 | 0 |")
    lines.append(f"| **Totals** | {len(deliveries)} | {total_avg:.1f} | {total_max} |")
    lines.append("")

    lines.extend(
        [
            "### By served version",
            "",
            "| Served version | Count | Avg duration ms | Max duration ms |",
            "| --- | ---: | ---: | ---: |",
        ]
    )
    by_version: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in deliveries:
        by_version[_label(row.get("served_by_version"))].append(row)
    for version in sorted(by_version):
        rows = by_version[version]
        durations = _delivery_duration_values(rows)
        lines.append(
            f"| {_md_cell(version)} | {len(rows)} | {_avg(durations):.1f} | {max(durations) if durations else 0} |"
        )
    if not by_version:
        lines.append("| No deliveries recorded | 0 | 0.0 | 0 |")
    lines.append(f"| **Totals** | {len(deliveries)} | {total_avg:.1f} | {total_max} |")
    lines.append("")

    lines.extend(
        [
            "### By product and run",
            "",
            "| Product | Run ID | Deliveries | Handled | Deferred | Rejected | Other | Avg duration ms | Max duration ms | Versions |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    by_product_run: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in deliveries:
        by_product_run[(_label(row.get("product_id")), _label(row.get("run_id")))].append(row)
    total_handled = 0
    total_deferred = 0
    total_rejected = 0
    total_other = 0
    for key in sorted(by_product_run):
        rows = by_product_run[key]
        handled = sum(1 for row in rows if row.get("status") == "handled")
        deferred = sum(1 for row in rows if row.get("status") == "deferred")
        rejected = sum(1 for row in rows if row.get("status") == "rejected")
        other = len(rows) - handled - deferred - rejected
        durations = _delivery_duration_values(rows)
        versions = sorted({str(row.get("served_by_version")) for row in rows if row.get("served_by_version") is not None})
        lines.append(
            "| "
            + " | ".join(
                [
                    _md_cell(key[0]),
                    _md_cell(key[1]),
                    str(len(rows)),
                    str(handled),
                    str(deferred),
                    str(rejected),
                    str(other),
                    f"{_avg(durations):.1f}",
                    str(max(durations) if durations else 0),
                    _md_cell(", ".join(versions)),
                ]
            )
            + " |"
        )
        total_handled += handled
        total_deferred += deferred
        total_rejected += rejected
        total_other += other
    if not by_product_run:
        lines.append("| No deliveries recorded |  | 0 | 0 | 0 | 0 | 0 | 0.0 | 0 |  |")
    lines.append(
        "| "
        + " | ".join(
            [
                "**Totals**",
                "",
                str(len(deliveries)),
                str(total_handled),
                str(total_deferred),
                str(total_rejected),
                str(total_other),
                f"{total_avg:.1f}",
                str(total_max),
                "",
            ]
        )
        + " |"
    )
    return lines


def _render_live_table(live: dict[str, Any]) -> list[str]:
    lines = [
        "Source: `harness.db` tables `deliveries` and `model_calls`, exported to `deliveries/all_deliveries.jsonl` and `ledger/model_calls.jsonl`. Unique served requests are distinct delivery request_ids with status handled/deferred/rejected (duplicate rows are counted once). Live model cost sums live model_calls rows once per run and divides by unique served request ids. Fully allocated model cost sums all model_calls rows for the run once, including failed attempts and discovery/build/change calls. Unknown-priced rows are excluded from known cost sums and reported as unknown call counts, never as zero.",
        "",
        "| Run ID | Products | Unique served requests | Duplicate rows ignored | Handled | Deferred | Rejected | Live model calls | Live known cost USD | Live unknown calls | Live cost per unique request USD | Fully allocated model calls | Fully allocated known cost USD | Fully allocated unknown calls | Fully allocated cost per unique request USD | Avg delivery latency ms | Max delivery latency ms | Avg live model latency ms |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    def _row(key: Any, entry: dict[str, Any]) -> str:
        return (
            "| "
            + " | ".join(
                [
                    _md_cell(key),
                    _md_cell(", ".join(entry.get("products") or [])),
                    str(entry.get("unique_served_requests")),
                    str(entry.get("duplicate_delivery_rows_ignored")),
                    str(entry.get("handled")),
                    str(entry.get("deferred")),
                    str(entry.get("rejected")),
                    str(entry.get("live_model_calls")),
                    _md_cell(entry.get("live_known_cost_usd")),
                    str(entry.get("live_unknown_cost_calls")),
                    _md_cell(entry.get("live_known_cost_per_unique_served_request_usd")),
                    str(entry.get("fully_allocated_model_calls")),
                    _md_cell(entry.get("fully_allocated_known_cost_usd")),
                    str(entry.get("fully_allocated_unknown_cost_calls")),
                    _md_cell(entry.get("fully_allocated_known_cost_per_unique_served_request_usd")),
                    _md_cell(entry.get("avg_delivery_latency_ms")),
                    str(entry.get("max_delivery_latency_ms")),
                    _md_cell(entry.get("avg_live_model_latency_ms")),
                ]
            )
            + " |"
        )

    by_run = live.get("by_run") or {}
    for run_key in sorted(by_run):
        lines.append(_row(run_key, by_run[run_key]))
    if not by_run:
        lines.append("| No live deliveries or live model calls recorded |  | 0 | 0 | 0 | 0 | 0 | 0 | 0.000000 | 0 | n/a | 0 | 0.000000 | 0 | n/a | 0.0 | 0 | 0.0 |")
    lines.append(_row("**Totals**", live.get("totals") or {}))
    return lines


def _render_model_section(
    model_calls: list[dict[str, Any]],
    stage_rows: list[dict[str, Any]],
) -> list[str]:
    lines = [
        "Source: `harness.db` table `model_calls`, exported to `ledger/model_calls.jsonl` with `provider`, `request_id` and `pricing_status` when present; stage costs come from `harness.db` table `stage_runs`. Known cost sums exclude NULL cost_usd or pricing_status='unknown' rows and count those rows separately as unknown.",
        "",
    ]
    total_cost, unknown_calls = _cost_summary(model_calls)
    total_latencies = [_int(row.get("latency_ms")) for row in model_calls if row.get("latency_ms") is not None]
    lines.append(
        f"Total model calls: {len(model_calls)}; input tokens: {sum(_int(row.get('input_tokens')) for row in model_calls)}; "
        f"output tokens: {sum(_int(row.get('output_tokens')) for row in model_calls)}; known cost USD: {total_cost:.6f}; "
        f"unknown cost calls: {unknown_calls}; avg latency ms: {_avg(total_latencies):.1f}."
    )
    lines.append("")
    groups = [
        ("By model", "Model", "model"),
        ("By stage", "Stage", "stage"),
        ("By product", "Product", "product_id"),
        ("By provider", "Provider", "provider"),
    ]
    for title, column, dimension in groups:
        lines.extend(
            [
                f"### {title}",
                "",
                f"| {column} | Calls | Input tokens | Output tokens | Known cost USD | Unknown cost calls | Avg latency ms |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        stats = _model_stats(model_calls, dimension)
        for key in sorted(stats):
            entry = stats[key]
            lines.append(
                "| "
                + " | ".join(
                    [
                        _md_cell(key),
                        str(entry["count"]),
                        str(entry["input_tokens"]),
                        str(entry["output_tokens"]),
                        f"{entry['cost']:.6f}",
                        str(entry["unknown_cost_calls"]),
                        f"{_avg(entry['latencies']):.1f}",
                    ]
                )
                + " |"
            )
        if not stats:
            lines.append("| No model calls recorded | 0 | 0 | 0 | 0.000000 | 0 | 0.0 |")
        lines.append(
            "| "
            + " | ".join(
                [
                    "**Totals**",
                    str(len(model_calls)),
                    str(sum(_int(row.get("input_tokens")) for row in model_calls)),
                    str(sum(_int(row.get("output_tokens")) for row in model_calls)),
                    f"{total_cost:.6f}",
                    str(unknown_calls),
                    f"{_avg(total_latencies):.1f}",
                ]
            )
            + " |"
        )
        lines.append("")
    stage_cost, stage_unknown = _cost_summary(stage_rows)
    lines.append(
        f"Source note: `model_calls` known cost total is {total_cost:.6f} USD across {len(model_calls)} calls "
        f"({unknown_calls} unknown cost calls excluded); `stage_runs` known cost total is {stage_cost:.6f} USD across {len(stage_rows)} stage rows "
        f"({stage_unknown} unknown cost rows excluded). Both totals are computed directly from their own tables and are not forced to match."
    )
    return lines


def _render_routing_section(routing: dict[str, Any]) -> list[str]:
    if not routing["present"]:
        return ["No routing changes recorded."]
    lines = ["Source: `routing_changes.json` in the workspace.", ""]
    if not routing["valid"]:
        lines.append("No routing changes recorded; the routing_changes.json file could not be parsed.")
        return lines
    entries = routing["entries"]
    if not entries:
        lines.append("No routing changes recorded.")
        return lines
    lines.extend(
        [
            f"Routing changes recorded: {len(entries)}.",
            "",
            "| At | From model | To model | Reason | Effect | Evidence |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for entry in entries:
        lines.append(
            "| "
            + " | ".join(
                [
                    _md_cell(entry.get("at")),
                    _md_cell(entry.get("from_model")),
                    _md_cell(entry.get("to_model")),
                    _md_cell(entry.get("reason")),
                    _md_cell(entry.get("effect")),
                    _md_cell(entry.get("evidence")),
                ]
            )
            + " |"
        )
    return lines


def _render_releases_md(
    releases: list[dict[str, Any]],
    orders_by_id: dict[Any, dict[str, Any]],
    molds_by_key: dict[tuple[Any, Any], dict[str, Any]],
) -> str:
    lines = [
        "# Releases",
        "",
        "Source: `harness.db` tables `releases`, `orders`, `products` and `molds`. Commit SHAs are shown in full as recorded; the exporter does not verify them against remote product repositories.",
        "",
    ]
    if not releases:
        lines.append("No releases recorded in harness.db.")
        lines.append("")
        return "\n".join(lines)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for release in sorted(releases, key=lambda row: (_label(row.get("product_id")), _int(row.get("id")))):
        grouped[_label(release.get("product_id"))].append(release)
    for product_id in sorted(grouped):
        lines.append(f"## {product_id}")
        lines.append("")
        lines.append(
            "| Product | Version | Commit SHA | Repo URL | Status | Created at | Switched live at | Run ID | Order ID | Order kind | Mold | Notes |"
        )
        lines.append(
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"
        )
        for release in grouped[product_id]:
            order = orders_by_id.get(release.get("order_id"), {})
            mold = molds_by_key.get((release.get("product_id"), release.get("version")))
            if mold is None:
                mold_label = "missing"
            else:
                content = mold.get("content")
                mold_label = "placeholder" if isinstance(content, dict) and content.get("placeholder") is True else "discovery"
            lines.append(
                "| "
                + " | ".join(
                    [
                        _md_cell(release.get("product_id")),
                        _md_cell(release.get("version")),
                        _md_cell(release.get("commit_sha")),
                        _md_cell(release.get("repo_url")),
                        _md_cell(release.get("status")),
                        _md_cell(release.get("created_at")),
                        _md_cell(release.get("switched_live_at")),
                        _md_cell(release.get("run_id")),
                        _md_cell(release.get("order_id")),
                        _md_cell(order.get("kind")),
                        _md_cell(mold_label),
                        _md_cell(release.get("notes")),
                    ]
                )
                + " |"
            )
        lines.append("")
    return "\n".join(lines)


def _render_results_md(
    accounting: dict[str, Any],
    stage_rows: list[dict[str, Any]],
    releases: list[dict[str, Any]],
    deliveries: list[dict[str, Any]],
    model_calls: list[dict[str, Any]],
    routing: dict[str, Any],
) -> str:
    lines = [
        "# Results",
        "",
        "Generated from `harness.db` and workspace evidence by `scripts/export_artifacts.py`. Every figure below is computed from recorded rows; no values are estimated or synthesized. The machine-readable projection is `accounting.json`; definitions and formulas are included there. Known costs exclude unknown-priced rows (NULL cost_usd or pricing_status='unknown'), which are counted separately and never treated as zero.",
        "",
        "## Cost and time per stage",
        "",
    ]
    lines.extend(_render_stage_table(stage_rows))
    lines.extend(["", "## Cost and time per accepted change", ""])
    lines.extend(_render_change_table(accounting.get("changes") or {}))
    lines.extend(["", "## Time per delivery", ""])
    lines.extend(_render_delivery_tables(deliveries))
    lines.extend(["", "## Live cost and time per unique served delivery", ""])
    lines.extend(_render_live_table(accounting.get("live") or {}))
    lines.extend(["", "## Model calls and cost", ""])
    lines.extend(_render_model_section(model_calls, stage_rows))
    lines.extend(["", "## Routing changes", ""])
    lines.extend(_render_routing_section(routing))
    lines.append("")
    return "\n".join(lines)


def _append_gap(gaps: list[str], seen: set[str], text: str) -> None:
    cleaned = " ".join(str(text).split())
    if not cleaned or cleaned in seen:
        return
    seen.add(cleaned)
    gaps.append(cleaned)


def _build_gaps(
    *,
    db_path: Path,
    db_notes: list[str],
    filtered: dict[str, list[dict[str, Any]]],
    known_gaps: list[str] | None,
    products: list[str] | None,
    runs: list[str] | None,
    fallback_records: int,
    raw_records: int,
    mold_missing_refs: list[str],
    mold_placeholder: list[str],
    release_mold_missing: list[str],
    release_notes_placeholder: list[str],
    release_commit_missing: list[str],
    release_commit_unmatched: list[str],
    contract_passing: list[str],
    contract_failing: list[str],
    planted_reports: list[str],
    routing: dict[str, Any],
) -> list[str]:
    gaps: list[str] = []
    seen: set[str] = set()
    for item in known_gaps or []:
        _append_gap(gaps, seen, item)
    for note in db_notes:
        _append_gap(gaps, seen, note)
    if products or runs:
        filter_parts = []
        if products:
            filter_parts.append("products=" + ", ".join(products))
        if runs:
            filter_parts.append("runs=" + ", ".join(runs))
        _append_gap(gaps, seen, "Export is filtered (" + "; ".join(filter_parts) + "); artifacts cover only the selected subset.")
    stage_rows = filtered["stage_runs"]
    deliveries = filtered["deliveries"]
    releases = filtered["releases"]
    molds = filtered["molds"]
    model_calls = filtered["model_calls"]
    checks = filtered["checks"]
    conversations = filtered["conversations"]
    orders = filtered["orders"]
    if not stage_rows:
        _append_gap(gaps, seen, "No stage_runs rows were recorded in harness.db.")
    if not orders:
        _append_gap(gaps, seen, "No orders rows were recorded in harness.db.")
    if not releases:
        _append_gap(gaps, seen, "No releases rows were recorded in harness.db.")
    if not deliveries:
        _append_gap(gaps, seen, "No deliveries rows were recorded in harness.db.")
    if not model_calls:
        _append_gap(gaps, seen, "No model_calls rows were recorded in harness.db; model costs and token totals are zero.")
    else:
        unknown_cost_rows = [row for row in model_calls if not _cost_is_known(row)]
        known_zero_cost_rows = [
            row
            for row in model_calls
            if _cost_is_known(row) and _decimal(row.get("cost_usd")) == 0
        ]
        if unknown_cost_rows and len(unknown_cost_rows) == len(model_calls):
            _append_gap(
                gaps,
                seen,
                f"No model_calls rows have known pricing ({len(unknown_cost_rows)} rows are unknown via NULL cost_usd or pricing_status='unknown'); model cost is unknown, not zero, and known cost totals exclude them.",
            )
        elif unknown_cost_rows:
            _append_gap(
                gaps,
                seen,
                f"{len(unknown_cost_rows)} model_calls rows have unknown pricing (NULL cost_usd or pricing_status='unknown'); known model costs exclude those rows and understate total cost. {len(known_zero_cost_rows)} rows have known zero cost.",
            )
    unknown_stage_rows = [row for row in stage_rows if not _cost_is_known(row)]
    if unknown_stage_rows:
        _append_gap(
            gaps,
            seen,
            f"{len(unknown_stage_rows)} stage_runs rows have unknown cost (NULL cost_usd or pricing_status='unknown'); stage known cost totals exclude them.",
        )
    if not molds:
        _append_gap(gaps, seen, "No molds rows were recorded in harness.db.")
    if not conversations and raw_records == 0:
        _append_gap(gaps, seen, "No conversation logs were recorded in conversations or harness.db conversations.")
    if fallback_records > 0:
        _append_gap(
            gaps,
            seen,
            f"{fallback_records} conversation rows had no matching raw JSONL record and were reconstructed from harness.db.",
        )
    for item in mold_placeholder:
        _append_gap(gaps, seen, f"Mold {item} is a legacy placeholder mold.")
    for item in mold_missing_refs:
        _append_gap(gaps, seen, f"Mold {item} cites conversation ids missing from exported logs.")
    for item in release_mold_missing:
        _append_gap(gaps, seen, f"Release {item} has no mold row in harness.db.")
    for item in release_notes_placeholder:
        _append_gap(gaps, seen, f"Release {item} notes mention a placeholder.")
    for item in release_commit_missing:
        _append_gap(gaps, seen, f"Release {item} has no commit_sha recorded.")
    for item in release_commit_unmatched:
        _append_gap(gaps, seen, f"Release {item} commit SHA does not appear in stage_runs.commit_sha.")
    if releases:
        _append_gap(
            gaps,
            seen,
            "Release commit SHAs are recorded in RELEASES.md but were not verified against remote product repositories by this exporter.",
        )
    incomplete_deliveries = sum(
        1
        for row in deliveries
        if row.get("status") in (None, "") or row.get("completed_at") in (None, "")
    )
    if incomplete_deliveries:
        _append_gap(
            gaps,
            seen,
            f"{incomplete_deliveries} delivery rows are incomplete (missing status or completed_at).",
        )
    if not checks:
        _append_gap(gaps, seen, "No checks rows were recorded in harness.db.")
    if not planted_reports:
        _append_gap(gaps, seen, "No planted-bug report matching reports/planted-bugs*.json was found.")
    if contract_failing:
        _append_gap(
            gaps,
            seen,
            "Contract check report(s) do not record ok=true: " + ", ".join(contract_failing) + ".",
        )
    if not contract_passing:
        _append_gap(
            gaps,
            seen,
            "No passing front-door contract check report (reports/contract-check-vps-*.json) was found.",
        )
    if not routing["present"]:
        _append_gap(gaps, seen, "No routing_changes.json file was found; no routing changes are recorded.")
    elif not routing["valid"]:
        _append_gap(
            gaps,
            seen,
            "routing_changes.json could not be parsed as a list of routing change objects.",
        )
    elif not routing["entries"]:
        _append_gap(gaps, seen, "routing_changes.json contains no routing changes.")
    else:
        for index, entry in enumerate(routing["entries"]):
            label = entry.get("at") or f"#{index + 1}"
            if not str(entry.get("reason") or "").strip():
                _append_gap(gaps, seen, f"Routing change {label} has no reason recorded.")
            if not str(entry.get("effect") or "").strip():
                _append_gap(gaps, seen, f"Routing change {label} has no effect recorded.")
    behavioral_rows = [
        row
        for row in checks
        if str(row.get("check_name") or "") == "behavioral_checks"
        or str(row.get("check_name") or "").startswith("behavioral_rule_")
        or str(row.get("check_name") or "") == "behavioral_decision_contract"
    ]
    uncovered_labels: list[str] = []
    seen_uncovered: set[str] = set()
    for row in checks:
        details = _load_json(row.get("details_json"), {})
        if not isinstance(details, dict):
            continue
        raw_uncovered = details.get("uncovered_rules")
        if isinstance(raw_uncovered, list):
            for item in raw_uncovered:
                if not isinstance(item, dict) or not item.get("rule_id"):
                    continue
                label = (
                    f"{row.get('product_id')} {row.get('version')} {item.get('rule_id')} "
                    f"({item.get('reason') or 'uncovered'})"
                )
                if label not in seen_uncovered:
                    seen_uncovered.add(label)
                    uncovered_labels.append(label)
        elif details.get("covered") is False and row.get("rule_id"):
            label = (
                f"{row.get('product_id')} {row.get('version')} {row.get('rule_id')} "
                f"({details.get('uncovered_reason') or 'uncovered'})"
            )
            if label not in seen_uncovered:
                seen_uncovered.add(label)
                uncovered_labels.append(label)
    if checks:
        _append_gap(
            gaps,
            seen,
            "Deterministic checks in checks/checks.jsonl cover mold/examiner contracts, forge-product-v1 artifacts, decision behavior probes and isolated practice replay; they do not prove live-world outcome equivalence or runtime policy/retry behavior beyond the recorded rows.",
        )
        if not behavioral_rows:
            _append_gap(
                gaps,
                seen,
                "No behavioral_checks rows were recorded in harness.db; deterministic behavioral rule coverage is not available for these releases.",
            )
    if uncovered_labels:
        _append_gap(
            gaps,
            seen,
            "Behavioral checks do not cover rule(s): "
            + "; ".join(uncovered_labels[:50])
            + (f" (and {len(uncovered_labels) - 50} more)" if len(uncovered_labels) > 50 else "")
            + ". These rules are not verified by the deterministic gate.",
        )
    return gaps


def _backing_exists(paths: list[str], out_dir: Path, workdir: Path) -> bool:
    roots = [out_dir, workdir]
    for path_text in paths:
        candidate = Path(path_text)
        if candidate.is_absolute():
            if not candidate.exists():
                return False
            continue
        if not any((root / path_text).exists() for root in roots):
            return False
    return True


def _render_claims_md(
    *,
    out_dir: Path,
    workdir: Path,
    filtered: dict[str, list[dict[str, Any]]],
    summary_counts: dict[str, Any],
    conversation_files: list[str],
    fallback_files: list[str],
    raw_copied_files: list[str],
    delivery_files: list[str],
    checks_rows: list[dict[str, Any]],
    molds_payload: list[dict[str, Any]],
    mold_missing_refs: list[str],
    mold_without_refs: list[str],
    mold_placeholder: list[str],
    contract_passing: list[str],
    contract_failing: list[str],
    planted_reports: list[str],
    routing: dict[str, Any],
    gaps: list[str],
    model_calls_exported: bool,
) -> str:
    claims: list[tuple[str, list[str]]] = []

    stage_count = len(filtered["stage_runs"])
    if stage_count > 0:
        claims.append(
            (
                f"All {stage_count} stage_runs rows in harness.db are exported to the canonical stage ledger with timestamps, run, product, order, stage, tokens, cost, duration, outcome, commit and details.",
                ["ledger/stage_runs.jsonl"],
            )
        )

    if filtered["orders"] or filtered["releases"] or filtered["products"]:
        claims.append(
            (
                f"All {len(filtered['orders'])} order rows, {len(filtered['releases'])} release rows and {len(filtered['products'])} product rows are exported as sanitized canonical rows in ledger/orders.jsonl, ledger/releases.jsonl and ledger/products.jsonl so change acceptance and live accounting can be recomputed from exported rows.",
                ["ledger/orders.jsonl", "ledger/releases.jsonl", "ledger/products.jsonl"],
            )
        )

    release_rows = sorted(filtered["releases"], key=lambda row: (_label(row.get("product_id")), _int(row.get("id"))))
    if release_rows:
        claims.append(
            (
                f"All {len(release_rows)} releases in harness.db are listed in RELEASES.md grouped by product with version, full commit SHA, repository URL, status, timestamps, run id, order id and order kind.",
                ["RELEASES.md", "ledger/releases.jsonl", "ledger/stage_runs.jsonl"],
            )
        )
        stage_commits = {row.get("commit_sha") for row in filtered["stage_runs"] if row.get("commit_sha")}
        if all(row.get("commit_sha") and row.get("commit_sha") in stage_commits for row in release_rows):
            claims.append(
                (
                    "Every release commit SHA in RELEASES.md also appears in stage_runs.commit_sha in ledger/stage_runs.jsonl.",
                    ["RELEASES.md", "ledger/stage_runs.jsonl"],
                )
            )

    delivery_count = len(filtered["deliveries"])
    if delivery_count > 0:
        claims.append(
            (
                f"All {delivery_count} deliveries in harness.db are exported with request id, product, run, order, kind, virtual time, status, served-by version, summary, response, received and completed times, and duration.",
                delivery_files if delivery_files else ["deliveries/all_deliveries.jsonl"],
            )
        )

    if molds_payload:
        claims.append(
            (
                f"All {len(molds_payload)} molds in harness.db are exported in molds/molds.json with recorded content and conversation_refs.",
                ["molds/molds.json"],
            )
        )
        if conversation_files and not mold_missing_refs and not mold_without_refs and not mold_placeholder:
            claims.append(
                (
                    "Every mold conversation_ref resolves to an exported conversation log or a conversation row in harness.db.",
                    ["molds/molds.json"] + conversation_files,
                )
            )

    if raw_copied_files:
        claims.append(
            (
                f"{len(raw_copied_files)} raw conversation JSONL files ({summary_counts.get('conversations_copied_records', 0)} records) are copied preserving run and order paths.",
                raw_copied_files,
            )
        )
    if fallback_files:
        claims.append(
            (
                f"{summary_counts.get('conversations_fallback_records', 0)} conversation rows without raw JSONL records were reconstructed from harness.db conversations into per-run fallback files.",
                fallback_files,
            )
        )

    if checks_rows:
        rule_ids = sorted({str(row.get("rule_id")) for row in checks_rows if row.get("rule_id") is not None})
        claims.append(
            (
                f"All {len(checks_rows)} release-gate check rows in harness.db are exported to checks/checks.jsonl with product, version, run, order, rule id, check name, outcome and details.",
                ["checks/checks.jsonl"],
            )
        )
        if rule_ids:
            claims.append(
                (
                    f"checks/checks.jsonl records checks for {len(rule_ids)} distinct rule id(s).",
                    ["checks/checks.jsonl"],
                )
            )
        behavior_covered: set[str] = set()
        behavior_uncovered: set[str] = set()
        has_behavior = False
        for row in checks_rows:
            name = str(row.get("check_name") or "")
            if name == "behavioral_checks" or name.startswith("behavioral_rule_") or name == "behavioral_decision_contract":
                has_behavior = True
            details = row.get("details")
            if not isinstance(details, dict):
                details = _load_json(row.get("details_json"), {})
            if not isinstance(details, dict):
                continue
            for rid in details.get("covered_rule_ids") or []:
                if rid is not None:
                    behavior_covered.add(str(rid))
            for item in details.get("uncovered_rules") or []:
                if isinstance(item, dict) and item.get("rule_id"):
                    behavior_uncovered.add(str(item.get("rule_id")))
            if details.get("covered") is False and row.get("rule_id"):
                behavior_uncovered.add(str(row.get("rule_id")))
        if has_behavior:
            claims.append(
                (
                    f"Deterministic checks cover {len(behavior_covered)} rule id(s) with behavioral probes and disclose {len(behavior_uncovered)} uncovered rule id(s) in Known gaps; deterministic checks do not prove live-world outcome equivalence or runtime retry/policy behavior.",
                    ["checks/checks.jsonl"],
                )
            )

    if planted_reports:
        claims.append(
            (
                "Planted-bug/examiner check results are recorded in the workspace report file(s) listed.",
                planted_reports,
            )
        )
    if contract_passing:
        claims.append(
            (
                "A front-door contract check report records ok=true.",
                contract_passing,
            )
        )

    if model_calls_exported:
        unknown_call_count = sum(1 for row in filtered["model_calls"] if not _cost_is_known(row))
        if unknown_call_count:
            model_claim = (
                f"Model call tokens and known cost totals in RESULTS.md are summed from all {len(filtered['model_calls'])} model_calls rows, exported to ledger/model_calls.jsonl; {unknown_call_count} unknown-priced rows are counted separately and excluded from known cost totals, which understate total cost."
            )
        else:
            model_claim = (
                f"Model call tokens and known cost totals in RESULTS.md are summed from all {len(filtered['model_calls'])} model_calls rows, exported to ledger/model_calls.jsonl; every row has known pricing."
            )
        claims.append((model_claim, ["RESULTS.md", "ledger/model_calls.jsonl", "accounting.json"]))

    if routing["present"] and routing["valid"] and routing["entries"]:
        complete = all(
            str(entry.get("reason") or "").strip() and str(entry.get("effect") or "").strip()
            for entry in routing["entries"]
        )
        if complete:
            claims.append(
                (
                    f"{len(routing['entries'])} routing change(s) are listed in RESULTS.md with reason, effect and evidence as recorded in routing_changes.json.",
                    ["RESULTS.md"],
                )
            )

    accepted_claims: list[tuple[str, list[str]]] = []
    missing_backing: list[str] = []
    for statement, paths in claims:
        if _backing_exists(paths, out_dir, workdir):
            accepted_claims.append((statement, paths))
        else:
            missing_backing.append(statement)
    for statement in missing_backing:
        gap = f"Claim omitted because a cited backing file was missing: {statement}"
        if gap not in gaps:
            gaps.append(gap)

    lines = [
        "# Claims",
        "",
        "Source: generated from harness.db, exported evidence files, and workspace reports present at export time. Each claim below cites files that exist in the export directory or workspace.",
        "",
    ]
    if filtered.get("_filters_note"):
        lines.append(str(filtered["_filters_note"]))
        lines.append("")
    if accepted_claims:
        lines.append("| Claim | Backing files |")
        lines.append("| --- | --- |")
        for statement, paths in accepted_claims:
            backing = ", ".join(f"`{path}`" for path in paths)
            lines.append(f"| {_md_cell(statement)} | {backing} |")
    else:
        lines.append("No claims are made because no backing evidence was found.")
    lines.extend(["", "## Known gaps", ""])
    if gaps:
        for gap in gaps:
            lines.append(f"- {gap}")
        lines.append("")
        lines.append("Review before submission: confirm each known gap above against the submission before filing.")
    else:
        lines.append("- No gaps were detected automatically; manual review is still required.")
    lines.extend(
        [
            "",
            "## Note to a client",
            "",
            (
                "You can trust the exported ledger, delivery, conversation, release and result tables as a direct "
                "projection of the workspace harness.db and evidence files at export time: counts and totals are "
                "computed from those rows, no figure is estimated, and accounting.json defines every cost and time "
                "formula so a reviewer can recompute each figure from ledger/orders.jsonl, ledger/products.jsonl, "
                "ledger/releases.jsonl, ledger/stage_runs.jsonl, ledger/model_calls.jsonl and "
                "deliveries/all_deliveries.jsonl. A change counts as accepted only when exported rows show live "
                "evidence (switched_live_at, active/superseded release, active product pointer, or live order with "
                "matching release version); failed stage_runs and model_calls tied to the change order are included "
                "in change cost and time. Live model cost is summed once per run and divided by unique served request "
                "ids, separately from fully allocated run model cost. Unknown-priced rows (NULL cost_usd or "
                "pricing_status='unknown') are excluded from known cost sums and reported as unknown counts, never as "
                "zero. Deterministic checks cover mold/examiner contracts, forge-product-v1 artifacts, decision "
                "behavior probes and isolated practice replay; they do not prove live-world outcome equivalence or "
                "cover rules disclosed as uncovered. The artifacts show what the harness recorded, not that every "
                "source record is true or complete. You would still need to verify that each commit SHA in "
                "RELEASES.md exists in its product repository and was made by the harness, confirm that product "
                "repositories and issues were created by the harness rather than a person, inspect the front-door "
                "contract check and planted-bug reports, confirm the traffic channel handles repeated request_id "
                "values and version routing as the delivery records show, and review every known gap above. This "
                "exporter does not verify remote repositories, does not rerun checks, and does not inspect product "
                "code."
            ),
            "",
        ]
    )
    return "\n".join(lines)


async def export_artifacts(
    settings_or_workdir: Any,
    out_dir: Any,
    *,
    products: list[str] | None = None,
    runs: list[str] | None = None,
    known_gaps: list[str] | None = None,
) -> dict[str, Any]:
    workdir = _resolve_workdir(settings_or_workdir)
    out_path = Path(out_dir).expanduser().resolve()
    out_path.mkdir(parents=True, exist_ok=True)
    for subdir in ("ledger", "conversations", "deliveries", "checks", "molds"):
        (out_path / subdir).mkdir(parents=True, exist_ok=True)

    db_path = workdir / "harness.db"
    raw_data, db_notes, db_found = _read_db(db_path)
    filtered = _filter_rows(raw_data, products, runs)
    pset = set(products) if products else None
    rset = set(runs) if runs else None
    notes: list[str] = list(db_notes)
    if products or runs:
        notes.append(
            "Export filtered to "
            + "; ".join(
                part
                for part in [
                    f"products={sorted(products)}" if products else "",
                    f"runs={sorted(runs)}" if runs else "",
                ]
                if part
            )
        )

    orders_by_id = {row.get("order_id"): row for row in raw_data["orders"]}
    conversation_sources = _select_conversation_sources(workdir, pset, rset, orders_by_id)

    raw_copied_files: list[str] = []
    raw_ids: set[str] = set()
    copied_record_count = 0
    for source in conversation_sources:
        rel = source["rel"]
        records = source["records"]
        copied_record_count += len(records)
        for record in records:
            if "conversation_id" in record and record.get("conversation_id") is not None:
                raw_ids.add(str(record.get("conversation_id")))
        target = out_path / "conversations" / rel
        preserve = workdir.resolve() == out_path.resolve()
        _copy_file(source["path"], target, preserve)
        raw_copied_files.append(f"conversations/{rel.as_posix()}")

    raw_evidence = _copy_raw_evidence(workdir, out_path, pset, rset)

    db_conversations = sorted(filtered["conversations"], key=lambda row: _int(row.get("id")))
    uncovered_by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
    fallback_ids: set[str] = set()
    for row in db_conversations:
        row_id = str(row.get("id"))
        if row_id in raw_ids:
            continue
        fallback_ids.add(row_id)
        run_key = str(row.get("run_id") or "unassigned")
        uncovered_by_run[run_key].append(row)

    fallback_files: list[str] = []
    generated_fallback_paths: set[Path] = set()
    fallback_records = 0
    for run_key in sorted(uncovered_by_run):
        records = []
        for row in sorted(uncovered_by_run[run_key], key=lambda item: _int(item.get("id"))):
            records.append(
                {
                    "ts": row.get("created_at"),
                    "conversation_id": row.get("id"),
                    "run_id": row.get("run_id"),
                    "order_id": row.get("order_id"),
                    "person_id": row.get("person_id"),
                    "event": "conversation",
                    "question": row.get("question"),
                    "answer": row.get("answer"),
                    "virtual_now": row.get("virtual_now"),
                    "created_at": row.get("created_at"),
                    "source": "conversations",
                }
            )
        target = out_path / "conversations" / run_key / "db_conversations.jsonl"
        _write_jsonl(target, records)
        generated_fallback_paths.add(target)
        fallback_files.append(f"conversations/{run_key}/db_conversations.jsonl")
        fallback_records += len(records)

    relevant_run_keys = {str(row.get("run_id") or "unassigned") for row in db_conversations}
    for source in conversation_sources:
        parts = source["rel"].parts
        if len(parts) > 1:
            relevant_run_keys.add(parts[0])
    for run_key in sorted(relevant_run_keys):
        stale = out_path / "conversations" / run_key / "db_conversations.jsonl"
        if stale not in generated_fallback_paths and stale.exists():
            try:
                stale.unlink()
            except OSError:
                pass

    conversation_file_rels = sorted(
        {
            *raw_copied_files,
            *fallback_files,
        }
    )

    stage_rows = _sorted_stage_rows(filtered["stage_runs"])
    stage_records = [_stage_record(row) for row in stage_rows]
    _write_jsonl(out_path / "ledger" / "stage_runs.jsonl", stage_records)
    by_run_stages: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row, record in zip(stage_rows, stage_records):
        run_key = str(row.get("run_id") or "unassigned")
        by_run_stages[run_key].append(record)
    for run_key in sorted(by_run_stages):
        _write_jsonl(out_path / "ledger" / run_key / "stages.jsonl", by_run_stages[run_key])

    model_calls = sorted(filtered["model_calls"], key=lambda row: _int(row.get("id")))
    model_call_records = [_model_call_record(row) for row in model_calls]
    _write_jsonl(out_path / "ledger" / "model_calls.jsonl", model_call_records)
    by_run_models: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row, record in zip(model_calls, model_call_records):
        run_key = str(row.get("run_id") or "unassigned")
        by_run_models[run_key].append(record)
    for run_key in sorted(by_run_models):
        _write_jsonl(out_path / "ledger" / run_key / "model_calls.jsonl", by_run_models[run_key])

    delivery_rows = _sorted_deliveries(filtered["deliveries"])
    delivery_records = [_delivery_record(row) for row in delivery_rows]
    _write_jsonl(out_path / "deliveries" / "all_deliveries.jsonl", delivery_records)
    by_run_deliveries: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row, record in zip(delivery_rows, delivery_records):
        run_key = str(row.get("run_id") or "unassigned")
        by_run_deliveries[run_key].append(record)
    delivery_files = ["deliveries/all_deliveries.jsonl"]
    for run_key in sorted(by_run_deliveries):
        _write_jsonl(out_path / "deliveries" / run_key / "deliveries.jsonl", by_run_deliveries[run_key])
        delivery_files.append(f"deliveries/{run_key}/deliveries.jsonl")

    check_rows = sorted(filtered["checks"], key=lambda row: _int(row.get("id")))
    check_records = [_check_record(row) for row in check_rows]
    _write_jsonl(out_path / "checks" / "checks.jsonl", check_records)

    product_rows = sorted(
        filtered["products"], key=lambda row: str(row.get("product_id") or "")
    )
    _write_jsonl(out_path / "ledger" / "products.jsonl", [_product_record(row) for row in product_rows])
    order_rows = sorted(
        filtered["orders"],
        key=lambda row: (str(row.get("created_at") or ""), str(row.get("order_id") or "")),
    )
    _write_jsonl(out_path / "ledger" / "orders.jsonl", [_order_record(row) for row in order_rows])
    release_export_rows = sorted(filtered["releases"], key=lambda row: _int(row.get("id")))
    _write_jsonl(
        out_path / "ledger" / "releases.jsonl",
        [_release_record(row) for row in release_export_rows],
    )

    mold_rows = sorted(filtered["molds"], key=lambda row: _int(row.get("id")))
    molds_payload = [_mold_record(row) for row in mold_rows]
    _write_text(
        out_path / "molds" / "molds.json",
        json.dumps(molds_payload, ensure_ascii=False, indent=2, default=str) + "\n",
    )

    exported_conversation_ids = set(raw_ids)
    for row in db_conversations:
        if row.get("id") is not None:
            exported_conversation_ids.add(str(row.get("id")))
    mold_missing_refs: list[str] = []
    mold_without_refs: list[str] = []
    mold_placeholder: list[str] = []
    for mold in molds_payload:
        mold_key = f"{mold.get('product_id')} {mold.get('version')}"
        refs = mold.get("conversation_refs") or []
        if not refs:
            mold_without_refs.append(mold_key)
        missing_refs = [str(ref) for ref in refs if str(ref) not in exported_conversation_ids]
        if missing_refs:
            mold_missing_refs.append(f"{mold_key} (missing refs: {', '.join(missing_refs)})")
        content = mold.get("content")
        if isinstance(content, dict) and content.get("placeholder") is True:
            mold_placeholder.append(mold_key)

    molds_by_key = {
        (row.get("product_id"), row.get("version")): row
        for row in molds_payload
    }
    releases_sorted = sorted(
        filtered["releases"],
        key=lambda row: (_label(row.get("product_id")), _int(row.get("id"))),
    )
    release_mold_missing: list[str] = []
    release_notes_placeholder: list[str] = []
    release_commit_missing: list[str] = []
    release_commit_unmatched: list[str] = []
    stage_commit_set = {row.get("commit_sha") for row in stage_rows if row.get("commit_sha")}
    for release in releases_sorted:
        key = f"{release.get('product_id')} {release.get('version')}"
        if (release.get("product_id"), release.get("version")) not in molds_by_key:
            release_mold_missing.append(key)
        notes_text = str(release.get("notes") or "").lower()
        if "placeholder" in notes_text:
            release_notes_placeholder.append(key)
        commit = release.get("commit_sha")
        if not commit:
            release_commit_missing.append(key)
        elif commit not in stage_commit_set:
            release_commit_unmatched.append(f"{key} ({commit})")

    routing = _load_routing_changes([workdir, out_path])
    report_roots = [out_path, workdir]
    contract_reports = _discover_reports(report_roots, ["contract-check-vps-*.json"])
    contract_passing, contract_failing = _contract_report_status(contract_reports)
    planted_report_pairs = _discover_reports(
        report_roots,
        ["planted-bugs*.json", "mutation-results*.json", "mutation*.json"],
    )
    planted_reports = [display for display, _ in planted_report_pairs]

    releases_md = _render_releases_md(releases_sorted, orders_by_id, molds_by_key)
    _write_text(out_path / "RELEASES.md", releases_md)

    accounting = _compute_accounting(
        stage_rows=stage_rows,
        orders=filtered["orders"],
        products=filtered["products"],
        releases=releases_sorted,
        deliveries=delivery_rows,
        model_calls=model_calls,
    )
    _write_text(
        out_path / "accounting.json",
        json.dumps(accounting, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
    )
    results_md = _render_results_md(
        accounting,
        stage_rows,
        releases_sorted,
        delivery_rows,
        model_calls,
        routing,
    )
    _write_text(out_path / "RESULTS.md", results_md)

    gaps = _build_gaps(
        db_path=db_path,
        db_notes=db_notes,
        filtered=filtered,
        known_gaps=known_gaps,
        products=products,
        runs=runs,
        fallback_records=fallback_records,
        raw_records=copied_record_count,
        mold_missing_refs=mold_missing_refs,
        mold_placeholder=mold_placeholder,
        release_mold_missing=release_mold_missing,
        release_notes_placeholder=release_notes_placeholder,
        release_commit_missing=release_commit_missing,
        release_commit_unmatched=release_commit_unmatched,
        contract_passing=contract_passing,
        contract_failing=contract_failing,
        planted_reports=planted_reports,
        routing=routing,
    )

    summary_counts: dict[str, Any] = {
        "runs": len(filtered["runs"]),
        "products": len(filtered["products"]),
        "orders": len(filtered["orders"]),
        "stage_runs": len(stage_rows),
        "model_calls": len(model_calls),
        "deliveries": len(delivery_rows),
        "releases": len(releases_sorted),
        "molds": len(molds_payload),
        "conversations_db": len(db_conversations),
        "conversations_copied_files": len(raw_copied_files),
        "conversations_copied_records": copied_record_count,
        "conversations_fallback_records": fallback_records,
        "conversation_files": len(conversation_file_rels),
        "checks": len(check_records),
    }

    filtered_for_claims = dict(filtered)
    if products or runs:
        filter_bits = []
        if products:
            filter_bits.append("products=" + ", ".join(sorted(products)))
        if runs:
            filter_bits.append("runs=" + ", ".join(sorted(runs)))
        filtered_for_claims["_filters_note"] = "Export filters: " + "; ".join(filter_bits) + "."
    claims_md = _render_claims_md(
        out_dir=out_path,
        workdir=workdir,
        filtered=filtered_for_claims,
        summary_counts=summary_counts,
        conversation_files=conversation_file_rels,
        fallback_files=fallback_files,
        raw_copied_files=raw_copied_files,
        delivery_files=delivery_files,
        checks_rows=check_records,
        molds_payload=molds_payload,
        mold_missing_refs=mold_missing_refs,
        mold_without_refs=mold_without_refs,
        mold_placeholder=mold_placeholder,
        contract_passing=contract_passing,
        contract_failing=contract_failing,
        planted_reports=planted_reports,
        routing=routing,
        gaps=gaps,
        model_calls_exported=bool(model_calls),
    )
    _write_text(out_path / "CLAIMS.md", claims_md)

    generated_files = [
        "RELEASES.md",
        "RESULTS.md",
        "CLAIMS.md",
        "accounting.json",
        "ledger/stage_runs.jsonl",
        "ledger/model_calls.jsonl",
        "ledger/orders.jsonl",
        "ledger/releases.jsonl",
        "ledger/products.jsonl",
        "deliveries/all_deliveries.jsonl",
        "checks/checks.jsonl",
        "molds/molds.json",
    ]
    for run_key in sorted(by_run_stages):
        generated_files.append(f"ledger/{run_key}/stages.jsonl")
    for run_key in sorted(by_run_models):
        generated_files.append(f"ledger/{run_key}/model_calls.jsonl")
    for run_key in sorted(by_run_deliveries):
        generated_files.append(f"deliveries/{run_key}/deliveries.jsonl")
    generated_files.extend(conversation_file_rels)
    for kind in ("ledger", "deliveries"):
        for rel in raw_evidence[kind]:
            generated_files.append(f"{kind}/raw/{rel}")
    generated_files = sorted(set(generated_files))

    return {
        "out_dir": str(out_path),
        "workdir": str(workdir),
        "db_found": db_found,
        "filters": {
            "products": list(products) if products else [],
            "runs": list(runs) if runs else [],
        },
        "counts": summary_counts,
        "files": generated_files,
        "raw_copied": raw_evidence,
        "known_gaps": gaps,
        "notes": notes,
        "accounting": accounting,
    }
