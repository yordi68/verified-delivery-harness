from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any


TABLES = [
    "runs",
    "products",
    "orders",
    "molds",
    "conversations",
    "stage_runs",
    "issues",
    "releases",
    "deliveries",
    "effects",
    "approvals",
    "events",
    "checks",
    "model_calls",
    "webhook_replays",
    "model_budget_reservations",
]

INTEGER_ID_TABLES = {
    "molds",
    "conversations",
    "stage_runs",
    "issues",
    "releases",
    "checks",
    "model_calls",
}

NATURAL_KEYS = {
    "runs": ("run_id",),
    "products": ("run_id", "product_id"),
    "orders": ("run_id", "order_id"),
    "molds": ("product_id", "version", "content_json", "created_at"),
    "conversations": (
        "run_id",
        "order_id",
        "person_id",
        "question",
        "answer",
        "virtual_now",
        "created_at",
    ),
    "stage_runs": (
        "run_id",
        "product_id",
        "order_id",
        "stage",
        "model",
        "outcome",
        "commit_sha",
        "details_json",
        "created_at",
    ),
    "releases": ("run_id", "product_id", "version"),
    "deliveries": ("run_id", "product_id", "request_id"),
    "effects": ("run_id", "idempotency_key"),
    "approvals": ("run_id", "approval_id"),
    "events": ("event_id", "processed_at", "result_json"),
    "checks": (
        "run_id",
        "product_id",
        "version",
        "order_id",
        "rule_id",
        "check_name",
        "outcome",
        "details_json",
        "created_at",
    ),
    "model_calls": (
        "run_id",
        "product_id",
        "order_id",
        "stage",
        "request_id",
        "model",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "latency_ms",
        "outcome",
        "created_at",
    ),
    "webhook_replays": ("webhook_id", "seen_at"),
    "model_budget_reservations": ("run_id", "reservation_id"),
}

RELAXED_PRIMARY_KEY_TABLES = frozenset(
    {
        "products",
        "orders",
        "deliveries",
        "effects",
        "approvals",
        "events",
    }
)
RELAXED_UNIQUE_TABLES = frozenset({"molds", "releases"})

MERGE_ORDER = [
    "runs",
    "conversations",
    "stage_runs",
    "issues",
    "releases",
    "products",
    "orders",
    "molds",
    "deliveries",
    "effects",
    "approvals",
    "events",
    "checks",
    "model_calls",
    "webhook_replays",
    "model_budget_reservations",
]

EVIDENCE_DIRS = ("conversations", "ledger", "deliveries", "reports")


class CombineError(RuntimeError):
    pass


def _quote_ident(name: Any) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _key_description(table: str, key: Any) -> str:
    columns = NATURAL_KEYS.get(table)
    if columns is not None and isinstance(key, tuple) and len(columns) == len(key):
        parts = ", ".join(f"{column}={value!r}" for column, value in zip(columns, key))
        return f"{table} ({parts})"
    return f"{table} key={key!r}"


def _natural_key(table: str, row: dict[str, Any]) -> tuple[Any, ...]:
    if table == "issues":
        issue_ref = row.get("issue_ref")
        if issue_ref is not None and str(issue_ref) != "":
            return (
                "issue_ref",
                row.get("product_id"),
                issue_ref,
                row.get("title"),
                row.get("body"),
                row.get("status"),
            )
        return (
            "natural",
            row.get("product_id"),
            issue_ref,
            row.get("title"),
            row.get("body"),
            row.get("status"),
            row.get("created_at"),
        )
    return tuple(row.get(column) for column in NATURAL_KEYS[table])


def _relaxed_create_sql(table: str, create_sql: str) -> str:
    sql = str(create_sql or "")
    if table in RELAXED_PRIMARY_KEY_TABLES:
        sql = re.sub(r"\bPRIMARY\s+KEY\b", "", sql, flags=re.IGNORECASE)
    if table in RELAXED_UNIQUE_TABLES:
        sql = re.sub(r",\s*UNIQUE\s*\([^)]*\)", "", sql, flags=re.IGNORECASE)
    return sql


def _snapshot_source_db(source: Path, temp_root: Path, index: int) -> Path | None:
    source_db = source / "harness.db"
    if not source_db.exists():
        return None
    if not source_db.is_file():
        raise CombineError(f"source harness.db is not a regular file: {source_db}")
    snap_dir = temp_root / f"source-{index}"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_db = snap_dir / "harness.db"
    try:
        shutil.copy2(source_db, snap_db)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(source_db) + suffix)
            if sidecar.is_file():
                shutil.copy2(sidecar, Path(str(snap_db) + suffix))
    except OSError as exc:
        raise CombineError(f"failed to snapshot source database {source_db}: {exc}") from exc
    try:
        conn = sqlite3.connect(snap_db)
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise CombineError(f"source harness.db could not be opened: {source}: {exc}") from exc
    messages = [str(row[0]) for row in rows]
    if messages != ["ok"]:
        raise CombineError(
            f"source harness.db failed integrity_check: {source}: {'; '.join(messages)}"
        )
    return snap_db


def _read_source_meta(snap_db: Path, source: Path) -> dict[str, Any]:
    conn = sqlite3.connect(snap_db)
    conn.row_factory = sqlite3.Row
    tables: dict[str, Any] = {}
    try:
        existing_rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        existing = {str(row[0]) for row in existing_rows}
        for table in TABLES:
            if table not in existing:
                continue
            info_rows = conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
            columns = [
                {
                    "name": str(row["name"]),
                    "type": row["type"],
                    "notnull": row["notnull"],
                    "default": row["dflt_value"],
                    "pk": row["pk"],
                }
                for row in info_rows
            ]
            create_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            create_sql = str(create_row[0]) if create_row is not None and create_row[0] else ""
            index_rows = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL",
                (table,),
            ).fetchall()
            indexes = [str(row[0]) for row in index_rows if row[0]]
            if "id" in {column["name"] for column in columns}:
                try:
                    raw_rows = conn.execute(
                        f"SELECT * FROM {_quote_ident(table)} ORDER BY {_quote_ident('id')}"
                    ).fetchall()
                except sqlite3.Error:
                    raw_rows = conn.execute(
                        f"SELECT * FROM {_quote_ident(table)}"
                    ).fetchall()
            else:
                try:
                    raw_rows = conn.execute(
                        f"SELECT * FROM {_quote_ident(table)} ORDER BY rowid"
                    ).fetchall()
                except sqlite3.Error:
                    raw_rows = conn.execute(
                        f"SELECT * FROM {_quote_ident(table)}"
                    ).fetchall()
            rows = [dict(row) for row in raw_rows]
            tables[table] = {
                "columns": columns,
                "column_names": [column["name"] for column in columns],
                "create_sql": create_sql,
                "indexes": indexes,
                "rows": rows,
            }
    except sqlite3.Error as exc:
        raise CombineError(f"source harness.db could not be read: {source}: {exc}") from exc
    finally:
        conn.close()
    return {"source": str(source), "tables": tables, "has_db": True}


def _schema_score(meta: dict[str, Any]) -> tuple[int, int, int]:
    tables = meta.get("tables") or {}
    return (
        len(tables),
        sum(len(table.get("columns") or []) for table in tables.values()),
        sum(len(table.get("indexes") or []) for table in tables.values()),
    )


def _table_defaults(
    conn: sqlite3.Connection, table: str
) -> tuple[list[str], dict[str, Any]]:
    info_rows = conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
    columns: list[str] = []
    defaults: dict[str, Any] = {}
    for row in info_rows:
        name = str(row[1])
        columns.append(name)
        default_sql = row[4]
        if default_sql is not None:
            try:
                value = conn.execute(f"SELECT {default_sql}").fetchone()[0]
            except sqlite3.Error:
                value = None
            defaults[name] = value
    return columns, defaults


def _create_output_schema(
    conn: sqlite3.Connection, metas: list[dict[str, Any]]
) -> dict[str, Any]:
    db_metas = [meta for meta in metas if meta.get("has_db")]
    if not db_metas:
        return {}
    schema_meta = max(
        enumerate(db_metas),
        key=lambda item: (_schema_score(item[1]), item[0]),
    )[1]
    schema_tables = schema_meta.get("tables") or {}
    for table in TABLES:
        source_table = schema_tables.get(table)
        if source_table is None:
            for meta in db_metas:
                candidate = (meta.get("tables") or {}).get(table)
                if candidate is not None:
                    source_table = candidate
                    break
        if source_table is None:
            continue
        create_sql = source_table.get("create_sql") or ""
        if not create_sql:
            raise CombineError(f"source schema for table {table} has no CREATE statement")
        conn.execute(_relaxed_create_sql(table, create_sql))
    schema_columns: dict[str, set[str]] = {}
    source_column_defs: dict[str, dict[str, dict[str, Any]]] = {}
    for meta in db_metas:
        for table, table_meta in (meta.get("tables") or {}).items():
            schema_columns.setdefault(table, set())
            source_column_defs.setdefault(table, {})
            for column in table_meta.get("columns") or []:
                name = column["name"]
                schema_columns[table].add(name)
                if name not in source_column_defs[table]:
                    source_column_defs[table][name] = column
    for table in TABLES:
        if table not in schema_columns:
            continue
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone():
            continue
        existing = {
            str(row[1])
            for row in conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
        }
        for column_name in sorted(schema_columns[table]):
            if column_name in existing:
                continue
            definition = source_column_defs[table][column_name]
            column_type = definition.get("type") or ""
            statement = (
                f"ALTER TABLE {_quote_ident(table)} ADD COLUMN "
                f"{_quote_ident(column_name)} {column_type}"
            )
            default_sql = definition.get("default")
            if default_sql is not None:
                statement += f" DEFAULT {default_sql}"
            try:
                conn.execute(statement)
            except sqlite3.Error as exc:
                raise CombineError(
                    f"could not add column {table}.{column_name} from older or newer schema: {exc}"
                ) from exc
    seen_indexes: set[str] = set()
    for meta in db_metas:
        for table, table_meta in (meta.get("tables") or {}).items():
            for index_sql in table_meta.get("indexes") or []:
                if index_sql in seen_indexes:
                    continue
                if re.match(r"\s*CREATE\s+UNIQUE\s+INDEX", str(index_sql), re.IGNORECASE):
                    continue
                seen_indexes.add(index_sql)
                try:
                    conn.execute(index_sql)
                except sqlite3.OperationalError as exc:
                    if "already exists" not in str(exc).lower():
                        raise CombineError(
                            f"could not create index for table {table}: {exc}"
                        ) from exc
    conn.commit()
    return {}


def _insert_row(
    conn: sqlite3.Connection,
    table: str,
    incoming: dict[str, Any],
    target_columns: list[str],
) -> None:
    target_set = set(target_columns)
    columns = [column for column in target_columns if column in incoming and column in target_set]
    if not columns:
        raise CombineError(f"no columns available to insert row into table {table}")
    placeholders = ", ".join("?" for _ in columns)
    column_sql = ", ".join(_quote_ident(column) for column in columns)
    values = [incoming[column] for column in columns]
    conn.execute(
        f"INSERT INTO {_quote_ident(table)} ({column_sql}) VALUES ({placeholders})",
        values,
    )


def _update_row(
    conn: sqlite3.Connection,
    table: str,
    key_column: str,
    key_value: Any,
    updates: dict[str, Any],
) -> None:
    if not updates:
        return
    assignments = ", ".join(f"{_quote_ident(column)} = ?" for column in updates)
    values = list(updates.values())
    values.append(key_value)
    conn.execute(
        f"UPDATE {_quote_ident(table)} SET {assignments} WHERE {_quote_ident(key_column)} = ?",
        values,
    )


def _remap_mold_refs(content_json: Any, id_map: dict[Any, Any]) -> Any:
    if not id_map or not isinstance(content_json, str):
        return content_json
    try:
        content = json.loads(content_json)
    except (TypeError, ValueError):
        return content_json
    if not isinstance(content, dict):
        return content_json
    refs = content.get("conversation_refs")
    if not isinstance(refs, list):
        return content_json
    changed = False
    new_refs: list[Any] = []
    for ref in refs:
        mapped_ref = ref
        if isinstance(ref, int) and not isinstance(ref, bool):
            if ref in id_map:
                mapped_ref = id_map[ref]
        elif isinstance(ref, str) and ref.isdigit():
            numeric = int(ref)
            if numeric in id_map:
                mapped_ref = id_map[numeric]
        if mapped_ref != ref:
            changed = True
        new_refs.append(mapped_ref)
    if not changed:
        return content_json
    content["conversation_refs"] = new_refs
    return json.dumps(content, ensure_ascii=False)


def _build_database(metas: list[dict[str, Any]], out_db: Path) -> dict[str, Any]:
    db_metas = [meta for meta in metas if meta.get("has_db")]
    table_stats: dict[str, dict[str, int]] = {
        table: {
            "source_rows": 0,
            "rows": 0,
            "duplicates_dropped": 0,
            "remapped_ids": 0,
            "expected_unique_rows": 0,
        }
        for table in TABLES
    }
    if not db_metas:
        return {
            "present": False,
            "integrity_check": None,
            "counts_match": True,
            "counts": {table: 0 for table in TABLES},
            "tables": table_stats,
            "source_schema": None,
        }
    schema_meta = max(
        enumerate(db_metas),
        key=lambda item: (_schema_score(item[1]), item[0]),
    )[1]
    conn = sqlite3.connect(out_db)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        _create_output_schema(conn, db_metas)
        target_columns: dict[str, list[str]] = {}
        target_defaults: dict[str, dict[str, Any]] = {}
        for table in TABLES:
            columns, defaults = _table_defaults(conn, table)
            target_columns[table] = columns
            target_defaults[table] = defaults
        expected_keys: dict[str, set[Any]] = {table: set() for table in TABLES}
        max_original_ids: dict[str, int] = {table: 0 for table in INTEGER_ID_TABLES}
        for meta in db_metas:
            for table, table_meta in (meta.get("tables") or {}).items():
                rows = table_meta.get("rows") or []
                table_stats[table]["source_rows"] += len(rows)
                for row in rows:
                    expected_keys[table].add(_natural_key(table, row))
                    if table in INTEGER_ID_TABLES:
                        old_id = row.get("id")
                        if isinstance(old_id, int) and not isinstance(old_id, bool):
                            if old_id > max_original_ids[table]:
                                max_original_ids[table] = old_id
        for table in TABLES:
            table_stats[table]["expected_unique_rows"] = len(expected_keys[table])
        states: dict[str, dict[str, Any]] = {}
        for table in TABLES:
            states[table] = {
                "entries": {},
                "used_ids": set(),
                "next_id": max_original_ids[table] + 1 if table in INTEGER_ID_TABLES else 1,
            }
        source_id_maps: list[dict[str, dict[Any, Any]]] = [
            {table: {} for table in INTEGER_ID_TABLES} for _ in metas
        ]
        conn.execute("BEGIN")
        try:
            for source_index, meta in enumerate(metas):
                if not meta.get("has_db"):
                    continue
                source_tables = meta.get("tables") or {}
                source_label = meta.get("source") or f"source-{source_index}"
                for table in MERGE_ORDER:
                    table_meta = source_tables.get(table)
                    if table_meta is None:
                        continue
                    source_columns = set(table_meta.get("column_names") or [])
                    source_column_order = list(table_meta.get("column_names") or [])
                    state = states[table]
                    id_table = table in INTEGER_ID_TABLES
                    key_columns = NATURAL_KEYS.get(table)
                    for raw_row in table_meta.get("rows") or []:
                        incoming = {column: raw_row.get(column) for column in source_column_order}
                        if table == "products":
                            release_map = source_id_maps[source_index]["releases"]
                            old_release = incoming.get("active_release_id")
                            if old_release is not None and old_release in release_map:
                                incoming["active_release_id"] = release_map[old_release]
                        elif table == "molds":
                            conversation_map = source_id_maps[source_index]["conversations"]
                            if "content_json" in incoming:
                                incoming["content_json"] = _remap_mold_refs(
                                    incoming.get("content_json"), conversation_map
                                )
                        key = _natural_key(table, incoming)
                        entry = state["entries"].get(key)
                        if entry is not None:
                            conflicts: list[str] = []
                            updates: dict[str, Any] = {}
                            for column, value in incoming.items():
                                if id_table and column == "id":
                                    continue
                                if column not in entry["columns"]:
                                    entry["columns"].add(column)
                                    existing_value = entry["values"].get(column)
                                    if existing_value != value:
                                        if existing_value is None and column in target_defaults[table]:
                                            stored_default = target_defaults[table][column]
                                            if stored_default == value:
                                                entry["values"][column] = value
                                                continue
                                        if existing_value is None:
                                            entry["values"][column] = value
                                            updates[column] = value
                                        else:
                                            conflicts.append(column)
                                elif entry["values"].get(column) != value:
                                    conflicts.append(column)
                            if conflicts:
                                raise CombineError(
                                    f"conflict in {_key_description(table, key)}: "
                                    f"columns {', '.join(sorted(conflicts))} differ in {source_label}"
                                )
                            if updates:
                                if id_table:
                                    identity_column = "id"
                                    identity_value = entry["values"].get("id")
                                else:
                                    if table == "issues":
                                        identity_column = "id"
                                        identity_value = entry["values"].get("id")
                                    else:
                                        identity_column = key_columns[0]
                                        identity_value = key[0]
                                _update_row(
                                    conn,
                                    table,
                                    identity_column,
                                    identity_value,
                                    updates,
                                )
                            if id_table:
                                old_id = raw_row.get("id")
                                if old_id is not None:
                                    source_id_maps[source_index][table][old_id] = entry["values"].get("id")
                            table_stats[table]["duplicates_dropped"] += 1
                            continue
                        if id_table:
                            old_id = incoming.get("id")
                            if old_id is not None and old_id not in state["used_ids"]:
                                new_id = old_id
                            else:
                                new_id = state["next_id"]
                                while new_id in state["used_ids"]:
                                    new_id += 1
                            if old_id != new_id:
                                table_stats[table]["remapped_ids"] += 1
                            incoming["id"] = new_id
                            state["used_ids"].add(new_id)
                            if new_id >= state["next_id"]:
                                state["next_id"] = new_id + 1
                            if old_id is not None:
                                source_id_maps[source_index][table][old_id] = new_id
                        _insert_row(conn, table, incoming, target_columns[table])
                        stored_values = {
                            column: incoming[column]
                            for column in target_columns[table]
                            if column in incoming
                        }
                        state["entries"][key] = {
                            "values": stored_values,
                            "columns": set(incoming.keys()),
                        }
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
        integrity_messages = [str(row[0]) for row in integrity_rows]
        if integrity_messages != ["ok"]:
            raise CombineError(
                "combined harness.db failed integrity_check: " + "; ".join(integrity_messages)
            )
        counts: dict[str, int] = {}
        present_tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        for table in TABLES:
            if table in present_tables:
                counts[table] = int(
                    conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(table)}").fetchone()[0]
                )
            else:
                counts[table] = 0
            table_stats[table]["rows"] = counts[table]
            expected = table_stats[table]["expected_unique_rows"]
            if counts[table] != expected:
                raise CombineError(
                    f"combined row count mismatch for table {table}: "
                    f"combined={counts[table]} expected_unique={expected}"
                )
        counts_match = all(
            counts[table] == table_stats[table]["expected_unique_rows"] for table in TABLES
        )
        return {
            "present": True,
            "integrity_check": "ok",
            "counts_match": counts_match,
            "counts": counts,
            "tables": table_stats,
            "source_schema": schema_meta.get("source"),
        }
    finally:
        conn.close()


def _json_line_key(line: str) -> str:
    try:
        parsed = json.loads(line)
    except (TypeError, ValueError):
        return "raw:" + line
    try:
        canonical = json.dumps(
            parsed,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        return "raw:" + line
    return "json:" + canonical


def _merge_jsonl_occurrences(
    occurrences: list[Path], target: Path
) -> dict[str, int]:
    source_records = 0
    duplicates_dropped = 0
    seen: set[str] = set()
    lines_out: list[str] = []
    for path in occurrences:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CombineError(f"could not read JSONL evidence file {path}: {exc}") from exc
        for line in text.splitlines():
            if not line.strip():
                continue
            source_records += 1
            key = _json_line_key(line)
            if key in seen:
                duplicates_dropped += 1
                continue
            seen.add(key)
            lines_out.append(line)
    if len(occurrences) == 1 and duplicates_dropped == 0:
        try:
            original_text = occurrences[0].read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CombineError(f"could not read JSONL evidence file {occurrences[0]}: {exc}") from exc
        nonblank_lines = [line for line in original_text.splitlines() if line.strip()]
        if len(nonblank_lines) == len(lines_out):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(occurrences[0], target)
            return {
                "copies": len(occurrences),
                "source_records": source_records,
                "records": len(lines_out),
                "duplicates_dropped": duplicates_dropped,
            }
    target.parent.mkdir(parents=True, exist_ok=True)
    text = ("\n".join(lines_out) + "\n") if lines_out else ""
    target.write_text(text, encoding="utf-8")
    return {
        "copies": len(occurrences),
        "source_records": source_records,
        "records": len(lines_out),
        "duplicates_dropped": duplicates_dropped,
    }


def _merge_evidence(sources: list[Path], staging: Path) -> dict[str, Any]:
    evidence_files: list[str] = []
    jsonl_stats: dict[str, dict[str, int]] = {}
    directory_stats: dict[str, dict[str, int]] = {}
    for directory in EVIDENCE_DIRS:
        per_rel: dict[str, list[Path]] = {}
        any_source_dir = False
        for source in sources:
            root = source / directory
            if root.exists() and not root.is_dir():
                raise CombineError(f"source evidence path is not a directory: {root}")
            if not root.is_dir():
                continue
            any_source_dir = True
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(root).as_posix()
                per_rel.setdefault(rel, []).append(path)
        file_count = 0
        jsonl_count = 0
        for rel in sorted(per_rel):
            occurrences = per_rel[rel]
            target = staging / directory / rel
            if target.exists() and target.is_dir():
                raise CombineError(f"evidence path conflict for {directory}/{rel}")
            target.parent.mkdir(parents=True, exist_ok=True)
            display = f"{directory}/{rel}"
            if rel.lower().endswith(".jsonl"):
                stats = _merge_jsonl_occurrences(occurrences, target)
                jsonl_stats[display] = stats
                jsonl_count += 1
                file_count += 1
                evidence_files.append(display)
                continue
            base_bytes = occurrences[0].read_bytes()
            for other in occurrences[1:]:
                other_bytes = other.read_bytes()
                if other_bytes != base_bytes:
                    raise CombineError(
                        f"conflicting evidence file {display}: sources differ in bytes"
                    )
            target.write_bytes(base_bytes)
            file_count += 1
            evidence_files.append(display)
        if any_source_dir or directory in ("conversations", "ledger", "deliveries"):
            (staging / directory).mkdir(parents=True, exist_ok=True)
        directory_stats[directory] = {
            "files": file_count,
            "jsonl_files": jsonl_count,
        }
    routing_paths = []
    for source in sources:
        candidate = source / "routing_changes.json"
        if candidate.exists() and not candidate.is_file():
            raise CombineError(f"routing_changes.json is not a regular file: {candidate}")
        if candidate.is_file():
            routing_paths.append(candidate)
    routing_copied: str | None = None
    if routing_paths:
        base_bytes = routing_paths[0].read_bytes()
        for other in routing_paths[1:]:
            other_bytes = other.read_bytes()
            if other_bytes == base_bytes:
                continue
            same_json = False
            try:
                same_json = json.loads(base_bytes.decode("utf-8")) == json.loads(
                    other_bytes.decode("utf-8")
                )
            except (UnicodeDecodeError, ValueError):
                same_json = False
            if not same_json:
                raise CombineError(
                    "conflicting routing_changes.json across source workspaces"
                )
        target = staging / "routing_changes.json"
        target.write_bytes(base_bytes)
        routing_copied = "routing_changes.json"
    for display, stats in sorted(jsonl_stats.items()):
        path = staging / display
        try:
            lines = [
                line
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        except (OSError, UnicodeDecodeError) as exc:
            raise CombineError(f"could not validate merged JSONL evidence {display}: {exc}") from exc
        keys = [_json_line_key(line) for line in lines]
        if len(keys) != len(set(keys)):
            raise CombineError(f"merged JSONL evidence still contains duplicates: {display}")
        if len(lines) != stats["records"]:
            raise CombineError(
                f"merged JSONL record count mismatch for {display}: "
                f"file={len(lines)} expected={stats['records']}"
            )
    return {
        "files": sorted(evidence_files),
        "directories": directory_stats,
        "jsonl": jsonl_stats,
        "jsonl_records": sum(stats["records"] for stats in jsonl_stats.values()),
        "jsonl_duplicates_dropped": sum(
            stats["duplicates_dropped"] for stats in jsonl_stats.values()
        ),
        "routing_changes": routing_copied,
    }


def combine_workspaces(
    workdirs: list[Path | str] | tuple[Path | str, ...],
    out: Path | str,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    if not workdirs:
        raise CombineError("at least one source workspace is required")
    sources = [Path(workdir).expanduser().resolve() for workdir in workdirs]
    for source in sources:
        if not source.is_dir():
            raise CombineError(f"source workspace is not a directory: {source}")
    out_path = Path(out).expanduser().resolve()
    for source in sources:
        if out_path == source or source in out_path.parents or out_path in source.parents:
            raise CombineError(
                f"output directory {out_path} must not overlap source workspace {source}"
            )
    if out_path.exists():
        if not out_path.is_dir():
            raise CombineError(f"output path exists and is not a directory: {out_path}")
        if any(out_path.iterdir()) and not overwrite:
            raise CombineError(
                f"output directory is not empty: {out_path} (use --overwrite to replace)"
            )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    staging: Path | None = None
    snapshots = None
    try:
        with tempfile.TemporaryDirectory(prefix="combine-snap-") as snap_root:
            snapshots = Path(snap_root)
            staging = Path(
                tempfile.mkdtemp(
                    prefix=f".{out_path.name}.combine-",
                    dir=str(out_path.parent),
                )
            )
            metas: list[dict[str, Any]] = []
            for index, source in enumerate(sources):
                snap_db = _snapshot_source_db(source, snapshots, index)
                if snap_db is None:
                    metas.append(
                        {
                            "source": str(source),
                            "tables": {},
                            "has_db": False,
                        }
                    )
                else:
                    metas.append(_read_source_meta(snap_db, source))
            db_summary = _build_database(metas, staging / "harness.db")
            evidence_summary = _merge_evidence(sources, staging)
            if out_path.exists():
                if out_path.is_dir():
                    shutil.rmtree(out_path)
                else:
                    out_path.unlink()
            staging.chmod(0o755)
            os.replace(staging, out_path)
            staging = None
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return {
        "out_dir": str(out_path),
        "sources": [str(source) for source in sources],
        "db": db_summary,
        "counts": db_summary.get("counts") or {table: 0 for table in TABLES},
        "tables": db_summary.get("tables") or {},
        "duplicates_dropped": {
            table: db_summary["tables"][table]["duplicates_dropped"]
            for table in TABLES
            if db_summary.get("tables")
        },
        "remapped_ids": {
            table: db_summary["tables"][table]["remapped_ids"]
            for table in TABLES
            if db_summary.get("tables")
        },
        "raw_jsonl": evidence_summary["jsonl"],
        "raw_jsonl_records": evidence_summary["jsonl_records"],
        "raw_jsonl_duplicates_dropped": evidence_summary["jsonl_duplicates_dropped"],
        "evidence": evidence_summary,
        "validation": {
            "integrity_check": db_summary.get("integrity_check"),
            "table_counts_match": db_summary.get("counts_match"),
            "sources_untouched": True,
        },
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Combine multiple private harness workspaces into one workspace."
    )
    parser.add_argument(
        "--workdir",
        "--source",
        dest="workdirs",
        action="append",
        required=True,
        help="Source workspace directory containing harness.db and evidence; repeatable.",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="Output workspace directory; must be new or empty unless --overwrite is passed.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing non-empty output directory.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        summary = combine_workspaces(args.workdirs, args.out, overwrite=args.overwrite)
    except (CombineError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
