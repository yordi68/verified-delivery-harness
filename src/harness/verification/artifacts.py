from __future__ import annotations

import ast
import io
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

_ISSUE_TRAILER_RE = re.compile(r"^[ \t]*Issue:[ \t]*#(\d+)[ \t]*$", re.MULTILINE)
_ISSUE_REF_RE = re.compile(r"^#(\d+)$")


def run_git(repo_path: Path, *args: str) -> tuple[bool, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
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


def commit_file(repo_path: Path, commit_sha: str, path: str) -> tuple[bool, str, str]:
    return run_git(repo_path, "show", f"{commit_sha}:{path}")


def commit_paths(repo_path: Path, commit_sha: str) -> tuple[bool, list[str], str]:
    ok, out, err = run_git(repo_path, "ls-tree", "-r", "--name-only", commit_sha)
    if not ok:
        return False, [], err or out
    return True, [line.strip() for line in out.splitlines() if line.strip()], ""


def commit_message(repo_path: Path, commit_sha: str) -> tuple[bool, str, str]:
    ok, out, err = run_git(repo_path, "show", "-s", "--format=%B", commit_sha)
    if not ok:
        return False, "", err or out
    return True, out, ""


@contextmanager
def materialized_commit(repo_path: Path, commit_sha: str) -> Iterator[Path]:
    archive_bytes = subprocess.run(
        ["git", "-C", str(repo_path), "archive", "--format=tar", commit_sha],
        capture_output=True,
        check=False,
        timeout=15,
    )
    if archive_bytes.returncode != 0:
        raise RuntimeError(
            f"cannot archive commit {commit_sha}: {archive_bytes.stderr.decode('utf-8', 'replace').strip()[:200]}"
        )
    temp_dir = Path(tempfile.mkdtemp(prefix="forge-candidate-probe-"))
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes.stdout), mode="r:") as archive:
            root = temp_dir.resolve()
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                name = member.name
                target = (temp_dir / name).resolve()
                if target != root and root not in target.parents:
                    raise RuntimeError(f"unsafe path in commit archive: {name}")
                target.parent.mkdir(parents=True, exist_ok=True)
                handle = archive.extractfile(member)
                if handle is not None:
                    target.write_bytes(handle.read())
        yield temp_dir
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _validate_server_source(source: str) -> list[str]:
    errors: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"app/server.py is not valid Python: {exc}"]
    imports_main = False
    calls_main_under_guard = False
    has_main_guard = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "harness.runtime.product_server":
            if any(alias.name == "main" for alias in node.names):
                imports_main = True
        if isinstance(node, ast.If):
            test = node.test
            if isinstance(test, ast.Compare):
                left = test.left
                if isinstance(left, ast.Name) and left.id == "__name__":
                    if any(
                        isinstance(comp, ast.Constant) and comp.value == "__main__"
                        for comp in test.comparators
                    ):
                        has_main_guard = True
                        for child in ast.walk(node):
                            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                                if child.func.id == "main":
                                    calls_main_under_guard = True
    if not imports_main:
        errors.append("app/server.py must import main from harness.runtime.product_server")
    if not has_main_guard or not calls_main_under_guard:
        errors.append("app/server.py must call main() under if __name__ == '__main__'")
    return errors


def validate_candidate_artifacts(
    repo_path: Path,
    *,
    commit_sha: str,
    order: dict[str, Any],
    candidate: dict[str, Any],
    mold: dict[str, Any] | None,
    repo_ready: bool,
    commit_exists: bool,
) -> dict[str, Any]:
    product_id = str(order.get("product_id") or candidate.get("product_id") or "")
    version = candidate.get("version")
    version_text = version if isinstance(version, str) else ""
    mold_dict = mold if isinstance(mold, dict) else {}
    mold_placeholder = mold_dict.get("placeholder") is True
    mold_rule_ids = [
        str(rule.get("id")).strip()
        for rule in mold_dict.get("rules") or []
        if isinstance(rule, dict) and rule.get("id") not in (None, "")
    ]
    result: dict[str, Any] = {
        "applicable": False,
        "legacy_placeholder": False,
        "skipped": False,
        "skip_reason": None,
        "passed": False,
        "errors": [],
        "details": {
            "candidate_sha": commit_sha if isinstance(commit_sha, str) else None,
            "product_id": product_id,
            "version": version_text,
            "mold_rule_ids": list(mold_rule_ids),
        },
        "manifest": None,
        "issue_number": None,
    }
    if not repo_ready or not commit_exists or not isinstance(commit_sha, str):
        result["applicable"] = True
        result["errors"].append("cannot validate product artifacts without a readable commit")
        result["details"]["errors"] = list(result["errors"])
        return result
    ok_paths, paths, err_paths = commit_paths(repo_path, commit_sha)
    if not ok_paths:
        result["applicable"] = True
        result["errors"].append(f"cannot list commit files: {err_paths.strip()[:200]}")
        result["details"]["errors"] = list(result["errors"])
        return result
    path_set = set(paths)
    result["details"]["files"] = sorted(
        path
        for path in path_set
        if path in {"product.json", "app/decision.py", "app/server.py", "app/__init__.py", "README.md"}
        or path.startswith("issues/")
        or path.startswith("mold/")
    )
    if "product.json" not in path_set:
        legacy_marker = "app/placeholder.txt" in path_set or mold_placeholder
        if legacy_marker:
            result["legacy_placeholder"] = True
            result["skipped"] = True
            result["passed"] = True
            result["skip_reason"] = "legacy_placeholder_candidate"
            result["details"]["skip_reason"] = "legacy_placeholder_candidate"
            return result
        result["applicable"] = True
        result["errors"].append(
            "product.json (schema forge-product-v1) is missing from the candidate commit"
        )
        result["details"]["errors"] = list(result["errors"])
        return result

    result["applicable"] = True
    errors: list[str] = []
    ok_manifest, manifest_text, manifest_err = commit_file(repo_path, commit_sha, "product.json")
    manifest: Any = None
    if not ok_manifest:
        errors.append(f"cannot read product.json: {(manifest_err or '').strip()[:200]}")
    else:
        try:
            manifest = json.loads(manifest_text)
        except (TypeError, ValueError) as exc:
            errors.append(f"product.json is not valid JSON: {exc}")
    if manifest is not None:
        if not isinstance(manifest, dict):
            errors.append("product.json must be a JSON object")
        else:
            result["manifest"] = manifest
            if manifest.get("schema") != "forge-product-v1":
                errors.append(
                    f"product.json schema {manifest.get('schema')!r} is not 'forge-product-v1'"
                )
            if str(manifest.get("product_id")) != product_id:
                errors.append(
                    f"product.json product_id {manifest.get('product_id')!r} does not match {product_id!r}"
                )
            if str(manifest.get("version")) != version_text:
                errors.append(
                    f"product.json version {manifest.get('version')!r} does not match {version_text!r}"
                )
            if manifest.get("entrypoint") != "app.server":
                errors.append(
                    f"product.json entrypoint {manifest.get('entrypoint')!r} must be 'app.server'"
                )
            if manifest.get("decision_module") != "app.decision":
                errors.append(
                    f"product.json decision_module {manifest.get('decision_module')!r} must be 'app.decision'"
                )
            expected_mold = f"mold/v{version_text}.json"
            if manifest.get("mold") != expected_mold:
                errors.append(
                    f"product.json mold {manifest.get('mold')!r} must be {expected_mold!r}"
                )
            raw_rules = manifest.get("rules")
            if not isinstance(raw_rules, list) or not all(isinstance(item, str) and item.strip() for item in raw_rules):
                errors.append("product.json rules must be a list of non-empty rule id strings")
            else:
                manifest_rules = [item.strip() for item in raw_rules]
                if len(set(manifest_rules)) != len(manifest_rules):
                    errors.append("product.json rules contains duplicate rule ids")
                missing_rules = sorted(set(mold_rule_ids) - set(manifest_rules))
                if missing_rules:
                    errors.append(
                        "product.json rules does not cover mold rule ids: " + ", ".join(missing_rules)
                    )
                extra_rules = sorted(set(manifest_rules) - set(mold_rule_ids))
                result["details"]["extra_manifest_rules"] = extra_rules
            issue_ref = manifest.get("issue_ref")
            if not isinstance(issue_ref, str) or _ISSUE_REF_RE.fullmatch(issue_ref) is None:
                errors.append(f"product.json issue_ref {issue_ref!r} must look like '#<n>'")
            else:
                result["issue_number"] = int(_ISSUE_REF_RE.fullmatch(issue_ref).group(1))

    ok_message, message_text, message_err = commit_message(repo_path, commit_sha)
    if not ok_message:
        errors.append(f"cannot read commit message: {(message_err or '').strip()[:200]}")
    else:
        match = _ISSUE_TRAILER_RE.search(message_text)
        if match is None:
            errors.append("commit message is missing an Issue: #<n> trailer")
        else:
            trailer_issue = int(match.group(1))
            result["details"]["issue_trailer"] = f"#{trailer_issue}"
            if result["issue_number"] is not None and trailer_issue != result["issue_number"]:
                errors.append(
                    f"commit Issue trailer #{trailer_issue} does not match product.json issue_ref #{result['issue_number']}"
                )

    for required in ("app/decision.py", "app/server.py"):
        if required not in path_set:
            errors.append(f"{required} is missing from the candidate commit")
    if "app/__init__.py" not in path_set:
        result["details"]["missing_app_init"] = True
    if "README.md" not in path_set:
        result["details"]["missing_readme"] = True

    if "app/decision.py" in path_set:
        ok_decision, decision_text, decision_err = commit_file(repo_path, commit_sha, "app/decision.py")
        if not ok_decision:
            errors.append(f"cannot read app/decision.py: {(decision_err or '').strip()[:200]}")
        elif not decision_text.strip():
            errors.append("app/decision.py is empty")
        else:
            try:
                ast.parse(decision_text)
            except SyntaxError as exc:
                errors.append(f"app/decision.py is not valid Python: {exc}")
            else:
                from harness.runtime.decision_policy import (
                    DecisionModuleError,
                    validate_decision_source_safety,
                )

                try:
                    validate_decision_source_safety(decision_text)
                except DecisionModuleError as exc:
                    errors.append(f"app/decision.py failed safety validation: {exc.message}")
    if "app/server.py" in path_set:
        ok_server, server_text, server_err = commit_file(repo_path, commit_sha, "app/server.py")
        if not ok_server:
            errors.append(f"cannot read app/server.py: {(server_err or '').strip()[:200]}")
        elif not server_text.strip():
            errors.append("app/server.py is empty")
        else:
            errors.extend(_validate_server_source(server_text))

    issue_number = result["issue_number"]
    if issue_number is not None:
        issue_path = f"issues/issue-{issue_number}.md"
        if issue_path not in path_set:
            errors.append(f"{issue_path} is missing from the candidate commit")
        else:
            ok_issue, issue_text, issue_err = commit_file(repo_path, commit_sha, issue_path)
            if not ok_issue:
                errors.append(f"cannot read {issue_path}: {(issue_err or '').strip()[:200]}")
            elif not issue_text.strip():
                errors.append(f"{issue_path} is empty")
            else:
                order_id = order.get("order_id")
                run_id = order.get("run_id")
                if isinstance(order_id, str) and order_id and order_id not in issue_text:
                    errors.append(f"{issue_path} does not reference order {order_id}")
                if isinstance(run_id, str) and run_id and run_id not in issue_text:
                    errors.append(f"{issue_path} does not reference run {run_id}")
                if issue_text.strip().splitlines()[0].strip().lower().startswith("title:"):
                    result["details"]["issue_title_present"] = True
                result["details"]["issue_file"] = issue_path

    result["errors"] = errors
    result["passed"] = not errors
    result["details"]["errors"] = list(errors)
    result["details"]["report"] = {
        "manifest_schema": manifest.get("schema") if isinstance(manifest, dict) else None,
        "manifest_rules": manifest.get("rules") if isinstance(manifest, dict) else None,
        "issue_ref": manifest.get("issue_ref") if isinstance(manifest, dict) else None,
        "issue_file": result["details"].get("issue_file"),
        "decision_file": "app/decision.py" if "app/decision.py" in path_set else None,
        "server_file": "app/server.py" if "app/server.py" in path_set else None,
    }
    return result
