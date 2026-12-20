#!/usr/bin/env python3
"""Standalone v1.11 generalization benchmark for the v1.8 decision builder.

This script intentionally exercises only the existing v1.8 whole-module
generation path (no modular SQLite implementation). It runs a synthetic
scenario's initial build and change order in an isolated temporary workspace
against the existing model gateway environment configuration.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for entry in (str(ROOT), str(SRC)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from harness.builders.placeholder import PlaceholderBuilder
from harness.config import Settings
from harness.redaction import redact_text
from harness.runtime.model_gateway import ModelGateway
from harness.storage.database import Database
from harness.verification.behavior import evaluate_decision_source_behavior

REPORT_SCHEMA = "forge-v111-generalization-benchmark-v1"
TEST_SECRET = "whsec_dGVzdC1zZWNyZXQ="
DEFAULT_FIXTURES_DIR = ROOT / "tests" / "fixtures" / "v111"
DEFAULT_SCENARIOS = ("seed_vault", "starling_archive")


def _safe_error(value: Any, limit: int = 1200) -> str:
    return redact_text(str(value))[:limit]


def load_scenario(fixtures_dir: Path, scenario_id: str) -> dict[str, Any]:
    path = fixtures_dir / f"{scenario_id}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    for phase in ("initial", "change"):
        entry = data.get(phase)
        if not isinstance(entry, dict):
            raise ValueError(f"{path} is missing {phase}")
        if not isinstance(entry.get("order"), dict) or not isinstance(entry.get("mold"), dict):
            raise ValueError(f"{path} has invalid {phase} order/mold")
    return data


def _git_revision() -> dict[str, Any]:
    def run(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(ROOT), *args],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()

    status = run("status", "--porcelain")
    return {
        "head": run("rev-parse", "HEAD"),
        "branch": run("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(status),
        "changed_files": [line for line in status.splitlines() if line],
    }


def _gateway_summary() -> dict[str, Any]:
    try:
        gateway = ModelGateway(environ=os.environ, stage="build")
    except Exception as exc:
        return {"configured": False, "error": _safe_error(exc)}
    url = getattr(gateway, "_url", None)
    host = urlsplit(str(url)).hostname if isinstance(url, str) and url else None
    return {
        "configured": bool(getattr(gateway, "configured", False)),
        "model": getattr(gateway, "model", None),
        "provider": getattr(gateway, "provider", None),
        "build_max_output_tokens": getattr(gateway, "build_max_output_tokens", None),
        "endpoint_host": host,
        "uses_opencode": bool(gateway._uses_opencode())
        if callable(getattr(gateway, "_uses_opencode", None))
        else False,
    }


def _attempt_summary(metadata: dict[str, Any]) -> dict[str, Any]:
    attempts = metadata.get("attempts") if isinstance(metadata.get("attempts"), list) else []
    cleaned = []
    for attempt in attempts:
        if not isinstance(attempt, dict):
            continue
        cleaned.append(
            {
                "attempt": attempt.get("attempt"),
                "attempt_id": attempt.get("attempt_id"),
                "outcome": attempt.get("outcome"),
                "duration_ms": attempt.get("duration_ms"),
                "input_tokens": attempt.get("input_tokens"),
                "output_tokens": attempt.get("output_tokens"),
                "finish_reason": attempt.get("finish_reason"),
                "stop_reason": attempt.get("stop_reason"),
                "requested_max_tokens": attempt.get("requested_max_tokens"),
                "model": attempt.get("model"),
                "provider": attempt.get("provider"),
                "cost_usd": attempt.get("cost_usd"),
                "pricing_status": attempt.get("pricing_status"),
                "error": attempt.get("error"),
            }
        )
    return {
        "attempt_count": len(cleaned),
        "repair_attempts": metadata.get("repair_attempts", 0) or 0,
        "input_tokens": metadata.get("input_tokens"),
        "output_tokens": metadata.get("output_tokens"),
        "cost_usd": metadata.get("cost_usd"),
        "pricing_status": metadata.get("pricing_status"),
        "finish_reason": metadata.get("finish_reason"),
        "stop_reason": metadata.get("stop_reason"),
        "requested_max_tokens": metadata.get("requested_max_tokens"),
        "effective_max_tokens": metadata.get("effective_max_tokens"),
        "duration_ms": metadata.get("duration_ms"),
        "model": metadata.get("model"),
        "provider": metadata.get("provider"),
        "outcome": metadata.get("outcome"),
        "decision_sha256": metadata.get("decision_sha256"),
        "attempts": cleaned,
    }


def _behavior_summary(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "passed": bool(result.get("passed")),
        "errors": [str(item) for item in (result.get("errors") or [])],
        "rule_count": result.get("rule_count"),
        "covered_rule_count": result.get("covered_rule_count"),
        "covered_rule_ids": result.get("covered_rule_ids"),
        "uncovered_rule_ids": result.get("uncovered_rule_ids"),
        "failed_rule_ids": result.get("failed_rule_ids"),
        "critical_rule_ids": result.get("critical_rule_ids"),
        "untested_critical_rule_ids": result.get("untested_critical_rule_ids"),
        "meaningful_coverage": result.get("meaningful_coverage"),
        "change_detected": result.get("change_detected"),
        "trial_count": result.get("trial_count"),
        "probe_count": len(result.get("probes") or []),
        "rule_checks": [
            {
                "rule_id": check.get("rule_id"),
                "outcome": check.get("outcome"),
                "failures": check.get("failures"),
                "trial_count": len(check.get("trials") or []),
            }
            for check in (result.get("rule_checks") or [])
            if isinstance(check, dict)
        ],
    }


def _db_model_calls(db: Database) -> list[dict[str, Any]]:
    """Return recorded model_calls rows synchronously via sqlite3."""
    import sqlite3

    connection = sqlite3.connect(db.path)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT attempt_id, model, provider, input_tokens, output_tokens, cost_usd, "
            "pricing_status, outcome, finish_reason, stop_reason, requested_max_tokens, "
            "duration_ms FROM model_calls WHERE stage = 'build' ORDER BY id"
        ).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.Error:
        return []
    finally:
        connection.close()


async def _open_workspace(root: Path, scenario_id: str) -> dict[str, Any]:
    workspace_dir = Path(tempfile.mkdtemp(prefix=f"{scenario_id}-", dir=str(root)))
    workdir = workspace_dir / "work"
    workdir.mkdir(parents=True)
    settings = Settings(
        _env_file=None,
        SIMHOURS_WORKDIR=str(workdir),
        SIMHOURS_REGISTRATION_SECRET=TEST_SECRET,
    )
    settings.ensure_dirs()
    db = Database(settings.db_path)
    await db.initialize()
    return {"root": workspace_dir, "workdir": workdir, "settings": settings, "db": db}


async def _run_phase(
    workspace: dict[str, Any],
    *,
    scenario: dict[str, Any],
    phase_name: str,
    version: str,
    order: dict[str, Any],
    mold: dict[str, Any],
    previous_release: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    db: Database = workspace["db"]
    builder = PlaceholderBuilder(workspace["settings"], db)
    product_id = str(order["product_id"])
    started = time.perf_counter()
    phase: dict[str, Any] = {
        "phase": phase_name,
        "version": version,
        "order_id": order.get("order_id"),
        "product_id": product_id,
        "status": "failed",
    }
    release: dict[str, Any] | None = None
    try:
        await db.ensure_run(order["run_id"])
        await db.save_mold(
            product_id=product_id,
            version=version,
            content=copy.deepcopy(mold),
        )
        release = await builder.build(copy.deepcopy(order), previous_release)
        phase["status"] = "succeeded"
    except Exception as exc:
        phase["error"] = _safe_error(f"{type(exc).__name__}: {exc}")
    phase["duration_ms"] = int(round((time.perf_counter() - started) * 1000))
    phase["model_calls_db"] = _db_model_calls(db)
    if release is not None:
        metadata = release.get("codegen") if isinstance(release.get("codegen"), dict) else {}
        phase["release"] = {
            "version": release.get("version"),
            "commit_sha": release.get("commit_sha"),
            "decision_sha256": release.get("decision_sha256"),
            "manifest": release.get("manifest"),
            "codegen": _attempt_summary(metadata),
        }
        repo_path = workspace["settings"].products_dir / product_id
        decision_path = repo_path / "app" / "decision.py"
        source = decision_path.read_text(encoding="utf-8") if decision_path.is_file() else ""
        if source:
            phase["decision_source_bytes"] = len(source.encode("utf-8"))
            try:
                behavior = await asyncio.to_thread(
                    evaluate_decision_source_behavior,
                    source,
                    mold=copy.deepcopy(mold),
                    product_id=product_id,
                    version=version,
                    order=copy.deepcopy(order),
                )
                phase["behavioral_verification"] = _behavior_summary(behavior)
            except Exception as exc:
                phase["behavioral_verification"] = {
                    "passed": False,
                    "errors": [_safe_error(exc)],
                }
        phase["product_repo"] = str(repo_path)
    return phase, release


async def run_benchmark(
    *,
    fixture_ids: list[str],
    fixtures_dir: Path,
    workspace_root: Path,
) -> dict[str, Any]:
    workspace_root.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "revision": _git_revision(),
        "gateway": _gateway_summary(),
        "fixtures_dir": str(fixtures_dir),
        "workspace_root": str(workspace_root),
        "scenarios": [],
        "ok": True,
        "errors": [],
    }
    for scenario_id in fixture_ids:
        scenario = load_scenario(fixtures_dir, scenario_id)
        workspace = await _open_workspace(workspace_root, scenario_id)
        scenario_report: dict[str, Any] = {
            "id": scenario_id,
            "label": scenario.get("label"),
            "synthetic": scenario.get("synthetic"),
            "workspace": str(workspace["root"]),
        }
        try:
            initial = scenario["initial"]
            initial_phase, release_v1 = await _run_phase(
                workspace,
                scenario=scenario,
                phase_name="initial",
                version=str(initial["version"]),
                order=copy.deepcopy(initial["order"]),
                mold=copy.deepcopy(initial["mold"]),
                previous_release=None,
            )
            scenario_report["initial"] = initial_phase
            if initial_phase["status"] != "succeeded" or release_v1 is None:
                scenario_report["change"] = {
                    "phase": "change",
                    "status": "skipped",
                    "reason": "initial build failed",
                }
                report["errors"].append(f"{scenario_id}/initial failed")
            else:
                change = scenario["change"]
                change_phase, _ = await _run_phase(
                    workspace,
                    scenario=scenario,
                    phase_name="change",
                    version=str(change["version"]),
                    order=copy.deepcopy(change["order"]),
                    mold=copy.deepcopy(change["mold"]),
                    previous_release=release_v1,
                )
                scenario_report["change"] = change_phase
                if change_phase["status"] != "succeeded":
                    report["errors"].append(f"{scenario_id}/change failed")
        finally:
            await workspace["db"].close()
        report["scenarios"].append(scenario_report)
    report["ok"] = not report["errors"]
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", action="append", default=None)
    parser.add_argument("--fixtures-dir", default=str(DEFAULT_FIXTURES_DIR))
    parser.add_argument("--workspace-root", required=True)
    parser.add_argument("--json-out", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    fixture_ids = list(args.scenario) if args.scenario else list(DEFAULT_SCENARIOS)
    report = asyncio.run(
        run_benchmark(
            fixture_ids=fixture_ids,
            fixtures_dir=Path(args.fixtures_dir).expanduser().resolve(),
            workspace_root=Path(args.workspace_root).expanduser().resolve(),
        )
    )
    out_path = Path(args.json_out).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
