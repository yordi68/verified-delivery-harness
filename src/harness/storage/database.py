"""SQLite persistence (WAL mode) for orders, releases, deliveries and evidence.

A single aiosqlite connection guarded by an asyncio lock keeps transactions
simple and avoids ``database is locked`` errors while the front door, the
background worker, and the traffic channel share one process. WAL mode still
lets an external process inspect the database safely.
"""

from __future__ import annotations

import asyncio
import argparse
import json
import math
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'open',
    budget_usd REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    product_id TEXT PRIMARY KEY,
    run_id TEXT,
    origin_order_id TEXT,
    client_name TEXT,
    active_release_id INTEGER,
    active_version TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    product_id TEXT NOT NULL,
    client_name TEXT,
    request_text TEXT,
    world_json TEXT,
    model_gateway_json TEXT,
    virtual_now TEXT,
    state TEXT NOT NULL,
    stage TEXT NOT NULL,
    note TEXT,
    release_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS molds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    version TEXT NOT NULL,
    content_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(product_id, version)
);

CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    order_id TEXT,
    person_id TEXT,
    question TEXT,
    answer TEXT,
    virtual_now TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stage_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    product_id TEXT,
    order_id TEXT,
    stage TEXT NOT NULL,
    harness TEXT,
    model TEXT,
    issue_id TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    duration_ms INTEGER,
    outcome TEXT,
    commit_sha TEXT,
    details_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    issue_ref TEXT,
    title TEXT,
    body TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    url TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS releases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    version TEXT NOT NULL,
    order_id TEXT,
    run_id TEXT,
    status TEXT NOT NULL,
    commit_sha TEXT,
    repo_url TEXT,
    image_digest TEXT,
    port INTEGER,
    pid INTEGER,
    notes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    switched_live_at TEXT,
    UNIQUE(product_id, version)
);

CREATE TABLE IF NOT EXISTS deliveries (
    request_id TEXT PRIMARY KEY,
    product_id TEXT NOT NULL,
    run_id TEXT,
    order_id TEXT,
    kind TEXT,
    virtual_now TEXT,
    payload_json TEXT,
    status TEXT,
    served_by_version TEXT,
    summary TEXT,
    response_json TEXT,
    received_at TEXT NOT NULL,
    completed_at TEXT,
    duration_ms INTEGER
);

CREATE TABLE IF NOT EXISTS effects (
    idempotency_key TEXT PRIMARY KEY,
    product_id TEXT,
    run_id TEXT,
    order_id TEXT,
    delivery_id TEXT,
    operation TEXT,
    request_json TEXT,
    status TEXT,
    response_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    product_id TEXT,
    order_id TEXT,
    delivery_id TEXT,
    run_id TEXT,
    status TEXT NOT NULL,
    request_json TEXT,
    decided_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    product_id TEXT,
    order_id TEXT,
    delivery_id TEXT,
    event_type TEXT,
    processed_at TEXT NOT NULL,
    result_json TEXT
);

CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT,
    version TEXT,
    run_id TEXT,
    order_id TEXT,
    rule_id TEXT,
    check_name TEXT,
    outcome TEXT,
    details_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    product_id TEXT,
    order_id TEXT,
    stage TEXT,
    request_id TEXT,
    attempt_id TEXT,
    model TEXT,
    provider TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    pricing_status TEXT,
    latency_ms INTEGER,
    outcome TEXT,
    finish_reason TEXT,
    stop_reason TEXT,
    requested_max_tokens INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_budget_reservations (
    reservation_id TEXT PRIMARY KEY,
    run_id TEXT,
    product_id TEXT,
    order_id TEXT,
    stage TEXT,
    request_id TEXT,
    reserved_usd REAL NOT NULL,
    actual_usd REAL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_replays (
    webhook_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_state ON orders(state);
CREATE INDEX IF NOT EXISTS idx_releases_product_status ON releases(product_id, status);
CREATE INDEX IF NOT EXISTS idx_stage_runs_run ON stage_runs(run_id);
CREATE INDEX IF NOT EXISTS idx_deliveries_product ON deliveries(product_id);
CREATE INDEX IF NOT EXISTS idx_budget_reservations_run ON model_budget_reservations(run_id, status);
"""

_MODEL_CALL_MIGRATIONS = (
    ("request_id", "TEXT"),
    ("attempt_id", "TEXT"),
    ("provider", "TEXT"),
    ("pricing_status", "TEXT"),
    ("finish_reason", "TEXT"),
    ("stop_reason", "TEXT"),
    ("requested_max_tokens", "INTEGER"),
)

_ISSUE_MIGRATIONS = (
    ("url", "TEXT"),
)


def _valid_budget(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return max(0.0, parsed)


def resolve_order_budget(
    model_gateway: dict[str, Any] | None,
    environ: dict[str, str] | None = None,
) -> float | None:
    env = os.environ if environ is None else environ
    if isinstance(model_gateway, dict):
        candidates = [model_gateway.get("budget_usd")]
        for key in ("openai", "anthropic", "provider"):
            nested = model_gateway.get(key)
            if isinstance(nested, dict):
                candidates.append(nested.get("budget_usd"))
        for candidate in candidates:
            parsed = _valid_budget(candidate)
            if parsed is not None:
                return parsed
    return _valid_budget(env.get("SIMHOURS_BUDGET_USD"))


def stop_run_sync(db_path: str | Path, run_id: str, *, status: str = "stopped") -> bool:
    path = Path(db_path).expanduser()
    if not path.is_file():
        return False
    conn = sqlite3.connect(path, timeout=5.0)
    try:
        now = utcnow()
        conn.execute(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) "
            "VALUES (?, ?, NULL, ?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET status = excluded.status, updated_at = excluded.updated_at",
            (run_id, status, now, now),
        )
        conn.commit()
        return True
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return False
    finally:
        conn.close()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _loads(value: str | None) -> Any:
    if value is None:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, default=str)


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug or "product"


def _order_row(row: aiosqlite.Row) -> dict[str, Any]:
    data = dict(row)
    data["world"] = _loads(data.pop("world_json", None))
    data["model_gateway"] = _loads(data.pop("model_gateway_json", None))
    data["release"] = _loads(data.pop("release_json", None))
    return data


def _release_row(row: aiosqlite.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _delivery_row(row: aiosqlite.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["payload"] = _loads(data.pop("payload_json", None))
    data["response"] = _loads(data.pop("response_json", None))
    return data


def _mold_row(row: aiosqlite.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["content"] = _loads(data.pop("content_json", None))
    return data


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.initialize() has not been called")
        return self._conn

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._conn.executescript(SCHEMA)
        await self._migrate()
        await self._conn.commit()

    async def _migrate(self) -> None:
        cursor = await self.conn.execute("PRAGMA table_info(model_calls)")
        try:
            rows = await cursor.fetchall()
        finally:
            await cursor.close()
        columns = {str(row["name"]) for row in rows}
        if columns:
            for name, column_type in _MODEL_CALL_MIGRATIONS:
                if name not in columns:
                    await self.conn.execute(
                        f"ALTER TABLE model_calls ADD COLUMN {name} {column_type}"
                    )
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_model_calls_run ON model_calls(run_id)"
        )
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_model_calls_request ON model_calls(request_id)"
        )
        cursor = await self.conn.execute("PRAGMA table_info(issues)")
        try:
            issue_rows = await cursor.fetchall()
        finally:
            await cursor.close()
        issue_columns = {str(row["name"]) for row in issue_rows}
        if issue_columns:
            for name, column_type in _ISSUE_MIGRATIONS:
                if name not in issue_columns:
                    await self.conn.execute(
                        f"ALTER TABLE issues ADD COLUMN {name} {column_type}"
                    )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> aiosqlite.Row | None:
        async with self._lock:
            cursor = await self.conn.execute(sql, params)
            try:
                return await cursor.fetchone()
            finally:
                await cursor.close()

    async def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
        async with self._lock:
            cursor = await self.conn.execute(sql, params)
            try:
                return list(await cursor.fetchall())
            finally:
                await cursor.close()

    async def _write(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        async with self._lock:
            cursor = await self.conn.execute(sql, params)
            await self.conn.commit()
            rowid = cursor.lastrowid or 0
            await cursor.close()
            return int(rowid)

    # ------------------------------------------------------------------ runs

    async def ensure_run(self, run_id: str, budget_usd: float | None = None) -> None:
        now = utcnow()
        budget = _valid_budget(budget_usd)
        await self._write(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) "
            "VALUES (?, 'open', ?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
            "budget_usd = COALESCE(runs.budget_usd, excluded.budget_usd), updated_at = excluded.updated_at",
            (run_id, budget, now, now),
        )

    async def set_run_budget(self, run_id: str, budget_usd: float | None) -> None:
        now = utcnow()
        budget = _valid_budget(budget_usd)
        await self._write(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) "
            "VALUES (?, 'open', ?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
            "budget_usd = excluded.budget_usd, updated_at = excluded.updated_at",
            (run_id, budget, now, now),
        )

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = await self._fetchone("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        return dict(row) if row is not None else None

    async def stop_run(self, run_id: str, *, status: str = "stopped") -> None:
        now = utcnow()
        await self._write(
            "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) "
            "VALUES (?, ?, NULL, ?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET status = excluded.status, updated_at = excluded.updated_at",
            (run_id, status, now, now),
        )

    async def list_model_calls(self, run_id: str | None = None) -> list[dict[str, Any]]:
        if run_id:
            rows = await self._fetchall(
                "SELECT * FROM model_calls WHERE run_id = ? ORDER BY id", (run_id,)
            )
        else:
            rows = await self._fetchall("SELECT * FROM model_calls ORDER BY id")
        return [dict(row) for row in rows]

    # ---------------------------------------------------------------- orders

    async def submit_order_atomic(
        self,
        *,
        order_id: str,
        run_id: str,
        kind: str,
        product_id: str | None,
        client_name: str | None,
        request_text: str | None,
        world: dict[str, Any] | None,
        model_gateway: dict[str, Any] | None,
        virtual_now: str | None,
    ) -> tuple[dict[str, Any], bool]:
        """Persist a new order once. Returns ``(order, created)``.

        The same ``order_id`` twice is one order: the existing row is returned
        unchanged and ``created`` is False.
        """
        now = utcnow()
        async with self._lock:
            conn = self.conn
            try:
                await conn.execute("BEGIN IMMEDIATE")
                cursor = await conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,))
                existing = await cursor.fetchone()
                await cursor.close()
                if existing is not None:
                    await conn.commit()
                    return _order_row(existing), False

                if kind == "change":
                    if not product_id:
                        raise ValueError("product_id is required for a change order")
                    cursor = await conn.execute("SELECT * FROM products WHERE product_id = ?", (product_id,))
                    product = await cursor.fetchone()
                    await cursor.close()
                    if product is None:
                        raise ValueError(f"unknown product_id for change order: {product_id}")
                else:
                    base = slugify(product_id or client_name or "product")
                    candidate = base
                    cursor = await conn.execute("SELECT * FROM products WHERE product_id = ?", (candidate,))
                    clash = await cursor.fetchone()
                    await cursor.close()
                    if clash is not None:
                        if clash["origin_order_id"] == order_id:
                            candidate = clash["product_id"]
                        else:
                            suffix = slugify(order_id)[-12:]
                            candidate = f"{base}-{suffix}"
                    product_id = candidate

                run_budget = resolve_order_budget(model_gateway)
                await conn.execute(
                    "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) "
                    "VALUES (?, 'open', ?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
                    "budget_usd = COALESCE(runs.budget_usd, excluded.budget_usd)",
                    (run_id, run_budget, now, now),
                )
                if kind != "change":
                    await conn.execute(
                        "INSERT INTO products (product_id, run_id, origin_order_id, client_name, "
                        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (product_id, run_id, order_id, client_name, now, now),
                    )
                await conn.execute(
                    "INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text, "
                    "world_json, model_gateway_json, virtual_now, state, stage, note, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'queued', ?, ?, ?)",
                    (
                        order_id,
                        run_id,
                        kind,
                        product_id,
                        client_name,
                        request_text,
                        _dumps(world),
                        _dumps(model_gateway),
                        virtual_now,
                        "Order accepted",
                        now,
                        now,
                    ),
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
            cursor = await conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,))
            row = await cursor.fetchone()
            await cursor.close()
            return _order_row(row), True

    async def get_order(self, order_id: str) -> dict[str, Any] | None:
        row = await self._fetchone("SELECT * FROM orders WHERE order_id = ?", (order_id,))
        return _order_row(row) if row is not None else None

    async def next_resumable_order(self) -> dict[str, Any] | None:
        row = await self._fetchone(
            "SELECT * FROM orders WHERE state IN ('queued','discovering','building','testing','deploying') "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1"
        )
        return _order_row(row) if row is not None else None

    async def update_order(
        self,
        order_id: str,
        *,
        state: str | None = None,
        stage: str | None = None,
        note: str | None = None,
        release: dict[str, Any] | None | object = ...,
        product_id: str | None = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        params: list[Any] = [utcnow()]
        if state is not None:
            fields.append("state = ?")
            params.append(state)
        if stage is not None:
            fields.append("stage = ?")
            params.append(stage)
        if note is not None:
            fields.append("note = ?")
            params.append(note)
        if release is not ...:
            fields.append("release_json = ?")
            params.append(_dumps(release))
        if product_id is not None:
            fields.append("product_id = ?")
            params.append(product_id)
        params.append(order_id)
        await self._write(f"UPDATE orders SET {', '.join(fields)} WHERE order_id = ?", tuple(params))

    # -------------------------------------------------------------- products

    async def get_product(self, product_id: str) -> dict[str, Any] | None:
        row = await self._fetchone("SELECT * FROM products WHERE product_id = ?", (product_id,))
        return dict(row) if row is not None else None

    async def create_product(self, product_id: str, run_id: str, origin_order_id: str, client_name: str | None) -> None:
        now = utcnow()
        await self._write(
            "INSERT INTO products (product_id, run_id, origin_order_id, client_name, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(product_id) DO NOTHING",
            (product_id, run_id, origin_order_id, client_name, now, now),
        )

    # -------------------------------------------------------------- releases

    async def create_candidate_release(
        self,
        *,
        product_id: str,
        version: str,
        order_id: str,
        run_id: str,
        commit_sha: str | None,
        repo_url: str | None,
        notes: str | None,
    ) -> dict[str, Any]:
        now = utcnow()
        await self._write(
            "INSERT INTO releases (product_id, version, order_id, run_id, status, commit_sha, repo_url, "
            "notes, created_at, updated_at) VALUES (?, ?, ?, ?, 'candidate', ?, ?, ?, ?, ?) "
            "ON CONFLICT(product_id, version) DO NOTHING",
            (product_id, version, order_id, run_id, commit_sha, repo_url, notes, now, now),
        )
        row = await self._fetchone(
            "SELECT * FROM releases WHERE product_id = ? AND version = ?", (product_id, version)
        )
        assert row is not None
        return dict(row)

    async def get_release(self, release_id: int) -> dict[str, Any] | None:
        return _release_row(await self._fetchone("SELECT * FROM releases WHERE id = ?", (release_id,)))

    async def get_active_release(self, product_id: str) -> dict[str, Any] | None:
        return _release_row(
            await self._fetchone(
                "SELECT * FROM releases WHERE product_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
                (product_id,),
            )
        )

    async def get_candidate_release_for_order(self, order_id: str) -> dict[str, Any] | None:
        return _release_row(
            await self._fetchone(
                "SELECT * FROM releases WHERE order_id = ? AND status IN ('candidate','active') "
                "ORDER BY id DESC LIMIT 1",
                (order_id,),
            )
        )

    async def list_releases(self, product_id: str | None = None) -> list[dict[str, Any]]:
        if product_id:
            rows = await self._fetchall("SELECT * FROM releases WHERE product_id = ? ORDER BY id", (product_id,))
        else:
            rows = await self._fetchall("SELECT * FROM releases ORDER BY id")
        return [dict(row) for row in rows]

    async def update_release(self, release_id: int, **fields: Any) -> None:
        allowed = {"status", "commit_sha", "repo_url", "image_digest", "port", "pid", "notes", "switched_live_at"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        updates["updated_at"] = utcnow()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        await self._write(f"UPDATE releases SET {assignments} WHERE id = ?", (*updates.values(), release_id))

    async def activate_release(self, *, product_id: str, release_id: int, version: str) -> None:
        """Atomically point the product's traffic at a new release (blue-green switch)."""
        now = utcnow()
        async with self._lock:
            conn = self.conn
            try:
                await conn.execute("BEGIN IMMEDIATE")
                await conn.execute(
                    "UPDATE releases SET status = 'superseded', updated_at = ? "
                    "WHERE product_id = ? AND status = 'active' AND id != ?",
                    (now, product_id, release_id),
                )
                await conn.execute(
                    "UPDATE releases SET status = 'active', switched_live_at = ?, updated_at = ? WHERE id = ?",
                    (now, now, release_id),
                )
                await conn.execute(
                    "UPDATE products SET active_release_id = ?, active_version = ?, updated_at = ? "
                    "WHERE product_id = ?",
                    (release_id, version, now, product_id),
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    # ------------------------------------------------------------ deliveries

    async def reserve_delivery(
        self,
        *,
        request_id: str,
        product_id: str,
        run_id: str | None,
        order_id: str | None,
        kind: str | None,
        virtual_now: str | None,
        payload: Any,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Insert a delivery placeholder. Returns (reserved, existing)."""
        now = utcnow()
        async with self._lock:
            conn = self.conn
            try:
                await conn.execute("BEGIN IMMEDIATE")
                cursor = await conn.execute("SELECT * FROM deliveries WHERE request_id = ?", (request_id,))
                existing = await cursor.fetchone()
                await cursor.close()
                if existing is not None:
                    await conn.commit()
                    return False, _delivery_row(existing)
                await conn.execute(
                    "INSERT INTO deliveries (request_id, product_id, run_id, order_id, kind, virtual_now, "
                    "payload_json, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (request_id, product_id, run_id, order_id, kind, virtual_now, _dumps(payload), now),
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
            cursor = await conn.execute("SELECT * FROM deliveries WHERE request_id = ?", (request_id,))
            row = await cursor.fetchone()
            await cursor.close()
            return True, _delivery_row(row)

    async def complete_delivery(
        self,
        *,
        request_id: str,
        status: str,
        served_by_version: str | None,
        summary: str | None,
        response: dict[str, Any],
        duration_ms: int,
    ) -> None:
        now = utcnow()
        await self._write(
            "UPDATE deliveries SET status = ?, served_by_version = ?, summary = ?, response_json = ?, "
            "completed_at = ?, duration_ms = ? WHERE request_id = ?",
            (status, served_by_version, summary, _dumps(response), now, duration_ms, request_id),
        )

    async def get_delivery(self, request_id: str) -> dict[str, Any] | None:
        return _delivery_row(await self._fetchone("SELECT * FROM deliveries WHERE request_id = ?", (request_id,)))

    # ------------------------------------------------------- webhook replays

    async def claim_webhook_id(self, webhook_id: str) -> bool:
        """Atomically record a webhook id. Returns True only for the first claimant."""
        now = utcnow()
        async with self._lock:
            conn = self.conn
            try:
                await conn.execute("BEGIN IMMEDIATE")
                cursor = await conn.execute(
                    "INSERT OR IGNORE INTO webhook_replays (webhook_id, seen_at) VALUES (?, ?)",
                    (webhook_id, now),
                )
                claimed = cursor.rowcount == 1
                await cursor.close()
                await conn.commit()
                return claimed
            except Exception:
                await conn.rollback()
                raise

    # -------------------------------------------------------------- evidence

    async def insert_stage_run(self, entry: dict[str, Any]) -> int:
        return await self._write(
            "INSERT INTO stage_runs (run_id, product_id, order_id, stage, harness, model, issue_id, "
            "input_tokens, output_tokens, cost_usd, duration_ms, outcome, commit_sha, details_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entry.get("run_id"),
                entry.get("product_id"),
                entry.get("order_id"),
                entry.get("stage"),
                entry.get("harness"),
                entry.get("model"),
                entry.get("issue_id"),
                entry.get("input_tokens"),
                entry.get("output_tokens"),
                entry.get("cost_usd"),
                entry.get("duration_ms"),
                entry.get("outcome"),
                entry.get("commit_sha"),
                _dumps(entry.get("details")),
                entry.get("ts") or utcnow(),
            ),
        )

    async def insert_conversation(
        self,
        *,
        run_id: str | None,
        order_id: str | None,
        person_id: str | None,
        question: str | None,
        answer: str | None,
        virtual_now: str | None,
    ) -> int:
        return await self._write(
            "INSERT INTO conversations (run_id, order_id, person_id, question, answer, virtual_now, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (run_id, order_id, person_id, question, answer, virtual_now, utcnow()),
        )

    async def list_conversations(self, order_id: str | None = None) -> list[dict[str, Any]]:
        if order_id is not None:
            rows = await self._fetchall(
                "SELECT * FROM conversations WHERE order_id = ? ORDER BY id ASC", (order_id,)
            )
        else:
            rows = await self._fetchall("SELECT * FROM conversations ORDER BY id ASC")
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ molds

    async def save_mold(self, *, product_id: str, version: str, content: dict[str, Any]) -> dict[str, Any]:
        now = utcnow()
        await self._write(
            "INSERT INTO molds (product_id, version, content_json, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(product_id, version) DO UPDATE SET content_json = excluded.content_json",
            (product_id, version, _dumps(content), now),
        )
        row = await self._fetchone(
            "SELECT * FROM molds WHERE product_id = ? AND version = ?", (product_id, version)
        )
        assert row is not None
        return _mold_row(row) or {}

    async def get_mold(self, product_id: str, version: str) -> dict[str, Any] | None:
        row = await self._fetchone(
            "SELECT * FROM molds WHERE product_id = ? AND version = ?", (product_id, version)
        )
        return _mold_row(row)

    async def get_latest_mold(self, product_id: str) -> dict[str, Any] | None:
        row = await self._fetchone(
            "SELECT * FROM molds WHERE product_id = ? ORDER BY id DESC LIMIT 1", (product_id,)
        )
        return _mold_row(row)

    async def list_molds(self, product_id: str | None = None) -> list[dict[str, Any]]:
        if product_id is not None:
            rows = await self._fetchall(
                "SELECT * FROM molds WHERE product_id = ? ORDER BY id ASC", (product_id,)
            )
        else:
            rows = await self._fetchall("SELECT * FROM molds ORDER BY id ASC")
        return [_mold_row(row) or {} for row in rows]

    async def insert_check(self, **fields: Any) -> None:
        await self._write(
            "INSERT INTO checks (product_id, version, run_id, order_id, rule_id, check_name, outcome, "
            "details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                fields.get("product_id"),
                fields.get("version"),
                fields.get("run_id"),
                fields.get("order_id"),
                fields.get("rule_id"),
                fields.get("check_name"),
                fields.get("outcome"),
                _dumps(fields.get("details")),
                utcnow(),
            ),
        )

    # ----------------------------------------------------- diagnostics / tests

    async def count_orders(self) -> int:
        row = await self._fetchone("SELECT COUNT(*) AS n FROM orders")
        return int(row["n"]) if row is not None else 0

    async def list_stage_runs(self, run_id: str | None = None) -> list[dict[str, Any]]:
        if run_id:
            rows = await self._fetchall("SELECT * FROM stage_runs WHERE run_id = ? ORDER BY id", (run_id,))
        else:
            rows = await self._fetchall("SELECT * FROM stage_runs ORDER BY id")
        return [dict(row) for row in rows]

    async def list_deliveries(self, product_id: str | None = None) -> list[dict[str, Any]]:
        if product_id:
            rows = await self._fetchall(
                "SELECT * FROM deliveries WHERE product_id = ? ORDER BY received_at", (product_id,)
            )
        else:
            rows = await self._fetchall("SELECT * FROM deliveries ORDER BY received_at")
        return [_delivery_row(row) or {} for row in rows]


def stop_run(db_path: str | Path, run_id: str, *, status: str = "stopped") -> bool:
    return stop_run_sync(db_path, run_id, status=status)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m harness.storage.database")
    default_db = os.environ.get("HARNESS_DB_PATH", "var/harness.db")
    parser.add_argument("--db-path", default=default_db)
    sub = parser.add_subparsers(dest="command", required=True)
    stop_parser = sub.add_parser("stop-run")
    stop_parser.add_argument("--db-path", default=argparse.SUPPRESS)
    stop_parser.add_argument("--run-id", required=True)
    stop_parser.add_argument("--status", default="stopped")
    resume_parser = sub.add_parser("resume-run")
    resume_parser.add_argument("--db-path", default=argparse.SUPPRESS)
    resume_parser.add_argument("--run-id", required=True)
    args = parser.parse_args(argv)
    status = "stopped" if args.command == "stop-run" else "open"
    if args.command == "stop-run":
        status = args.status
    db_path = getattr(args, "db_path", default_db)
    ok = stop_run_sync(db_path, args.run_id, status=status)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
