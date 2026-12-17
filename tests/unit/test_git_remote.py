from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.builders import git_remote
from harness.builders.git_remote import (
    DEFAULT_PUBLIC_REPO_URL,
    GitRemoteError,
    default_public_repo_url,
    find_or_create_github_issue,
    normalize_public_repo_url,
    push_product_repo,
    resolve_remote_target,
    verify_remote_commit_exists,
    verify_remote_head,
)
from harness.redaction import clear_secrets, redact_text


@pytest.fixture(autouse=True)
def _clean_redaction():
    clear_secrets()
    yield
    clear_secrets()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _make_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test Builder")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD").strip()


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


def test_resolve_https_template_substitutes_product_and_public_url():
    resolved = resolve_remote_target(
        "https://github.com/yordi68/{product_id}.git", "refund-desk"
    )
    assert resolved.kind == "https"
    assert resolved.push_target == "https://github.com/yordi68/refund-desk.git"
    assert resolved.public_url == "https://github.com/yordi68/refund-desk"
    assert resolved.display == "https://github.com/yordi68/refund-desk"
    assert resolved.hostname == "github.com"
    assert resolved.owner == "yordi68"
    assert resolved.repo == "refund-desk"

    base = resolve_remote_target(
        "https://github.com/yordi68/", "refund-desk"
    )
    assert base.push_target == "https://github.com/yordi68/refund-desk.git"
    assert base.public_url == "https://github.com/yordi68/refund-desk"

    exact = resolve_remote_target(
        "https://github.com/yordi68/single-product.git", "refund-desk"
    )
    assert exact.push_target == "https://github.com/yordi68/single-product.git"
    assert exact.public_url == "https://github.com/yordi68/single-product"

    fallback = resolve_remote_target(
        "https://git.example.test/{product_id}.git",
        "refund-desk",
        fallback_repo_url="https://github.com/example/fallback.git",
    )
    assert fallback.public_url == "https://git.example.test/refund-desk"
    assert fallback.owner is None and fallback.repo is None


def test_resolve_https_strips_embedded_credentials_and_query_from_public_url():
    resolved = resolve_remote_target(
        "https://deploy:topsecret@github.com/yordi68/{product_id}.git?ref=main#frag",
        "refund-desk",
        fallback_repo_url="https://user:pass@github.com/fallback/repo.git",
    )
    assert resolved.public_url == "https://github.com/yordi68/refund-desk"
    assert "topsecret" not in resolved.public_url
    assert "topsecret" in resolved.push_target
    assert "deploy:topsecret" in resolved.embedded_secrets
    assert "topsecret" not in repr(resolved)
    assert "deploy:topsecret" not in repr(resolved)


def test_resolve_local_path_and_file_url_rules(tmp_path):
    root = tmp_path / "remotes"
    local = resolve_remote_target(str(root), "refund-desk")
    assert local.kind == "local"
    assert local.local_path == root / "refund-desk.git"
    assert local.public_url == DEFAULT_PUBLIC_REPO_URL
    assert not str(local.public_url).startswith("file://")

    file_url = resolve_remote_target(
        f"file://{root}/",
        "refund-desk",
        fallback_repo_url="https://user:pass@github.com/example/fallback.git",
    )
    assert file_url.kind == "local"
    assert file_url.local_path == root / "refund-desk.git"
    assert file_url.public_url == "https://github.com/example/fallback"

    exact = resolve_remote_target(str(tmp_path / "exact.git"), "refund-desk")
    assert exact.local_path == tmp_path / "exact.git"

    template = resolve_remote_target(
        f"file://{root}/{{product_id}}.git", "refund-desk"
    )
    assert template.local_path == root / "refund-desk.git"


def test_resolve_rejects_missing_and_unsupported_remotes(tmp_path):
    with pytest.raises(GitRemoteError):
        resolve_remote_target("   ", "refund-desk")
    with pytest.raises(GitRemoteError):
        resolve_remote_target("ssh://git@github.com/yordi68/repo.git", "refund-desk")
    with pytest.raises(GitRemoteError):
        resolve_remote_target("file://remote-host/tmp/repos", "refund-desk")


def test_normalize_public_repo_url_and_default_fallback():
    assert (
        normalize_public_repo_url(
            "https://user:pass@github.com/owner/repo.git?x=1#frag"
        )
        == "https://github.com/owner/repo"
    )
    assert normalize_public_repo_url("https://github.com/owner/repo/") == (
        "https://github.com/owner/repo"
    )
    assert normalize_public_repo_url("http://github.com/owner/repo") == ""
    assert normalize_public_repo_url("file:///tmp/repo") == ""
    assert normalize_public_repo_url("") == ""
    assert normalize_public_repo_url("https://github.com/" + "a" * 500) == ""
    assert default_public_repo_url("http://insecure.example/repo") == (
        DEFAULT_PUBLIC_REPO_URL
    )
    assert default_public_repo_url(
        "https://user:pass@github.com/example/fallback.git"
    ) == "https://github.com/example/fallback"


def test_push_local_bare_remote_auto_initializes_and_is_idempotent(tmp_path):
    repo, sha = _make_repo(tmp_path)
    remote_root = tmp_path / "remotes"
    public = push_product_repo(
        repo,
        "refund-desk",
        str(remote_root),
        fallback_repo_url="https://github.com/example/fallback.git",
    )
    bare = remote_root / "refund-desk.git"
    assert public == "https://github.com/example/fallback"
    assert (bare / "HEAD").exists()
    assert _git(bare, "rev-parse", "--is-bare-repository").strip() == "true"
    assert _git(bare, "rev-parse", "refs/heads/main").strip() == sha

    # Re-pushing to the already initialized bare repo works and updates main.
    (repo / "app.txt").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "second")
    sha2 = _git(repo, "rev-parse", "HEAD").strip()
    public2 = push_product_repo(
        repo,
        "refund-desk",
        str(remote_root),
        fallback_repo_url="https://github.com/example/fallback.git",
    )
    assert public2 == public
    assert _git(bare, "rev-parse", "refs/heads/main").strip() == sha2

    # A file:// root behaves the same way.
    file_public = push_product_repo(
        repo,
        "file-product",
        f"file://{tmp_path / 'file-remotes'}",
        fallback_repo_url="https://github.com/example/fallback.git",
    )
    file_bare = tmp_path / "file-remotes" / "file-product.git"
    assert file_public == "https://github.com/example/fallback"
    assert _git(file_bare, "rev-parse", "refs/heads/main").strip() == sha2

    # Pushing never adds a remote (or credentials) to the product repo config.
    config = (repo / ".git" / "config").read_text(encoding="utf-8")
    assert "[remote " not in config


def test_push_local_non_bare_target_fails_cleanly(tmp_path):
    repo, _sha = _make_repo(tmp_path)
    target = tmp_path / "not-bare.git"
    target.mkdir()
    (target / "junk.txt").write_text("x", encoding="utf-8")
    with pytest.raises(GitRemoteError) as excinfo:
        push_product_repo(
            repo,
            "refund-desk",
            f"file://{target}",
            auto_create=False,
        )
    assert "not a bare git repository" in str(excinfo.value)


def test_push_github_auto_creates_public_repo_and_uses_token_only_for_push(
    tmp_path, monkeypatch
):
    token = "ghp_testtoken_abc123"
    calls: list[tuple[str, str, dict | None, str]] = []
    pushed: dict[str, object] = {}

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        calls.append((method, url, json_body, token))
        if method == "GET" and url == "https://api.github.com/repos/yordi68/refund-desk":
            return _FakeResponse(404, {"message": "Not Found"})
        if method == "GET" and url == "https://api.github.com/user":
            return _FakeResponse(200, {"login": "yordi68"})
        if method == "POST" and url == "https://api.github.com/user/repos":
            return _FakeResponse(201, {"full_name": "yordi68/refund-desk"})
        raise AssertionError(f"unexpected GitHub API call: {method} {url}")

    def fake_push(repo_path, push_target, display, *, secrets):
        pushed.update(
            {
                "repo_path": repo_path,
                "push_target": push_target,
                "display": display,
                "secrets": list(secrets),
            }
        )

    monkeypatch.setattr(git_remote, "_github_api_request", fake_api)
    monkeypatch.setattr(git_remote, "_push_git", fake_push)

    public = push_product_repo(
        tmp_path / "unused-repo",
        "refund-desk",
        "https://github.com/yordi68/{product_id}.git",
        token=token,
        auto_create=True,
    )

    assert public == "https://github.com/yordi68/refund-desk"
    assert [(m, u) for m, u, _body, _tok in calls] == [
        ("GET", "https://api.github.com/repos/yordi68/refund-desk"),
        ("GET", "https://api.github.com/user"),
        ("POST", "https://api.github.com/user/repos"),
    ]
    assert calls[-1][2] == {
        "name": "refund-desk",
        "private": False,
        "auto_init": False,
    }
    assert all(tok == token for _m, _u, _body, tok in calls)
    assert all(token not in url for _m, url, _body, _tok in calls)
    assert pushed["push_target"] == (
        f"https://x-access-token:{token}@github.com/yordi68/refund-desk.git"
    )
    assert pushed["display"] == "https://github.com/yordi68/refund-desk"
    assert token not in str(public)
    assert token not in str(pushed["display"])
    assert token not in redact_text(f"leaked {token}")
    assert "[REDACTED]" in redact_text(f"leaked {token}")


def test_push_github_existing_repo_skips_api_user_and_create(tmp_path, monkeypatch):
    token = "ghp_existingtoken_123"
    calls: list[tuple[str, str]] = []
    pushed: dict[str, object] = {}

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        calls.append((method, url))
        assert method == "GET"
        assert url == "https://api.github.com/repos/yordi68/refund-desk"
        return _FakeResponse(200, {"full_name": "yordi68/refund-desk"})

    def fake_push(repo_path, push_target, display, *, secrets):
        pushed["push_target"] = push_target
        pushed["display"] = display

    monkeypatch.setattr(git_remote, "_github_api_request", fake_api)
    monkeypatch.setattr(git_remote, "_push_git", fake_push)

    public = push_product_repo(
        tmp_path / "unused-repo",
        "refund-desk",
        "https://github.com/yordi68/{product_id}.git",
        token=token,
        auto_create=True,
    )
    assert public == "https://github.com/yordi68/refund-desk"
    assert calls == [("GET", "https://api.github.com/repos/yordi68/refund-desk")]
    assert pushed["push_target"] == (
        f"https://x-access-token:{token}@github.com/yordi68/refund-desk.git"
    )


def test_push_github_auto_create_disabled_skips_api_but_keeps_push_token(
    tmp_path, monkeypatch
):
    token = "ghp_manualtoken_456"
    pushed: dict[str, object] = {}

    def fail_api(*args, **kwargs):
        raise AssertionError("GitHub API must not be called when auto_create is false")

    def fake_push(repo_path, push_target, display, *, secrets):
        pushed["push_target"] = push_target
        pushed["display"] = display

    monkeypatch.setattr(git_remote, "_github_api_request", fail_api)
    monkeypatch.setattr(git_remote, "_push_git", fake_push)

    public = push_product_repo(
        tmp_path / "unused-repo",
        "refund-desk",
        "https://github.com/yordi68/{product_id}.git",
        token=token,
        auto_create=False,
    )
    assert public == "https://github.com/yordi68/refund-desk"
    assert pushed["push_target"] == (
        f"https://x-access-token:{token}@github.com/yordi68/refund-desk.git"
    )


def test_push_github_auto_create_uses_org_endpoint_and_treats_422_as_ok(
    tmp_path, monkeypatch
):
    token = "ghp_orgtoken_789"
    calls: list[tuple[str, str]] = []
    pushed: list[str] = []

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        calls.append((method, url))
        if method == "GET" and url == "https://api.github.com/repos/acme-org/refund-desk":
            return _FakeResponse(404, {"message": "Not Found"})
        if method == "GET" and url == "https://api.github.com/user":
            return _FakeResponse(200, {"login": "yordi68"})
        if method == "POST" and url == "https://api.github.com/orgs/acme-org/repos":
            # 422 (already exists race) is idempotent success.
            return _FakeResponse(422, {"message": "name already exists"})
        raise AssertionError(f"unexpected GitHub API call: {method} {url}")

    monkeypatch.setattr(git_remote, "_github_api_request", fake_api)
    monkeypatch.setattr(
        git_remote,
        "_push_git",
        lambda repo_path, push_target, display, *, secrets: pushed.append(push_target),
    )

    public = push_product_repo(
        tmp_path / "unused-repo",
        "refund-desk",
        "https://github.com/acme-org/{product_id}.git",
        token=token,
        auto_create=True,
    )
    assert public == "https://github.com/acme-org/refund-desk"
    assert calls == [
        ("GET", "https://api.github.com/repos/acme-org/refund-desk"),
        ("GET", "https://api.github.com/user"),
        ("POST", "https://api.github.com/orgs/acme-org/repos"),
    ]
    assert len(pushed) == 1 and token in pushed[0]


def test_github_auto_create_failure_sanitizes_token_and_skips_push(tmp_path, monkeypatch):
    token = "ghp_failtoken_000111"

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        if method == "GET" and "/repos/" in url:
            return _FakeResponse(404, {"message": "Not Found"})
        if method == "GET" and url.endswith("/user"):
            return _FakeResponse(200, {"login": "yordi68"})
        if method == "POST" and url.endswith("/user/repos"):
            return _FakeResponse(403, {"message": f"forbidden for {token}"})
        if method == "POST" and url.endswith("/orgs/yordi68/repos"):
            return _FakeResponse(403, {"message": f"forbidden for {token}"})
        raise AssertionError(f"unexpected GitHub API call: {method} {url}")

    def fail_push(*args, **kwargs):
        raise AssertionError("push must not run when repo creation fails")

    monkeypatch.setattr(git_remote, "_github_api_request", fake_api)
    monkeypatch.setattr(git_remote, "_push_git", fail_push)

    with pytest.raises(GitRemoteError) as excinfo:
        push_product_repo(
            tmp_path / "unused-repo",
            "refund-desk",
            "https://github.com/yordi68/{product_id}.git",
            token=token,
            auto_create=True,
        )
    message = str(excinfo.value)
    assert token not in message
    assert "403" in message
    assert "***" in message or "[REDACTED]" in message


def test_push_failure_redacts_token_in_git_output(tmp_path, monkeypatch):
    token = "ghp_pushfailtoken_xyz"
    captured: dict[str, str] = {}

    def fake_run(cmd, **kwargs):
        push_arg = next(arg for arg in cmd if arg.startswith("https://"))
        captured["push_arg"] = push_arg
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=f"fatal: unable to access '{push_arg}': Could not resolve host",
        )

    monkeypatch.setattr(git_remote.subprocess, "run", fake_run)
    with pytest.raises(GitRemoteError) as excinfo:
        push_product_repo(
            tmp_path / "unused-repo",
            "refund-desk",
            "https://github.com/yordi68/{product_id}.git",
            token=token,
            auto_create=False,
        )
    message = str(excinfo.value)
    assert captured["push_arg"] == (
        f"https://x-access-token:{token}@github.com/yordi68/refund-desk.git"
    )
    assert token not in message
    assert "ghp_" not in message
    assert "x-access-token" not in message
    assert "***" in message
    assert "git push to https://github.com/yordi68/refund-desk failed" in message
    assert excinfo.value.__cause__ is None


def test_push_failure_redacts_embedded_credentials(tmp_path, monkeypatch):
    captured: dict[str, str] = {}

    def fake_run(cmd, **kwargs):
        push_arg = next(arg for arg in cmd if arg.startswith("https://"))
        captured["push_arg"] = push_arg
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=f"fatal: Authentication failed for '{push_arg}'",
        )

    monkeypatch.setattr(git_remote.subprocess, "run", fake_run)
    with pytest.raises(GitRemoteError) as excinfo:
        push_product_repo(
            tmp_path / "unused-repo",
            "refund-desk",
            "https://deploy:supersecret@example.com/org/{product_id}.git",
            auto_create=False,
            fallback_repo_url="https://github.com/example/fallback.git",
        )
    message = str(excinfo.value)
    assert (
        captured["push_arg"]
        == "https://deploy:supersecret@example.com/org/refund-desk.git"
    )
    assert "supersecret" not in message
    assert "deploy:supersecret" not in message
    assert "***" in message


def test_find_or_create_github_issue_reuses_marker_and_redacts_token(monkeypatch):
    token = "ghp_issue_secret_123"
    calls: list[tuple[str, str, dict | None]] = []
    created_bodies: list[dict] = []

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        calls.append((method, url, json_body))
        if method == "GET" and "/issues?" in url:
            return _FakeResponse(200, [])
        if method == "POST" and url.endswith("/issues"):
            created_bodies.append(json_body)
            return _FakeResponse(
                201,
                {"number": 12, "html_url": "https://github.com/yordi68/refund-desk/issues/12"},
            )
        raise AssertionError(f"unexpected GitHub API call: {method} {url}")

    monkeypatch.setattr(git_remote, "_github_api_request", fake_api)
    marker = "<!-- forge-issue order_id=order-1 -->"
    created = find_or_create_github_issue(
        "yordi68",
        "refund-desk",
        token,
        title="refund-desk: new_product order-1",
        body=f"# title\n\n{marker}\n",
        marker=marker,
    )
    assert created["created"] is True
    assert created["ref"] == "#12"
    assert created["number"] == 12
    assert created_bodies[0]["body"].find(marker) >= 0

    def fake_existing(method, url, *, token, json_body=None, timeout=15.0):
        calls.append((method, url, json_body))
        assert method == "GET"
        return _FakeResponse(
            200,
            [
                {
                    "number": 12,
                    "body": f"already there\n{marker}\n",
                    "html_url": "https://github.com/yordi68/refund-desk/issues/12",
                }
            ],
        )

    monkeypatch.setattr(git_remote, "_github_api_request", fake_existing)
    found = find_or_create_github_issue(
        "yordi68",
        "refund-desk",
        token,
        title="title",
        body=f"body {marker}",
        marker=marker,
    )
    assert found["created"] is False
    assert found["ref"] == "#12"

    def failing_api(method, url, *, token, json_body=None, timeout=15.0):
        if method == "GET":
            return _FakeResponse(403, {"message": f"forbidden for {token}"})
        raise AssertionError("must not create after failed lookup")

    monkeypatch.setattr(git_remote, "_github_api_request", failing_api)
    with pytest.raises(GitRemoteError) as excinfo:
        find_or_create_github_issue(
            "yordi68",
            "refund-desk",
            token,
            title="title",
            body="body",
            marker=marker,
        )
    assert token not in str(excinfo.value)
    assert "403" in str(excinfo.value)
    assert "***" in str(excinfo.value) or "[REDACTED]" in str(excinfo.value)


def test_verify_remote_head_and_commit_exists_for_local_bare(tmp_path):
    repo, sha = _make_repo(tmp_path)
    remote_root = tmp_path / "remotes"
    public = push_product_repo(
        repo,
        "refund-desk",
        str(remote_root),
        fallback_repo_url="https://github.com/example/fallback.git",
    )
    assert public == "https://github.com/example/fallback"
    bare = remote_root / "refund-desk.git"
    assert verify_remote_head(repo, str(bare), sha) == sha
    assert verify_remote_commit_exists(repo, "refund-desk", sha, str(remote_root))
    with pytest.raises(GitRemoteError) as excinfo:
        verify_remote_head(repo, str(bare), "b" * 40)
    assert "expected" in str(excinfo.value)
    assert verify_remote_commit_exists(repo, "refund-desk", "c" * 40, str(remote_root)) is False


def test_push_product_repo_verifies_remote_sha_after_push(tmp_path, monkeypatch):
    repo, sha = _make_repo(tmp_path)
    remote_root = tmp_path / "remotes"

    def fake_verify(repo_path, push_target, expected_sha, *, secrets=(), display="remote"):
        raise GitRemoteError("remote verification failed: simulated mismatch")

    real_push_git = git_remote._push_git

    def wrapped_push(repo_path, push_target, display, *, secrets):
        real_push_git(repo_path, push_target, display, secrets=secrets)

    monkeypatch.setattr(git_remote, "verify_remote_head", fake_verify)
    with pytest.raises(GitRemoteError) as excinfo:
        push_product_repo(
            repo,
            "refund-desk",
            str(remote_root),
            fallback_repo_url="https://github.com/example/fallback.git",
        )
    assert "remote verification failed" in str(excinfo.value)
    assert _git(remote_root / "refund-desk.git", "rev-parse", "refs/heads/main").strip() == sha
