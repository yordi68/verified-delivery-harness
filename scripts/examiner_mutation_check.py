from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from harness.storage.database import Database
from harness.verification.examiner import generate_checks, run_mutation_suite


async def _load_mold_from_db(db_path: Path, product_id: str, version: str) -> dict[str, Any]:
    database = Database(db_path)
    await database.initialize()
    try:
        row = await database.get_mold(product_id, version)
    finally:
        await database.close()
    if row is None:
        raise SystemExit(f"no saved mold for product_id={product_id!r} version={version!r} in {db_path}")
    content = row.get("content")
    if not isinstance(content, dict):
        raise SystemExit(f"saved mold content for product_id={product_id!r} version={version!r} is not a JSON object")
    return content


def _load_mold_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"cannot read mold JSON from {path}: {exc}") from None
    if isinstance(data, dict) and "rules" not in data and isinstance(data.get("content"), dict):
        data = data["content"]
    if not isinstance(data, dict):
        raise SystemExit(f"mold JSON in {path} is not an object")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run examiner planted-bug mutation checks against a saved mold.")
    parser.add_argument("--db", type=Path, help="SQLite database path containing saved molds")
    parser.add_argument("--product-id", help="Product id to load from --db")
    parser.add_argument("--version", help="Mold version to load from --db")
    parser.add_argument("--mold", type=Path, help="Path to a mold JSON file")
    parser.add_argument("--out", type=Path, default=Path("reports/planted-bugs.json"), help="Output report path")
    args = parser.parse_args(argv)

    if args.mold is not None:
        mold = _load_mold_file(args.mold)
    else:
        if args.db is None or not args.product_id or not args.version:
            parser.error("provide --mold PATH or --db PATH --product-id ID --version V")
        mold = asyncio.run(_load_mold_from_db(args.db, args.product_id, args.version))

    product_id = str(mold.get("product_id") or args.product_id or "unknown")
    version = str(mold.get("version") or args.version or "unknown")
    specs = list(generate_checks(mold, product_id=product_id, version=version))
    report = run_mutation_suite(mold, specs=specs)
    report["specification"] = {
        "product_id": product_id,
        "version": version,
        "rule_count": len(mold.get("rules") or []),
        "spec_count": len(specs),
    }
    out_path = args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0 if report.get("all_caught") else 2


if __name__ == "__main__":
    raise SystemExit(main())
