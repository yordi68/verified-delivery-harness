from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from harness.redaction import redact_text, register_secret
from harness.sim.contract_check import FrontDoorClient

DEFAULT_URL = "https://forge.yautomations.com/mcp"
DEFAULT_SECRET_ENV = "SIMHOURS_REGISTRATION_SECRET"
REQUIRED_DESCRIBE_FIELDS = ("contract_version", "name", "version", "repo_url", "harnesses", "models")


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a positive number") from exc
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise argparse.ArgumentTypeError("timeout must be a positive number")
    return parsed


def _scrub(value: Any, secret: str) -> str:
    text = redact_text(str(value))
    if secret:
        candidates = [secret]
        raw = secret.removeprefix("whsec_")
        if raw and raw != secret:
            candidates.append(raw)
            try:
                decoded = base64.b64decode(raw).decode("utf-8", "ignore")
            except Exception:
                decoded = ""
            if decoded and len(decoded) >= 4:
                candidates.append(decoded)
        for candidate in sorted(candidates, key=len, reverse=True):
            if candidate:
                text = text.replace(candidate, "***")
    return text[:500]


def _health_url(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc}/health"


def _summary(url: str) -> dict[str, Any]:
    return {
        "ok": False,
        "url": url,
        "contract_version": None,
        "name": None,
        "version": None,
        "models": None,
        "harnesses": None,
        "describe_ms": None,
        "health_status": None,
        "error": None,
    }


def _check_health(url: str, timeout: float) -> str:
    health_url = _health_url(url)
    if health_url is None:
        return "not_applicable"
    try:
        response = httpx.get(health_url, timeout=min(max(0.1, timeout), 5.0))
    except httpx.HTTPError:
        return "unreachable"
    except Exception:
        return "unreachable"
    if response.status_code == 200:
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("status") in (None, "ok"):
            return "ok"
        return "ok"
    return f"http_{response.status_code}"


async def _call_describe(url: str, secret: str, timeout: float) -> tuple[Any, float]:
    async with FrontDoorClient(url, secret, read_timeout=max(timeout, 1.0)) as client:
        data, elapsed_ms = await client.raw_call("describe", {}, timeout=timeout)
    return data, elapsed_ms


def _probe(url: str, secret: str, timeout: float) -> dict[str, Any]:
    summary = _summary(url)
    if not secret:
        summary["error"] = "registration secret is not set"
        return summary
    register_secret(secret)
    health_status = _check_health(url, timeout)
    summary["health_status"] = health_status
    try:
        described, elapsed_ms = asyncio.run(_call_describe(url, secret, timeout))
    except Exception as exc:
        error = _scrub(f"{type(exc).__name__}: {exc}", secret)
        if health_status != "ok" and health_status != "not_applicable":
            error = f"{error}; health={health_status}"
        summary["error"] = error
        return summary
    summary["describe_ms"] = round(elapsed_ms, 1)
    errors: list[str] = []
    if not isinstance(described, dict):
        errors.append("describe did not return a JSON object")
    else:
        contract_version = described.get("contract_version")
        name = described.get("name")
        version = described.get("version")
        models = described.get("models")
        harnesses = described.get("harnesses")
        summary["contract_version"] = contract_version
        summary["name"] = name
        summary["version"] = version
        summary["models"] = models
        summary["harnesses"] = harnesses
        missing = [key for key in REQUIRED_DESCRIBE_FIELDS if key not in described]
        if missing:
            errors.append("describe missing fields: " + ", ".join(missing))
        if contract_version != "1":
            errors.append(f"unsupported contract_version: {contract_version!r}")
        if not isinstance(name, str) or not name.strip():
            errors.append("describe name must be a non-empty string")
        if not isinstance(version, str) or not version.strip():
            errors.append("describe version must be a non-empty string")
        if not isinstance(models, (list, tuple, dict)):
            errors.append("describe models must be a list or object")
        if not isinstance(harnesses, (list, tuple, dict)):
            errors.append("describe harnesses must be a list or object")
    if elapsed_ms > 5000.0:
        errors.append(f"describe took {elapsed_ms:.1f}ms (limit 5000ms)")
    if health_status not in ("ok", "not_applicable"):
        errors.append(f"health check failed: {health_status}")
    if errors:
        summary["error"] = _scrub("; ".join(errors), secret)
        summary["ok"] = False
        return summary
    summary["ok"] = True
    return summary


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only signed MCP preflight for a hosted Forge front door."
    )
    parser.add_argument("--url", default=DEFAULT_URL, help="Front door MCP URL.")
    parser.add_argument("--secret", default=None, help="Registration secret (never printed).")
    parser.add_argument(
        "--secret-env",
        default=DEFAULT_SECRET_ENV,
        help="Environment variable holding the registration secret.",
    )
    parser.add_argument("--json-out", default=None, help="Optional path to write the JSON summary.")
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=10.0,
        help="Describe timeout in seconds (default: 10.0).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    secret = args.secret if args.secret is not None else os.environ.get(args.secret_env, "")
    secret = str(secret or "")
    if secret:
        register_secret(secret)
    summary = _probe(args.url, secret, args.timeout)
    payload = json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False)
    if args.json_out:
        out_path = Path(args.json_out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
