from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from harness.redaction import redact_text, register_secret
from harness.runtime.model_gateway import ModelGateway


def _finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a positive number") from exc
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise argparse.ArgumentTypeError("timeout must be a positive number")
    return parsed


def _build_summary(gateway: ModelGateway, result: dict[str, Any]) -> dict[str, Any]:
    ready = result.get("ready") is True
    raw_reason = result.get("reason")
    reason = redact_text(str(raw_reason))[:300] if raw_reason is not None else None
    raw_marker = result.get("marker")
    marker = bool(raw_marker) if raw_marker is not None else None
    raw_latency = result.get("latency_ms")
    latency_ms = None
    if raw_latency is not None and not isinstance(raw_latency, bool):
        try:
            latency_ms = max(0, int(raw_latency))
        except (TypeError, ValueError):
            latency_ms = None
    raw_pricing = result.get("pricing_status")
    pricing_status = str(raw_pricing) if raw_pricing is not None else None
    raw_code = result.get("code")
    code = str(raw_code) if raw_code else ("ready" if ready else "error")
    return {
        "budget_usd": _finite_number(gateway.budget_usd),
        "code": code,
        "configured": bool(gateway.configured),
        "cost_usd": _finite_number(result.get("cost_usd")),
        "latency_ms": latency_ms,
        "marker": marker,
        "model": gateway.model,
        "pricing_status": pricing_status,
        "provider": gateway.provider,
        "ready": ready,
        "reason": reason,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Probe the configured model gateway with a safe synthetic request."
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional path to write the JSON summary.",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=2.0,
        help="Probe timeout in seconds (default: 2.0).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    env_key = os.environ.get("SIMHOURS_MODEL_API_KEY")
    if env_key:
        register_secret(env_key)
    gateway = ModelGateway(environ=os.environ)
    try:
        result = gateway.probe_readiness(timeout_seconds=args.timeout)
    except Exception as exc:
        result = {
            "ready": False,
            "code": "error",
            "reason": f"{type(exc).__name__}: {exc}",
        }
    summary = _build_summary(gateway, result if isinstance(result, dict) else {})
    payload = json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False)
    if args.json_out:
        out_path = Path(args.json_out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if summary["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
