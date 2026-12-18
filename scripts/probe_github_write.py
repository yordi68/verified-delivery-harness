from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

_SCRIPT_PATH = globals().get("__file__")
if isinstance(_SCRIPT_PATH, str):
    _ROOT = Path(_SCRIPT_PATH).resolve().parents[1]
    _SRC = _ROOT / "src"
    if (_SRC / "harness").is_dir() and str(_SRC) not in sys.path:
        sys.path.insert(0, str(_SRC))

from harness.builders import git_remote
from harness.builders.github_app import resolve_github_auth
from harness.config import Settings
from harness.redaction import redact_text, register_secret

GITHUB_API = "https://api.github.com"


def _empty_summary() -> dict[str, Any]:
    return {
        "ok": False,
        "owner": None,
        "repo": None,
        "created": False,
        "issue": False,
        "pushed": False,
        "deleted": False,
        "delete_status": None,
        "error": None,
    }


def _add_secret(secrets: list[str], value: Any) -> None:
    if not isinstance(value, str):
        return
    text = value.strip()
    if not text:
        return
    for item in {text, quote(text, safe=""), quote_plus(text)}:
        if len(item) >= 3:
            register_secret(item)
            if item not in secrets:
                secrets.append(item)


def _scrub(value: Any, secrets: list[str]) -> str:
    text = redact_text(str(value))
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret and len(secret) >= 3:
            text = text.replace(secret, "***")
    return text


def _git(repo_path: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return (proc.stdout or "").strip()


def _create_tiny_repo(repo_path: Path, marker: str) -> tuple[Path, str]:
    repo_path.mkdir(parents=True, exist_ok=True)
    _git(repo_path, "init", "-q", "-b", "main")
    _git(repo_path, "config", "user.name", "Forge Preflight")
    _git(repo_path, "config", "user.email", "forge-preflight@example.invalid")
    (repo_path / "README.md").write_text(
        "# Forge disposable write preflight\n\n"
        f"{marker}\n",
        encoding="utf-8",
    )
    _git(repo_path, "add", "-A")
    _git(repo_path, "commit", "-q", "-m", "chore: forge disposable write preflight")
    commit_sha = _git(repo_path, "rev-parse", "HEAD").lower()
    if not commit_sha:
        raise RuntimeError("local disposable commit sha is empty")
    return repo_path, commit_sha


def _response_status(response: Any) -> int | None:
    value = getattr(response, "status_code", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _response_json(response: Any) -> Any:
    json_attr = getattr(response, "json", None)
    if not callable(json_attr):
        return None
    try:
        return json_attr()
    except Exception:
        return None


def _run_probe(
    summary: dict[str, Any],
    errors: list[str],
    secrets: list[str],
    *,
    suffix: str | None = None,
) -> None:
    try:
        settings = Settings()
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
        return
    settings_token = getattr(settings, "git_token", None)
    if settings_token is not None:
        _add_secret(
            secrets,
            settings_token.get_secret_value() if hasattr(settings_token, "get_secret_value") else settings_token,
        )
    for key in (
        "SIMHOURS_GIT_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "HARNESS_GIT_TOKEN",
        "SIMHOURS_GITHUB_APP_PRIVATE_KEY",
        "SIMHOURS_GITHUB_APP_PRIVATE_KEY_B64",
    ):
        _add_secret(secrets, os.environ.get(key))
    remote = str(getattr(settings, "git_remote", None) or "").strip()
    if not remote:
        errors.append("SIMHOURS_GIT_REMOTE is not configured")
        return
    token: str | None = None
    owner: str | None = None
    repo: str | None = None
    cleanup_ready = False
    try:
        auth = resolve_github_auth(settings)
        if auth is None:
            errors.append(
                "GitHub token is not configured; set SIMHOURS_GIT_TOKEN or configure the GitHub App"
            )
            return
        token = str(auth.token or "").strip()
        if not token:
            errors.append("GitHub token resolution returned an empty token")
            token = None
            return
        _add_secret(secrets, token)
        disposable_name = f"forge-preflight-disposable-{suffix or uuid.uuid4().hex[:10]}"
        resolved = git_remote.resolve_remote_target(
            remote,
            disposable_name,
            fallback_repo_url=getattr(settings, "repo_url", None),
        )
        for item in getattr(resolved, "embedded_secrets", ()) or ():
            _add_secret(secrets, item)
        if getattr(resolved, "kind", None) != "https" or getattr(resolved, "hostname", "") != "github.com":
            errors.append(
                "configured git remote must be a GitHub HTTPS URL, got "
                f"kind={getattr(resolved, 'kind', None)!r} hostname={getattr(resolved, 'hostname', None)!r}"
            )
            return
        owner = getattr(resolved, "owner", None)
        repo = getattr(resolved, "repo", None)
        if not isinstance(owner, str) or not owner.strip() or not isinstance(repo, str) or not repo.strip():
            errors.append("configured git remote does not resolve to a GitHub owner and repository")
            owner = None
            repo = None
            return
        owner = owner.strip()
        repo = repo.strip()
        summary["owner"] = owner
        summary["repo"] = repo
        if repo != disposable_name or not repo.startswith("forge-preflight-disposable-"):
            errors.append(
                "configured GitHub remote does not produce a unique disposable repository name; "
                "use a {product_id} template"
            )
            return
        cleanup_ready = True
        marker = f"<!-- forge-preflight-write marker={suffix or disposable_name} -->"
        try:
            git_remote.ensure_github_repository(owner, repo, token)
            summary["created"] = True
            issue = git_remote.find_or_create_github_issue(
                owner,
                repo,
                token,
                title="Forge disposable write preflight",
                body=(
                    "Disposable repository write verification for the hosted Forge harness. "
                    "This repository and issue are deleted automatically after the check.\n\n"
                    f"{marker}\n"
                ),
                marker=marker,
            )
            issue_number = issue.get("number") if isinstance(issue, dict) else None
            if not isinstance(issue_number, int) or isinstance(issue_number, bool):
                raise RuntimeError(f"issue creation returned no issue number: {issue!r}")
            issue_url = f"{GITHUB_API}/repos/{owner}/{repo}/issues/{issue_number}"
            issue_response = git_remote._github_api_request("GET", issue_url, token=token)
            issue_status = _response_status(issue_response)
            if issue_status != 200:
                raise RuntimeError(f"issue verification failed with HTTP {issue_status}")
            issue_payload = _response_json(issue_response)
            issue_body = issue_payload.get("body") if isinstance(issue_payload, dict) else None
            if not isinstance(issue_body, str) or marker not in issue_body:
                raise RuntimeError("issue verification did not find the disposable marker")
            summary["issue"] = True
            with tempfile.TemporaryDirectory(prefix="forge-github-write-") as temp_dir:
                repo_path, commit_sha = _create_tiny_repo(Path(temp_dir) / "repo", marker)
                git_remote.push_product_repo(
                    repo_path,
                    disposable_name,
                    remote,
                    token=token,
                    auto_create=False,
                    fallback_repo_url=getattr(settings, "repo_url", None),
                )
                verified = git_remote.verify_remote_commit_exists(
                    repo_path,
                    disposable_name,
                    commit_sha,
                    remote,
                    token=token,
                    fallback_repo_url=getattr(settings, "repo_url", None),
                )
                if verified is not True:
                    raise RuntimeError("remote commit verification failed after push")
            summary["pushed"] = True
        finally:
            if cleanup_ready and owner and repo and token:
                try:
                    delete_url = f"{GITHUB_API}/repos/{owner}/{repo}"
                    delete_response = git_remote._github_api_request("DELETE", delete_url, token=token)
                    delete_status = _response_status(delete_response)
                    summary["delete_status"] = delete_status
                    summary["deleted"] = delete_status in (204, 404)
                    if not summary["deleted"]:
                        errors.append(f"disposable repository delete failed with HTTP {delete_status}")
                except Exception as exc:
                    errors.append(f"disposable repository delete error: {type(exc).__name__}: {exc}")
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")


def _emit(summary: dict[str, Any], errors: list[str], secrets: list[str], json_out: str | None) -> int:
    error_text = "; ".join(str(item) for item in errors if str(item).strip())
    summary["error"] = _scrub(error_text, secrets)[:1000] if error_text else None
    summary["ok"] = bool(
        summary.get("created")
        and summary.get("issue")
        and summary.get("pushed")
        and summary.get("deleted")
        and summary.get("error") is None
    )
    payload = json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False)
    if json_out:
        out_path = Path(json_out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if summary["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create, verify, and delete a disposable GitHub repository to prove write access."
    )
    parser.add_argument(
        "--confirm-disposable",
        action="store_true",
        help="Required acknowledgement that a disposable GitHub repository will be created and deleted.",
    )
    parser.add_argument("--json-out", default=None, help="Optional path for the safe JSON summary.")
    args = parser.parse_args(argv)
    summary = _empty_summary()
    errors: list[str] = []
    secrets: list[str] = []
    if not args.confirm_disposable:
        errors.append(
            "refusing to run without --confirm-disposable; this probe creates and deletes a disposable GitHub repository"
        )
        return _emit(summary, errors, secrets, args.json_out)
    _run_probe(summary, errors, secrets)
    return _emit(summary, errors, secrets, args.json_out)


if __name__ == "__main__":
    raise SystemExit(main())
