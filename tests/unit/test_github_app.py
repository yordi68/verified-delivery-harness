from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from pydantic import SecretStr

from harness.builders import git_remote
from harness.builders.github_app import (
    ENV_APP_ID,
    ENV_GIT_TOKEN,
    ENV_INSTALLATION_ID,
    ENV_PRIVATE_KEY,
    ENV_PRIVATE_KEY_B64,
    ENV_PRIVATE_KEY_PATH,
    GitHubAppAuth,
    GitHubAppConfigError,
    GitHubAppError,
    resolve_github_auth,
    resolve_github_token,
)
from harness.builders.placeholder import BuilderError, PlaceholderBuilder
from harness.config import Settings
from harness.redaction import clear_secrets, redact_text
from harness.storage.database import Database

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_ENV_KEYS = (
    ENV_APP_ID,
    ENV_INSTALLATION_ID,
    ENV_PRIVATE_KEY,
    ENV_PRIVATE_KEY_B64,
    ENV_PRIVATE_KEY_PATH,
    ENV_GIT_TOKEN,
)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    for name in APP_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    clear_secrets()
    yield
    clear_secrets()


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "test.db")
    await database.initialize()
    yield database
    await database.close()


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def private_pem(rsa_key):
    return rsa_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")


def _pkcs1_pem(rsa_key):
    return rsa_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode("utf-8")


def _b64(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _decode_segment(segment: str):
    padding_len = (-len(segment)) % 4
    raw = base64.urlsafe_b64decode(segment + "=" * padding_len)
    return json.loads(raw.decode("utf-8"))


def _decode_jwt(token: str, public_key):
    header_segment, payload_segment, signature_segment = token.split(".")
    header = _decode_segment(header_segment)
    payload = _decode_segment(payload_segment)
    padding_len = (-len(signature_segment)) % 4
    signature = base64.urlsafe_b64decode(signature_segment + "=" * padding_len)
    public_key.verify(
        signature,
        f"{header_segment}.{payload_segment}".encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    return header, payload


def _iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _auth_from_env(env, **kwargs):
    auth = GitHubAppAuth.from_env(env, **kwargs)
    assert auth is not None
    return auth


def _app_env(private_pem: str, **overrides):
    env = {
        ENV_APP_ID: "12345",
        ENV_INSTALLATION_ID: "77",
        ENV_PRIVATE_KEY_B64: _b64(private_pem),
    }
    env.update(overrides)
    return env


def _settings(monkeypatch, tmp_path, **env):
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work"))
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dGVzdC1zZWNyZXQ=")
    for name in APP_ENV_KEYS + ("SIMHOURS_GIT_REMOTE", "SIMHOURS_GIT_AUTO_CREATE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    loaded = Settings(_env_file=None)
    loaded.ensure_dirs()
    return loaded


def _order(**overrides):
    order = {
        "order_id": "order-1",
        "run_id": "run-1",
        "product_id": "refund-desk",
        "kind": "new_product",
        "client_name": "Acme Returns",
        "request_text": "Build a refund desk",
    }
    order.update(overrides)
    return order


class _FakeResponse:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _installation_payload(login: str = "acme-org", account_type: str = "Organization"):
    return {
        "id": 77,
        "account": {"login": login, "type": account_type},
        "permissions": {
            "contents": "write",
            "issues": "write",
            "administration": "write",
            "metadata": "read",
        },
        "repository_selection": "all",
    }


def test_app_jwt_rs256_claims_signature_and_pem_formats(rsa_key, private_pem):
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
    auth = GitHubAppAuth(
        app_id=12345,
        private_key_pem=private_pem,
        clock=lambda: now,
    )
    token = auth.app_jwt()
    header, payload = _decode_jwt(token, rsa_key.public_key())
    assert header == {"alg": "RS256", "typ": "JWT"}
    assert payload["iss"] == 12345
    assert payload["iat"] == int(now.timestamp()) - 60
    assert payload["exp"] == int(now.timestamp()) + 540
    assert payload["exp"] - payload["iat"] == 600

    pkcs1 = _pkcs1_pem(rsa_key)
    auth_pkcs1 = GitHubAppAuth(app_id="12345", private_key=pkcs1, clock=lambda: now)
    header_pkcs1, payload_pkcs1 = _decode_jwt(auth_pkcs1.app_jwt(), rsa_key.public_key())
    assert header_pkcs1["alg"] == "RS256"
    assert payload_pkcs1["iss"] == "12345"
    assert auth_pkcs1.create_jwt() == auth_pkcs1.build_jwt()

    position = len(token) // 2
    replacement = "A" if token[position] != "A" else "B"
    tampered = token[:position] + replacement + token[position + 1 :]
    with pytest.raises(Exception):
        _decode_jwt(tampered, rsa_key.public_key())
    assert "BEGIN PRIVATE KEY" not in repr(auth)
    assert private_pem not in repr(auth)
    assert "PRIVATE KEY" not in str(auth)


def test_app_auth_rejects_invalid_or_non_rsa_keys_without_leaking_key():
    ec_key = ec.generate_private_key(ec.SECP256R1())
    ec_pem = ec_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    with pytest.raises(GitHubAppConfigError):
        GitHubAppAuth(app_id="1", private_key_pem=ec_pem)
    secret_material = "not-a-real-pem-secret-material-1234567890"
    with pytest.raises(GitHubAppConfigError) as excinfo:
        GitHubAppAuth(app_id="1", private_key_pem=secret_material)
    assert secret_material not in str(excinfo.value)
    assert secret_material not in redact_text(f"leaked {secret_material}")
    with pytest.raises(GitHubAppConfigError):
        GitHubAppAuth(app_id="1", private_key_pem="")
    with pytest.raises(GitHubAppConfigError):
        GitHubAppAuth(app_id="", private_key_pem=ec_pem)


def test_installation_auto_discovery_single_mints_and_caches_token(
    rsa_key, private_pem
):
    now_ts = 1_800_000_000.0
    requests: list[httpx.Request] = []
    mint_payload = {
        "token": "ghs_single_install_token_123456",
        "expires_at": _iso(now_ts + 3600),
        "permissions": {"contents": "write", "issues": "write"},
        "repository_selection": "all",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        authorization = request.headers.get("authorization", "")
        assert authorization.startswith("Bearer ")
        jwt_token = authorization.split(" ", 1)[1]
        _, payload = _decode_jwt(jwt_token, rsa_key.public_key())
        assert str(payload["iss"]) == "12345"
        if request.method == "GET" and request.url.path == "/app/installations":
            return httpx.Response(200, json=[_installation_payload()])
        if request.method == "GET" and request.url.path == "/app/installations/77":
            return httpx.Response(200, json=_installation_payload())
        if (
            request.method == "POST"
            and request.url.path == "/app/installations/77/access_tokens"
        ):
            return httpx.Response(201, json=mint_payload)
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        transport=httpx.MockTransport(handler),
        clock=lambda: now_ts,
    )
    token = auth.installation_token()
    assert token == mint_payload["token"]
    assert len(requests) == 2
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/app/installations"
    assert requests[1].method == "POST"
    assert requests[1].url.path == "/app/installations/77/access_tokens"
    assert requests[1].headers.get("accept") == "application/vnd.github+json"
    assert requests[1].headers.get("x-github-api-version") == "2022-11-28"

    info = auth.installation_info()
    assert info["installation_id"] == 77
    assert info["account_login"] == "acme-org"
    assert info["account_type"] == "Organization"
    assert info["permissions"]["administration"] == "write"
    assert len(requests) == 3
    assert requests[2].method == "GET"
    assert requests[2].url.path == "/app/installations/77"
    assert token not in json.dumps(info)
    assert private_pem not in json.dumps(info)
    assert token not in repr(auth)
    assert "ghs_single" not in repr(auth)
    assert token not in redact_text(f"token={token}")
    assert "[REDACTED]" in redact_text(f"token={token}")
    assert private_pem not in redact_text(f"key={private_pem}")


def test_installation_auto_discovery_none_and_multiple_raise_clear_errors(private_pem):
    calls: list[tuple[str, str]] = []

    def none_handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json=[])

    auth_none = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        transport=httpx.MockTransport(none_handler),
    )
    with pytest.raises(GitHubAppError) as exc_none:
        auth_none.installation_token()
    message_none = str(exc_none.value)
    assert "no GitHub App installations found" in message_none
    assert ENV_INSTALLATION_ID in message_none
    assert "Bearer" not in message_none
    assert private_pem not in message_none
    assert calls == [("GET", "/app/installations")]

    def multiple_handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(
            200,
            json=[
                _installation_payload("acme-org", "Organization"),
                {"id": 88, "account": {"login": "other-org", "type": "Organization"}},
            ],
        )

    auth_multiple = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        transport=httpx.MockTransport(multiple_handler),
    )
    with pytest.raises(GitHubAppError) as exc_multiple:
        auth_multiple.installation_token()
    message_multiple = str(exc_multiple.value)
    assert "multiple GitHub App installations" in message_multiple
    assert "77 (acme-org)" in message_multiple
    assert "88 (other-org)" in message_multiple
    assert ENV_INSTALLATION_ID in message_multiple
    assert private_pem not in message_multiple
    assert not any(method == "POST" for method, _path in calls)


def test_explicit_installation_id_skips_discovery_and_token_caches_refreshes(
    rsa_key, private_pem
):
    clock = {"now": 1_800_000_000.0}
    state = {"posts": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        authorization = request.headers.get("authorization", "")
        assert authorization.startswith("Bearer ")
        _decode_jwt(authorization.split(" ", 1)[1], rsa_key.public_key())
        if (
            request.method == "POST"
            and request.url.path == "/app/installations/55/access_tokens"
        ):
            state["posts"] += 1
            current = state["posts"]
            return httpx.Response(
                200,
                json={
                    "token": f"ghs_refresh_token_{current}_abcdef",
                    "expires_at": _iso(clock["now"] + 3600),
                    "permissions": {"contents": "write"},
                },
            )
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        installation_id="55",
        transport=httpx.MockTransport(handler),
        clock=lambda: clock["now"],
    )
    first = auth.installation_token()
    second = auth.installation_token()
    assert first == second == "ghs_refresh_token_1_abcdef"
    assert state["posts"] == 1
    assert auth.get_installation_token() == first
    assert auth.access_token() == first
    assert auth.token() == first
    assert state["posts"] == 1

    auth.invalidate()
    third = auth.installation_token()
    assert third == "ghs_refresh_token_2_abcdef"
    assert state["posts"] == 2

    clock["now"] = clock["now"] + 3600 - 30
    fourth = auth.installation_token()
    assert fourth == "ghs_refresh_token_3_abcdef"
    assert state["posts"] == 3
    assert auth.last_token_record().expires_at_iso() == _iso(
        clock["now"] + 3600
    )
    assert auth.last_token_record().safe_dict()["permissions"] == {"contents": "write"}
    assert "ghs_refresh_token_3" not in repr(auth.last_token_record())

    auth.invalidate(55)
    fifth = auth.installation_token()
    assert fifth == "ghs_refresh_token_4_abcdef"
    assert state["posts"] == 4


def test_installation_token_cache_is_thread_safe(rsa_key, private_pem):
    lock = threading.Lock()
    state = {"posts": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        with lock:
            state["posts"] += 1
            current = state["posts"]
        return httpx.Response(
            200,
            json={
                "token": f"ghs_thread_token_{current}_abcdef",
                "expires_at": _iso(1_800_000_000.0 + 3600),
            },
        )

    auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        installation_id=99,
        transport=httpx.MockTransport(handler),
        clock=lambda: 1_800_000_000.0,
    )
    with ThreadPoolExecutor(max_workers=6) as pool:
        tokens = list(pool.map(lambda _index: auth.installation_token(), range(6)))
    assert len(set(tokens)) == 1
    assert state["posts"] == 1


def test_env_key_sources_b64_inline_escaped_and_path(rsa_key, private_pem, tmp_path):
    env_b64 = _app_env(private_pem)
    auth_b64 = _auth_from_env(env_b64)
    assert auth_b64.app_id == "12345"
    assert auth_b64.installation_id == 77
    _, payload = _decode_jwt(auth_b64.app_jwt(), rsa_key.public_key())
    assert payload["iss"] == "12345"

    env_inline = {
        ENV_APP_ID: "12345",
        ENV_INSTALLATION_ID: "77",
        ENV_PRIVATE_KEY: private_pem.replace("\n", "\\n"),
    }
    auth_inline = _auth_from_env(env_inline)
    _, payload_inline = _decode_jwt(auth_inline.app_jwt(), rsa_key.public_key())
    assert payload_inline["iss"] == "12345"

    key_path = tmp_path / "github-app.pem"
    key_path.write_text(private_pem, encoding="utf-8")
    env_path = {
        ENV_APP_ID: "54321",
        ENV_PRIVATE_KEY_PATH: str(key_path),
    }
    auth_path = _auth_from_env(env_path)
    assert auth_path.installation_id is None
    _, payload_path = _decode_jwt(auth_path.app_jwt(), rsa_key.public_key())
    assert payload_path["iss"] == "54321"


def test_env_key_source_validation_and_unconfigured(private_pem, tmp_path):
    assert GitHubAppAuth.from_env({}) is None
    assert GitHubAppAuth.from_env({ENV_INSTALLATION_ID: "77"}) is None
    assert GitHubAppAuth.from_env({ENV_APP_ID: "12345"}) is None
    assert GitHubAppAuth.from_env({ENV_PRIVATE_KEY_B64: _b64(private_pem)}) is None

    key_path = tmp_path / "key.pem"
    key_path.write_text(private_pem, encoding="utf-8")
    with pytest.raises(GitHubAppConfigError) as exc_multi:
        GitHubAppAuth.from_env(
            {
                ENV_APP_ID: "12345",
                ENV_PRIVATE_KEY_B64: _b64(private_pem),
                ENV_PRIVATE_KEY_PATH: str(key_path),
            }
        )
    message_multi = str(exc_multi.value)
    assert ENV_PRIVATE_KEY_B64 in message_multi
    assert ENV_PRIVATE_KEY_PATH in message_multi
    assert private_pem not in message_multi
    assert _b64(private_pem) not in message_multi

    with pytest.raises(GitHubAppConfigError) as exc_bad_b64:
        GitHubAppAuth.from_env(
            {ENV_APP_ID: "12345", ENV_PRIVATE_KEY_B64: "%%%%not-base64%%%%"}
        )
    assert "not valid base64" in str(exc_bad_b64.value)
    assert "not-base64" not in str(exc_bad_b64.value)

    with pytest.raises(GitHubAppConfigError):
        GitHubAppAuth.from_env(
            {ENV_APP_ID: "12345", ENV_PRIVATE_KEY_PATH: str(tmp_path / "missing.pem")}
        )
    with pytest.raises(GitHubAppConfigError):
        GitHubAppAuth(
            app_id="12345", private_key_pem=private_pem, installation_id="not-a-number"
        )


def test_app_info_and_installation_info_return_safe_metadata(rsa_key, private_pem):
    jwt_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        authorization = request.headers.get("authorization", "")
        assert authorization.startswith("Bearer ")
        jwt_token = authorization.split(" ", 1)[1]
        jwt_seen.append(jwt_token)
        _decode_jwt(jwt_token, rsa_key.public_key())
        if request.url.path == "/app":
            return httpx.Response(
                200,
                json={
                    "id": 12345,
                    "slug": "forge-bot",
                    "name": "Forge Bot",
                    "permissions": {"contents": "write", "metadata": "read"},
                },
            )
        if request.url.path == "/app/installations/77":
            return httpx.Response(200, json=_installation_payload())
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        installation_id=77,
        transport=httpx.MockTransport(handler),
    )
    app = auth.app_info()
    assert app["app_id"] == 12345
    assert app["slug"] == "forge-bot"
    assert app["name"] == "Forge Bot"
    assert app["permissions"] == {"contents": "write", "metadata": "read"}
    installation = auth.installation_info()
    assert installation["installation_id"] == 77
    assert installation["account_login"] == "acme-org"
    assert installation["account_type"] == "Organization"
    assert installation["repository_selection"] == "all"
    assert installation["permissions"]["issues"] == "write"
    assert private_pem not in json.dumps(app) + json.dumps(installation)
    assert all(jwt_token not in json.dumps(app) for jwt_token in jwt_seen)
    assert auth.cached_installation_info(77)["account_login"] == "acme-org"


def test_api_errors_redact_jwt_and_private_key(private_pem, rsa_key):
    captured = {"jwt": ""}

    def handler(request: httpx.Request) -> httpx.Response:
        authorization = request.headers.get("authorization", "")
        jwt_token = authorization.split(" ", 1)[1] if " " in authorization else ""
        captured["jwt"] = jwt_token
        return httpx.Response(
            401,
            json={"message": f"bad credentials for {jwt_token} and {private_pem}"},
        )

    auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        installation_id=77,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(GitHubAppError) as excinfo:
        auth.installation_token()
    message = str(excinfo.value)
    assert "HTTP 401" in message
    assert captured["jwt"] not in message
    assert private_pem not in message
    assert "***" in message or "[REDACTED]" in message
    for line in private_pem.splitlines():
        if len(line) > 30 and "-----" not in line:
            assert line not in message

    with pytest.raises(GitHubAppError) as info_exc:
        auth.app_info()
    assert captured["jwt"] not in str(info_exc.value)
    assert private_pem not in str(info_exc.value)


def test_settings_github_app_fields_aliases_repr_and_configured_property(
    monkeypatch, tmp_path, private_pem
):
    env = _app_env(private_pem)
    monkeypatch.setenv("SIMHOURS_WORKDIR", str(tmp_path / "work"))
    monkeypatch.setenv("SIMHOURS_REGISTRATION_SECRET", "whsec_dGVzdC1zZWNyZXQ=")
    monkeypatch.setenv(ENV_APP_ID, env[ENV_APP_ID])
    monkeypatch.setenv(ENV_INSTALLATION_ID, env[ENV_INSTALLATION_ID])
    monkeypatch.setenv(ENV_PRIVATE_KEY_B64, env[ENV_PRIVATE_KEY_B64])
    monkeypatch.setenv(ENV_GIT_TOKEN, "ghp_existing_settings_token_123")
    settings = Settings(_env_file=None)
    assert settings.github_app_id == "12345"
    assert settings.github_app_installation_id == "77"
    assert isinstance(settings.github_app_private_key_b64, SecretStr)
    assert settings.github_app_private_key_b64.get_secret_value() == _b64(private_pem)
    assert settings.github_app_configured is True
    assert settings.git_token.get_secret_value() == "ghp_existing_settings_token_123"
    assert private_pem not in repr(settings)
    assert _b64(private_pem) not in repr(settings)
    assert "ghp_existing_settings_token_123" not in repr(settings)

    monkeypatch.delenv(ENV_PRIVATE_KEY_B64)
    no_key = Settings(_env_file=None)
    assert no_key.github_app_configured is False


def test_resolve_github_token_prefers_existing_token_and_uses_app_otherwise(
    rsa_key, private_pem
):
    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"app API must not be called: {request.url}")

    env_with_token = _app_env(private_pem, **{ENV_GIT_TOKEN: "ghp_existing_priority"})
    token = resolve_github_token(
        env_with_token, transport=httpx.MockTransport(fail_handler)
    )
    assert token == "ghp_existing_priority"
    assert resolve_github_token({}) is None

    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/app/installations":
            return httpx.Response(200, json=[_installation_payload()])
        if (
            request.method == "POST"
            and request.url.path == "/app/installations/77/access_tokens"
        ):
            return httpx.Response(
                200,
                json={
                    "token": "ghs_resolved_app_token_123456",
                    "expires_at": _iso(1_800_000_000.0 + 3600),
                    "permissions": {"contents": "write"},
                },
            )
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    env_app = _app_env(private_pem)
    env_app.pop(ENV_INSTALLATION_ID)
    resolved = resolve_github_token(
        env_app,
        transport=httpx.MockTransport(handler),
        clock=lambda: 1_800_000_000.0,
    )
    assert resolved == "ghs_resolved_app_token_123456"
    assert getattr(resolved, "source", None) == "app"
    assert resolved not in repr(resolved)
    assert calls == [
        ("GET", "/app/installations"),
        ("POST", "/app/installations/77/access_tokens"),
    ]
    context = resolve_github_auth(
        env_app,
        transport=httpx.MockTransport(handler),
        clock=lambda: 1_800_000_000.0,
    )
    assert context is not None
    assert context.source == "app"
    assert context.token == resolved
    assert "ghs_resolved_app_token" not in repr(context)
    assert context.installation["account_login"] == "acme-org"


def test_resolve_github_token_from_settings_uses_app_installation(
    monkeypatch, tmp_path, private_pem
):
    env = _app_env(private_pem)
    settings = _settings(
        monkeypatch,
        tmp_path,
        **{
            ENV_APP_ID: env[ENV_APP_ID],
            ENV_INSTALLATION_ID: env[ENV_INSTALLATION_ID],
            ENV_PRIVATE_KEY_B64: env[ENV_PRIVATE_KEY_B64],
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if (
            request.method == "POST"
            and request.url.path == "/app/installations/77/access_tokens"
        ):
            return httpx.Response(
                200,
                json={
                    "token": "ghs_settings_app_token_abcdef",
                    "expires_at": _iso(1_800_000_000.0 + 3600),
                },
            )
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    token = resolve_github_token(
        settings,
        transport=httpx.MockTransport(handler),
        clock=lambda: 1_800_000_000.0,
    )
    assert token == "ghs_settings_app_token_abcdef"
    assert "ghs_settings_app_token" not in redact_text(f"value {token}")


async def test_builder_uses_github_app_token_for_github_remote_and_org_repo(
    db, monkeypatch, tmp_path, private_pem
):
    token = "ghs_builder_app_token_abcdef123"
    env = _app_env(private_pem)
    settings = _settings(
        monkeypatch,
        tmp_path,
        SIMHOURS_GIT_REMOTE="https://github.com/acme-org/{product_id}.git",
        **{
            ENV_APP_ID: env[ENV_APP_ID],
            ENV_INSTALLATION_ID: env[ENV_INSTALLATION_ID],
            ENV_PRIVATE_KEY_B64: env[ENV_PRIVATE_KEY_B64],
        },
    )
    auth_calls: list[tuple[str, str]] = []

    def auth_handler(request: httpx.Request) -> httpx.Response:
        auth_calls.append((request.method, request.url.path))
        if request.url.path == "/app/installations/77":
            return httpx.Response(200, json=_installation_payload("acme-org", "Organization"))
        if (
            request.method == "POST"
            and request.url.path == "/app/installations/77/access_tokens"
        ):
            return httpx.Response(
                200,
                json={
                    "token": token,
                    "expires_at": _iso(1_800_000_000.0 + 3600),
                    "permissions": {"contents": "write", "issues": "write"},
                },
            )
        raise AssertionError(f"unexpected auth request {request.method} {request.url}")

    auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        installation_id=77,
        transport=httpx.MockTransport(auth_handler),
        clock=lambda: 1_800_000_000.0,
    )
    monkeypatch.setattr(
        GitHubAppAuth,
        "from_settings",
        classmethod(lambda cls, settings, **kwargs: auth),
    )
    api_calls: list[tuple[str, str, dict | None, str]] = []

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        api_calls.append((method, url, json_body, token))
        if method == "GET" and url == "https://api.github.com/repos/acme-org/refund-desk":
            return _FakeResponse(404, {"message": "Not Found"})
        if method == "POST" and url == "https://api.github.com/orgs/acme-org/repos":
            return _FakeResponse(201, {"full_name": "acme-org/refund-desk"})
        if method == "GET" and "/issues?" in url:
            return _FakeResponse(200, [])
        if method == "POST" and url.endswith("/repos/acme-org/refund-desk/issues"):
            return _FakeResponse(
                201,
                {
                    "number": 9,
                    "html_url": "https://github.com/acme-org/refund-desk/issues/9",
                },
            )
        raise AssertionError(f"unexpected GitHub API call {method} {url}")

    pushed: list[dict] = []

    def fake_push(repo_path, push_target, display, *, secrets):
        pushed.append(
            {"repo_path": repo_path, "push_target": push_target, "display": display, "secrets": list(secrets)}
        )

    monkeypatch.setattr(git_remote, "_github_api_request", fake_api)
    monkeypatch.setattr(git_remote, "_push_git", fake_push)
    builder = PlaceholderBuilder(settings, db)
    release = await builder.build(_order(), None)
    assert release["repo_url"] == "https://github.com/acme-org/refund-desk"
    assert release["issue_ref"] == "#9"
    assert release["issue_url"] == "https://github.com/acme-org/refund-desk/issues/9"
    assert len(pushed) == 1
    assert pushed[0]["push_target"] == (
        f"https://x-access-token:{token}@github.com/acme-org/refund-desk.git"
    )
    assert pushed[0]["display"] == "https://github.com/acme-org/refund-desk"
    assert pushed[0]["secrets"]
    assert all(call[3] == token for call in api_calls)
    assert all(call[1] != "https://api.github.com/user" for call in api_calls)
    assert [c[0] for c in auth_calls].count("POST") == 1
    assert ("GET", "/app/installations/77") in auth_calls
    assert token not in str(release)
    assert token not in json.dumps({k: v for k, v in release.items() if k != "build_metadata_path"})
    assert token not in release["repo_url"]
    assert "[REDACTED]" in redact_text(f"leak {token}")
    product = settings.products_dir / "refund-desk"
    config = (product / ".git" / "config").read_text(encoding="utf-8")
    assert token not in config
    assert "x-access-token" not in config


async def test_builder_skips_app_auth_for_local_remote(
    db, monkeypatch, tmp_path, private_pem
):
    env = _app_env(private_pem)
    remote_root = tmp_path / "local-remotes"
    settings = _settings(
        monkeypatch,
        tmp_path,
        SIMHOURS_GIT_REMOTE=str(remote_root),
        **{
            ENV_APP_ID: env[ENV_APP_ID],
            ENV_INSTALLATION_ID: env[ENV_INSTALLATION_ID],
            ENV_PRIVATE_KEY_B64: env[ENV_PRIVATE_KEY_B64],
        },
    )

    def fail_resolve(*args, **kwargs):
        raise AssertionError("GitHub App auth must not be resolved for local remotes")

    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"GitHub API must not be called for local remotes: {request.url}")

    auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        installation_id=77,
        transport=httpx.MockTransport(fail_handler),
    )
    monkeypatch.setattr("harness.builders.placeholder.resolve_github_token", fail_resolve)
    monkeypatch.setattr(
        GitHubAppAuth,
        "from_settings",
        classmethod(lambda cls, settings, **kwargs: auth),
    )
    builder = PlaceholderBuilder(settings, db)
    release = await builder.build(_order(), None)
    bare = remote_root / "refund-desk.git"
    assert (bare / "HEAD").exists()
    assert release["repo_url"] == "https://github.com/yordi68/verified-delivery-harness"
    assert release["commit_sha"]
    assert "ghs_" not in str(release)


async def test_builder_rejects_owner_mismatch_before_repo_creation_or_push(
    db, monkeypatch, tmp_path, private_pem
):
    token = "ghs_owner_mismatch_token_1234"
    env = _app_env(private_pem)
    settings = _settings(
        monkeypatch,
        tmp_path,
        SIMHOURS_GIT_REMOTE="https://github.com/acme-org/{product_id}.git",
        **{
            ENV_APP_ID: env[ENV_APP_ID],
            ENV_INSTALLATION_ID: env[ENV_INSTALLATION_ID],
            ENV_PRIVATE_KEY_B64: env[ENV_PRIVATE_KEY_B64],
        },
    )

    def auth_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app/installations/77":
            return httpx.Response(200, json=_installation_payload("other-org", "Organization"))
        if (
            request.method == "POST"
            and request.url.path == "/app/installations/77/access_tokens"
        ):
            return httpx.Response(
                200,
                json={
                    "token": token,
                    "expires_at": _iso(1_800_000_000.0 + 3600),
                },
            )
        raise AssertionError(f"unexpected auth request {request.method} {request.url}")

    auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        installation_id=77,
        transport=httpx.MockTransport(auth_handler),
        clock=lambda: 1_800_000_000.0,
    )
    monkeypatch.setattr(
        GitHubAppAuth,
        "from_settings",
        classmethod(lambda cls, settings, **kwargs: auth),
    )

    def fail_api(*args, **kwargs):
        raise AssertionError("repository API must not be called on owner mismatch")

    def fail_push(*args, **kwargs):
        raise AssertionError("push must not run on owner mismatch")

    monkeypatch.setattr(git_remote, "_github_api_request", fail_api)
    monkeypatch.setattr(git_remote, "_push_git", fail_push)
    builder = PlaceholderBuilder(settings, db)
    with pytest.raises(BuilderError) as excinfo:
        await builder.build(_order(), None)
    message = str(excinfo.value)
    assert "does not match GitHub App installation account" in message
    assert "other-org" in message
    assert token not in message
    assert private_pem not in message
    assert await db.get_candidate_release_for_order("order-1") is None


async def test_builder_personal_account_missing_repo_has_clear_org_error(
    db, monkeypatch, tmp_path, private_pem
):
    token = "ghs_personal_account_token_999"
    env = _app_env(private_pem)
    settings = _settings(
        monkeypatch,
        tmp_path,
        SIMHOURS_GIT_REMOTE="https://github.com/yordi68/{product_id}.git",
        **{
            ENV_APP_ID: env[ENV_APP_ID],
            ENV_INSTALLATION_ID: env[ENV_INSTALLATION_ID],
            ENV_PRIVATE_KEY_B64: env[ENV_PRIVATE_KEY_B64],
        },
    )

    def auth_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app/installations/77":
            return httpx.Response(200, json=_installation_payload("yordi68", "User"))
        if (
            request.method == "POST"
            and request.url.path == "/app/installations/77/access_tokens"
        ):
            return httpx.Response(
                200,
                json={
                    "token": token,
                    "expires_at": _iso(1_800_000_000.0 + 3600),
                },
            )
        raise AssertionError(f"unexpected auth request {request.method} {request.url}")

    auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        installation_id=77,
        transport=httpx.MockTransport(auth_handler),
        clock=lambda: 1_800_000_000.0,
    )
    monkeypatch.setattr(
        GitHubAppAuth,
        "from_settings",
        classmethod(lambda cls, settings, **kwargs: auth),
    )
    calls: list[tuple[str, str]] = []

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        calls.append((method, url))
        if method == "GET" and url == "https://api.github.com/repos/yordi68/refund-desk":
            return _FakeResponse(404, {"message": "Not Found"})
        raise AssertionError(f"unexpected GitHub API call {method} {url}")

    def fail_push(*args, **kwargs):
        raise AssertionError("push must not run when repo creation fails")

    monkeypatch.setattr(git_remote, "_github_api_request", fake_api)
    monkeypatch.setattr(git_remote, "_push_git", fail_push)
    builder = PlaceholderBuilder(settings, db)
    with pytest.raises(BuilderError) as excinfo:
        await builder.build(_order(), None)
    message = str(excinfo.value)
    assert "personal account" in message
    assert "organization" in message
    assert token not in message
    assert private_pem not in message
    assert calls == [("GET", "https://api.github.com/repos/yordi68/refund-desk")]


async def test_builder_existing_git_token_precedence_skips_app_auth(
    db, monkeypatch, tmp_path, private_pem
):
    token = "ghp_explicit_precedence_token_123"
    env = _app_env(private_pem)
    settings = _settings(
        monkeypatch,
        tmp_path,
        SIMHOURS_GIT_REMOTE="https://github.com/yordi68/{product_id}.git",
        **{
            ENV_GIT_TOKEN: token,
            ENV_APP_ID: env[ENV_APP_ID],
            ENV_INSTALLATION_ID: env[ENV_INSTALLATION_ID],
            ENV_PRIVATE_KEY_B64: env[ENV_PRIVATE_KEY_B64],
        },
    )

    def fail_from_settings(*args, **kwargs):
        raise AssertionError("GitHub App auth must not be resolved when SIMHOURS_GIT_TOKEN is set")

    monkeypatch.setattr(
        GitHubAppAuth,
        "from_settings",
        classmethod(fail_from_settings),
    )
    api_calls: list[tuple[str, str]] = []

    def fake_api(method, url, *, token, json_body=None, timeout=15.0):
        api_calls.append((method, url))
        if method == "GET" and url == "https://api.github.com/repos/yordi68/refund-desk":
            return _FakeResponse(200, {"full_name": "yordi68/refund-desk"})
        if method == "GET" and "/issues?" in url:
            return _FakeResponse(200, [])
        if method == "POST" and url.endswith("/repos/yordi68/refund-desk/issues"):
            return _FakeResponse(
                201,
                {
                    "number": 4,
                    "html_url": "https://github.com/yordi68/refund-desk/issues/4",
                },
            )
        raise AssertionError(f"unexpected GitHub API call {method} {url}")

    pushed: list[str] = []

    def fake_push(repo_path, push_target, display, *, secrets):
        pushed.append(push_target)

    monkeypatch.setattr(git_remote, "_github_api_request", fake_api)
    monkeypatch.setattr(git_remote, "_push_git", fake_push)
    builder = PlaceholderBuilder(settings, db)
    release = await builder.build(_order(), None)
    assert release["issue_ref"] == "#4"
    assert pushed == [
        f"https://x-access-token:{token}@github.com/yordi68/refund-desk.git"
    ]
    assert api_calls
    assert token not in str(release)


async def test_builder_local_remote_with_explicit_token_still_pushes_locally(
    db, monkeypatch, tmp_path
):
    token = "ghp_local_explicit_token_123"
    remote_root = tmp_path / "local-token-remotes"
    settings = _settings(
        monkeypatch,
        tmp_path,
        SIMHOURS_GIT_REMOTE=str(remote_root),
        **{ENV_GIT_TOKEN: token},
    )
    def fail_api(*args, **kwargs):
        raise AssertionError("GitHub API must not be called for local remotes")

    monkeypatch.setattr(git_remote, "_github_api_request", fail_api)
    builder = PlaceholderBuilder(settings, db)
    release = await builder.build(_order(), None)
    bare = remote_root / "refund-desk.git"
    assert (bare / "HEAD").exists()
    assert release["commit_sha"]
    assert token not in str(release)


def test_probe_github_app_unconfigured_and_secret_safe(
    monkeypatch, tmp_path, capsys, rsa_key, private_pem
):
    from scripts.probe_github_app import main as probe_main

    out_path = tmp_path / "missing.json"
    exit_code = probe_main(["--json-out", str(out_path)])
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert exit_code == 1
    assert summary == json.loads(out_path.read_text(encoding="utf-8"))
    assert summary["configured"] is False
    assert summary["token_obtained"] is False
    assert summary["permissions"] == {}
    assert summary["error"] and "not configured" in summary["error"]
    assert set(summary) == {
        "configured",
        "app_id",
        "app_slug",
        "app_name",
        "installation_id",
        "account_login",
        "account_type",
        "token_obtained",
        "expires_at",
        "permissions",
        "error",
    }

    token = "ghs_probe_success_token_abcdef"
    auth_calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_calls.append((request.method, request.url.path))
        if request.url.path == "/app/installations/77":
            return httpx.Response(200, json=_installation_payload())
        if request.url.path == "/app":
            return httpx.Response(
                200,
                json={
                    "id": 12345,
                    "slug": "forge-bot",
                    "name": "Forge Bot",
                    "permissions": {"contents": "write", "issues": "write"},
                },
            )
        if (
            request.method == "POST"
            and request.url.path == "/app/installations/77/access_tokens"
        ):
            return httpx.Response(
                200,
                json={
                    "token": token,
                    "expires_at": _iso(1_800_000_000.0 + 3600),
                    "permissions": {"contents": "write", "issues": "write"},
                },
            )
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        installation_id=77,
        transport=httpx.MockTransport(handler),
        clock=lambda: 1_800_000_000.0,
    )
    monkeypatch.setattr(
        GitHubAppAuth,
        "from_env",
        classmethod(lambda cls, environ=None, **kwargs: auth),
    )
    out_path2 = tmp_path / "probe-success.json"
    exit_code2 = probe_main(["--json-out", str(out_path2)])
    captured2 = capsys.readouterr()
    summary2 = json.loads(captured2.out)
    assert exit_code2 == 0
    assert summary2 == json.loads(out_path2.read_text(encoding="utf-8"))
    assert summary2["configured"] is True
    assert summary2["app_id"] == 12345
    assert summary2["app_slug"] == "forge-bot"
    assert summary2["app_name"] == "Forge Bot"
    assert summary2["installation_id"] == 77
    assert summary2["account_login"] == "acme-org"
    assert summary2["account_type"] == "Organization"
    assert summary2["token_obtained"] is True
    assert summary2["expires_at"] == _iso(1_800_000_000.0 + 3600)
    assert summary2["permissions"] == {
        "contents": "write",
        "issues": "write",
        "administration": "write",
        "metadata": "read",
    }
    assert summary2["error"] is None
    combined = captured2.out + captured2.err + out_path2.read_text(encoding="utf-8")
    assert token not in combined
    assert private_pem not in combined
    assert "PRIVATE KEY" not in combined
    assert "eyJ" not in combined
    assert {path for _method, path in auth_calls} >= {
        "/app/installations/77",
        "/app",
        "/app/installations/77/access_tokens",
    }

    def failing_handler(request: httpx.Request) -> httpx.Response:
        jwt_token = request.headers.get("authorization", "").removeprefix("Bearer ")
        return httpx.Response(
            401,
            json={"message": f"denied {jwt_token} {private_pem}"},
        )

    failing_auth = GitHubAppAuth(
        app_id="12345",
        private_key_pem=private_pem,
        installation_id=77,
        transport=httpx.MockTransport(failing_handler),
    )
    monkeypatch.setattr(
        GitHubAppAuth,
        "from_env",
        classmethod(lambda cls, environ=None, **kwargs: failing_auth),
    )
    exit_code3 = probe_main(["--skip-installation-check"])
    captured3 = capsys.readouterr()
    summary3 = json.loads(captured3.out)
    assert exit_code3 == 1
    assert summary3["error"]
    assert summary3["token_obtained"] is False
    assert token not in captured3.out
    assert private_pem not in captured3.out
    assert "eyJ" not in captured3.out


def test_probe_github_app_script_runs_as_file_without_config(capsys):
    env = os.environ.copy()
    for key in APP_ENV_KEYS:
        env.pop(key, None)
    completed = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "probe_github_app.py")],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert completed.returncode == 1
    summary = json.loads(completed.stdout)
    assert summary["configured"] is False
    assert summary["token_obtained"] is False
    assert "not configured" in summary["error"]
    assert "PRIVATE KEY" not in completed.stdout
    assert "PRIVATE KEY" not in completed.stderr
