from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from harness.redaction import clear_secrets
from scripts import probe_github_write
from scripts.probe_github_write import main as probe_main

SECRET_TOKEN = "ghp_test_supersecret_token_987654321"
REMOTE_TEMPLATE = "https://github.com/yo-harness-bot/{product_id}.git"
SUMMARY_KEYS = {
    "ok",
    "owner",
    "repo",
    "created",
    "issue",
    "pushed",
    "deleted",
    "delete_status",
    "error",
}


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def _clean_secrets():
    clear_secrets()
    yield
    clear_secrets()


def _clear_probe_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    for key in (
        "SIMHOURS_GIT_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "HARNESS_GIT_TOKEN",
        "SIMHOURS_GITHUB_APP_ID",
        "SIMHOURS_GITHUB_APP_INSTALLATION_ID",
        "SIMHOURS_GITHUB_APP_PRIVATE_KEY",
        "SIMHOURS_GITHUB_APP_PRIVATE_KEY_B64",
        "SIMHOURS_GITHUB_APP_PRIVATE_KEY_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dW5pdC10ZXN0LXNlY3JldA==")
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", REMOTE_TEMPLATE)
    monkeypatch.setenv("SIMHOURS_GIT_TOKEN", SECRET_TOKEN)


def _patch_success(monkeypatch: pytest.MonkeyPatch, *, delete_status: int = 204):
    calls = {"ensure": [], "issue": [], "api": [], "push": [], "verify": []}
    marker_holder = {"marker": ""}

    def fake_ensure(owner, repo, token):
        calls["ensure"].append((owner, repo, token))

    def fake_issue(owner, repo, token, *, title, body, marker):
        calls["issue"].append((owner, repo, token, title, body, marker))
        marker_holder["marker"] = marker
        return {"number": 7, "ref": "#7", "url": "https://github.com/example/issues/7", "created": True}

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        calls["api"].append((method, url, token, json_body))
        if method == "GET" and url.endswith("/issues/7"):
            return _Response(200, {"number": 7, "body": f"probe\n{marker_holder['marker']}\n"})
        if method == "DELETE" and "/repos/yo-harness-bot/forge-preflight-disposable-" in url:
            return _Response(delete_status)
        raise AssertionError(f"unexpected API call {method} {url}")

    def fake_push(repo_path, product_id, remote, *, token, auto_create, fallback_repo_url):
        calls["push"].append((str(repo_path), product_id, remote, token, auto_create))
        assert (repo_path / ".git").is_dir()
        assert (repo_path / "README.md").is_file()
        marker = marker_holder["marker"]
        assert marker in (repo_path / "README.md").read_text(encoding="utf-8")
        return f"https://github.com/yo-harness-bot/{product_id}"

    def fake_verify(repo_path, product_id, commit_sha, remote, *, token, fallback_repo_url):
        calls["verify"].append((str(repo_path), product_id, commit_sha, remote, token))
        assert len(commit_sha) == 40
        assert product_id.startswith("forge-preflight-disposable-")
        return True

    monkeypatch.setattr(
        probe_github_write,
        "resolve_github_auth",
        lambda settings: SimpleNamespace(token=SECRET_TOKEN, source="token"),
    )
    monkeypatch.setattr(probe_github_write.git_remote, "ensure_github_repository", fake_ensure)
    monkeypatch.setattr(probe_github_write.git_remote, "find_or_create_github_issue", fake_issue)
    monkeypatch.setattr(probe_github_write.git_remote, "_github_api_request", fake_api)
    monkeypatch.setattr(probe_github_write.git_remote, "push_product_repo", fake_push)
    monkeypatch.setattr(probe_github_write.git_remote, "verify_remote_commit_exists", fake_verify)
    return calls


def test_probe_github_write_refuses_without_confirm_disposable(tmp_path, monkeypatch, capsys):
    _clear_probe_env(monkeypatch, tmp_path)

    def fail(*args, **kwargs):
        raise AssertionError("network function must not be called without confirmation")

    monkeypatch.setattr(probe_github_write, "resolve_github_auth", fail)
    monkeypatch.setattr(probe_github_write.git_remote, "_github_api_request", fail)
    out_path = tmp_path / "refused.json"
    code = probe_main(["--json-out", str(out_path)])
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert code == 1
    assert set(summary) == SUMMARY_KEYS
    assert summary["ok"] is False
    assert summary["owner"] is None and summary["repo"] is None
    assert summary["created"] is False
    assert summary["issue"] is False
    assert summary["pushed"] is False
    assert summary["deleted"] is False
    assert summary["delete_status"] is None
    assert "--confirm-disposable" in summary["error"]
    assert SECRET_TOKEN not in captured.out
    assert SECRET_TOKEN not in captured.err
    assert json.loads(out_path.read_text(encoding="utf-8")) == summary


def test_probe_github_write_creates_verifies_and_deletes_disposable_repo(
    tmp_path, monkeypatch, capsys
):
    _clear_probe_env(monkeypatch, tmp_path)
    calls = _patch_success(monkeypatch)
    out_path = tmp_path / "write-probe.json"
    code = probe_main(["--confirm-disposable", "--json-out", str(out_path)])
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert code == 0, captured.out
    assert set(summary) == SUMMARY_KEYS
    assert summary["ok"] is True
    assert summary["owner"] == "yo-harness-bot"
    assert summary["repo"].startswith("forge-preflight-disposable-")
    assert summary["created"] is True
    assert summary["issue"] is True
    assert summary["pushed"] is True
    assert summary["deleted"] is True
    assert summary["delete_status"] == 204
    assert summary["error"] is None
    assert len(calls["ensure"]) == 1
    assert calls["ensure"][0][:2] == ("yo-harness-bot", summary["repo"])
    assert calls["ensure"][0][2] == SECRET_TOKEN
    assert len(calls["issue"]) == 1
    assert calls["issue"][0][5].startswith("<!-- forge-preflight-write marker=")
    assert len(calls["push"]) == 1
    assert calls["push"][0][1] == summary["repo"]
    assert calls["push"][0][2] == REMOTE_TEMPLATE
    assert calls["push"][0][3] == SECRET_TOKEN
    assert calls["push"][0][4] is False
    assert len(calls["verify"]) == 1
    assert calls["verify"][0][1] == summary["repo"]
    assert calls["verify"][0][4] == SECRET_TOKEN
    api_methods = [item[0] for item in calls["api"]]
    assert api_methods == ["GET", "DELETE"]
    assert calls["api"][1][1] == f"https://api.github.com/repos/yo-harness-bot/{summary['repo']}"
    assert SECRET_TOKEN not in captured.out
    assert SECRET_TOKEN not in captured.err
    saved = json.loads(out_path.read_text(encoding="utf-8"))
    assert saved == summary
    assert SECRET_TOKEN not in out_path.read_text(encoding="utf-8")


def test_probe_github_write_delete_failure_reports_error_without_leaking_token(
    tmp_path, monkeypatch, capsys
):
    _clear_probe_env(monkeypatch, tmp_path)
    calls = _patch_success(monkeypatch, delete_status=500)
    code = probe_main(["--confirm-disposable"])
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert code == 1
    assert summary["ok"] is False
    assert summary["created"] is True
    assert summary["issue"] is True
    assert summary["pushed"] is True
    assert summary["deleted"] is False
    assert summary["delete_status"] == 500
    assert "delete failed with HTTP 500" in summary["error"]
    assert len([item for item in calls["api"] if item[0] == "DELETE"]) == 1
    assert SECRET_TOKEN not in captured.out
    assert SECRET_TOKEN not in captured.err


def test_probe_github_write_push_failure_still_deletes_and_redacts_token(
    tmp_path, monkeypatch, capsys
):
    _clear_probe_env(monkeypatch, tmp_path)
    calls = _patch_success(monkeypatch)

    def failing_push(repo_path, product_id, remote, *, token, auto_create, fallback_repo_url):
        raise RuntimeError(f"push exploded with token {token}")

    monkeypatch.setattr(probe_github_write.git_remote, "push_product_repo", failing_push)
    code = probe_main(["--confirm-disposable"])
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert code == 1
    assert summary["ok"] is False
    assert summary["created"] is True
    assert summary["issue"] is True
    assert summary["pushed"] is False
    assert summary["deleted"] is True
    assert summary["delete_status"] == 204
    assert "push exploded" in summary["error"]
    assert SECRET_TOKEN not in summary["error"]
    assert "[REDACTED]" in summary["error"]
    assert len([item for item in calls["api"] if item[0] == "DELETE"]) == 1
    assert SECRET_TOKEN not in captured.out
    assert SECRET_TOKEN not in captured.err


def test_probe_github_write_refuses_fixed_repo_remote(tmp_path, monkeypatch, capsys):
    _clear_probe_env(monkeypatch, tmp_path)
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", "https://github.com/yo-harness-bot/fixed-product.git")
    calls = {"ensure": 0, "api": 0}

    def fail_ensure(*args, **kwargs):
        calls["ensure"] += 1

    def fail_api(*args, **kwargs):
        calls["api"] += 1
        raise AssertionError("must not delete a fixed repository")

    monkeypatch.setattr(
        probe_github_write,
        "resolve_github_auth",
        lambda settings: SimpleNamespace(token=SECRET_TOKEN, source="token"),
    )
    monkeypatch.setattr(probe_github_write.git_remote, "ensure_github_repository", fail_ensure)
    monkeypatch.setattr(probe_github_write.git_remote, "_github_api_request", fail_api)
    code = probe_main(["--confirm-disposable"])
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert code == 1
    assert summary["ok"] is False
    assert summary["created"] is False
    assert summary["deleted"] is False
    assert "unique disposable repository name" in summary["error"]
    assert calls == {"ensure": 0, "api": 0}
