"""Publish built product repositories to the configured git remote.

Resolution rules for ``SIMHOURS_GIT_REMOTE``:

* A local filesystem path or ``file://`` URL is treated as a root directory
  containing one bare repository per product (``<root>/<product_id>.git``).
  A path that contains ``{product_id}`` or ends in ``.git`` is used verbatim.
  Missing bare repositories are initialized with ``git init --bare``.
* An ``https://`` URL may contain a ``{product_id}`` placeholder. A URL ending
  in ``.git`` (without a placeholder) is used verbatim; any other base URL has
  ``/<product_id>.git`` appended. Credentials embedded in the URL are used for
  the push only and stripped from the public release URL.
* GitHub HTTPS targets can create the public repository through the GitHub
  REST API when ``SIMHOURS_GIT_TOKEN`` is set and auto-create is enabled.

Release ``repo_url`` values are always credential-free HTTPS URLs. Local/file
remotes have no publicly reachable URL, so they fall back to the configured
harness repository URL. Tokens and embedded credentials are never persisted in
git config, logged, or included in raised errors.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, quote_plus, unquote, urlsplit

import httpx

from harness.redaction import register_secret

logger = logging.getLogger("harness.git_remote")

DEFAULT_PUBLIC_REPO_URL = "https://github.com/yordi68/verified-delivery-harness"
_PUBLIC_HTTPS_RE = re.compile(r"^https://[^\s]{1,492}$")
_URL_USERINFO_RE = re.compile(r"(https?://)[^\s/@]+@")
_GITHUB_API = "https://api.github.com"


class GitRemoteError(RuntimeError):
    """Raised when a configured product remote cannot be resolved or pushed."""


@dataclass(frozen=True)
class ResolvedRemote:
    kind: str
    push_target: str = field(repr=False)
    public_url: str
    display: str
    local_path: Path | None = None
    hostname: str = ""
    owner: str | None = None
    repo: str | None = None
    embedded_secrets: tuple[str, ...] = field(default_factory=tuple, repr=False)


def normalize_public_repo_url(value: Any) -> str:
    """Return a credential-free, browser-friendly HTTPS repo URL, or ''."""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    # Strip embedded userinfo before parsing so an unescaped '@' in a password
    # cannot confuse host extraction.
    cleaned = _URL_USERINFO_RE.sub(r"\1", raw)
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return ""
    if parts.scheme.lower() != "https" or not parts.hostname:
        return ""
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        return ""
    if port is not None and port != 443:
        host = f"{host}:{port}"
    path = parts.path or ""
    if len(path) > 1:
        path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    url = f"https://{host}{path}"
    return url if _PUBLIC_HTTPS_RE.fullmatch(url) else ""


def default_public_repo_url(configured: str | None = None) -> str:
    """Return the sanitized configured repo URL or the actual harness fallback."""
    normalized = normalize_public_repo_url(configured)
    if normalized:
        return normalized
    normalized = normalize_public_repo_url(DEFAULT_PUBLIC_REPO_URL)
    return normalized or DEFAULT_PUBLIC_REPO_URL


def _embedded_secret_values(target: str) -> tuple[str, ...]:
    try:
        parts = urlsplit(target)
    except ValueError:
        return ()
    if "@" not in parts.netloc:
        return ()
    userinfo = parts.netloc.rsplit("@", 1)[0]
    values: list[str] = [userinfo, unquote(userinfo)]
    if parts.password:
        values.extend([parts.password, unquote(parts.password)])
    if parts.username and ":" not in userinfo:
        values.extend([parts.username, unquote(parts.username)])
    result: list[str] = []
    for item in values:
        if item and item not in result:
            result.append(item)
    return tuple(result)


def _github_owner_repo(hostname: str, path: str) -> tuple[str | None, str | None]:
    if hostname.lower() != "github.com":
        return None, None
    segments = [unquote(segment) for segment in path.strip("/").split("/") if segment]
    if len(segments) != 2:
        return None, None
    owner = segments[0].strip()
    repo = segments[1].strip()
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        return None, None
    return owner, repo


def _is_existing_bare_repo(path: Path) -> bool:
    try:
        if not path.is_dir():
            return False
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--is-bare-repository"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and proc.stdout.strip().lower() == "true"


def resolve_remote_target(
    remote: str,
    product_id: str,
    *,
    fallback_repo_url: str | None = None,
) -> ResolvedRemote:
    """Resolve ``SIMHOURS_GIT_REMOTE`` for one product without side effects."""
    if not isinstance(remote, str) or not remote.strip():
        raise GitRemoteError("git remote is not configured")
    product = str(product_id or "").strip()
    if not product:
        raise GitRemoteError("product_id is required to resolve the git remote")
    raw = remote.strip()
    public_fallback = default_public_repo_url(fallback_repo_url)

    try:
        parts = urlsplit(raw)
    except ValueError:
        raise GitRemoteError("git remote URL is malformed") from None
    scheme = parts.scheme.lower()

    if scheme == "file":
        if parts.netloc not in ("", "localhost"):
            raise GitRemoteError("file:// git remote must point to a local path")
        raw_path = unquote(parts.path)
        if not raw_path:
            raise GitRemoteError("file:// git remote has no path")
        has_placeholder = "{product_id}" in raw_path
        expanded = raw_path.replace("{product_id}", product) if has_placeholder else raw_path
        path = Path(expanded).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        exact = (
            has_placeholder
            or raw_path.rstrip("/\\").endswith(".git")
            or _is_existing_bare_repo(path)
        )
        if not exact:
            path = path / f"{product}.git"
        return ResolvedRemote(
            kind="local",
            push_target=str(path),
            public_url=public_fallback,
            display=str(path),
            local_path=path,
        )

    if scheme == "https":
        if not parts.hostname:
            raise GitRemoteError("https git remote is missing a host")
        encoded_product = quote(product, safe="")
        if "{product_id}" in raw:
            target = raw.replace("{product_id}", encoded_product)
        elif raw.rstrip("/").endswith(".git"):
            target = raw.rstrip("/")
        else:
            target = f"{raw.rstrip('/')}/{encoded_product}.git"
        try:
            target_parts = urlsplit(target)
        except ValueError:
            raise GitRemoteError("git remote URL is malformed") from None
        if target_parts.scheme.lower() != "https" or not target_parts.hostname:
            raise GitRemoteError("git remote is not a valid https URL")
        hostname = target_parts.hostname.lower()
        owner, repo = _github_owner_repo(hostname, target_parts.path)
        public_url = normalize_public_repo_url(target) or public_fallback
        return ResolvedRemote(
            kind="https",
            push_target=target,
            public_url=public_url,
            display=public_url,
            hostname=hostname,
            owner=owner,
            repo=repo,
            embedded_secrets=_embedded_secret_values(target),
        )

    if scheme:
        raise GitRemoteError(f"unsupported git remote scheme: {scheme}")
    if re.match(r"^[^/\\]+@[^:]+:", raw):
        raise GitRemoteError("unsupported git remote; use https://, file://, or a local path")

    # Local filesystem path.
    has_placeholder = "{product_id}" in raw
    expanded = raw.replace("{product_id}", product) if has_placeholder else raw
    path = Path(expanded).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    exact = (
        has_placeholder
        or raw.rstrip("/\\").endswith(".git")
        or _is_existing_bare_repo(path)
    )
    if not exact:
        path = path / f"{product}.git"
    return ResolvedRemote(
        kind="local",
        push_target=str(path),
        public_url=public_fallback,
        display=str(path),
        local_path=path,
    )


def _redact(text: str, secrets: Iterable[str]) -> str:
    if not text:
        return ""
    result = str(text)
    values = {secret for secret in secrets if isinstance(secret, str) and secret}
    for secret in sorted(values, key=len, reverse=True):
        result = result.replace(secret, "***")
    result = _URL_USERINFO_RE.sub(r"\1***@", result)
    return result


def _ensure_bare_repo(path: Path, *, secrets: Iterable[str]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GitRemoteError(
            f"cannot create local git remote directory for {path}: {_redact(str(exc), secrets)[:300]}"
        ) from None
    if path.exists():
        if path.is_dir() and not any(path.iterdir()):
            pass  # empty directory: initialize below
        else:
            check = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--is-bare-repository"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=15,
            )
            if check.returncode == 0 and check.stdout.strip().lower() == "true":
                return
            raise GitRemoteError(f"local git remote {path} exists but is not a bare git repository")
    try:
        init = subprocess.run(
            ["git", "init", "--bare", "-q", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitRemoteError(
            f"failed to initialize bare git remote {path}: {_redact(str(exc), secrets)[:300]}"
        ) from None
    if init.returncode != 0:
        detail = _redact((init.stderr or init.stdout or "").strip(), secrets)
        raise GitRemoteError(f"failed to initialize bare git remote {path}: {detail[:300]}")
    # Make `main` the remote's default branch for fresh clones; non-fatal.
    subprocess.run(
        ["git", "-C", str(path), "symbolic-ref", "HEAD", "refs/heads/main"],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


def _redact_known(text: str, resolved: ResolvedRemote, token: str | None) -> str:
    secrets: list[str] = list(resolved.embedded_secrets)
    if token:
        secrets.extend([token, quote(token, safe=""), quote_plus(token)])
    return _redact(text, secrets)


def _github_api_request(
    method: str,
    url: str,
    *,
    token: str,
    json_body: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> Any:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "verified-delivery-harness",
    }
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            return client.request(method, url, headers=headers, json=json_body)
    except httpx.HTTPError as exc:
        message = _redact(str(exc), [token, quote(token, safe=""), quote_plus(token)])
        raise GitRemoteError(f"GitHub API {method} request failed: {message[:300]}") from None


def _response_message(response: Any) -> str:
    try:
        payload = response.json()
    except Exception:
        return ""
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str) and message:
            return f": {message[:200]}"
    return ""


def ensure_github_repository(
    owner: str,
    repo: str,
    token: str,
    *,
    account_type: str | None = None,
    github_app: bool = False,
) -> None:
    """Ensure a public GitHub repository exists, creating it if missing.

    A 422 response is treated as idempotent success (the repository already
    exists or was created concurrently). Errors never include the token.
    """
    secrets = [token, quote(token, safe=""), quote_plus(token)]
    owner_q = quote(owner, safe="")
    repo_q = quote(repo, safe="")
    normalized_account_type = str(account_type or "").strip().lower()
    is_personal_account = normalized_account_type == "user"
    is_organization_account = normalized_account_type == "organization"
    try:
        check = _github_api_request(
            "GET",
            f"{_GITHUB_API}/repos/{owner_q}/{repo_q}",
            token=token,
        )
        status = int(check.status_code)
        if status == 200:
            return
        if status != 404:
            detail = _response_message(check)
            raise GitRemoteError(
                f"GitHub repository lookup for {owner}/{repo} failed with HTTP {status}{detail}"
            )

        if github_app and is_personal_account:
            raise GitRemoteError(
                f"GitHub Apps cannot create repositories on personal account '{owner}'; "
                "install the GitHub App on an organization or create the repository manually"
            )

        if is_organization_account:
            endpoints = [f"{_GITHUB_API}/orgs/{owner_q}/repos"]
        else:
            login: str | None = None
            try:
                user_response = _github_api_request("GET", f"{_GITHUB_API}/user", token=token)
                if int(user_response.status_code) == 200:
                    user_payload = user_response.json()
                    if isinstance(user_payload, dict) and isinstance(user_payload.get("login"), str):
                        login = user_payload["login"]
            except GitRemoteError:
                raise
            except Exception:
                login = None

            if login and login.lower() == owner.lower():
                endpoints = [
                    f"{_GITHUB_API}/user/repos",
                    f"{_GITHUB_API}/orgs/{owner_q}/repos",
                ]
            elif login:
                endpoints = [f"{_GITHUB_API}/orgs/{owner_q}/repos"]
            else:
                endpoints = [
                    f"{_GITHUB_API}/user/repos",
                    f"{_GITHUB_API}/orgs/{owner_q}/repos",
                ]

        payload = {"name": repo, "private": False, "auto_init": False}
        last_status: int | None = None
        last_detail = ""
        for endpoint in endpoints:
            created = _github_api_request("POST", endpoint, token=token, json_body=payload)
            create_status = int(created.status_code)
            if create_status in (200, 201, 422):
                return
            last_status = create_status
            last_detail = _response_message(created)
            if create_status not in (403, 404):
                break
        hint = (
            "; GitHub Apps cannot create repositories on personal accounts, "
            "so install the App on an organization or create the repository manually"
            if github_app
            else ""
        )
        raise GitRemoteError(
            f"GitHub repository creation for {owner}/{repo} failed with HTTP {last_status}{last_detail}{hint}"
        )
    except GitRemoteError as exc:
        safe = _redact(str(exc), secrets)
        if safe == str(exc):
            raise
        raise GitRemoteError(safe) from None


def _issue_marker_matches(body: Any, marker: str, *, allow_legacy_order_marker: bool) -> bool:
    text = str(body or "")
    if not marker:
        return False
    if marker in text:
        return True
    lines = [line.strip() for line in marker.splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    order_marker = lines[0]
    run_marker = lines[1]
    if order_marker in text and run_marker in text:
        return True
    if allow_legacy_order_marker and order_marker in text and "<!-- forge-issue run_id=" not in text:
        return True
    return False


def find_or_create_github_issue(
    owner: str,
    repo: str,
    token: str,
    *,
    title: str,
    body: str,
    marker: str,
    allow_legacy_order_marker: bool = False,
) -> dict[str, Any]:
    secrets = [token, quote(token, safe=""), quote_plus(token)]
    owner_q = quote(owner, safe="")
    repo_q = quote(repo, safe="")
    base = f"{_GITHUB_API}/repos/{owner_q}/{repo_q}/issues"
    try:
        listing = _github_api_request(
            "GET",
            f"{base}?state=all&per_page=100",
            token=token,
        )
        status = int(listing.status_code)
        if status == 200:
            try:
                payload = listing.json()
            except Exception:
                payload = None
            if isinstance(payload, list):
                for item in payload:
                    if not isinstance(item, dict) or item.get("pull_request") is not None:
                        continue
                    raw_body = item.get("body")
                    if _issue_marker_matches(
                        raw_body,
                        marker,
                        allow_legacy_order_marker=allow_legacy_order_marker,
                    ):
                        number = item.get("number")
                        if isinstance(number, int) and not isinstance(number, bool):
                            ref = f"#{number}"
                            return {
                                "number": number,
                                "ref": ref,
                                "url": str(item.get("html_url") or ""),
                                "created": False,
                            }
        elif status != 404:
            detail = _response_message(listing)
            raise GitRemoteError(
                f"GitHub issue lookup for {owner}/{repo} failed with HTTP {status}{detail}"
            )
        created = _github_api_request(
            "POST",
            base,
            token=token,
            json_body={"title": title, "body": body},
        )
        create_status = int(created.status_code)
        if create_status not in (200, 201):
            detail = _response_message(created)
            raise GitRemoteError(
                f"GitHub issue creation for {owner}/{repo} failed with HTTP {create_status}{detail}"
            )
        try:
            created_payload = created.json()
        except Exception:
            created_payload = None
        if not isinstance(created_payload, dict):
            raise GitRemoteError(f"GitHub issue creation for {owner}/{repo} returned an invalid response")
        number = created_payload.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            raise GitRemoteError(f"GitHub issue creation for {owner}/{repo} returned no issue number")
        return {
            "number": number,
            "ref": f"#{number}",
            "url": str(created_payload.get("html_url") or ""),
            "created": True,
        }
    except GitRemoteError as exc:
        safe = _redact(str(exc), secrets)
        if safe == str(exc):
            raise
        raise GitRemoteError(safe) from None


def _github_push_url(target: str, token: str) -> str:
    try:
        parts = urlsplit(target)
    except ValueError:
        return target
    if parts.scheme.lower() != "https" or not parts.hostname:
        return target
    if parts.username is not None:
        return target
    netloc = parts.netloc.rsplit("@", 1)[-1]
    path = parts.path or ""
    query = f"?{parts.query}" if parts.query else ""
    fragment = f"#{parts.fragment}" if parts.fragment else ""
    return f"https://x-access-token:{quote(token, safe='')}@{netloc}{path}{query}{fragment}"


def verify_remote_head(
    repo_path: Path | str,
    push_target: str,
    expected_sha: str,
    *,
    secrets: Iterable[str] = (),
    display: str = "remote",
) -> str:
    git_dir = Path(repo_path)
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    expected = str(expected_sha or "").strip().lower()
    if not expected:
        raise GitRemoteError(f"cannot verify remote {display}: expected commit is empty")
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(git_dir),
                "ls-remote",
                "--refs",
                push_target,
                "refs/heads/main",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        message = _redact(str(exc), secrets)
        raise GitRemoteError(
            f"remote verification for {display} failed: {message[:300]}"
        ) from None
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout or "").strip()
        message = _redact(output, secrets)
        raise GitRemoteError(
            f"remote verification for {display} failed: {message[:500]}"
        )
    remote_sha = ""
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == "refs/heads/main":
            remote_sha = parts[0].strip().lower()
            break
    if not remote_sha:
        raise GitRemoteError(
            f"remote verification for {display} failed: refs/heads/main is missing"
        )
    if remote_sha != expected:
        raise GitRemoteError(
            f"remote verification for {display} failed: remote main is {remote_sha}, "
            f"expected {expected}"
        )
    return remote_sha


def verify_remote_commit_exists(
    repo_path: Path | str,
    product_id: str,
    commit_sha: str,
    remote: str,
    *,
    token: str | None = None,
    fallback_repo_url: str | None = None,
) -> bool:
    expected = str(commit_sha or "").strip().lower()
    if not expected or not re.fullmatch(r"[0-9a-f]{7,64}", expected):
        return False
    token_text = token.strip() if isinstance(token, str) and token.strip() else None
    resolved = resolve_remote_target(remote, product_id, fallback_repo_url=fallback_repo_url)
    secrets: list[str] = list(resolved.embedded_secrets)
    if token_text:
        secrets.extend([token_text, quote(token_text, safe=""), quote_plus(token_text)])
    if resolved.kind == "local":
        if resolved.local_path is None:
            return False
        try:
            proc = subprocess.run(
                [
                    "git",
                    "--git-dir",
                    str(resolved.local_path),
                    "cat-file",
                    "-e",
                    f"{expected}^{{commit}}",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0
    if resolved.hostname == "github.com" and resolved.owner and resolved.repo:
        headers = {"Accept": "application/vnd.github+json"}
        if token_text:
            headers["Authorization"] = f"Bearer {token_text}"
        try:
            response = httpx.get(
                f"{_GITHUB_API}/repos/{resolved.owner}/{resolved.repo}/commits/{expected}",
                headers=headers,
                timeout=15.0,
            )
            if response.status_code == 200:
                return True
            if response.status_code in (404, 422):
                return False
        except httpx.HTTPError:
            pass
    push_target = resolved.push_target
    if token_text:
        push_target = _github_push_url(push_target, token_text)
        secrets.append(push_target)
    try:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_path),
                "ls-remote",
                push_target,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0].strip().lower() == expected:
            return True
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == "refs/heads/main":
            return parts[0].strip().lower() == expected
    return False


def _push_git(
    repo_path: Path,
    push_target: str,
    display: str,
    *,
    secrets: Iterable[str],
) -> None:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_path),
                "push",
                "--porcelain",
                push_target,
                "HEAD:refs/heads/main",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        message = _redact(str(exc), secrets)
        raise GitRemoteError(f"git push to {display} failed: {message[:300]}") from None
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout or "").strip()
        lowered = output.lower()
        if any(
            marker in lowered
            for marker in (
                "non-fast-forward",
                "fetch first",
                "updates were rejected",
                "failed to push some refs",
            )
        ):
            fetched = subprocess.run(
                ["git", "-C", str(repo_path), "fetch", "--no-tags", push_target, "main"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=60,
                env=env,
            )
            old_sha = ""
            if fetched.returncode == 0:
                rev = subprocess.run(
                    ["git", "-C", str(repo_path), "rev-parse", "FETCH_HEAD"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=15,
                    env=env,
                )
                if rev.returncode == 0:
                    old_sha = rev.stdout.strip().lower()
            archived = False
            if old_sha:
                archive_ref = f"refs/heads/archive-before-{old_sha[:12]}"
                archive = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo_path),
                        "push",
                        push_target,
                        f"{old_sha}:{archive_ref}",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=60,
                    env=env,
                )
                archived = archive.returncode == 0
            if archived and old_sha:
                forced = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo_path),
                        "push",
                        "--porcelain",
                        f"--force-with-lease=refs/heads/main:{old_sha}",
                        push_target,
                        "HEAD:refs/heads/main",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=60,
                    env=env,
                )
                if forced.returncode == 0:
                    proc = forced
                else:
                    message = _redact(
                        (forced.stderr or forced.stdout or "").strip(), secrets
                    )
                    raise GitRemoteError(
                        f"git push to {display} failed after archiving remote history: "
                        f"{message[:500]}"
                    )
            else:
                message = _redact(output, secrets)
                raise GitRemoteError(
                    f"git push to {display} failed; could not preserve existing remote history: "
                    f"{message[:500]}"
                )
        else:
            message = _redact(output, secrets)
            raise GitRemoteError(f"git push to {display} failed: {message[:500]}")
    try:
        head_proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        message = _redact(str(exc), secrets)
        raise GitRemoteError(f"remote verification for {display} failed: {message[:300]}") from None
    expected_sha = head_proc.stdout.strip().lower() if head_proc.returncode == 0 else ""
    verify_remote_head(
        repo_path,
        push_target,
        expected_sha,
        secrets=secrets,
        display=display,
    )


def push_product_repo(
    repo_path: Path | str,
    product_id: str,
    remote: str,
    *,
    token: str | None = None,
    auto_create: bool = True,
    fallback_repo_url: str | None = None,
    account_type: str | None = None,
    github_app: bool = False,
) -> str:
    """Push ``HEAD`` to ``refs/heads/main`` on the resolved remote.

    Returns the credential-free public HTTPS repo URL for the release.
    Raises :class:`GitRemoteError` with sanitized output on any failure.
    """
    token_text = token.strip() if isinstance(token, str) and token.strip() else None
    resolved = resolve_remote_target(remote, product_id, fallback_repo_url=fallback_repo_url)
    secrets: list[str] = list(resolved.embedded_secrets)
    if token_text:
        secrets.extend([token_text, quote(token_text, safe=""), quote_plus(token_text)])
    for secret in (token_text, *resolved.embedded_secrets):
        if secret:
            register_secret(secret)

    try:
        if resolved.kind == "local":
            if resolved.local_path is None:
                raise GitRemoteError("local git remote path could not be resolved")
            _ensure_bare_repo(resolved.local_path, secrets=secrets)
            _push_git(
                Path(repo_path),
                resolved.push_target,
                resolved.display,
                secrets=secrets,
            )
            return resolved.public_url

        if (
            resolved.hostname == "github.com"
            and token_text
            and auto_create
            and resolved.owner
            and resolved.repo
        ):
            if github_app or account_type:
                ensure_github_repository(
                    resolved.owner,
                    resolved.repo,
                    token_text,
                    account_type=account_type,
                    github_app=github_app,
                )
            else:
                ensure_github_repository(resolved.owner, resolved.repo, token_text)

        push_target = resolved.push_target
        if token_text:
            push_target = _github_push_url(push_target, token_text)
        secrets.append(push_target)
        _push_git(
            Path(repo_path),
            push_target,
            resolved.public_url or resolved.display,
            secrets=secrets,
        )
        return resolved.public_url
    except GitRemoteError as exc:
        raise GitRemoteError(_redact(str(exc), secrets)) from None
    except Exception as exc:
        raise GitRemoteError(
            _redact(f"git remote publish failed: {exc}", secrets)[:500]
        ) from None
