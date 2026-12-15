"""Factory contract v1 request authentication.

Every call from Sim Hours carries:

* ``Authorization: Bearer <registration secret>``
* ``X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">``

Both are checked against the same registration secret, the signature is
computed over the exact raw request body, and the timestamp must be fresh.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any, Callable

logger = logging.getLogger("harness.auth")


class AuthError(Exception):
    def __init__(self, reason: str, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status_code = status_code


def sign_body(secret: str, timestamp: int, body: bytes) -> str:
    """Return the hex HMAC-SHA256 signature for ``"<t>.<raw body>"``."""
    payload = f"{timestamp}.".encode("utf-8") + body
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def build_auth_headers(secret: str, body: bytes, timestamp: int | None = None) -> dict[str, str]:
    """Build the headers Sim Hours sends (also used by the contract-check client)."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    return {
        "Authorization": f"Bearer {secret}",
        "X-SimHours-Signature": f"t={ts},v1={sign_body(secret, ts, body)}",
    }


def parse_signature_header(header: str) -> tuple[int, str]:
    if not header:
        raise AuthError("missing_signature", "Missing X-SimHours-Signature header")
    timestamp_raw: str | None = None
    signature: str | None = None
    for part in header.split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key == "t" and timestamp_raw is None:
            timestamp_raw = value
        elif key == "v1" and signature is None:
            signature = value
    if timestamp_raw is None or signature is None:
        raise AuthError("malformed_signature", "Malformed X-SimHours-Signature header")
    try:
        timestamp = int(timestamp_raw)
    except (TypeError, ValueError) as exc:
        raise AuthError("malformed_signature", "Signature timestamp is not an integer") from exc
    return timestamp, signature


def verify_request(
    *,
    secret: str,
    authorization: str | None,
    signature_header: str | None,
    body: bytes,
    now: float | None = None,
    max_age_seconds: int = 300,
) -> None:
    """Validate bearer token and HMAC signature, or raise :class:`AuthError`."""
    if not authorization:
        raise AuthError("missing_authorization", "Missing Authorization header")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AuthError("invalid_authorization", "Authorization header must use Bearer scheme")
    if not hmac.compare_digest(token.strip().encode("utf-8"), secret.encode("utf-8")):
        raise AuthError("invalid_token", "Invalid bearer token")

    timestamp, provided_signature = parse_signature_header(signature_header or "")
    current = time.time() if now is None else now
    if abs(current - timestamp) > max_age_seconds:
        raise AuthError("stale_signature", "Signature timestamp is outside the allowed window")

    expected = sign_body(secret, timestamp, body)
    if not hmac.compare_digest(expected.encode("ascii"), provided_signature.lower().encode("ascii")):
        raise AuthError("invalid_signature", "Signature does not match request body")


class SimHoursAuthMiddleware:
    """ASGI middleware enforcing Factory contract authentication.

    Reads the raw body once, verifies it, and replays the body to the
    downstream ASGI app so the MCP server sees the exact bytes that were signed.
    """

    def __init__(
        self,
        app: Callable[..., Any],
        *,
        secret_provider: Callable[[], str] | None = None,
        secret: str | None = None,
        max_age_seconds: int = 300,
        exempt_paths: tuple[str, ...] = ("/health",),
    ) -> None:
        self.app = app
        self._secret_provider = secret_provider or (lambda: secret or "")
        self.max_age_seconds = max_age_seconds
        self.exempt_paths = set(exempt_paths)

    async def __call__(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET").upper()
        if path in self.exempt_paths and method in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return

        body = b""
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break

        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope.get("headers", [])}
        try:
            verify_request(
                secret=self._secret_provider(),
                authorization=headers.get("authorization"),
                signature_header=headers.get("x-simhours-signature"),
                body=body,
                max_age_seconds=self.max_age_seconds,
            )
        except AuthError as exc:
            logger.warning(
                "auth_failed",
                extra={"reason": exc.reason, "path": path, "method": method},
            )
            payload = json.dumps({"error": exc.reason, "detail": exc.message}).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": exc.status_code,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(payload)).encode("ascii")),
                        (b"www-authenticate", b'Bearer realm="simhours"'),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": payload, "more_body": False})
            return

        replayed = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)
