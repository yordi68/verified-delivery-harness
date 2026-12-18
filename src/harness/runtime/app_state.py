"""Small synchronous SQLite helper for the interim Halden delivery handler.

The product subprocess is a ``ThreadingHTTPServer`` and the approval webhook may
run in the main harness process, so this module uses short-lived sync sqlite3
connections with ``busy_timeout`` and explicit ``BEGIN IMMEDIATE`` transactions
around effects/approvals/events.  All writes are small and committed promptly.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_UNSET = object()


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _loads(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, default=str)


_EVENT_METADATA_KEYS = (
    "approval_id",
    "decision",
    "by",
    "subject",
    "event_id",
    "request_id",
    "type",
    "webhook_id",
    "delivery_id",
    "attempts",
)


def _processing_event_result(previous: Any = None) -> dict[str, Any]:
    """Processing event state that preserves retry metadata across reclaims."""
    result: dict[str, Any] = {"state": "processing"}
    if not isinstance(previous, dict):
        return result
    containers = [previous]
    inner = previous.get("result")
    if isinstance(inner, dict):
        containers.append(inner)
    for container in containers:
        for key in _EVENT_METADATA_KEYS:
            if key not in result and container.get(key) is not None:
                result[key] = container[key]
    return result


def _age_seconds(value: Any) -> float | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds())


def _owner_pid_dead(request: Any) -> bool:
    if not isinstance(request, dict):
        return False
    owner = request.get("owner_pid")
    if not isinstance(owner, int) or isinstance(owner, bool):
        return False
    if owner == os.getpid():
        return False
    try:
        os.kill(owner, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return False
    return False


def resolve_db_path(
    db_path: str | Path | None = None,
    environ: dict[str, str] | None = None,
) -> str | None:
    """Locate the harness SQLite DB without ever creating a new empty file."""
    env = os.environ if environ is None else environ
    if db_path:
        return str(Path(db_path).expanduser())
    explicit = env.get("HARNESS_DB_PATH")
    if explicit:
        return str(Path(explicit).expanduser())
    for key in ("HARNESS_WORKDIR", "SIMHOURS_WORKDIR"):
        value = env.get(key)
        if value:
            return str((Path(value).expanduser() / "harness.db"))
    fallback = Path("var") / "harness.db"
    if fallback.is_file():
        return str(fallback)
    return None


def _valid_world(world: Any) -> bool:
    return (
        isinstance(world, dict)
        and isinstance(world.get("mcp_url"), str)
        and bool(world.get("mcp_url"))
        and isinstance(world.get("app_token"), str)
        and bool(world.get("app_token"))
    )


class AppState:
    def __init__(self, path: str | Path | None) -> None:
        self.path: str | None = str(Path(path).expanduser()) if path else None
        self.available: bool = bool(self.path and Path(self.path).is_file())

    # ------------------------------------------------------------- sqlite io

    def _connect(self) -> sqlite3.Connection:
        if not self.available or not self.path:
            raise sqlite3.OperationalError("harness database is not available")
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_ledger_schema(self, conn: sqlite3.Connection) -> bool:
        try:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'model_calls'"
            ).fetchone()
        except sqlite3.Error:
            return False
        if row is None:
            return False
        try:
            columns = {
                str(info["name"])
                for info in conn.execute("PRAGMA table_info(model_calls)").fetchall()
            }
            for name, column_type in (
                ("request_id", "TEXT"),
                ("attempt_id", "TEXT"),
                ("provider", "TEXT"),
                ("pricing_status", "TEXT"),
                ("finish_reason", "TEXT"),
                ("stop_reason", "TEXT"),
                ("requested_max_tokens", "INTEGER"),
            ):
                if name not in columns:
                    conn.execute(
                        f"ALTER TABLE model_calls ADD COLUMN {name} {column_type}"
                    )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS model_budget_reservations ("
                "reservation_id TEXT PRIMARY KEY, run_id TEXT, product_id TEXT, "
                "order_id TEXT, stage TEXT, request_id TEXT, reserved_usd REAL NOT NULL, "
                "actual_usd REAL, status TEXT NOT NULL, created_at TEXT NOT NULL, "
                "updated_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_budget_reservations_run "
                "ON model_budget_reservations(run_id, status)"
            )
        except sqlite3.Error:
            return False
        return True

    @staticmethod
    def _finite_cost(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(parsed) or parsed < 0.0:
            return None
        return parsed

    def _committed_budget(self, conn: sqlite3.Connection, run_id: str) -> float:
        total = 0.0
        rows = conn.execute(
            "SELECT cost_usd FROM model_calls WHERE run_id = ?", (run_id,)
        ).fetchall()
        for row in rows:
            cost = self._finite_cost(row["cost_usd"])
            if cost is not None:
                total += cost
        try:
            reservations = conn.execute(
                "SELECT reserved_usd FROM model_budget_reservations "
                "WHERE run_id = ? AND status IN ('reserved', 'unknown')",
                (run_id,),
            ).fetchall()
        except sqlite3.Error:
            reservations = []
        for row in reservations:
            reserved = self._finite_cost(row["reserved_usd"])
            if reserved is not None:
                total += reserved
        return total

    def _effect_row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["request"] = _loads(data.pop("request_json", None), {}) or {}
        data["response"] = _loads(data.pop("response_json", None), None)
        return data

    def _approval_row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["request"] = _loads(data.pop("request_json", None), {}) or {}
        return data

    def _event_row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["result"] = _loads(data.pop("result_json", None), {}) or {}
        return data

    # ------------------------------------------------------ order/product read

    def _load_product_context(
        self,
        product_id: str,
        *,
        env_order_id: str | None = None,
        env_run_id: str | None = None,
        prefer_webhook: bool = False,
    ) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            try:
                product_row = conn.execute(
                    "SELECT * FROM products WHERE product_id = ?", (product_id,)
                ).fetchone()
            except sqlite3.Error:
                product_row = None
            try:
                rows = conn.execute(
                    "SELECT rowid AS _rowid, * FROM orders WHERE product_id = ? ORDER BY rowid ASC",
                    (product_id,),
                ).fetchall()
            except sqlite3.Error:
                return None
            if not rows and env_order_id:
                rows = conn.execute(
                    "SELECT rowid AS _rowid, * FROM orders WHERE order_id = ? ORDER BY rowid ASC",
                    (env_order_id,),
                ).fetchall()
            if not rows:
                return None
            product = dict(product_row) if product_row is not None else {}
            orders: list[dict[str, Any]] = []
            for row in rows:
                order = dict(row)
                order["world"] = _loads(order.pop("world_json", None), None)
                orders.append(order)

            origin_row: dict[str, Any] | None = None
            origin_id = product.get("origin_order_id")
            if origin_id:
                origin_row = next((o for o in orders if o.get("order_id") == origin_id), None)
            if origin_row is None:
                origin_row = next((o for o in orders if o.get("kind") != "change"), None)
            if origin_row is None:
                origin_row = next((o for o in orders if o.get("kind") == "new_product"), None)
            if origin_row is None:
                origin_row = orders[0]

            env_order = next((o for o in orders if env_order_id and o.get("order_id") == env_order_id), None)
            world: dict[str, Any] | None = None
            if prefer_webhook:
                candidates = [
                    o
                    for o in orders
                    if isinstance(o.get("world"), dict) and o["world"].get("webhook_secret")
                ]
                for candidate in reversed(candidates):
                    w = candidate["world"]
                    if w.get("mcp_url") and w.get("app_token"):
                        world = w
                        break
                if world is None and candidates:
                    world = candidates[-1]["world"]
            if world is None and env_order is not None and _valid_world(env_order.get("world")):
                world = env_order["world"]
            if world is None:
                for candidate in reversed(orders):
                    if _valid_world(candidate.get("world")):
                        world = candidate["world"]
                        break
            if world is None:
                # Keep a world dict with a webhook_secret available even if the
                # app token is missing (webhook route can then answer 401).
                for candidate in reversed(orders):
                    w = candidate.get("world")
                    if isinstance(w, dict) and w.get("mcp_url"):
                        world = w
                        break
            if world is None:
                world = {}

            active_version = product.get("active_version")
            try:
                rel = conn.execute(
                    "SELECT version FROM releases WHERE product_id = ? AND status = 'active' "
                    "ORDER BY id DESC LIMIT 1",
                    (product_id,),
                ).fetchone()
                if rel is not None and rel["version"]:
                    active_version = rel["version"]
            except sqlite3.Error:
                pass

            change_orders = [
                {
                    "order_id": o.get("order_id"),
                    "virtual_now": o.get("virtual_now"),
                    "created_at": o.get("created_at"),
                    "state": o.get("state"),
                    "request_text": o.get("request_text"),
                }
                for o in orders
                if o.get("kind") == "change"
            ]
            client_name = (
                origin_row.get("client_name")
                or product.get("client_name")
                or (env_order or {}).get("client_name")
                or ""
            )
            request_text = origin_row.get("request_text") or (env_order or {}).get("request_text") or ""
            run_id = (
                env_run_id
                or origin_row.get("run_id")
                or product.get("run_id")
                or (env_order or {}).get("run_id")
                or ""
            )
            origin_order_id = (
                product.get("origin_order_id")
                or origin_row.get("order_id")
                or (env_order or {}).get("order_id")
                or ""
            )
            return {
                "product_id": product_id,
                "origin_order_id": str(origin_order_id),
                "run_id": str(run_id),
                "client_name": str(client_name),
                "request_text": str(request_text),
                "world": world,
                "change_orders": change_orders,
                "active_version": str(active_version) if active_version else None,
                "orders": orders,
            }
        finally:
            conn.close()

    def get_product_context(
        self,
        product_id: str,
        env_order_id: str | None = None,
        env_run_id: str | None = None,
    ) -> dict[str, Any] | None:
        if not self.available:
            return None
        try:
            return self._load_product_context(
                product_id, env_order_id=env_order_id, env_run_id=env_run_id
            )
        except sqlite3.Error:
            return None

    def get_product_webhook_context(self, product_id: str) -> dict[str, Any] | None:
        if not self.available:
            return None
        try:
            return self._load_product_context(product_id, prefer_webhook=True)
        except sqlite3.Error:
            return None

    # ------------------------------------------------------------- effects

    def get_effect(self, key: str) -> dict[str, Any] | None:
        if not self.available:
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM effects WHERE idempotency_key = ?", (key,)).fetchone()
            return self._effect_row(row)
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def claim_effect(
        self,
        key: str,
        *,
        product_id: str | None = None,
        run_id: str | None = None,
        order_id: str | None = None,
        delivery_id: str | None = None,
        operation: str | None = None,
        request_data: dict[str, Any] | None = None,
        stale_seconds: float = 45.0,
    ) -> tuple[str, dict[str, Any] | None]:
        if not self.available:
            return "unavailable", None
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM effects WHERE idempotency_key = ?", (key,)).fetchone()
            now = _utcnow()
            if row is None:
                conn.execute(
                    "INSERT INTO effects (idempotency_key, product_id, run_id, order_id, delivery_id, "
                    "operation, request_json, status, response_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'processing', NULL, ?, ?)",
                    (
                        key,
                        product_id,
                        run_id,
                        order_id,
                        delivery_id,
                        operation,
                        _dumps(request_data or {}),
                        now,
                        now,
                    ),
                )
                new = conn.execute(
                    "SELECT * FROM effects WHERE idempotency_key = ?", (key,)
                ).fetchone()
                conn.execute("COMMIT")
                return "claimed", self._effect_row(new)
            status = str(row["status"] or "")
            if status == "done":
                conn.execute("COMMIT")
                return "done", self._effect_row(row)
            if status == "processing":
                age = _age_seconds(row["updated_at"])
                if age is not None and age < stale_seconds:
                    conn.execute("COMMIT")
                    return "busy", self._effect_row(row)
            conn.execute(
                "UPDATE effects SET status = 'processing', updated_at = ?, "
                "delivery_id = COALESCE(?, delivery_id) WHERE idempotency_key = ?",
                (now, delivery_id, key),
            )
            new = conn.execute("SELECT * FROM effects WHERE idempotency_key = ?", (key,)).fetchone()
            conn.execute("COMMIT")
            return "claimed", self._effect_row(new)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def update_effect(
        self,
        key: str,
        *,
        status: str | None = None,
        response: Any = _UNSET,
        request_data: Any = _UNSET,
        request_patch: dict[str, Any] | None = None,
        delivery_id: str | None = None,
    ) -> dict[str, Any] | None:
        if not self.available:
            return None
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM effects WHERE idempotency_key = ?", (key,)).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            now = _utcnow()
            fields: list[str] = ["updated_at = ?"]
            params: list[Any] = [now]
            if status is not None:
                fields.append("status = ?")
                params.append(status)
            if response is not _UNSET:
                fields.append("response_json = ?")
                params.append(_dumps(response) if response is not None else None)
            if request_data is not _UNSET:
                fields.append("request_json = ?")
                params.append(_dumps(request_data) if request_data is not None else None)
            elif request_patch:
                current = _loads(row["request_json"], {}) or {}
                if not isinstance(current, dict):
                    current = {}
                current.update(request_patch)
                fields.append("request_json = ?")
                params.append(_dumps(current))
            if delivery_id is not None:
                fields.append("delivery_id = ?")
                params.append(delivery_id)
            params.append(key)
            conn.execute(f"UPDATE effects SET {', '.join(fields)} WHERE idempotency_key = ?", tuple(params))
            new = conn.execute("SELECT * FROM effects WHERE idempotency_key = ?", (key,)).fetchone()
            conn.execute("COMMIT")
            return self._effect_row(new)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def complete_effect(
        self,
        key: str,
        *,
        status: str = "done",
        response: Any = _UNSET,
        request_data: Any = _UNSET,
        request_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        return self.update_effect(
            key,
            status=status,
            response=response,
            request_data=request_data,
            request_patch=request_patch,
        )

    def fail_effect(self, key: str, *, status: str = "retry", error: Any = _UNSET) -> dict[str, Any] | None:
        return self.update_effect(key, status=status, response=error)

    def reclaim_followup(
        self,
        key: str,
        *,
        old_hash: str,
        new_hash: str,
        patch: dict[str, Any] | None = None,
        expected_state: str = "awaiting_offer",
    ) -> tuple[bool, dict[str, Any] | None]:
        if not self.available:
            return False, None
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM effects WHERE idempotency_key = ?", (key,)).fetchone()
            if row is None or row["status"] != "done":
                conn.execute("COMMIT")
                return False, self._effect_row(row)
            req = _loads(row["request_json"], {}) or {}
            resp = _loads(row["response_json"], {}) or {}
            if not isinstance(req, dict) or req.get("content_hash") != old_hash:
                conn.execute("COMMIT")
                return False, self._effect_row(row)
            if not isinstance(resp, dict) or resp.get("state") != expected_state:
                conn.execute("COMMIT")
                return False, self._effect_row(row)
            merged = dict(req)
            if patch:
                merged.update(patch)
            merged["content_hash"] = new_hash
            merged["followup_of_hash"] = old_hash
            merged["previous_response"] = resp
            now = _utcnow()
            conn.execute(
                "UPDATE effects SET status = 'processing', request_json = ?, response_json = NULL, "
                "updated_at = ? WHERE idempotency_key = ?",
                (_dumps(merged), now, key),
            )
            new = conn.execute(
                "SELECT * FROM effects WHERE idempotency_key = ?", (key,)
            ).fetchone()
            conn.execute("COMMIT")
            return True, self._effect_row(new)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------- approvals

    def save_approval_pending(
        self,
        approval_id: str,
        *,
        product_id: str,
        order_id: str,
        delivery_id: str | None,
        run_id: str,
        request_data: dict[str, Any],
    ) -> dict[str, Any] | None:
        if not self.available or not approval_id:
            return None
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = _utcnow()
            cursor = conn.execute(
                "INSERT INTO approvals (approval_id, product_id, order_id, delivery_id, run_id, "
                "status, request_json, decided_at, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?, NULL, ?) "
                "ON CONFLICT(approval_id) DO NOTHING",
                (approval_id, product_id, order_id, delivery_id, run_id, _dumps(request_data), now),
            )
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is not None and cursor.rowcount == 0:
                existing_delivery = row["delivery_id"]
                same_owner = (
                    row["product_id"] == product_id
                    and row["run_id"] == run_id
                    and (existing_delivery == delivery_id or not existing_delivery)
                )
                if not same_owner:
                    conn.execute("COMMIT")
                    return None
            conn.execute("COMMIT")
            return self._approval_row(row)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        if not self.available:
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            return self._approval_row(row)
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def claim_approval_decision(
        self,
        approval_id: str,
        decision: str,
        *,
        product_id: str | None = None,
        event_meta: dict[str, Any] | None = None,
        stale_seconds: float = 60.0,
    ) -> tuple[str, dict[str, Any] | None]:
        if not self.available:
            return "unknown", None
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return "unknown", None
            if product_id and row["product_id"] and row["product_id"] != product_id:
                conn.execute("COMMIT")
                return "unknown", self._approval_row(row)
            status = str(row["status"] or "")
            req = _loads(row["request_json"], {}) or {}
            if not isinstance(req, dict):
                req = {}
            meta = event_meta if isinstance(event_meta, dict) else {}
            merged = dict(req)
            if meta:
                merged["decision_meta"] = meta
            by = meta.get("by") if isinstance(meta.get("by"), str) else ""
            if by:
                merged["decision_by"] = by
            event_id = meta.get("event_id") or meta.get("webhook_id") or ""
            if event_id:
                merged["decision_event_id"] = str(event_id)
            now = _utcnow()

            processing = f"{decision}_processing"
            pending_retry = f"{decision}_pending"
            if status == "pending" or status == pending_retry:
                merged["decision"] = decision
                merged["decision_started_at"] = now
                conn.execute(
                    "UPDATE approvals SET status = ?, decided_at = ?, "
                    "request_json = ? WHERE approval_id = ?",
                    (processing, now, _dumps(merged), approval_id),
                )
                new = conn.execute(
                    "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
                ).fetchone()
                conn.execute("COMMIT")
                return "claimed", self._approval_row(new)
            if status == processing:
                age = _age_seconds(row["decided_at"] or row["created_at"])
                if age is not None and age < stale_seconds:
                    conn.execute("COMMIT")
                    return "busy", self._approval_row(row)
                merged["decision"] = decision
                merged["decision_started_at"] = now
                conn.execute(
                    "UPDATE approvals SET status = ?, decided_at = ?, request_json = ? "
                    "WHERE approval_id = ?",
                    (processing, now, _dumps(merged), approval_id),
                )
                new = conn.execute(
                    "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
                ).fetchone()
                conn.execute("COMMIT")
                return "claimed", self._approval_row(new)
            if status == decision:
                conn.execute("COMMIT")
                return "done", self._approval_row(row)
            conn.execute("COMMIT")
            return "conflict", self._approval_row(row)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def complete_approval(
        self,
        approval_id: str,
        decision: str,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        if not self.available:
            return None
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            req = _loads(row["request_json"], {}) or {}
            if not isinstance(req, dict):
                req = {}
            req["result"] = result
            req["completed_at"] = _utcnow()
            now = _utcnow()
            conn.execute(
                "UPDATE approvals SET status = ?, decided_at = COALESCE(decided_at, ?), "
                "request_json = ? WHERE approval_id = ?",
                (decision, now, _dumps(req), approval_id),
            )
            new = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            conn.execute("COMMIT")
            return self._approval_row(new)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def fail_approval_decision(
        self,
        approval_id: str,
        decision: str,
        error: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not self.available:
            return None
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            req = _loads(row["request_json"], {}) or {}
            if not isinstance(req, dict):
                req = {}
            if error:
                req["last_error"] = error
            now = _utcnow()
            conn.execute(
                "UPDATE approvals SET status = ?, decided_at = COALESCE(decided_at, ?), "
                "request_json = ? WHERE approval_id = ?",
                (f"{decision}_pending", now, _dumps(req), approval_id),
            )
            new = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            conn.execute("COMMIT")
            return self._approval_row(new)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def mark_approval_failed(
        self,
        approval_id: str,
        decision: str,
        error: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not self.available:
            return None
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            req = _loads(row["request_json"], {}) or {}
            if not isinstance(req, dict):
                req = {}
            req["last_error"] = error
            now = _utcnow()
            req["failed_at"] = now
            conn.execute(
                "UPDATE approvals SET status = ?, decided_at = COALESCE(decided_at, ?), "
                "request_json = ? WHERE approval_id = ?",
                (f"{decision}_failed", now, _dumps(req), approval_id),
            )
            new = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            conn.execute("COMMIT")
            return self._approval_row(new)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    # ---------------------------------------------------------------- events

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        if not self.available:
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
            return self._event_row(row)
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def claim_event(
        self,
        event_id: str,
        *,
        product_id: str | None = None,
        order_id: str | None = None,
        delivery_id: str | None = None,
        event_type: str | None = None,
        stale_seconds: float = 45.0,
    ) -> tuple[str, dict[str, Any] | None]:
        if not self.available:
            return "unavailable", None
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
            now = _utcnow()
            if row is None:
                conn.execute(
                    "INSERT INTO events (event_id, product_id, order_id, delivery_id, event_type, "
                    "processed_at, result_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        event_id,
                        product_id,
                        order_id,
                        delivery_id,
                        event_type,
                        now,
                        _dumps({"state": "processing"}),
                    ),
                )
                new = conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
                conn.execute("COMMIT")
                return "claimed", self._event_row(new)
            result = _loads(row["result_json"], {}) or {}
            state = result.get("state") if isinstance(result, dict) else ""
            if state == "processing":
                age = _age_seconds(row["processed_at"])
                if age is not None and age < stale_seconds:
                    conn.execute("COMMIT")
                    return "busy", self._event_row(row)
                conn.execute(
                    "UPDATE events SET processed_at = ?, result_json = ? WHERE event_id = ?",
                    (now, _dumps(_processing_event_result(result)), event_id),
                )
                new = conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
                conn.execute("COMMIT")
                return "claimed", self._event_row(new)
            if state == "retry":
                conn.execute(
                    "UPDATE events SET processed_at = ?, result_json = ? WHERE event_id = ?",
                    (now, _dumps(_processing_event_result(result)), event_id),
                )
                new = conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
                conn.execute("COMMIT")
                return "claimed", self._event_row(new)
            conn.execute("COMMIT")
            return "done", self._event_row(row)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def complete_event(self, event_id: str, result: dict[str, Any], *, state: str = "done") -> None:
        if not self.available:
            return
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = _utcnow()
            conn.execute(
                "UPDATE events SET processed_at = ?, result_json = ? WHERE event_id = ?",
                (now, _dumps({"state": state, "result": result}), event_id),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    # ------------------------------------------------------- reconciliation

    def list_reconcilable_approvals(
        self,
        *,
        product_id: str | None = None,
        limit: int = 20,
        stale_seconds: float = 60.0,
    ) -> list[dict[str, Any]]:
        """Approval decisions that still need completion (or stale claims)."""
        if not self.available:
            return []
        conn = self._connect()
        try:
            cutoff = (
                datetime.now(timezone.utc) - timedelta(seconds=stale_seconds)
            ).isoformat(timespec="milliseconds")
            sql = (
                "SELECT * FROM approvals WHERE ("
                "status IN ('approved_pending', 'rejected_pending') "
                "OR (status IN ('approved_processing', 'rejected_processing') "
                "AND COALESCE(decided_at, created_at) <= ?)"
                ")"
            )
            params: list[Any] = [cutoff]
            if product_id:
                sql += " AND product_id = ?"
                params.append(product_id)
            sql += " ORDER BY COALESCE(decided_at, created_at) ASC LIMIT ?"
            params.append(max(1, int(limit)))
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [row for row in (self._approval_row(r) for r in rows) if row is not None]
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def list_retry_events(
        self,
        *,
        product_id: str | None = None,
        limit: int = 20,
        stale_seconds: float = 45.0,
    ) -> list[dict[str, Any]]:
        """Event rows in durable ``retry`` state or stale ``processing`` claims."""
        if not self.available:
            return []
        conn = self._connect()
        try:
            sql = "SELECT * FROM events WHERE (result_json LIKE ? OR result_json LIKE ?)"
            params: list[Any] = ['%"retry"%', '%"processing"%']
            if product_id:
                sql += " AND product_id = ?"
                params.append(product_id)
            sql += " ORDER BY processed_at ASC"
            rows = conn.execute(sql, tuple(params)).fetchall()
            out: list[dict[str, Any]] = []
            for raw in rows:
                row = self._event_row(raw)
                if row is None:
                    continue
                result = row.get("result")
                if not isinstance(result, dict):
                    continue
                state = result.get("state")
                if state == "retry":
                    out.append(row)
                elif state == "processing":
                    age = _age_seconds(row.get("processed_at"))
                    if age is not None and age >= stale_seconds:
                        out.append(row)
                if len(out) >= max(1, int(limit)):
                    break
            return out
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def list_reconcilable_ticket_effects(
        self,
        *,
        product_id: str | None = None,
        limit: int = 20,
        stale_seconds: float = 45.0,
    ) -> list[dict[str, Any]]:
        """Ticket effect rows needing continuation.

        Includes rows explicitly marked ``retry``, stale ``processing`` claims
        left by a crashed handler, and completed rows stuck in
        ``approval_pending`` whose approval may have been decided meanwhile.
        """
        if not self.available:
            return []
        conn = self._connect()
        try:
            sql = (
                "SELECT * FROM effects WHERE operation = 'ticket' AND ("
                "status = 'retry' OR status = 'processing' "
                "OR response_json LIKE ?"
                ")"
            )
            params: list[Any] = ['%"approval_pending"%']
            if product_id:
                sql += " AND product_id = ?"
                params.append(product_id)
            sql += " ORDER BY updated_at ASC LIMIT ?"
            params.append(max(1, int(limit)) * 5)
            rows = conn.execute(sql, tuple(params)).fetchall()
            out: list[dict[str, Any]] = []
            for raw in rows:
                row = self._effect_row(raw)
                if row is None:
                    continue
                status = str(row.get("status") or "")
                if status == "retry":
                    out.append(row)
                elif status == "processing":
                    age = _age_seconds(row.get("updated_at"))
                    if (age is not None and age >= stale_seconds) or _owner_pid_dead(
                        row.get("request")
                    ):
                        out.append(row)
                elif status == "done":
                    response = row.get("response")
                    if isinstance(response, dict) and response.get("state") == "approval_pending":
                        out.append(row)
                if len(out) >= max(1, int(limit)):
                    break
            return out
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def complete_retry_events_for_approval(
        self,
        approval_id: str,
        result: dict[str, Any],
        *,
        state: str = "done",
    ) -> int:
        """Mark retry-state events that referenced ``approval_id`` as complete."""
        if not self.available or not approval_id:
            return 0
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT event_id, result_json FROM events WHERE result_json LIKE ?",
                (f'%"{approval_id}"%',),
            ).fetchall()
            targets: list[str] = []
            for row in rows:
                parsed = _loads(row["result_json"], {}) or {}
                if not isinstance(parsed, dict) or parsed.get("state") != "retry":
                    continue
                inner = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
                if str(inner.get("approval_id") or "") != approval_id:
                    continue
                targets.append(str(row["event_id"]))
            if not targets:
                conn.execute("COMMIT")
                return 0
            now = _utcnow()
            payload = _dumps({"state": state, "result": result})
            for event_id in targets:
                conn.execute(
                    "UPDATE events SET processed_at = ?, result_json = ? WHERE event_id = ?",
                    (now, payload, event_id),
                )
            conn.execute("COMMIT")
            return len(targets)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return 0
        finally:
            conn.close()

    def get_mold(self, product_id: str, version: str | None = None) -> dict[str, Any] | None:
        if not self.available or not self.path:
            return None
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            if version is not None:
                row = conn.execute(
                    "SELECT id, product_id, version, content_json, created_at FROM molds "
                    "WHERE product_id = ? AND version = ?",
                    (product_id, version),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id, product_id, version, content_json, created_at FROM molds "
                    "WHERE product_id = ? ORDER BY id DESC LIMIT 1",
                    (product_id,),
                ).fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "product_id": row["product_id"],
                "version": row["version"],
                "content": _loads(row["content_json"], {}),
                "created_at": row["created_at"],
            }
        except sqlite3.Error:
            return None
        finally:
            if conn is not None:
                conn.close()

    def get_run(self, run_id: str | None) -> dict[str, Any] | None:
        if not self.available or not self.path or not run_id:
            return None
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return dict(row) if row is not None else None
        except sqlite3.Error:
            return None
        finally:
            if conn is not None:
                conn.close()

    def ensure_run(self, run_id: str | None, budget_usd: float | None = None) -> dict[str, Any] | None:
        if not self.available or not self.path or not run_id:
            return None
        budget = self._finite_cost(budget_usd)
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            now = _utcnow()
            conn.execute(
                "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) "
                "VALUES (?, 'open', ?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
                "budget_usd = COALESCE(runs.budget_usd, excluded.budget_usd)",
                (run_id, budget, now, now),
            )
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            conn.execute("COMMIT")
            return dict(row) if row is not None else None
        except Exception:
            try:
                if conn is not None:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return None
        finally:
            if conn is not None:
                conn.close()

    def set_run_budget(self, run_id: str | None, budget_usd: float | None) -> dict[str, Any] | None:
        if not self.available or not self.path or not run_id:
            return None
        budget = self._finite_cost(budget_usd)
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            now = _utcnow()
            conn.execute(
                "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) "
                "VALUES (?, 'open', ?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
                "budget_usd = excluded.budget_usd, updated_at = excluded.updated_at",
                (run_id, budget, now, now),
            )
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            conn.execute("COMMIT")
            return dict(row) if row is not None else None
        except Exception:
            try:
                if conn is not None:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return None
        finally:
            if conn is not None:
                conn.close()

    def stop_run(self, run_id: str | None, *, status: str = "stopped") -> bool:
        if not self.available or not self.path or not run_id:
            return False
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            now = _utcnow()
            conn.execute(
                "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) "
                "VALUES (?, ?, NULL, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
                "status = excluded.status, updated_at = excluded.updated_at",
                (run_id, status, now, now),
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            try:
                if conn is not None:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return False
        finally:
            if conn is not None:
                conn.close()

    def get_run_status(self, run_id: str | None) -> str:
        run = self.get_run(run_id)
        if not isinstance(run, dict):
            return ""
        return str(run.get("status") or "")

    def is_run_stopped(self, run_id: str | None) -> bool:
        return self.get_run_status(run_id).strip().lower() == "stopped"

    def get_run_budget_summary(self, run_id: str | None) -> dict[str, Any]:
        run = self.get_run(run_id)
        budget = self._finite_cost(run.get("budget_usd")) if isinstance(run, dict) else None
        if not self.available or not self.path or not run_id:
            return {"mode": "in_memory", "budget_usd": None, "spent_usd": 0.0, "reserved_usd": 0.0, "remaining_usd": None}
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            if not self._ensure_ledger_schema(conn):
                return {"mode": "in_memory", "budget_usd": budget, "spent_usd": 0.0, "reserved_usd": 0.0, "remaining_usd": budget}
            rows = conn.execute(
                "SELECT cost_usd FROM model_calls WHERE run_id = ?", (run_id,)
            ).fetchall()
            spent = 0.0
            for row in rows:
                cost = self._finite_cost(row["cost_usd"])
                if cost is not None:
                    spent += cost
            reserved = 0.0
            try:
                reservations = conn.execute(
                    "SELECT reserved_usd FROM model_budget_reservations "
                    "WHERE run_id = ? AND status IN ('reserved', 'unknown')",
                    (run_id,),
                ).fetchall()
                for row in reservations:
                    value = self._finite_cost(row["reserved_usd"])
                    if value is not None:
                        reserved += value
            except sqlite3.Error:
                pass
            remaining = None
            if budget is not None:
                remaining = max(0.0, budget - spent - reserved)
            return {
                "mode": "sqlite",
                "status": str((run or {}).get("status") or ""),
                "budget_usd": budget,
                "spent_usd": spent,
                "reserved_usd": reserved,
                "remaining_usd": remaining,
            }
        except sqlite3.Error:
            return {"mode": "sqlite", "budget_usd": budget, "spent_usd": 0.0, "reserved_usd": 0.0, "remaining_usd": budget}
        finally:
            if conn is not None:
                conn.close()

    def reserve_model_budget(
        self,
        *,
        run_id: str | None,
        amount_usd: float,
        product_id: str | None = None,
        order_id: str | None = None,
        stage: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        amount = self._finite_cost(amount_usd)
        if amount is None:
            return {"ok": False, "reason": "invalid_amount", "message": "reservation amount must be finite and nonnegative"}
        if not self.available or not self.path or not run_id:
            return {
                "ok": True,
                "mode": "in_memory",
                "reservation_id": None,
                "budget_usd": None,
                "reserved_usd": amount,
            }
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            if not self._ensure_ledger_schema(conn):
                return {
                    "ok": True,
                    "mode": "in_memory",
                    "reservation_id": None,
                    "budget_usd": None,
                    "reserved_usd": amount,
                }
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            now = _utcnow()
            if row is None:
                conn.execute(
                    "INSERT INTO runs (run_id, status, budget_usd, created_at, updated_at) "
                    "VALUES (?, 'open', NULL, ?, ?)",
                    (run_id, now, now),
                )
                row = conn.execute(
                    "SELECT * FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
            status = str((row or {})["status"] or "").strip().lower() if row is not None else ""
            if status == "stopped":
                conn.execute("COMMIT")
                return {
                    "ok": False,
                    "reason": "run_stopped",
                    "message": "run is stopped; no new model spending is allowed",
                    "budget_usd": self._finite_cost(row["budget_usd"]) if row is not None else None,
                }
            budget = self._finite_cost(row["budget_usd"]) if row is not None else None
            committed = self._committed_budget(conn, run_id)
            if budget is not None:
                available = budget - committed
                if available <= 0.0 or amount > available + 1e-9:
                    conn.execute("COMMIT")
                    return {
                        "ok": False,
                        "reason": "budget_exhausted",
                        "message": "model run budget exhausted",
                        "budget_usd": budget,
                        "committed_usd": committed,
                        "available_usd": max(0.0, available),
                        "requested_usd": amount,
                    }
            reservation_id = f"res-{uuid.uuid4().hex}"
            conn.execute(
                "INSERT INTO model_budget_reservations "
                "(reservation_id, run_id, product_id, order_id, stage, request_id, "
                "reserved_usd, actual_usd, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'reserved', ?, ?)",
                (
                    reservation_id,
                    run_id,
                    product_id,
                    order_id,
                    stage,
                    request_id,
                    amount,
                    now,
                    now,
                ),
            )
            conn.execute("COMMIT")
            return {
                "ok": True,
                "mode": "sqlite",
                "reservation_id": reservation_id,
                "run_id": run_id,
                "budget_usd": budget,
                "reserved_usd": amount,
                "committed_usd": committed,
            }
        except sqlite3.Error:
            try:
                if conn is not None:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return {
                "ok": False,
                "reason": "unavailable",
                "message": "budget ledger is unavailable",
            }
        finally:
            if conn is not None:
                conn.close()

    def release_model_budget(self, reservation_id: str | None, *, status: str = "released") -> None:
        if not self.available or not self.path or not reservation_id:
            return
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            if not self._ensure_ledger_schema(conn):
                return
            now = _utcnow()
            conn.execute(
                "UPDATE model_budget_reservations SET status = ?, updated_at = ? "
                "WHERE reservation_id = ?",
                (status, now, reservation_id),
            )
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                conn.close()

    def get_model_gateway(self, product_id: str) -> dict[str, Any] | None:
        if not self.available or not self.path:
            return None
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            rows = conn.execute(
                "SELECT model_gateway_json FROM orders WHERE product_id = ? "
                "AND model_gateway_json IS NOT NULL AND TRIM(model_gateway_json) != '' "
                "ORDER BY rowid DESC",
                (product_id,),
            ).fetchall()
            for row in rows:
                gateway = _loads(row["model_gateway_json"], None)
                if isinstance(gateway, dict) and gateway:
                    return gateway
            return None
        except sqlite3.Error:
            return None
        finally:
            if conn is not None:
                conn.close()

    def record_model_call(
        self,
        *,
        run_id: str | None,
        product_id: str | None,
        order_id: str | None,
        stage: str,
        model: str | None,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float | None,
        latency_ms: int,
        outcome: str,
        request_id: str | None = None,
        attempt_id: str | None = None,
        provider: str | None = None,
        pricing_status: str | None = None,
        reservation_id: str | None = None,
        finish_reason: str | None = None,
        stop_reason: str | None = None,
        requested_max_tokens: int | None = None,
    ) -> None:
        if not self.available or not self.path:
            return
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            use_full = self._ensure_ledger_schema(conn)
            normalized_cost = self._finite_cost(cost_usd)
            status = pricing_status
            if not status:
                status = "unknown" if normalized_cost is None else "known"
            if normalized_cost is None:
                status = "unknown" if pricing_status is None else pricing_status
            attempt_value = str(attempt_id) if attempt_id is not None else None
            finish_value = str(finish_reason) if finish_reason is not None else None
            stop_value = str(stop_reason) if stop_reason is not None else None
            requested_value = (
                int(requested_max_tokens)
                if isinstance(requested_max_tokens, int)
                and not isinstance(requested_max_tokens, bool)
                and requested_max_tokens > 0
                else None
            )
            if not use_full:
                conn.execute(
                    "INSERT INTO model_calls (run_id, product_id, order_id, stage, model, "
                    "input_tokens, output_tokens, cost_usd, latency_ms, outcome, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        product_id,
                        order_id,
                        stage,
                        model,
                        input_tokens,
                        output_tokens,
                        normalized_cost,
                        latency_ms,
                        outcome,
                        _utcnow(),
                    ),
                )
                return
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO model_calls (run_id, product_id, order_id, stage, request_id, "
                "attempt_id, model, provider, input_tokens, output_tokens, cost_usd, pricing_status, "
                "latency_ms, outcome, finish_reason, stop_reason, requested_max_tokens, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    product_id,
                    order_id,
                    stage,
                    request_id,
                    attempt_value,
                    model,
                    provider,
                    input_tokens,
                    output_tokens,
                    normalized_cost,
                    status,
                    latency_ms,
                    outcome,
                    finish_value,
                    stop_value,
                    requested_value,
                    _utcnow(),
                ),
            )
            if reservation_id:
                reservation_status = "reconciled" if normalized_cost is not None else "unknown"
                conn.execute(
                    "UPDATE model_budget_reservations SET actual_usd = ?, status = ?, "
                    "updated_at = ? WHERE reservation_id = ?",
                    (
                        normalized_cost,
                        reservation_status,
                        _utcnow(),
                        reservation_id,
                    ),
                )
            conn.execute("COMMIT")
        except Exception:
            try:
                if conn is not None:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def list_model_calls(self, run_id: str | None = None) -> list[dict[str, Any]]:
        if not self.available or not self.path:
            return []
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            if not self._ensure_ledger_schema(conn):
                return []
            if run_id:
                rows = conn.execute(
                    "SELECT * FROM model_calls WHERE run_id = ? ORDER BY id", (run_id,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM model_calls ORDER BY id").fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error:
            return []
        finally:
            if conn is not None:
                conn.close()

    def get_model_spend(self, product_id: str) -> float:
        if not self.available or not self.path:
            return 0.0
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            rows = conn.execute(
                "SELECT cost_usd FROM model_calls WHERE product_id = ?",
                (product_id,),
            ).fetchall()
            total = 0.0
            for row in rows:
                value = row["cost_usd"]
                if value is None or isinstance(value, bool):
                    continue
                try:
                    cost = float(value)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(cost) or cost < 0:
                    continue
                total += cost
            return total
        except sqlite3.Error:
            return 0.0
        finally:
            if conn is not None:
                conn.close()

    def list_reconcilable_effects(
        self,
        *,
        operation: str,
        product_id: str | None = None,
        limit: int = 20,
        stale_seconds: float = 45.0,
        include_approval_pending: bool = True,
    ) -> list[dict[str, Any]]:
        if not self.available or not self.path:
            return []
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            if include_approval_pending:
                sql = (
                    "SELECT * FROM effects WHERE operation = ? AND ("
                    "status = 'retry' OR status = 'processing' "
                    "OR (status = 'done' AND (response_json LIKE ? OR response_json LIKE ?))"
                    ")"
                )
                params: list[Any] = [
                    operation,
                    '%"approval_pending"%',
                    '%"awaiting_approval"%',
                ]
            else:
                sql = (
                    "SELECT * FROM effects WHERE operation = ? AND ("
                    "status = 'retry' OR status = 'processing'"
                    ")"
                )
                params = [operation]
            if product_id:
                sql += " AND product_id = ?"
                params.append(product_id)
            sql += " ORDER BY updated_at ASC"
            rows = conn.execute(sql, tuple(params)).fetchall()
            out: list[dict[str, Any]] = []
            max_items = max(1, int(limit))
            for raw in rows:
                row = self._effect_row(raw)
                if row is None:
                    continue
                status = str(row.get("status") or "")
                if status == "retry":
                    out.append(row)
                elif status == "processing":
                    age = _age_seconds(row.get("updated_at"))
                    if (age is not None and age >= stale_seconds) or _owner_pid_dead(
                        row.get("request")
                    ):
                        out.append(row)
                elif include_approval_pending and status == "done":
                    response = row.get("response")
                    if isinstance(response, dict) and response.get("state") in (
                        "approval_pending",
                        "awaiting_approval",
                    ):
                        out.append(row)
                if len(out) >= max_items:
                    break
            return out
        except sqlite3.Error:
            return []
        finally:
            if conn is not None:
                conn.close()
