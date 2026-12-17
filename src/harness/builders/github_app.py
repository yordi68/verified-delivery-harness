from __future__ import annotations

import base64
import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from harness.redaction import redact_text, register_secret

GITHUB_API_BASE = "https://api.github.com"
ENV_APP_ID = "SIMHOURS_GITHUB_APP_ID"
ENV_INSTALLATION_ID = "SIMHOURS_GITHUB_APP_INSTALLATION_ID"
ENV_PRIVATE_KEY_B64 = "SIMHOURS_GITHUB_APP_PRIVATE_KEY_B64"
ENV_PRIVATE_KEY = "SIMHOURS_GITHUB_APP_PRIVATE_KEY"
ENV_PRIVATE_KEY_PATH = "SIMHOURS_GITHUB_APP_PRIVATE_KEY_PATH"
ENV_GIT_TOKEN = "SIMHOURS_GIT_TOKEN"
ENV_APP_VARS = (
    ENV_APP_ID,
    ENV_INSTALLATION_ID,
    ENV_PRIVATE_KEY_B64,
    ENV_PRIVATE_KEY,
    ENV_PRIVATE_KEY_PATH,
)
_TOKEN_REUSE_MARGIN_SECONDS = 60
_JWT_IAT_LEEWAY_SECONDS = 60
_JWT_LIFETIME_SECONDS = 540
_USER_AGENT = "verified-delivery-harness"
_API_VERSION = "2022-11-28"


class GitHubAppError(RuntimeError):
    pass


class GitHubAppConfigError(GitHubAppError):
    pass


class GitHubToken(str):
    def __new__(
        cls,
        value: str,
        *,
        source: str = "app",
        auth: Any = None,
        installation: dict[str, Any] | None = None,
        expires_at: datetime | None = None,
    ) -> "GitHubToken":
        obj = super().__new__(cls, value)
        obj.source = source
        obj.auth = auth
        obj.installation = installation
        obj.expires_at = expires_at
        return obj

    def __repr__(self) -> str:
        return "GitHubToken('***')"


@dataclass(frozen=True)
class InstallationToken:
    token: str = field(repr=False)
    installation_id: int
    expires_at: datetime
    expires_ts: float = field(repr=False)
    permissions: dict[str, str] = field(default_factory=dict)
    repository_selection: str | None = None

    def expires_at_iso(self) -> str:
        return (
            self.expires_at.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def safe_dict(self) -> dict[str, Any]:
        return {
            "installation_id": self.installation_id,
            "expires_at": self.expires_at_iso(),
            "permissions": dict(self.permissions),
            "repository_selection": self.repository_selection,
        }


@dataclass(frozen=True)
class ResolvedGitHubAuth:
    token: str = field(repr=False)
    source: str
    app_auth: "GitHubAppAuth | None" = field(default=None, repr=False, compare=False)
    installation: dict[str, Any] | None = None
    installation_id: int | None = None
    expires_at: datetime | None = None

    def __repr__(self) -> str:
        return (
            f"ResolvedGitHubAuth(source={self.source!r}, "
            f"installation_id={self.installation_id!r}, token='***')"
        )


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _normalize_permissions(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, str] = {}
    for key in sorted(raw):
        if not isinstance(key, str):
            continue
        value = raw[key]
        if isinstance(value, str) and value:
            result[key] = value
    return result


def _copy_installation(info: dict[str, Any]) -> dict[str, Any]:
    copied = dict(info)
    copied["permissions"] = dict(info.get("permissions") or {})
    account = info.get("account")
    if isinstance(account, dict):
        copied["account"] = dict(account)
    return copied


def _secret_text(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "get_secret_value"):
        try:
            value = value.get_secret_value()
        except Exception:
            return None
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(value, bool):
        return None
    if not isinstance(value, str):
        if isinstance(value, (int, float)):
            value = str(value)
        else:
            return None
    if not value.strip():
        return None
    return value


def _env_text(environ: Mapping[str, Any], name: str) -> str | None:
    try:
        raw = environ.get(name)
    except Exception:
        return None
    return _secret_text(raw)


def _parse_installation_id(value: Any, *, label: str = ENV_INSTALLATION_ID) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise GitHubAppConfigError(f"{label} must be a positive integer")
    if isinstance(value, int):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if not text.isdigit():
            raise GitHubAppConfigError(f"{label} must be a positive integer")
        parsed = int(text)
    if parsed <= 0:
        raise GitHubAppConfigError(f"{label} must be a positive integer")
    return parsed


def _response_message(response: Any) -> str:
    try:
        payload = response.json()
    except Exception:
        return ""
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str) and message:
            return f": {message[:4000]}"
    return ""


class GitHubAppAuth:
    def __init__(
        self,
        app_id: Any,
        private_key: str | bytes | None = None,
        installation_id: Any = None,
        *,
        private_key_pem: str | bytes | None = None,
        timeout: float = 15.0,
        transport: Any = None,
        client: Any = None,
        base_url: str = GITHUB_API_BASE,
        clock: Callable[[], Any] | None = None,
    ) -> None:
        if private_key is None:
            private_key = private_key_pem
        if private_key is None:
            raise GitHubAppConfigError("GitHub App private key is required")
        if isinstance(private_key, bytes):
            try:
                key_text = private_key.decode("utf-8")
            except UnicodeDecodeError:
                raise GitHubAppConfigError(
                    "GitHub App private key must be UTF-8 PEM text"
                ) from None
        elif isinstance(private_key, str):
            key_text = private_key
        else:
            raise GitHubAppConfigError("GitHub App private key must be PEM text")
        if "\\n" in key_text:
            key_text = key_text.replace("\\n", "\n")
        key_text = key_text.strip()
        if not key_text:
            raise GitHubAppConfigError("GitHub App private key is empty")
        register_secret(key_text)
        for line in key_text.splitlines():
            stripped = line.strip()
            if len(stripped) >= 32 and "-----" not in stripped:
                register_secret(stripped)
        try:
            loaded_key = serialization.load_pem_private_key(
                key_text.encode("utf-8"), password=None
            )
        except Exception:
            raise GitHubAppConfigError(
                "GitHub App private key could not be loaded; expected an unencrypted PEM RSA private key"
            ) from None
        if not isinstance(loaded_key, rsa.RSAPrivateKey):
            raise GitHubAppConfigError(
                "GitHub App private key must be an RSA private key"
            )
        if app_id is None or isinstance(app_id, bool):
            raise GitHubAppConfigError("GitHub App id is required")
        if isinstance(app_id, str):
            app_id_text = app_id.strip()
            if not app_id_text:
                raise GitHubAppConfigError("GitHub App id is required")
            normalized_app_id: int | str = app_id_text
        elif isinstance(app_id, int):
            normalized_app_id = app_id
        else:
            app_id_text = str(app_id).strip()
            if not app_id_text:
                raise GitHubAppConfigError("GitHub App id is required")
            normalized_app_id = app_id_text
        self.app_id: int | str = normalized_app_id
        self.installation_id: int | None = _parse_installation_id(installation_id)
        self.timeout = float(timeout)
        self._private_key = loaded_key
        self._secret_values = tuple(
            value
            for value in (
                key_text,
                *(line.strip() for line in key_text.splitlines() if len(line.strip()) >= 32),
            )
            if value
        )
        if (
            transport is not None
            and not isinstance(transport, httpx.BaseTransport)
            and callable(transport)
        ):
            transport = httpx.MockTransport(transport)
        self._transport = transport
        self._client = client
        self._base_url = str(base_url or GITHUB_API_BASE).rstrip("/")
        self._clock = clock
        self._lock = threading.RLock()
        self._token_cache: dict[int, InstallationToken] = {}
        self._installation_metadata: dict[int, dict[str, Any]] = {}
        self._discovered_installation_id: int | None = None
        self._last_token: InstallationToken | None = None

    def __repr__(self) -> str:
        return (
            f"GitHubAppAuth(app_id={self.app_id!r}, "
            f"installation_id={self.installation_id!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()

    def _now_ts(self) -> float:
        if self._clock is None:
            return time.time()
        value = self._clock()
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.timestamp()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        raise GitHubAppError("GitHub App clock returned an unsupported value")

    def _scrub(self, text: Any, extra: tuple[str, ...] | list[str] = ()) -> str:
        result = "" if text is None else str(text)
        values = [*self._secret_values, *extra]
        for value in sorted({v for v in values if isinstance(v, str) and v}, key=len, reverse=True):
            result = result.replace(value, "***")
        return redact_text(result)

    def _response_message(self, response: Any) -> str:
        return _response_message(response)

    def _request(
        self,
        method: str,
        url: str,
        *,
        authorization: str,
        json_body: dict[str, Any] | None = None,
        sensitive: tuple[str, ...] | list[str] = (),
    ) -> Any:
        headers = {
            "Authorization": f"Bearer {authorization}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _API_VERSION,
            "User-Agent": _USER_AGENT,
        }
        try:
            if self._client is not None:
                try:
                    return self._client.request(
                        method,
                        url,
                        headers=headers,
                        json=json_body,
                        timeout=self.timeout,
                    )
                except TypeError:
                    return self._client.request(
                        method, url, headers=headers, json=json_body
                    )
            with httpx.Client(
                timeout=self.timeout,
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                return client.request(method, url, headers=headers, json=json_body)
        except httpx.HTTPError as exc:
            message = self._scrub(str(exc), [authorization, *sensitive])
            raise GitHubAppError(
                f"GitHub App API {method} request failed: {message[:300]}"
            ) from None

    def app_jwt(self, *, now: datetime | None = None) -> str:
        current_ts = now.timestamp() if now is not None else self._now_ts()
        header = {"alg": "RS256", "typ": "JWT"}
        payload = {
            "iss": self.app_id,
            "iat": int(current_ts) - _JWT_IAT_LEEWAY_SECONDS,
            "exp": int(current_ts) + _JWT_LIFETIME_SECONDS,
        }
        encoded_header = _b64url(
            json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        encoded_payload = _b64url(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        signing_input = f"{encoded_header}.{encoded_payload}"
        signature = self._private_key.sign(
            signing_input.encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        token = f"{signing_input}.{_b64url(signature)}"
        register_secret(token)
        return token

    def create_jwt(self, *, now: datetime | None = None) -> str:
        return self.app_jwt(now=now)

    def build_jwt(self, *, now: datetime | None = None) -> str:
        return self.app_jwt(now=now)

    def generate_jwt(self, *, now: datetime | None = None) -> str:
        return self.app_jwt(now=now)

    def get_app_jwt(self, *, now: datetime | None = None) -> str:
        return self.app_jwt(now=now)

    def jwt(self, *, now: datetime | None = None) -> str:
        return self.app_jwt(now=now)

    def app_info(self) -> dict[str, Any]:
        jwt_token = self.app_jwt()
        response = self._request(
            "GET",
            f"{self._base_url}/app",
            authorization=jwt_token,
            sensitive=[jwt_token],
        )
        status = int(response.status_code)
        if status != 200:
            detail = self._scrub(_response_message(response), [jwt_token])[:220]
            raise GitHubAppError(
                f"GitHub App identity lookup failed with HTTP {status}{detail}"
            )
        try:
            payload = response.json()
        except Exception:
            payload = None
        if not isinstance(payload, dict):
            raise GitHubAppError(
                "GitHub App identity lookup returned an invalid response"
            )
        app_id = payload.get("id", self.app_id)
        permissions = _normalize_permissions(payload.get("permissions"))
        return {
            "app_id": app_id,
            "id": app_id,
            "slug": str(payload.get("slug") or ""),
            "name": str(payload.get("name") or ""),
            "permissions": permissions,
        }

    def _normalize_installation(
        self, payload: Mapping[str, Any], installation_id: int
    ) -> dict[str, Any]:
        raw_account = payload.get("account")
        account = raw_account if isinstance(raw_account, Mapping) else {}
        login = account.get("login")
        account_type = account.get("type")
        login_text = login if isinstance(login, str) else ""
        type_text = account_type if isinstance(account_type, str) else ""
        permissions = _normalize_permissions(payload.get("permissions"))
        info: dict[str, Any] = {
            "installation_id": installation_id,
            "app_id": self.app_id,
            "account_login": login_text,
            "account_type": type_text,
            "account": {"login": login_text, "type": type_text},
            "permissions": permissions,
        }
        if "repository_selection" in payload:
            info["repository_selection"] = payload.get("repository_selection")
        if "suspended_at" in payload:
            info["suspended_at"] = payload.get("suspended_at")
        return info

    def resolve_installation_id(self) -> int:
        with self._lock:
            if self.installation_id is not None:
                return self.installation_id
            if self._discovered_installation_id is not None:
                return self._discovered_installation_id
        jwt_token = self.app_jwt()
        response = self._request(
            "GET",
            f"{self._base_url}/app/installations",
            authorization=jwt_token,
            sensitive=[jwt_token],
        )
        status = int(response.status_code)
        if status != 200:
            detail = self._scrub(_response_message(response), [jwt_token])[:220]
            raise GitHubAppError(
                f"GitHub App installation lookup failed with HTTP {status}{detail}"
            )
        try:
            payload = response.json()
        except Exception:
            payload = None
        if not isinstance(payload, list):
            raise GitHubAppError(
                "GitHub App installation lookup returned an invalid response"
            )
        installations = [item for item in payload if isinstance(item, Mapping)]
        if not installations:
            raise GitHubAppError(
                f"no GitHub App installations found for app {self.app_id}; "
                f"install the GitHub App on an organization or set {ENV_INSTALLATION_ID}"
            )
        if len(installations) > 1:
            parts: list[str] = []
            for item in installations[:20]:
                raw_account = item.get("account")
                account = raw_account if isinstance(raw_account, Mapping) else {}
                login = account.get("login") if isinstance(account.get("login"), str) else "unknown"
                parts.append(f"{item.get('id')} ({login})")
            raise GitHubAppError(
                f"multiple GitHub App installations found for app {self.app_id}: "
                f"{', '.join(parts)}; set {ENV_INSTALLATION_ID} to select one"
            )
        entry = installations[0]
        raw_id = entry.get("id")
        try:
            resolved_id = int(raw_id)
        except (TypeError, ValueError):
            raise GitHubAppError(
                "GitHub App installation lookup returned no installation id"
            ) from None
        if resolved_id <= 0:
            raise GitHubAppError(
                "GitHub App installation lookup returned no installation id"
            )
        with self._lock:
            self._discovered_installation_id = resolved_id
            self._installation_metadata[resolved_id] = self._normalize_installation(
                entry, resolved_id
            )
        return resolved_id

    def installation_info(self, installation_id: Any = None) -> dict[str, Any]:
        explicit = _parse_installation_id(installation_id)
        target = explicit if explicit is not None else self.resolve_installation_id()
        jwt_token = self.app_jwt()
        response = self._request(
            "GET",
            f"{self._base_url}/app/installations/{target}",
            authorization=jwt_token,
            sensitive=[jwt_token],
        )
        status = int(response.status_code)
        if status != 200:
            detail = self._scrub(_response_message(response), [jwt_token])[:220]
            raise GitHubAppError(
                f"GitHub App installation lookup for {target} failed with HTTP {status}{detail}"
            )
        try:
            payload = response.json()
        except Exception:
            payload = None
        if not isinstance(payload, Mapping):
            raise GitHubAppError(
                f"GitHub App installation lookup for {target} returned an invalid response"
            )
        info = self._normalize_installation(payload, target)
        with self._lock:
            self._installation_metadata[target] = info
        return _copy_installation(info)

    def cached_installation_info(
        self, installation_id: int | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            target = installation_id
            if target is None:
                target = self._discovered_installation_id or self.installation_id
            if target is None:
                return None
            cached = self._installation_metadata.get(int(target))
            return _copy_installation(cached) if cached is not None else None

    def _parse_expires_at(self, raw: Any, now_ts: float) -> datetime:
        if isinstance(raw, str) and raw.strip():
            text = raw.strip()
            if text.endswith("Z") or text.endswith("z"):
                text = f"{text[:-1]}+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                parsed = None
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.astimezone(timezone.utc)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            try:
                return datetime.fromtimestamp(float(raw), tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                pass
        return datetime.fromtimestamp(now_ts + 3600, tz=timezone.utc)

    def obtain_installation_token(self, installation_id: Any = None) -> InstallationToken:
        explicit = _parse_installation_id(installation_id)
        target = explicit if explicit is not None else self.resolve_installation_id()
        with self._lock:
            now_ts = self._now_ts()
            cached = self._token_cache.get(target)
            if (
                cached is not None
                and cached.expires_ts - _TOKEN_REUSE_MARGIN_SECONDS > now_ts
            ):
                register_secret(cached.token)
                self._last_token = cached
                return cached
            jwt_token = self.app_jwt()
            response = self._request(
                "POST",
                f"{self._base_url}/app/installations/{target}/access_tokens",
                authorization=jwt_token,
                sensitive=[jwt_token],
            )
            status = int(response.status_code)
            if status not in (200, 201):
                detail = self._response_message(response)
                safe_detail = self._scrub(detail, [jwt_token])[:220]
                raise GitHubAppError(
                    f"GitHub App installation token request for installation {target} "
                    f"failed with HTTP {status}{safe_detail}"
                )
            try:
                payload = response.json()
            except Exception:
                payload = None
            if not isinstance(payload, Mapping):
                raise GitHubAppError(
                    f"GitHub App installation token request for installation {target} "
                    "returned an invalid response"
                )
            raw_token = payload.get("token")
            if not isinstance(raw_token, str) or not raw_token.strip():
                raise GitHubAppError(
                    f"GitHub App installation token request for installation {target} "
                    "returned no token"
                )
            token = raw_token.strip()
            expires_at = self._parse_expires_at(payload.get("expires_at"), now_ts)
            record = InstallationToken(
                token=token,
                installation_id=target,
                expires_at=expires_at,
                expires_ts=expires_at.timestamp(),
                permissions=_normalize_permissions(payload.get("permissions")),
                repository_selection=(
                    str(payload.get("repository_selection") or "") or None
                ),
            )
            register_secret(token)
            self._token_cache[target] = record
            self._last_token = record
            return record

    def installation_token(self, installation_id: Any = None) -> str:
        return self.obtain_installation_token(installation_id).token

    def get_installation_token(self, installation_id: Any = None) -> str:
        return self.installation_token(installation_id)

    def get_token(self, installation_id: Any = None) -> str:
        return self.installation_token(installation_id)

    def get_access_token(self, installation_id: Any = None) -> str:
        return self.installation_token(installation_id)

    def installation_access_token(self, installation_id: Any = None) -> str:
        return self.installation_token(installation_id)

    def access_token(self, installation_id: Any = None) -> str:
        return self.installation_token(installation_id)

    def token(self, installation_id: Any = None) -> str:
        return self.installation_token(installation_id)

    def last_token_record(self) -> InstallationToken | None:
        with self._lock:
            return self._last_token

    def invalidate(self, installation_id: Any = None) -> None:
        explicit = _parse_installation_id(installation_id)
        with self._lock:
            if explicit is None:
                self._token_cache.clear()
                self._last_token = None
            else:
                self._token_cache.pop(explicit, None)
                if self._last_token is not None and self._last_token.installation_id == explicit:
                    self._last_token = None

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> "GitHubAppAuth | None":
        env = os.environ if environ is None else environ
        app_id = _env_text(env, ENV_APP_ID)
        installation_id = _env_text(env, ENV_INSTALLATION_ID)
        b64_value = _env_text(env, ENV_PRIVATE_KEY_B64)
        inline_value = _env_text(env, ENV_PRIVATE_KEY)
        path_value = _env_text(env, ENV_PRIVATE_KEY_PATH)
        sources: list[str] = []
        if b64_value:
            sources.append(ENV_PRIVATE_KEY_B64)
        if inline_value:
            sources.append(ENV_PRIVATE_KEY)
        if path_value:
            sources.append(ENV_PRIVATE_KEY_PATH)
        if not app_id or not sources:
            return None
        if len(sources) > 1:
            raise GitHubAppConfigError(
                "multiple GitHub App private key sources are configured "
                f"({', '.join(sources)}); set exactly one of {ENV_PRIVATE_KEY_B64}, "
                f"{ENV_PRIVATE_KEY}, or {ENV_PRIVATE_KEY_PATH}"
            )
        if b64_value:
            compact = "".join(b64_value.split())
            register_secret(b64_value)
            register_secret(compact)
            normalized_b64 = compact.replace("-", "+").replace("_", "/")
            normalized_b64 += "=" * (-len(normalized_b64) % 4)
            try:
                decoded = base64.b64decode(normalized_b64, validate=True)
            except Exception:
                raise GitHubAppConfigError(
                    f"{ENV_PRIVATE_KEY_B64} is not valid base64 private key data"
                ) from None
            try:
                key_text = decoded.decode("utf-8")
            except UnicodeDecodeError:
                raise GitHubAppConfigError(
                    f"{ENV_PRIVATE_KEY_B64} does not decode to UTF-8 PEM text"
                ) from None
        elif inline_value:
            key_text = inline_value.replace("\\n", "\n")
            register_secret(inline_value)
            register_secret(key_text)
        else:
            assert path_value is not None
            path = Path(path_value).expanduser()
            try:
                key_text = path.read_text(encoding="utf-8")
            except OSError as exc:
                reason = exc.strerror or type(exc).__name__
                raise GitHubAppConfigError(
                    f"failed to read {ENV_PRIVATE_KEY_PATH} at {path}: {reason}"
                ) from None
            register_secret(key_text)
        return cls(
            app_id=app_id,
            private_key=key_text,
            installation_id=installation_id,
            **kwargs,
        )

    @classmethod
    def from_settings(cls, settings: Any, **kwargs: Any) -> "GitHubAppAuth | None":
        env: dict[str, Any] = {}
        if settings is None:
            return cls.from_env({}, **kwargs)
        mapping = (
            ("git_token", ENV_GIT_TOKEN),
            ("github_app_id", ENV_APP_ID),
            ("github_app_installation_id", ENV_INSTALLATION_ID),
            ("github_app_private_key_b64", ENV_PRIVATE_KEY_B64),
            ("github_app_private_key", ENV_PRIVATE_KEY),
            ("github_app_private_key_path", ENV_PRIVATE_KEY_PATH),
        )
        for attr, name in mapping:
            if not hasattr(settings, attr):
                continue
            value = _secret_text(getattr(settings, attr))
            if value is not None:
                env[name] = value
        return cls.from_env(env, **kwargs)


def _explicit_git_token(source: Any) -> str | None:
    if source is None:
        value = os.environ.get(ENV_GIT_TOKEN)
    elif isinstance(source, Mapping):
        value = source.get(ENV_GIT_TOKEN)
    else:
        value = getattr(source, "git_token", None)
    text = _secret_text(value)
    if text is None:
        return None
    stripped = text.strip()
    return stripped or None


def resolve_github_auth(
    settings_or_env: Any = None,
    *,
    transport: Any = None,
    client: Any = None,
    clock: Callable[[], Any] | None = None,
    timeout: float | None = None,
) -> ResolvedGitHubAuth | None:
    explicit = _explicit_git_token(settings_or_env)
    if explicit:
        register_secret(explicit)
        return ResolvedGitHubAuth(token=explicit, source="token")
    kwargs: dict[str, Any] = {
        "transport": transport,
        "client": client,
        "clock": clock,
    }
    if timeout is not None:
        kwargs["timeout"] = timeout
    if settings_or_env is None or isinstance(settings_or_env, Mapping):
        auth = GitHubAppAuth.from_env(settings_or_env, **kwargs)
    else:
        auth = GitHubAppAuth.from_settings(settings_or_env, **kwargs)
    if auth is None:
        return None
    token_value = auth.installation_token()
    record = auth.last_token_record()
    installation_id = record.installation_id if record is not None else auth.installation_id
    metadata = auth.cached_installation_info(installation_id)
    expires_at = record.expires_at if record is not None else None
    wrapped = GitHubToken(
        token_value,
        source="app",
        auth=auth,
        installation=metadata,
        expires_at=expires_at,
    )
    return ResolvedGitHubAuth(
        token=wrapped,
        source="app",
        app_auth=auth,
        installation=metadata,
        installation_id=installation_id,
        expires_at=expires_at,
    )


def resolve_github_token(
    settings_or_env: Any = None,
    *,
    transport: Any = None,
    client: Any = None,
    clock: Callable[[], Any] | None = None,
    timeout: float | None = None,
) -> str | None:
    resolved = resolve_github_auth(
        settings_or_env,
        transport=transport,
        client=client,
        clock=clock,
        timeout=timeout,
    )
    if resolved is None:
        return None
    return resolved.token


def resolve_github_installation_info(
    settings_or_env: Any = None,
    *,
    transport: Any = None,
    client: Any = None,
    clock: Callable[[], Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any] | None:
    kwargs: dict[str, Any] = {
        "transport": transport,
        "client": client,
        "clock": clock,
    }
    if timeout is not None:
        kwargs["timeout"] = timeout
    if settings_or_env is None or isinstance(settings_or_env, Mapping):
        auth = GitHubAppAuth.from_env(settings_or_env, **kwargs)
    else:
        auth = GitHubAppAuth.from_settings(settings_or_env, **kwargs)
    if auth is None:
        return None
    return auth.installation_info()
