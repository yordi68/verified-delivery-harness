from __future__ import annotations

import hashlib
import hmac
import time

import pytest

from harness.mcp.authentication import (
    AuthError,
    build_auth_headers,
    parse_signature_header,
    sign_body,
    verify_request,
)

SECRET = "unit-test-secret-abc123"


def _verify(secret=SECRET, auth=None, sig=None, body=b'{"x":1}', now=None):
    if auth is None:
        auth = f"Bearer {secret}"
    if sig is None:
        ts = int(time.time() if now is None else now)
        sig = f"t={ts},v1={sign_body(secret, ts, body)}"
    verify_request(
        secret=secret,
        authorization=auth,
        signature_header=sig,
        body=body,
        now=now,
        max_age_seconds=300,
    )


def test_sign_body_matches_rfc2104_construction():
    ts = 1700000000
    body = b'{"jsonrpc":"2.0"}'
    expected = hmac.new(SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    assert sign_body(SECRET, ts, body) == expected


def test_build_headers_roundtrip():
    body = b'{"hello":"world"}'
    headers = build_auth_headers(SECRET, body)
    verify_request(
        secret=SECRET,
        authorization=headers["Authorization"],
        signature_header=headers["X-SimHours-Signature"],
        body=body,
        max_age_seconds=300,
    )


def test_valid_request_passes():
    _verify()


def test_missing_authorization_rejected():
    with pytest.raises(AuthError) as exc:
        verify_request(secret=SECRET, authorization=None, signature_header="t=1,v1=abc", body=b"")
    assert exc.value.reason == "missing_authorization"


def test_non_bearer_scheme_rejected():
    with pytest.raises(AuthError) as exc:
        _verify(auth=f"Basic {SECRET}")
    assert exc.value.reason == "invalid_authorization"


def test_wrong_token_rejected():
    ts = int(time.time())
    body = b"{}"
    with pytest.raises(AuthError) as exc:
        verify_request(
            secret=SECRET,
            authorization="Bearer wrong-token",
            signature_header=f"t={ts},v1={sign_body('wrong-token', ts, body)}",
            body=body,
        )
    assert exc.value.reason == "invalid_token"


def test_missing_signature_rejected():
    with pytest.raises(AuthError) as exc:
        verify_request(secret=SECRET, authorization=f"Bearer {SECRET}", signature_header=None, body=b"")
    assert exc.value.reason == "missing_signature"


@pytest.mark.parametrize("header", ["", "t=123", "v1=abc", "garbage", "t=notanint,v1=abc"])
def test_malformed_signature_rejected(header):
    with pytest.raises(AuthError) as exc:
        parse_signature_header(header)
    assert exc.value.reason in {"missing_signature", "malformed_signature"}


def test_bad_signature_rejected():
    ts = int(time.time())
    with pytest.raises(AuthError) as exc:
        _verify(sig=f"t={ts},v1={'0' * 64}", now=ts)
    assert exc.value.reason == "invalid_signature"


def test_tampered_body_rejected():
    ts = int(time.time())
    signature = sign_body(SECRET, ts, b'{"amount":1}')
    with pytest.raises(AuthError) as exc:
        _verify(sig=f"t={ts},v1={signature}", body=b'{"amount":1000}', now=ts)
    assert exc.value.reason == "invalid_signature"


def test_stale_and_future_timestamps_rejected():
    body = b"{}"
    now = 1_800_000_000
    stale_sig = f"t={now - 301},v1={sign_body(SECRET, now - 301, body)}"
    with pytest.raises(AuthError) as exc:
        _verify(sig=stale_sig, body=body, now=now)
    assert exc.value.reason == "stale_signature"

    future_sig = f"t={now + 301},v1={sign_body(SECRET, now + 301, body)}"
    with pytest.raises(AuthError) as exc:
        _verify(sig=future_sig, body=body, now=now)
    assert exc.value.reason == "stale_signature"

    # Within the window is accepted.
    edge_sig = f"t={now - 300},v1={sign_body(SECRET, now - 300, body)}"
    _verify(sig=edge_sig, body=body, now=now)


def test_signature_header_with_extra_fields_and_spaces():
    ts, sig = parse_signature_header(" t=1234567890 , v1=deadbeef , extra=1 ")
    assert ts == 1234567890 and sig == "deadbeef"
