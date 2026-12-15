"""Simple bearer-token middleware for the local Sim Hours world simulator."""

from __future__ import annotations

import hmac
import json
from typing import Any, Callable


class BearerAuthMiddleware:
    def __init__(
        self,
        app: Callable[..., Any],
        *,
        tokens: tuple[str, ...] | list[str],
        exempt_paths: tuple[str, ...] = ("/health",),
    ) -> None:
        self.app = app
        self.tokens = [token.encode("utf-8") for token in tokens]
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
        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        valid = scheme.lower() == "bearer" and any(
            hmac.compare_digest(token.strip().encode("utf-8"), candidate) for candidate in self.tokens
        )
        if not valid:
            payload = json.dumps({"error": "invalid_token"}).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(payload)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": payload, "more_body": False})
            return
        await self.app(scope, receive, send)
