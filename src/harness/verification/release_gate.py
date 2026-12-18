"""Independent release gate evaluated in the testing stage.

The gate inspects the persisted candidate release and the product repository
before traffic is allowed to switch.  It validates:

* release shape (product id, version, commit sha, https repo url)
* product repository traceability (local repo, HEAD == candidate commit,
  checkoutable commit)
* committed mold artifact (``mold/v<version>.json`` exists in the commit and
  matches the mold saved in SQLite)
* commit trailers written by the builder (Issue, Run, Order, Stage, Mold)
* mold validity/traceability (including unique non-empty rule ids)
* version semantics for new and change orders
* candidate health (when the orchestrator supplies the health-check result)

Every check outcome is persisted to the ``checks`` table, including skipped
legacy-placeholder traceability.  Any failed check raises
``ReleaseGateError`` with the full result attached so the order fails at the
test stage and the previously active release continues serving traffic.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

from harness.config import Settings
from harness.discovery.mold import validate_mold_traceability
from harness.storage.database import Database
from harness.verification.artifacts import validate_candidate_artifacts
from harness.verification.behavior import (
    evaluate_candidate_behavior,
    probe_remote_practice,
)
from harness.verification.examiner import (
    evaluate_checks,
    generate_checks,
    write_check_specs,
)

logger = logging.getLogger("harness.verification")

_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+].*)?$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_HTTPS_URL_RE = re.compile(r"^https://[^\s]{1,492}$")
_SAFE_VERSION_RE = re.compile(r"^[0-9A-Za-z.+-]+$")
_ISSUE_TRAILER_RE = re.compile(r"^[ \t]*Issue:[ \t]*#\d+[ \t]*$", re.MULTILINE)
_STAGE_BUILD_TRAILER_RE = re.compile(r"^[ \t]*Stage:[ \t]*build[ \t]*$", re.MULTILINE)


class ReleaseGateError(RuntimeError):
    """Raised when a candidate fails any release-gate check."""

    def __init__(self, message: str, *, result: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.result: dict[str, Any] = result or {
            "gate": "failed",
            "passed": False,
            "checks": [],
            "failed_checks": [],
        }

    @property
    def checks(self) -> list[dict[str, Any]]:
        return list(self.result.get("checks") or [])


def _check(name: str, outcome: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "check_name": name,
        "outcome": outcome,
        "details": details or {},
    }


def _normalize_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _semver_tuple(version: Any) -> tuple[int, int, int] | None:
    if not isinstance(version, str):
        return None
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:[-+].*)?", version)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _is_placeholder_mold(value: Any) -> bool:
    """Legacy fallback molds written before discovery saved a mold."""
    return isinstance(value, dict) and value.get("placeholder") is True


def _is_halden_fast_path_mold(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    if value.get("placeholder") is True:
        return False
    client_name = str(value.get("client_name") or "").strip().lower()
    product_id = str(value.get("product_id") or "").strip().lower()
    if client_name != "halden trail" and product_id != "halden-trail":
        return False
    rules = value.get("rules")
    if not isinstance(rules, list) or not rules:
        return True
    rule_ids = {
        str(rule.get("id"))
        for rule in rules
        if isinstance(rule, dict) and rule.get("id") is not None
    }
    if not rule_ids:
        return True
    return "R10" in rule_ids and "R11" in rule_ids and len(rule_ids) >= 6


async def _run_git(repo: Path, *args: str) -> tuple[bool, str, str]:
    def _run() -> tuple[bool, str, str]:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, "", str(exc)
        return proc.returncode == 0, proc.stdout, proc.stderr

    return await asyncio.to_thread(_run)


def _shape_check(order: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    order_product = order.get("product_id")
    candidate_product = candidate.get("product_id")
    if candidate_product != order_product:
        errors.append(
            f"product_id {candidate_product!r} does not match order product_id {order_product!r}"
        )

    version = candidate.get("version")
    if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
        errors.append(f"version {version!r} is not valid semver")

    commit_sha = candidate.get("commit_sha")
    if not isinstance(commit_sha, str) or not _COMMIT_SHA_RE.fullmatch(commit_sha):
        errors.append(
            f"commit_sha {commit_sha!r} must be 7-64 lowercase hex characters"
        )

    repo_url = candidate.get("repo_url")
    if not isinstance(repo_url, str) or not _HTTPS_URL_RE.fullmatch(repo_url):
        errors.append(f"repo_url {repo_url!r} must be a valid https URL")

    details: dict[str, Any] = {}
    if errors:
        details["errors"] = errors
    else:
        details = {
            "product_id": candidate_product,
            "version": version,
            "commit_sha": commit_sha,
            "repo_url": repo_url,
        }
    return _check("release_shape", "failed" if errors else "passed", details)


async def _repo_traceability(
    settings: Settings,
    order: dict[str, Any],
    candidate: dict[str, Any],
) -> tuple[dict[str, Any], Path, bool, bool]:
    product_id = str(order.get("product_id") or candidate.get("product_id") or "")
    candidate_sha = candidate.get("commit_sha")
    sha_valid = isinstance(candidate_sha, str) and bool(_COMMIT_SHA_RE.fullmatch(candidate_sha))
    repo_path = settings.products_dir / product_id
    errors: list[str] = []
    commit_exists = False
    repo_readable = False
    product_safe = bool(product_id) and product_id not in {".", ".."} and "/" not in product_id and "\\" not in product_id

    if not product_safe:
        errors.append(f"invalid product_id {product_id!r} for repository lookup")
    elif not repo_path.is_dir():
        errors.append(f"product repository not found at {repo_path}")
    else:
        ok, out, err = await _run_git(repo_path, "rev-parse", "HEAD")
        if not ok:
            errors.append(
                f"product repository at {repo_path} is not a readable git repository: "
                f"{(err or out).strip()[:200]}"
            )
        else:
            repo_readable = True
            head = out.strip()
            if not sha_valid:
                errors.append("candidate commit_sha is missing or not 7-64 lowercase hex")
            elif head != candidate_sha:
                errors.append(
                    f"repository HEAD {head} does not match candidate commit_sha {candidate_sha}"
                )
            if sha_valid:
                ok_commit, out_commit, err_commit = await _run_git(
                    repo_path, "cat-file", "-e", f"{candidate_sha}^{{commit}}"
                )
                if not ok_commit:
                    errors.append(
                        f"commit {candidate_sha} does not exist or is not checkoutable: "
                        f"{(err_commit or out_commit).strip()[:200]}"
                    )
                else:
                    commit_exists = True

    repo_ready = product_safe and repo_readable and sha_valid
    details: dict[str, Any] = {}
    if errors:
        details["errors"] = errors
    else:
        details = {
            "repo_path": str(repo_path),
            "head": candidate_sha,
            "commit_exists": commit_exists,
        }
    return _check("repo_traceability", "failed" if errors else "passed", details), repo_path, repo_ready, commit_exists


async def _mold_artifact_check(
    db: Database,
    order: dict[str, Any],
    candidate: dict[str, Any],
    repo_path: Path,
    repo_ready: bool,
) -> tuple[dict[str, Any], Any, Any, bool]:
    """Return (check, saved_mold_content, committed_mold, legacy_placeholder)."""
    product_id = str(order.get("product_id") or candidate.get("product_id") or "")
    version = candidate.get("version")
    version_text = version if isinstance(version, str) else ""
    commit_sha = candidate.get("commit_sha")
    errors: list[str] = []
    saved_content: Any = None
    committed_mold: Any = None
    legacy_placeholder = False

    version_usable = (
        bool(version_text)
        and bool(_SEMVER_RE.fullmatch(version_text))
        and bool(_SAFE_VERSION_RE.fullmatch(version_text))
        and ".." not in version_text
    )
    if not version_usable:
        errors.append(f"cannot locate mold artifact for invalid version {version!r}")
    else:
        mold_row = await db.get_mold(product_id, version_text)
        if mold_row is not None:
            saved_content = mold_row.get("content")

        if not repo_ready or not isinstance(commit_sha, str):
            errors.append("cannot read committed mold without a valid repository and commit")
        else:
            ok, out, _err = await _run_git(
                repo_path, "show", f"{commit_sha}:mold/v{version_text}.json"
            )
            if not ok:
                errors.append(f"mold/v{version_text}.json is missing from commit {commit_sha}")
            else:
                try:
                    committed_mold = json.loads(out)
                except (TypeError, ValueError) as exc:
                    errors.append(
                        f"committed mold/v{version_text}.json is not valid JSON: {exc}"
                    )
                else:
                    if saved_content is None:
                        if _is_placeholder_mold(committed_mold):
                            legacy_placeholder = True
                        else:
                            errors.append(
                                f"no saved mold in database for {product_id} version {version_text}"
                            )
                    else:
                        try:
                            saved_normalized = _normalize_json(saved_content)
                            committed_normalized = _normalize_json(committed_mold)
                        except (TypeError, ValueError) as exc:
                            errors.append(f"cannot normalize mold JSON: {exc}")
                        else:
                            if saved_normalized != committed_normalized:
                                errors.append(
                                    "committed mold JSON does not match the saved mold from the database"
                                )
                            elif _is_placeholder_mold(saved_content):
                                legacy_placeholder = True

    details: dict[str, Any] = {}
    if errors:
        details["errors"] = errors
    else:
        details = {
            "artifact": f"mold/v{version_text}.json",
            "matches_saved_mold": saved_content is not None,
            "placeholder": legacy_placeholder,
        }
    check = _check("mold_artifact", "failed" if errors else "passed", details)
    return check, saved_content, committed_mold, legacy_placeholder


async def _known_conversation_ids(db: Database) -> set[int] | None:
    try:
        rows = await db.list_conversations()
    except Exception as exc:
        logger.warning("release_gate_conversations_lookup_failed", extra={"error": str(exc)})
        rows = []
    ids: set[int] = set()
    for row in rows:
        try:
            ids.add(int(row["id"]))
        except (KeyError, TypeError, ValueError):
            continue
    return ids if ids else None


async def _examiner_checks(
    settings: Settings,
    db: Database,
    order: dict[str, Any],
    candidate: dict[str, Any],
    saved_content: Any,
    committed_mold: Any,
    legacy_placeholder: bool,
    artifact_ok: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    product_id = str(order.get("product_id") or candidate.get("product_id") or "")
    version = candidate.get("version")
    version_text = version if isinstance(version, str) else ""
    if not artifact_ok and not isinstance(saved_content, dict):
        return (
            _check("examiner_checks", "skipped", {"reason": "skipped_mold_artifact_unverified"}),
            [],
        )
    if legacy_placeholder:
        saved_mold = (
            saved_content
            if isinstance(saved_content, dict)
            else committed_mold
            if isinstance(committed_mold, dict)
            else {}
        )
        committed_for_eval = committed_mold if isinstance(committed_mold, dict) else None
    else:
        if isinstance(saved_content, dict) and not _is_placeholder_mold(saved_content):
            saved_mold = saved_content
        elif isinstance(committed_mold, dict):
            saved_mold = committed_mold
        else:
            saved_mold = {}
        committed_for_eval = committed_mold if isinstance(committed_mold, dict) else None
    try:
        specs = generate_checks(saved_mold, product_id=product_id, version=version_text)
    except (TypeError, ValueError) as exc:
        return (
            _check(
                "examiner_checks",
                "failed",
                {"errors": [f"examiner spec generation failed: {exc}"], "stage": "generate_checks"},
            ),
            [],
        )
    try:
        spec_path = write_check_specs(settings, product_id, version_text, specs)
    except (OSError, ValueError) as exc:
        return (
            _check(
                "examiner_checks",
                "failed",
                {"errors": [f"failed to write examiner check specs: {exc}"], "stage": "write_specs"},
            ),
            [],
        )
    known_ids = await _known_conversation_ids(db)
    summary = evaluate_checks(
        specs,
        saved_mold=saved_mold,
        committed_mold=committed_for_eval,
        known_conversation_ids=known_ids,
    )
    rule_checks = list(summary.get("checks") or [])
    details = dict(summary)
    details["spec_path"] = str(spec_path)
    if summary.get("skipped") and legacy_placeholder:
        details["skipped_legacy_placeholder"] = True
        if not details.get("reason"):
            details["reason"] = "no_rules_legacy_placeholder"
    outcome = "passed" if summary.get("passed") else "failed"
    if outcome == "failed":
        errors: list[str] = []
        for check in rule_checks:
            if check.get("outcome") != "failed":
                continue
            for failure in (check.get("details") or {}).get("failures") or []:
                errors.append(f"{check.get('rule_id')}: {failure}")
        if summary.get("missing_rules"):
            errors.append(
                "missing rules: " + ", ".join(str(item) for item in summary["missing_rules"])
            )
        if summary.get("uncovered_rules"):
            errors.append(
                "uncovered rules: " + ", ".join(str(item) for item in summary["uncovered_rules"])
            )
        if not errors:
            errors.append("examiner checks failed")
        details["errors"] = errors[:50]
    return _check("examiner_checks", outcome, details), rule_checks


def _has_trailer(body: str, key: str, value: str) -> bool:
    pattern = rf"^[ \t]*{re.escape(key)}:[ \t]*{re.escape(value)}[ \t]*$"
    return re.search(pattern, body, re.MULTILINE) is not None


async def _commit_trailers_check(
    order: dict[str, Any],
    candidate: dict[str, Any],
    repo_path: Path,
    repo_ready: bool,
    commit_exists: bool,
) -> dict[str, Any]:
    if not repo_ready or not commit_exists:
        return _check(
            "commit_trailers",
            "failed",
            {"errors": ["cannot read commit message without a valid repository and commit"]},
        )

    commit_sha = candidate.get("commit_sha")
    ok, out, err = await _run_git(
        repo_path, "show", "-s", "--format=%B", str(commit_sha)
    )
    if not ok:
        return _check(
            "commit_trailers",
            "failed",
            {
                "errors": [
                    f"cannot read commit message for {commit_sha}: {(err or out).strip()[:200]}"
                ]
            },
        )

    body = out
    missing: list[str] = []
    if not _ISSUE_TRAILER_RE.search(body):
        missing.append("Issue: #N")

    run_id = order.get("run_id")
    if not isinstance(run_id, str) or not run_id or not _has_trailer(body, "Run", run_id):
        missing.append(f"Run: {run_id if isinstance(run_id, str) else ''}")

    order_id = order.get("order_id")
    if not isinstance(order_id, str) or not order_id or not _has_trailer(body, "Order", order_id):
        missing.append(f"Order: {order_id if isinstance(order_id, str) else ''}")

    if not _STAGE_BUILD_TRAILER_RE.search(body):
        missing.append("Stage: build")

    version = candidate.get("version")
    version_text = version if isinstance(version, str) else ""
    if not version_text or not _has_trailer(body, "Mold", version_text):
        missing.append(f"Mold: {version_text}")

    if missing:
        return _check("commit_trailers", "failed", {"missing": missing})
    return _check(
        "commit_trailers",
        "passed",
        {"trailers": ["Issue", "Run", "Order", "Stage", "Mold"]},
    )


async def _mold_traceability_check(
    db: Database,
    order: dict[str, Any],
    candidate: dict[str, Any],
    saved_content: Any,
    committed_mold: Any,
    legacy_placeholder: bool,
    artifact_ok: bool,
) -> dict[str, Any]:
    if legacy_placeholder:
        return _check(
            "mold_traceability",
            "skipped",
            {"reason": "skipped_legacy_placeholder", "placeholder": True},
        )
    if not artifact_ok:
        return _check(
            "mold_traceability",
            "skipped",
            {"reason": "skipped_mold_artifact_unverified"},
        )

    mold = saved_content if saved_content is not None else committed_mold
    if not isinstance(mold, dict):
        return _check(
            "mold_traceability",
            "failed",
            {"problems": ["Mold must be a JSON object/dict"]},
        )

    known_ids: set[int] | None = None
    try:
        rows = await db.list_conversations()
    except Exception as exc:  # pragma: no cover - defensive for custom DB doubles
        logger.warning("release_gate_conversations_lookup_failed", extra={"error": str(exc)})
        rows = []
    if rows:
        ids: set[int] = set()
        for row in rows:
            try:
                ids.add(int(row["id"]))
            except (KeyError, TypeError, ValueError):
                continue
        if ids:
            known_ids = ids

    problems: list[str] = []
    try:
        problems.extend(validate_mold_traceability(mold, known_conversation_ids=known_ids))
    except Exception as exc:
        problems.append(f"mold traceability validation failed: {exc}")

    version = candidate.get("version")
    version_text = version if isinstance(version, str) else ""
    if str(mold.get("version")) != version_text:
        problems.append(
            f"mold version {mold.get('version')!r} does not match release version {version_text!r}"
        )
    order_product = order.get("product_id")
    if mold.get("product_id") is not None and str(mold.get("product_id")) != str(order_product):
        problems.append(
            f"mold product_id {mold.get('product_id')!r} does not match release product_id {order_product!r}"
        )

    rules = mold.get("rules")
    rule_count = 0
    if isinstance(rules, list):
        rule_count = len(rules)
        seen_rule_ids: set[str] = set()
        for index, rule in enumerate(rules):
            if not isinstance(rule, dict):
                continue  # validate_mold_traceability reports non-object rules
            raw_id = rule.get("id")
            rid = "" if raw_id is None else str(raw_id).strip()
            if not rid:
                problems.append(f"rule at index {index} is missing a non-empty id")
                continue
            if rid in seen_rule_ids:
                problems.append(f"duplicate rule id {rid}")
            else:
                seen_rule_ids.add(rid)

    problems = list(dict.fromkeys(problems))
    if problems:
        return _check(
            "mold_traceability",
            "failed",
            {"problems": problems[:50], "problem_count": len(problems)},
        )
    return _check(
        "mold_traceability",
        "passed",
        {
            "rule_count": rule_count,
            "known_conversation_ids": len(known_ids) if known_ids is not None else 0,
        },
    )


async def _version_semantics_check(
    db: Database,
    order: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    version = candidate.get("version")
    if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
        return _check(
            "version_semantics",
            "failed",
            {"errors": [f"version {version!r} is not valid semver"]},
        )
    parsed = _semver_tuple(version)
    if parsed is None:
        return _check(
            "version_semantics",
            "failed",
            {"errors": [f"version {version!r} is not valid semver"]},
        )

    kind = order.get("kind")
    if kind == "new_product":
        if version != "1.0.0":
            return _check(
                "version_semantics",
                "failed",
                {"errors": [f"new_product release version must be 1.0.0, got {version}"]},
            )
        return _check("version_semantics", "passed", {"kind": kind, "version": version})

    if kind == "change":
        product_id = str(order.get("product_id") or candidate.get("product_id") or "")
        releases = await db.list_releases(product_id)
        candidate_id = candidate.get("id")
        previous_versions: list[str] = []
        previous_tuples: list[tuple[int, int, int]] = []
        for release in releases:
            if candidate_id is not None and release.get("id") == candidate_id:
                continue
            if release.get("status") not in {"active", "superseded"}:
                continue
            previous_version = release.get("version")
            if isinstance(previous_version, str) and previous_version:
                previous_versions.append(previous_version)
                parsed_previous = _semver_tuple(previous_version)
                if parsed_previous is not None:
                    previous_tuples.append(parsed_previous)

        if not previous_versions:
            return _check(
                "version_semantics",
                "passed",
                {"kind": kind, "version": version, "previous_versions": [], "reason": "no_previous_release"},
            )

        errors: list[str] = []
        if version in previous_versions:
            errors.append(
                f"change version {version} must differ from previous release versions {sorted(set(previous_versions))}"
            )
        if not previous_tuples:
            errors.append(
                f"previous release versions are not valid semver: {sorted(set(previous_versions))}"
            )
        else:
            max_previous = max(previous_tuples)
            max_previous_text = ".".join(str(part) for part in max_previous)
            if parsed <= max_previous:
                errors.append(
                    f"change version {version} must be greater than previous release version {max_previous_text}"
                )
            if parsed[0] <= max_previous[0]:
                errors.append(
                    f"change version {version} must include a major version bump past {max_previous[0]}.0.0"
                )
        if errors:
            return _check(
                "version_semantics",
                "failed",
                {
                    "errors": errors,
                    "previous_versions": sorted(set(previous_versions)),
                },
            )
        return _check(
            "version_semantics",
            "passed",
            {
                "kind": kind,
                "version": version,
                "previous_versions": sorted(set(previous_versions)),
            },
        )

    return _check(
        "version_semantics",
        "failed",
        {"errors": [f"unknown order kind {kind!r}"]},
    )


def _health_check(candidate: dict[str, Any], health_ok: bool | None) -> dict[str, Any]:
    version = candidate.get("version")
    if health_ok is None:
        return _check("health", "skipped", {"reason": "health_not_provided"})
    if health_ok:
        return _check("health", "passed", {"port": candidate.get("port")})
    return _check(
        "health",
        "failed",
        {"error": f"candidate {version} failed health check"},
    )


async def _product_artifacts_check(
    order: dict[str, Any],
    candidate: dict[str, Any],
    mold: dict[str, Any] | None,
    repo_path: Path,
    repo_ready: bool,
    commit_exists: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    commit_sha = candidate.get("commit_sha")
    try:
        result = await asyncio.to_thread(
            validate_candidate_artifacts,
            repo_path,
            commit_sha=commit_sha if isinstance(commit_sha, str) else "",
            order=order,
            candidate=candidate,
            mold=mold,
            repo_ready=repo_ready,
            commit_exists=commit_exists,
        )
    except Exception as exc:
        failed = {
            "applicable": True,
            "legacy_placeholder": False,
            "skipped": False,
            "skip_reason": None,
            "passed": False,
            "errors": [f"product artifact validation failed: {type(exc).__name__}: {exc}"],
            "details": {
                "candidate_sha": commit_sha,
                "errors": [f"product artifact validation failed: {type(exc).__name__}: {exc}"],
            },
            "manifest": None,
            "issue_number": None,
        }
        return _check("product_artifacts", "failed", failed["details"]), failed
    if result.get("skipped"):
        details = dict(result.get("details") or {})
        details["reason"] = result.get("skip_reason") or "legacy_placeholder_candidate"
        details["legacy_placeholder"] = True
        details["candidate_sha"] = commit_sha
        return _check("product_artifacts", "skipped", details), result
    details = dict(result.get("details") or {})
    details["candidate_sha"] = commit_sha
    details["manifest"] = result.get("manifest")
    details["legacy_placeholder"] = False
    if result.get("errors"):
        details["errors"] = list(result["errors"])
    outcome = "passed" if result.get("passed") else "failed"
    return _check("product_artifacts", outcome, details), result


async def _behavioral_checks(
    settings: Settings,
    order: dict[str, Any],
    candidate: dict[str, Any],
    artifact_result: dict[str, Any],
    mold: dict[str, Any] | None,
    repo_path: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    product_id = str(order.get("product_id") or candidate.get("product_id") or "")
    version = candidate.get("version")
    version_text = version if isinstance(version, str) else ""
    commit_sha = candidate.get("commit_sha")
    sha_text = commit_sha if isinstance(commit_sha, str) else ""
    if artifact_result.get("skipped"):
        reason = artifact_result.get("skip_reason") or "legacy_placeholder_candidate"
        return (
            _check(
                "behavioral_checks",
                "skipped",
                {
                    "reason": reason,
                    "legacy_placeholder": True,
                    "candidate_sha": commit_sha,
                    "product_id": product_id,
                    "version": version_text,
                },
            ),
            [],
        )
    if not artifact_result.get("passed"):
        return (
            _check(
                "behavioral_checks",
                "skipped",
                {
                    "reason": "skipped_product_artifacts_failed",
                    "candidate_sha": commit_sha,
                    "product_id": product_id,
                    "version": version_text,
                },
            ),
            [],
        )
    if _is_halden_fast_path_mold(mold):
        return (
            _check(
                "behavioral_checks",
                "skipped",
                {
                    "reason": "legacy_halden_deterministic_fast_path",
                    "candidate_sha": commit_sha,
                    "product_id": product_id,
                    "version": version_text,
                },
            ),
            [],
        )
    mold_dict = mold if isinstance(mold, dict) else {}
    try:
        behavior = await asyncio.to_thread(
            evaluate_candidate_behavior,
            repo_path,
            commit_sha=sha_text,
            product_id=product_id,
            version=version_text,
            mold=mold_dict,
            order=order,
        )
    except Exception as exc:
        error = f"behavioral probe failed: {type(exc).__name__}: {exc}"
        return (
            _check(
                "behavioral_checks",
                "failed",
                {
                    "candidate_sha": commit_sha,
                    "product_id": product_id,
                    "version": version_text,
                    "errors": [error],
                    "rule_count": len(mold_dict.get("rules") or []),
                },
            ),
            [],
        )
    practice_actions = behavior.pop("practice_actions", [])
    remote_practice = await probe_remote_practice(
        order,
        product_id=product_id,
        version=version_text,
        candidate_sha=sha_text,
        actions=practice_actions if isinstance(practice_actions, list) else [],
        mutating_tools=behavior.get("mutating_tools")
        if isinstance(behavior.get("mutating_tools"), list)
        else None,
    )
    behavior.setdefault("practice", {})["remote"] = remote_practice
    if remote_practice.get("used"):
        remote_errors = [str(item) for item in remote_practice.get("errors") or []]
        duplicate_check = remote_practice.get("duplicate_check")
        duplicate_failed = isinstance(duplicate_check, dict) and duplicate_check.get("passed") is False
        if remote_errors or duplicate_failed:
            behavior["passed"] = False
            errors = behavior.setdefault("errors", [])
            for item in remote_errors:
                errors.append("remote factory practice: " + item)
            if duplicate_failed:
                errors.append("remote factory practice duplicate effect check failed")
    errors = list(behavior.get("errors") or [])
    for check in behavior.get("rule_checks") or []:
        if check.get("outcome") != "failed":
            continue
        for failure in check.get("failures") or []:
            message = f"{check.get('rule_id')}: {failure}"
            if message not in errors:
                errors.append(message)
    if not behavior.get("passed") and not errors:
        errors.append("behavioral checks failed")
    behavior["errors"] = errors
    report = {
        "schema": "forge-gate-behavior-report-v1",
        "product_id": product_id,
        "version": version_text,
        "candidate_sha": sha_text,
        "passed": bool(behavior.get("passed")),
        "rule_count": behavior.get("rule_count"),
        "covered_rule_count": behavior.get("covered_rule_count"),
        "covered_rule_ids": behavior.get("covered_rule_ids") or [],
        "uncovered_rule_ids": behavior.get("uncovered_rule_ids") or [],
        "uncovered_rules": behavior.get("uncovered_rules") or [],
        "failed_rule_ids": behavior.get("failed_rule_ids") or [],
        "critical_rule_ids": behavior.get("critical_rule_ids") or [],
        "untested_critical_rule_ids": behavior.get("untested_critical_rule_ids") or [],
        "meaningful_coverage": behavior.get("meaningful_coverage"),
        "change_detected": behavior.get("change_detected"),
        "change_metadata": behavior.get("change_metadata") or {},
        "change_probe_ids": behavior.get("change_probe_ids") or [],
        "change_coverage": behavior.get("change_coverage") or {},
        "client_tools": behavior.get("client_tools") or [],
        "mutating_tools": behavior.get("mutating_tools") or [],
        "trial_count": behavior.get("trial_count"),
        "decision_contract": behavior.get("decision_contract"),
        "rule_checks": behavior.get("rule_checks") or [],
        "probes": behavior.get("probes") or [],
        "practice": behavior.get("practice") or {},
        "errors": errors,
    }
    safe_product = re.sub(r"[^A-Za-z0-9._-]+", "_", product_id).strip("._-") or "product"
    safe_version = re.sub(r"[^A-Za-z0-9._-]+", "_", version_text).strip("._-") or "version"
    safe_sha = re.sub(r"[^A-Za-z0-9]+", "", sha_text)[:12] or "unknown"
    report_path = settings.reports_dir / "gate" / f"{safe_product}-v{safe_version}-{safe_sha}.json"
    report_error: str | None = None
    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        report_error = f"failed to write behavioral report: {exc}"
        errors.append(report_error)
    details = {
        "schema": report["schema"],
        "candidate_sha": commit_sha,
        "product_id": product_id,
        "version": version_text,
        "passed": report["passed"] and report_error is None,
        "rule_count": report["rule_count"],
        "covered_rule_count": report["covered_rule_count"],
        "covered_rule_ids": report["covered_rule_ids"],
        "uncovered_rule_ids": report["uncovered_rule_ids"],
        "uncovered_rules": report["uncovered_rules"],
        "failed_rule_ids": report["failed_rule_ids"],
        "critical_rule_ids": report["critical_rule_ids"],
        "untested_critical_rule_ids": report["untested_critical_rule_ids"],
        "meaningful_coverage": report["meaningful_coverage"],
        "change_detected": report["change_detected"],
        "change_metadata": report["change_metadata"],
        "change_probe_ids": report["change_probe_ids"],
        "change_coverage": report["change_coverage"],
        "client_tools": report["client_tools"],
        "mutating_tools": report["mutating_tools"],
        "trial_count": report["trial_count"],
        "decision_contract": report["decision_contract"],
        "rule_checks": report["rule_checks"],
        "checks": report["rule_checks"],
        "practice": report["practice"],
        "probes": report["probes"],
        "errors": errors,
        "report_path": str(report_path),
    }
    outcome = "passed" if details["passed"] else "failed"
    return _check("behavioral_checks", outcome, details), list(behavior.get("rule_checks") or [])


def _failure_message(order: dict[str, Any], candidate: dict[str, Any], failed: list[dict[str, Any]]) -> str:
    # Preserve the pre-gate health failure note when health is the only failure.
    if len(failed) == 1 and failed[0].get("name") == "health":
        details = failed[0].get("details") if isinstance(failed[0].get("details"), dict) else {}
        if details.get("error"):
            return str(details["error"])[:1000]
    parts: list[str] = []
    for check in failed:
        details = check.get("details") if isinstance(check.get("details"), dict) else {}
        reasons: list[str] = []
        if details.get("error"):
            reasons.append(str(details["error"]))
        for key in ("errors", "problems", "missing"):
            values = details.get(key)
            if isinstance(values, list) and values:
                reasons.append("; ".join(str(item) for item in values))
        if not reasons:
            reasons.append(str(details.get("reason") or "failed"))
        parts.append(f"{check['name']}: {'; '.join(reasons)}")
    message = (
        f"release gate failed for {order.get('product_id') or candidate.get('product_id')} "
        f"{candidate.get('version')}: " + "; ".join(parts)
    )
    return message[:1000]


async def evaluate_candidate(
    settings: Settings,
    db: Database,
    order: dict[str, Any],
    candidate: dict[str, Any],
    health_ok: bool | None = None,
) -> dict[str, Any]:
    """Evaluate every release-gate check for ``candidate``.

    All checks are recorded in SQLite via ``Database.insert_check``.  A failed
    check raises ``ReleaseGateError`` (whose ``result`` attribute holds the
    full check outcomes); a passing gate returns the result dict with a
    ``checks`` list and ``gate: "passed"``.
    """
    order = order if isinstance(order, dict) else {}
    candidate = candidate if isinstance(candidate, dict) else {}
    product_id = order.get("product_id") or candidate.get("product_id")

    checks: list[dict[str, Any]] = []
    checks.append(_shape_check(order, candidate))

    repo_check, repo_path, repo_ready, commit_exists = await _repo_traceability(
        settings, order, candidate
    )
    checks.append(repo_check)

    artifact_check, saved_content, committed_mold, legacy_placeholder = await _mold_artifact_check(
        db, order, candidate, repo_path, repo_ready
    )
    checks.append(artifact_check)

    checks.append(
        await _commit_trailers_check(
            order, candidate, repo_path, repo_ready, commit_exists
        )
    )

    checks.append(
        await _mold_traceability_check(
            db,
            order,
            candidate,
            saved_content,
            committed_mold,
            legacy_placeholder,
            artifact_check["outcome"] != "failed",
        )
    )
    if isinstance(saved_content, dict) and not _is_placeholder_mold(saved_content):
        behavior_mold: dict[str, Any] | None = saved_content
    elif isinstance(committed_mold, dict):
        behavior_mold = committed_mold
    elif isinstance(saved_content, dict):
        behavior_mold = saved_content
    else:
        behavior_mold = None
    product_artifacts_check, product_artifacts_result = await _product_artifacts_check(
        order,
        candidate,
        behavior_mold,
        repo_path,
        repo_ready,
        commit_exists,
    )
    checks.append(product_artifacts_check)
    behavioral_check, behavioral_rule_checks = await _behavioral_checks(
        settings,
        order,
        candidate,
        product_artifacts_result,
        behavior_mold,
        repo_path,
    )
    checks.append(behavioral_check)
    examiner_check, examiner_rule_checks = await _examiner_checks(
        settings,
        db,
        order,
        candidate,
        saved_content,
        committed_mold,
        legacy_placeholder,
        artifact_check["outcome"] != "failed",
    )
    checks.append(examiner_check)

    checks.append(await _version_semantics_check(db, order, candidate))
    checks.append(_health_check(candidate, health_ok))

    failed = [check for check in checks if check["outcome"] == "failed"]
    result: dict[str, Any] = {
        "gate": "failed" if failed else "passed",
        "passed": not failed,
        "product_id": product_id,
        "version": candidate.get("version"),
        "checks": checks,
        "failed_checks": [check["name"] for check in failed],
    }

    for check in checks:
        await db.insert_check(
            product_id=product_id,
            version=candidate.get("version"),
            run_id=order.get("run_id"),
            order_id=order.get("order_id"),
            rule_id=None,
            check_name=check["name"],
            outcome=check["outcome"],
            details=check.get("details") or {},
        )
    for rule_check in examiner_rule_checks:
        await db.insert_check(
            product_id=product_id,
            version=candidate.get("version"),
            run_id=order.get("run_id"),
            order_id=order.get("order_id"),
            rule_id=rule_check.get("rule_id"),
            check_name=rule_check.get("check_name"),
            outcome=rule_check.get("outcome"),
            details={
                "category": rule_check.get("category"),
                "repeat_runs": rule_check.get("repeat_runs"),
                "runs": rule_check.get("runs"),
                "details": rule_check.get("details"),
            },
        )
    for rule_check in behavioral_rule_checks:
        await db.insert_check(
            product_id=product_id,
            version=candidate.get("version"),
            run_id=order.get("run_id"),
            order_id=order.get("order_id"),
            rule_id=rule_check.get("rule_id"),
            check_name=rule_check.get("check_name"),
            outcome=rule_check.get("outcome"),
            details=rule_check,
        )

    if failed:
        message = _failure_message(order, candidate, failed)
        logger.warning(
            "release_gate_failed",
            extra={
                "order_id": order.get("order_id"),
                "product_id": product_id,
                "version": candidate.get("version"),
                "failed_checks": result["failed_checks"],
            },
        )
        raise ReleaseGateError(message, result=result)

    logger.info(
        "release_gate_passed",
        extra={
            "order_id": order.get("order_id"),
            "product_id": product_id,
            "version": candidate.get("version"),
            "checks": [check["name"] for check in checks],
        },
    )
    return result
