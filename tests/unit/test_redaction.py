from __future__ import annotations

import pytest

from harness.redaction import (
    REDACTED,
    clear_secrets,
    is_sensitive_key,
    redact_obj,
    redact_text,
    register_secret,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    clear_secrets()
    yield
    clear_secrets()


def test_redact_text_replaces_registered_secret():
    register_secret("super-secret-token")
    assert redact_text("auth=super-secret-token ok") == f"auth={REDACTED} ok"


def test_redact_text_ignores_empty_and_short_values():
    register_secret("")
    register_secret("ab")
    assert redact_text("ab") == "ab"


def test_redact_obj_scrubs_sensitive_keys_and_values():
    register_secret("factory-token-123")
    obj = {
        "factory_token": "factory-token-123",
        "app_token": "app-token-456",
        "Authorization": "Bearer xyz",
        "api_key": "k",
        "X-SimHours-Signature": "t=1,v1=abc",
        "input_tokens": 123,
        "output_tokens": 456,
        "message": "leaked factory-token-123 here",
        "nested": {"token": "t", "ok": ["factory-token-123", 5]},
    }
    redacted = redact_obj(obj)
    assert redacted["factory_token"] == REDACTED
    assert redacted["app_token"] == REDACTED
    assert redacted["Authorization"] == REDACTED
    assert redacted["api_key"] == REDACTED
    assert redacted["X-SimHours-Signature"] == REDACTED
    # Usage counters must remain visible in the ledger.
    assert redacted["input_tokens"] == 123
    assert redacted["output_tokens"] == 456
    assert "factory-token-123" not in redacted["message"]
    assert redacted["nested"]["token"] == REDACTED
    assert redacted["nested"]["ok"] == [REDACTED, 5]


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("token", True),
        ("factory_token", True),
        ("app_token", True),
        ("api_key", True),
        ("model_api_key", True),
        ("Authorization", True),
        ("X-SimHours-Signature", True),
        ("input_tokens", False),
        ("output_tokens", False),
        ("idempotency_key", False),
        ("served_by_version", False),
        ("summary", False),
    ],
)
def test_is_sensitive_key(key, expected):
    assert is_sensitive_key(key) is expected
