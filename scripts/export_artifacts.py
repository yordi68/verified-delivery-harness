from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from harness.evidence.exporter import export_artifacts


def _read_known_gaps(path_text: str | None, parser: argparse.ArgumentParser) -> list[str] | None:
    if not path_text:
        return None
    path = Path(path_text)
    if not path.exists() or path.is_dir():
        parser.error(f"--known-gaps-file does not exist: {path_text}")
    gaps: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith("- "):
            text = text[2:].strip()
        elif text.startswith("* "):
            text = text[2:].strip()
        if text:
            gaps.append(text)
    return gaps


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export Final 3 evidence artifacts from a harness workspace.")
    parser.add_argument(
        "--workdir",
        default=os.environ.get("SIMHOURS_WORKDIR", "./var"),
        help="Harness workspace containing harness.db and evidence directories (default: SIMHOURS_WORKDIR or ./var).",
    )
    parser.add_argument(
        "--out",
        default=".",
        help="Output directory for generated artifacts (default: .).",
    )
    parser.add_argument(
        "--known-gaps-file",
        default=None,
        help="Optional newline-delimited file of known gaps to include in CLAIMS.md.",
    )
    parser.add_argument(
        "--product",
        action="append",
        default=None,
        help="Limit export to this product_id; repeatable.",
    )
    parser.add_argument(
        "--run",
        action="append",
        default=None,
        help="Limit export to this run_id; repeatable.",
    )
    args = parser.parse_args(argv)
    gaps = _read_known_gaps(args.known_gaps_file, parser)
    summary = asyncio.run(
        export_artifacts(
            args.workdir,
            args.out,
            products=args.product,
            runs=args.run,
            known_gaps=gaps,
        )
    )
    print(json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
