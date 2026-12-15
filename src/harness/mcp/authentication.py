"""Standard Webhooks authentication for the MCP front door.

Every Sim Hours call carries:

* ``webhook-id``: a unique message identifier (replayed ids are rejected)
* ``webhook-timestamp``: Unix seconds
* ``webhook-signature``: ``v1,<base64 HMAC-SHA256>`` (one or more signatures
  separated by spaces)

The signature is HMAC-SHA256 over ``"{webhook-id}.{webhook-timestamp}.{raw request body}"``,
keyed with the base64-decoded part of the ``whsec_<base64>`` registration
secret. There is no bearer token on front-door calls; the signature is the
authentication. Timestamps more than ``max_age_seconds`` (default 300 s) away
from our clock are rejected.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from typing import Any, Awaitable, Callable

logger = logging.getLogger("harness.auth")

_SECRET_PREFIX = "whsec_"
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_TIMESTAMP_RE = re.compile(r"^-?[0-9]+$")
_REPLAY_TTL_SECONDS = 3600.0


class AuthError(Exception):
    def __init__(self, reason: str, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status_code = status_code


def _decode_base64(value: str) -> bytes:
    """Decode standard base64, accepting input with or without padding."""
    if not isinstance(value, str) or not value or not _BASE64_RE.fullmatch(value):
        raise ValueError("value is not valid base64")
    if "=" in value and len(value) % 4 != 0:
        raise ValueError("value has invalid base64 padding")
    unpadded = value.rstrip("=")
    if len(unpadded) % 4 == 1:
        raise ValueError("value is not valid base64")
    padded = unpadded + "=" * (-len(unpadded) % 4)
    try:
        return base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("value is not valid base64") from exc


def parse_webhook_secret(secret: str) -> bytes:
    """Return the HMAC key bytes from a ``whsec_<base64>`` secret.

    Raises :class:`ValueError` when the secret does not have the ``whsec_``
    prefix, is empty, or its key material is not valid base64.
    """
    if not isinstance(secret, str) or not secret.startswith(_SECRET_PREFIX):
        raise ValueError("webhook secret must start with 'whsec_'")
    encoded = secret[len(_SECRET_PREFIX) :]
    if not encoded:
        raise ValueError("webhook secret is missing its base64 key material")
    try:
        key = _decode_base64(encoded)
    except ValueError as exc:
        raise ValueError(f"webhook secret key is not valid base64: {exc}") from exc
    if not key:
        raise ValueError("webhook secret decoded to an empty key")
    return key


def _sign_digest(key: bytes, webhook_id: str, timestamp: int, body: bytes) -> bytes:
    signed_content = f"{webhook_id}.{int(timestamp)}.".encode("utf-8") + body
    return hmac.new(key, signed_content, hashlib.sha256).digest()


def webhook_signature(secret: str, webhook_id: str, timestamp: int, body: bytes) -> str:
    """Return the base64 HMAC-SHA256 digest (without the ``v1,`` prefix)."""
    key = parse_webhook_secret(secret)
    return base64.b64encode(_sign_digest(key, webhook_id, timestamp, body)).decode("ascii")


def build_webhook_headers(
    secret: str,
    body: bytes,
    webhook_id: str | None = None,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build the Standard Webhooks headers Sim Hours sends."""
    message_id = webhook_id if webhook_id is not None else f"msg_{uuid.uuid4().hex}"
    ts = int(time.time()) if timestamp is None else int(timestamp)
    signature = webhook_signature(secret, message_id, ts, body)
    return {
        "webhook-id": message_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": f"v1,{signature}",
    }


def _parse_signature_candidates(header: str) -> list[bytes]:
    """Return decoded ``v1`` signatures; unknown versions and junk are ignored."""
    candidates: list[bytes] = []
    for token in header.split():
        if "," not in token:
            continue
        version, _, encoded = token.partition(",")
        if version.strip() != "v1":
            continue
        encoded = encoded.strip()
        if not encoded:
            continue
        try:
            signature = _decode_base64(encoded)
        except ValueError:
            continue
        if len(signature) == hashlib.sha256().digest_size:
            candidates.append(signature)
    return candidates


def verify_request(
    *,
    secret: str,
    webhook_id: str | None,
    webhook_timestamp: str | None,
    webhook_signature: str | None,
    body: bytes,
    now: float | None = None,
    max_age_seconds: int = 300,
) -> None:
    """Validate Standard Webhooks headers and signature, or raise :class:`AuthError`."""
    if webhook_id is None or not webhook_id.strip():
        raise AuthError("missing_webhook_id", "Missing webhook-id header")
    if webhook_timestamp is None:
        raise AuthError("missing_webhook_timestamp", "Missing webhook-timestamp header")
    timestamp_raw = webhook_timestamp.strip()
    if not timestamp_raw or not _TIMESTAMP_RE.fullmatch(timestamp_raw):
        raise AuthError("malformed_webhook_timestamp", "webhook-timestamp must be an integer Unix timestamp")
    timestamp = int(timestamp_raw)

    current = time.time() if now is None else now
    if abs(current - timestamp) > max_age_seconds:
        raise AuthError("stale_webhook_timestamp", "Webhook timestamp is outside the allowed window")

    if webhook_signature is None or not webhook_signature.strip():
        raise AuthError("missing_webhook_signature", "Missing webhook-signature header")

    try:
        key = parse_webhook_secret(secret)
    except ValueError as exc:
        raise AuthError("invalid_secret", "Registration secret is not a valid whsec_ secret") from exc

    candidates = _parse_signature_candidates(webhook_signature)
    if not candidates:
        raise AuthError(
            "malformed_webhook_signature",
            "webhook-signature has no usable v1 signature",
        )

    expected = _sign_digest(key, webhook_id, timestamp, body)
    matched = False
    for candidate in candidates:
        matched |= hmac.compare_digest(expected, candidate)
    if not matched:
        raise AuthError("invalid_signature", "Signature does not match request")


class StandardWebhooksAuthMiddleware:
    """ASGI middleware enforcing Standard Webhooks authentication.

    Reads the raw body once, verifies it, checks replay protection, and
    replays the exact body bytes to the downstream ASGI app.
    """

    def __init__(
        self,
        app: Callable[..., Any],
        *,
        secret: str,
        max_age_seconds: int = 300,
        exempt_paths: tuple[str, ...] = ("/health",),
        replay_checker: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        self.app = app
        self.secret = secret
        self.max_age_seconds = max_age_seconds
        self.exempt_paths = set(exempt_paths)
        self._replay_checker = replay_checker
        self._replay_cache: dict[str, float] = {}
        self._replay_lock = asyncio.Lock()

    async def _claim_replay_builtin(self, webhook_id: str) -> bool:
        now = time.monotonic()
        async with self._replay_lock:
            expired = [
                key
                for key, seen_at in self._replay_cache.items()
                if now - seen_at > _REPLAY_TTL_SECONDS
            ]
            for key in expired:
                del self._replay_cache[key]
            if webhook_id in self._replay_cache:
                return False
            self._replay_cache[webhook_id] = now
            return True

    async def _send_error(
        self,
        send: Callable[..., Any],
        status_code: int,
        reason: str,
        message: str,
    ) -> None:
        payload = json.dumps({"error": reason, "detail": message}).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Any],
        send: Callable[..., Any],
    ) -> None:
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

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        webhook_id = headers.get("webhook-id")
        try:
            verify_request(
                secret=self.secret,
                webhook_id=webhook_id,
                webhook_timestamp=headers.get("webhook-timestamp"),
                webhook_signature=headers.get("webhook-signature"),
                body=body,
                max_age_seconds=self.max_age_seconds,
            )
            assert webhook_id is not None
            checker = self._replay_checker or self._claim_replay_builtin
            try:
                fresh = await checker(webhook_id)
            except Exception as exc:
                raise AuthError(
                    "replay_store_error",
                    "Could not verify webhook replay state",
                    status_code=503,
                ) from exc
            if not fresh:
                raise AuthError("replayed_webhook_id", "Webhook id has already been used")
        except AuthError as exc:
            log = logger.error if exc.reason == "replay_store_error" else logger.warning
            log("auth_failed", extra={"reason": exc.reason, "path": path, "method": method})
            await self._send_error(send, exc.status_code, exc.reason, exc.message)
            return

        replayed = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)
