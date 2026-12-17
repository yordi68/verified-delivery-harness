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

from harness.builders.github_app import (
    ENV_GIT_TOKEN,
    GitHubAppAuth,
    GitHubAppError,
)
from harness.redaction import redact_text, register_secret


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
        description="Probe GitHub App authentication with safe JSON output."
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional path to write the JSON summary.",
    )
    parser.add_argument(
        "--skip-installation-check",
        action="store_true",
        help="Skip fetching installation account metadata after minting a token.",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=15.0,
        help="GitHub API timeout in seconds (default: 15.0).",
    )
    return parser


def _empty_summary() -> dict[str, Any]:
    return {
        "configured": False,
        "app_id": None,
        "app_slug": None,
        "app_name": None,
        "installation_id": None,
        "account_login": None,
        "account_type": None,
        "token_obtained": False,
        "expires_at": None,
        "permissions": {},
        "error": None,
    }


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    for name in (
        "SIMHOURS_GITHUB_APP_PRIVATE_KEY",
        "SIMHOURS_GITHUB_APP_PRIVATE_KEY_B64",
        ENV_GIT_TOKEN,
    ):
        value = os.environ.get(name)
        if value:
            register_secret(value)
    summary = _empty_summary()
    errors: list[str] = []
    try:
        auth = GitHubAppAuth.from_env(os.environ, timeout=args.timeout)
    except GitHubAppError as exc:
        summary["error"] = redact_text(str(exc))[:300]
        payload = json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False)
        if args.json_out:
            out_path = Path(args.json_out).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(payload + "\n", encoding="utf-8")
        print(payload)
        return 1
    if auth is None:
        summary["error"] = (
            "GitHub App is not configured; set SIMHOURS_GITHUB_APP_ID and one of "
            "SIMHOURS_GITHUB_APP_PRIVATE_KEY_B64, SIMHOURS_GITHUB_APP_PRIVATE_KEY, "
            "or SIMHOURS_GITHUB_APP_PRIVATE_KEY_PATH"
        )
        payload = json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False)
        if args.json_out:
            out_path = Path(args.json_out).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(payload + "\n", encoding="utf-8")
        print(payload)
        return 1
    summary["configured"] = True
    summary["app_id"] = auth.app_id
    record = None
    try:
        auth.app_jwt()
        record = auth.obtain_installation_token()
        summary["token_obtained"] = True
        summary["installation_id"] = record.installation_id
        summary["expires_at"] = record.expires_at_iso()
        summary["permissions"] = dict(record.permissions)
    except GitHubAppError as exc:
        errors.append(redact_text(str(exc))[:300])
    except Exception as exc:
        errors.append(redact_text(f"{type(exc).__name__}: {exc}")[:300])
    if record is not None:
        try:
            app_metadata = auth.app_info()
            summary["app_slug"] = app_metadata.get("slug") or None
            summary["app_name"] = app_metadata.get("name") or None
            if app_metadata.get("app_id") is not None:
                summary["app_id"] = app_metadata.get("app_id")
            app_permissions = app_metadata.get("permissions")
            if isinstance(app_permissions, dict) and app_permissions:
                summary["permissions"] = dict(app_permissions)
        except Exception:
            pass
        if not args.skip_installation_check:
            try:
                installation = auth.installation_info(record.installation_id)
                if installation.get("installation_id") is not None:
                    summary["installation_id"] = installation.get("installation_id")
                summary["account_login"] = installation.get("account_login") or None
                summary["account_type"] = installation.get("account_type") or None
                installation_permissions = installation.get("permissions")
                if isinstance(installation_permissions, dict) and installation_permissions:
                    summary["permissions"] = dict(installation_permissions)
            except Exception:
                pass
    if errors:
        summary["error"] = redact_text("; ".join(errors))[:500]
    ok = (
        summary["configured"] is True
        and summary["token_obtained"] is True
        and summary["installation_id"] is not None
        and summary["error"] is None
    )
    payload = json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False)
    if args.json_out:
        out_path = Path(args.json_out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
