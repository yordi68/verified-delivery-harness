"""Secret registration and redaction helpers.

Credentials (registration secret, world tokens, model keys) must never appear
in logs, ledger files, delivery records, or API responses. Anything that
crosses those boundaries goes through these helpers.
"""

from __future__ import annotations

import threading
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_EXACT = {
    "token",
    "secret",
    "password",
    "authorization",
    "signature",
    "api_key",
    "apikey",
    "x_simhours_signature",
}
# Suffix matching keeps usage counters such as `input_tokens` / `output_tokens` visible.
_SENSITIVE_SUFFIXES = (
    "_token",
    "_secret",
    "_password",
    "_authorization",
    "_signature",
    "_api_key",
    "_apikey",
)

_lock = threading.Lock()
_secrets: set[str] = set()
# Always treat short placeholders in tests too, but never replace trivial one-char secrets.
_MIN_SECRET_LEN = 3


def register_secret(value: str | None) -> None:
    """Remember a secret value so it can be scrubbed from every output."""
    if not value or len(value) < _MIN_SECRET_LEN:
        return
    with _lock:
        _secrets.add(value)


def clear_secrets() -> None:
    """Testing helper: forget registered secret values."""
    with _lock:
        _secrets.clear()


def redact_text(text: str) -> str:
    if not text:
        return text
    with _lock:
        secrets = sorted(_secrets, key=len, reverse=True)
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, REDACTED)
    return text


def is_sensitive_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    if normalized in _SENSITIVE_EXACT:
        return True
    return any(normalized.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES)


def redact_obj(value: Any) -> Any:
    """Recursively scrub secret values and sensitive dict keys."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and is_sensitive_key(key):
                result[key] = REDACTED
            else:
                result[key] = redact_obj(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_obj(item) for item in value]
    return value
