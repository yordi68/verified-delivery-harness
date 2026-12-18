from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

CORE_TABLES = (
    "runs",
    "products",
    "orders",
    "molds",
    "releases",
    "deliveries",
    "effects",
    "approvals",
    "events",
    "checks",
    "model_calls",
)
TERMINAL_ORDER_STATES = frozenset({"live", "failed"})
ACTIVE_ORDER_STATES = frozenset({"queued", "discovering", "building", "testing", "deploying"})


class ArchiveVerificationError(RuntimeError):
    pass


def _find_db(root: Path) -> Path:
    candidates = [
        root / "harness.db",
        root / "work" / "harness.db",
        root / "var" / "harness.db",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    matches = sorted(path for path in root.rglob("harness.db") if path.is_file())
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ArchiveVerificationError(f"no harness.db found in archive: {root}")
    raise ArchiveVerificationError(f"multiple harness.db files found in archive: {root}")


def _counts(conn: sqlite3.Connection, tables: list[str]) -> dict[str, int]:
    existing = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    counts: dict[str, int] = {}
    for table in tables:
        if table in existing:
            counts[table] = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        else:
            counts[table] = 0
    return counts


def verify_archive(archive: Path | str, *, require_fresh_safe: bool = False) -> dict[str, Any]:
    source = Path(archive).expanduser().resolve()
    if not source.exists():
        raise ArchiveVerificationError(f"archive not found: {source}")
    temp_root: tempfile.TemporaryDirectory[str] | None = None
    try:
        if source.is_dir():
            root = source
        elif source.is_file() and source.name.endswith((".tar.gz", ".tgz", ".tar")):
            temp_root = tempfile.TemporaryDirectory(prefix="forge-archive-verify-")
            root = Path(temp_root.name)
            try:
                with tarfile.open(source, mode="r:*") as archive_file:
                    archive_file.extractall(root, filter="data")
            except (OSError, tarfile.TarError) as exc:
                raise ArchiveVerificationError(f"could not extract archive: {exc}") from None
        else:
            raise ArchiveVerificationError(f"archive must be a directory or tar archive: {source}")
        db_path = _find_db(root)
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise ArchiveVerificationError(f"cannot open archive database: {exc}") from None
        try:
            integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
            integrity = [str(row[0]) for row in integrity_rows]
            counts = _counts(conn, list(CORE_TABLES))
            runs = []
            existing_tables = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            if "runs" in existing_tables:
                runs = [
                    {"run_id": str(row[0]), "status": str(row[1])}
                    for row in conn.execute("SELECT run_id, status FROM runs ORDER BY created_at, run_id")
                ]
            order_states: dict[str, int] = {}
            if "orders" in existing_tables:
                for state, count in conn.execute(
                    "SELECT state, COUNT(*) FROM orders GROUP BY state"
                ):
                    order_states[str(state)] = int(count)
        finally:
            conn.close()
        open_runs = [row["run_id"] for row in runs if str(row["status"]).lower() == "open"]
        active_orders = sum(
            count for state, count in order_states.items() if state in ACTIVE_ORDER_STATES
        )
        terminal_orders = sum(
            count for state, count in order_states.items() if state in TERMINAL_ORDER_STATES
        )
        integrity_ok = integrity == ["ok"]
        safe_for_fresh_volume = bool(integrity_ok and not open_runs and active_orders == 0)
        result = {
            "archive": str(source),
            "database": str(db_path.relative_to(root)),
            "integrity_check": "ok" if integrity_ok else integrity,
            "counts": counts,
            "runs": runs,
            "open_runs": open_runs,
            "order_states": order_states,
            "active_orders": active_orders,
            "terminal_orders": terminal_orders,
            "safe_for_fresh_volume": safe_for_fresh_volume,
        }
        if not integrity_ok:
            raise ArchiveVerificationError(
                "archive database failed integrity_check: " + "; ".join(integrity)
            )
        if require_fresh_safe and not safe_for_fresh_volume:
            raise ArchiveVerificationError(
                "archive is not safe for a fresh work volume: "
                f"open_runs={open_runs} active_orders={active_orders}"
            )
        return result
    finally:
        if temp_root is not None:
            temp_root.cleanup()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify a private workspace archive before selecting a fresh work volume."
    )
    parser.add_argument("archive", help="Private archive directory or tar.gz file.")
    parser.add_argument(
        "--require-fresh-safe",
        action="store_true",
        help="Exit nonzero unless the archive integrity is ok, no run is open and no order is active.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        result = verify_archive(args.archive, require_fresh_safe=args.require_fresh_safe)
    except ArchiveVerificationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
