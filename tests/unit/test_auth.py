from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest

from harness.mcp.authentication import (
    AuthError,
    StandardWebhooksAuthMiddleware,
    build_webhook_headers,
    parse_webhook_secret,
    verify_request,
    webhook_signature,
)

KEY = b"0123456789abcdef0123456789abcdef"
SECRET = "whsec_" + base64.b64encode(KEY).decode("ascii")
OTHER_SECRET = "whsec_" + base64.b64encode(b"another-key-0123456789abcdef01234").decode("ascii")
WEBHOOK_ID = "msg_2unitTestId"
NOW = 1_800_000_000
BODY = b'{"jsonrpc":"2.0","method":"tools/list","id":1}'


def _signed_kwargs(
    *,
    secret: str = SECRET,
    webhook_id: str = WEBHOOK_ID,
    timestamp: int = NOW,
    body: bytes = BODY,
    now: int = NOW,
) -> dict[str, object]:
    headers = build_webhook_headers(secret, body, webhook_id=webhook_id, timestamp=timestamp)
    return {
        "secret": secret,
        "webhook_id": headers["webhook-id"],
        "webhook_timestamp": headers["webhook-timestamp"],
        "webhook_signature": headers["webhook-signature"],
        "body": body,
        "now": now,
    }


def _verify(**overrides: object) -> None:
    kwargs = _signed_kwargs()
    kwargs.update(overrides)
    verify_request(**kwargs)  # type: ignore[arg-type]


def test_parse_webhook_secret_decodes_key_with_or_without_padding():
    assert parse_webhook_secret(SECRET) == KEY
    assert "=" in SECRET
    assert parse_webhook_secret(SECRET.rstrip("=")) == KEY


@pytest.mark.parametrize(
    "secret",
    ["plain-secret", "", "whsec_", "whsec_!!!!", "whsec_a", "whsec_abc===", "WHSEC_YWJj"],
)
def test_parse_webhook_secret_rejects_bad_format_or_base64(secret):
    with pytest.raises(ValueError):
        parse_webhook_secret(secret)


def test_webhook_signature_matches_manual_hmac_construction():
    timestamp = 1_700_000_000
    body = b'{"jsonrpc":"2.0"}'
    signed_content = f"{WEBHOOK_ID}.{timestamp}.".encode("utf-8") + body
    expected_digest = hmac.new(KEY, signed_content, hashlib.sha256).digest()
    expected = base64.b64encode(expected_digest).decode("ascii")
    assert webhook_signature(SECRET, WEBHOOK_ID, timestamp, body) == expected
    # The function returns the bare base64 digest, never the header value.
    assert not expected.startswith("v1,")


def test_webhook_signature_accepts_unpadded_secret_and_build_rejects_bad_secret():
    assert webhook_signature(SECRET.rstrip("="), WEBHOOK_ID, NOW, BODY) == webhook_signature(
        SECRET, WEBHOOK_ID, NOW, BODY
    )
    with pytest.raises(ValueError):
        webhook_signature("not-a-whsec-secret", WEBHOOK_ID, NOW, BODY)
    with pytest.raises(ValueError):
        build_webhook_headers("whsec_!!!!", BODY, webhook_id=WEBHOOK_ID, timestamp=NOW)


def test_build_webhook_headers_roundtrip():
    headers = build_webhook_headers(SECRET, BODY, webhook_id=WEBHOOK_ID, timestamp=NOW)
    assert set(headers) == {"webhook-id", "webhook-timestamp", "webhook-signature"}
    assert headers["webhook-id"] == WEBHOOK_ID
    assert headers["webhook-timestamp"] == str(NOW)
    assert headers["webhook-signature"].startswith("v1,")
    verify_request(
        secret=SECRET,
        webhook_id=headers["webhook-id"],
        webhook_timestamp=headers["webhook-timestamp"],
        webhook_signature=headers["webhook-signature"],
        body=BODY,
        now=NOW,
    )


def test_build_webhook_headers_generates_unique_ids_and_timestamp():
    seen_items = []
    for _ in range(25):
        headers = build_webhook_headers(SECRET, b"{}")
        seen_items.append((headers["webhook-id"], headers["webhook-timestamp"]))
        assert headers["webhook-id"].startswith("msg_")
        assert headers["webhook-timestamp"].isdigit()
        assert headers["webhook-signature"].startswith("v1,")
    ids = {item[0] for item in seen_items}
    assert len(ids) == len(seen_items)
    for _webhook_id, timestamp in seen_items:
        assert abs(int(timestamp) - int(time.time())) <= 5

    explicit = build_webhook_headers(SECRET, b"{}", webhook_id="msg_fixed", timestamp=1)
    assert explicit["webhook-id"] == "msg_fixed"
    assert explicit["webhook-timestamp"] == "1"


def test_valid_request_passes():
    _verify()


def test_missing_webhook_id_rejected():
    for missing in (None, "", "   "):
        with pytest.raises(AuthError) as exc:
            _verify(webhook_id=missing)
        assert exc.value.reason == "missing_webhook_id"
        assert exc.value.status_code == 401


def test_missing_webhook_timestamp_rejected():
    with pytest.raises(AuthError) as exc:
        _verify(webhook_timestamp=None)
    assert exc.value.reason == "missing_webhook_timestamp"


@pytest.mark.parametrize("timestamp", ["abc", "", "   ", "1800000000.5", "1_800_000_000"])
def test_malformed_webhook_timestamp_rejected(timestamp):
    with pytest.raises(AuthError) as exc:
        _verify(webhook_timestamp=timestamp)
    assert exc.value.reason == "malformed_webhook_timestamp"


def test_missing_webhook_signature_rejected():
    for missing in (None, "", "   "):
        with pytest.raises(AuthError) as exc:
            _verify(webhook_signature=missing)
        assert exc.value.reason == "missing_webhook_signature"


def test_stale_and_future_timestamps_rejected_but_edge_accepted():
    body = b"{}"
    with pytest.raises(AuthError) as exc:
        verify_request(**_signed_kwargs(timestamp=NOW - 301, body=body, now=NOW))
    assert exc.value.reason == "stale_webhook_timestamp"

    with pytest.raises(AuthError) as exc:
        verify_request(**_signed_kwargs(timestamp=NOW + 301, body=body, now=NOW))
    assert exc.value.reason == "stale_webhook_timestamp"

    # Exactly max_age seconds in the past or future is accepted.
    verify_request(**_signed_kwargs(timestamp=NOW - 300, body=body, now=NOW))
    verify_request(**_signed_kwargs(timestamp=NOW + 300, body=body, now=NOW))


def test_tampered_body_rejected():
    kwargs = _signed_kwargs(body=b'{"amount":1}')
    kwargs["body"] = b'{"amount":1000}'
    with pytest.raises(AuthError) as exc:
        verify_request(**kwargs)  # type: ignore[arg-type]
    assert exc.value.reason == "invalid_signature"


def test_tampered_webhook_id_or_timestamp_rejected():
    kwargs = _signed_kwargs()
    kwargs["webhook_id"] = "msg_someone_else"
    with pytest.raises(AuthError) as exc:
        verify_request(**kwargs)  # type: ignore[arg-type]
    assert exc.value.reason == "invalid_signature"

    kwargs = _signed_kwargs()
    kwargs["webhook_timestamp"] = str(NOW + 1)
    with pytest.raises(AuthError) as exc:
        verify_request(**kwargs)  # type: ignore[arg-type]
    assert exc.value.reason == "invalid_signature"


def test_wrong_secret_rejected():
    kwargs = _signed_kwargs(secret=OTHER_SECRET)
    kwargs["secret"] = SECRET
    with pytest.raises(AuthError) as exc:
        verify_request(**kwargs)  # type: ignore[arg-type]
    assert exc.value.reason == "invalid_signature"


@pytest.mark.parametrize("bad_secret", ["not-a-whsec-secret", "whsec_", "whsec_!!!!", "whsec_a"])
def test_invalid_secret_rejected_by_verify_request(bad_secret):
    kwargs = _signed_kwargs()
    kwargs["secret"] = bad_secret
    with pytest.raises(AuthError) as exc:
        verify_request(**kwargs)  # type: ignore[arg-type]
    assert exc.value.reason == "invalid_secret"


def test_verify_request_uses_secret_without_padding():
    unpadded_secret = SECRET.rstrip("=")
    verify_request(**_signed_kwargs(secret=unpadded_secret))


def test_signature_header_with_extra_or_missing_spaces():
    good = webhook_signature(SECRET, WEBHOOK_ID, NOW, BODY)
    bad = base64.b64encode(b"\x00" * 32).decode("ascii")
    _verify(webhook_signature=f"v1,{bad} v1,{good}")
    _verify(webhook_signature=f"   v1,{bad}    v1,{good}   ")
    _verify(webhook_signature=f"  v1,{good}  ")


def test_unknown_signature_versions_ignored_but_unknown_only_fails():
    good = webhook_signature(SECRET, WEBHOOK_ID, NOW, BODY)
    # Unknown versions are ignored when a valid v1 signature is present.
    _verify(webhook_signature=f"v1a,def v1,{good}")
    _verify(webhook_signature=f"v2,whatever v1,{good}")

    # Unknown version alone has no usable v1 signature.
    with pytest.raises(AuthError) as exc:
        _verify(webhook_signature="v1a,def")
    assert exc.value.reason == "malformed_webhook_signature"
    with pytest.raises(AuthError) as exc:
        _verify(webhook_signature=f"v2,{good}")
    assert exc.value.reason == "malformed_webhook_signature"


@pytest.mark.parametrize(
    "header",
    ["garbage", "v1", "v1,", "v1,!!!!", "v1,not-base64!", "v1,abc", "v1,abc====", "v1a,def v2,abc"],
)
def test_malformed_signature_header_rejected(header):
    with pytest.raises(AuthError) as exc:
        _verify(webhook_signature=header)
    assert exc.value.reason == "malformed_webhook_signature"


def test_bad_signature_rejected():
    bad = base64.b64encode(b"\x00" * 32).decode("ascii")
    with pytest.raises(AuthError) as exc:
        _verify(webhook_signature=f"v1,{bad}")
    assert exc.value.reason == "invalid_signature"


def test_signature_without_padding_accepted():
    signature = webhook_signature(SECRET, WEBHOOK_ID, NOW, BODY)
    assert "=" in signature
    _verify(webhook_signature=f"v1,{signature.rstrip('=')}")


# --------------------------------------------------------------- middleware


def _scope(method: str = "POST", path: str = "/mcp", headers: dict[str, str] | None = None) -> dict:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [
            (key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or {}).items()
        ],
    }


async def _run_middleware(
    middleware: StandardWebhooksAuthMiddleware,
    *,
    method: str = "POST",
    path: str = "/mcp",
    headers: dict[str, str] | None = None,
    chunks: list[bytes] | None = None,
):
    if chunks is None:
        chunks = [BODY]
    messages = [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]
    sent: list[dict] = []

    async def receive():
        if messages:
            return messages.pop(0)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await middleware(_scope(method, path, headers), receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    body = b"".join(
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    )
    return start["status"], json.loads(body)


def _capturing_app():
    captured: dict[str, object] = {"called": False, "body": b""}

    async def app(scope, receive, send):
        captured["called"] = True
        body = b""
        while True:
            message = await receive()
            if message["type"] != "http.request":
                continue
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        captured["body"] = body
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"ok":true}', "more_body": False})

    return app, captured


async def test_middleware_verifies_and_replays_exact_body():
    app, captured = _capturing_app()
    middleware = StandardWebhooksAuthMiddleware(app, secret=SECRET)
    body = b'{"jsonrpc":"2.0"}'
    headers = build_webhook_headers(SECRET, body, webhook_id="msg_mw_2", timestamp=int(time.time()))
    status, payload = await _run_middleware(middleware, headers=headers, chunks=[b'{"jsonrpc":', b'"2.0"}'])
    assert status == 200
    assert payload == {"ok": True}
    assert captured["called"] is True
    assert captured["body"] == body


async def test_middleware_rejects_bad_signature_without_poisoning_replay():
    app, captured = _capturing_app()
    middleware = StandardWebhooksAuthMiddleware(app, secret=SECRET)
    body = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
    timestamp = int(time.time())
    webhook_id = "msg_replay_test"
    bad_headers = build_webhook_headers(SECRET, b"different body", webhook_id=webhook_id, timestamp=timestamp)
    status, payload = await _run_middleware(middleware, headers=bad_headers, chunks=[body])
    assert status == 401
    assert payload["error"] == "invalid_signature"
    assert captured["called"] is False

    headers = build_webhook_headers(SECRET, body, webhook_id=webhook_id, timestamp=timestamp)
    status, _payload = await _run_middleware(middleware, headers=headers, chunks=[body])
    assert status == 200
    assert captured["body"] == body

    status, payload = await _run_middleware(middleware, headers=headers, chunks=[body])
    assert status == 401
    assert payload["error"] == "replayed_webhook_id"
    assert payload["detail"]


async def test_middleware_custom_replay_checker_and_store_failure():
    app, captured = _capturing_app()
    body = b"{}"

    seen: list[str] = []

    async def already_seen(webhook_id: str) -> bool:
        seen.append(webhook_id)
        return False

    middleware = StandardWebhooksAuthMiddleware(app, secret=SECRET, replay_checker=already_seen)
    headers = build_webhook_headers(SECRET, body, webhook_id="msg_custom", timestamp=int(time.time()))
    status, payload = await _run_middleware(middleware, headers=headers, chunks=[body])
    assert status == 401
    assert payload["error"] == "replayed_webhook_id"
    assert seen == ["msg_custom"]
    assert captured["called"] is False

    async def broken_store(webhook_id: str) -> bool:
        raise RuntimeError("database unavailable")

    failing = StandardWebhooksAuthMiddleware(app, secret=SECRET, replay_checker=broken_store)
    headers = build_webhook_headers(SECRET, body, webhook_id="msg_store_error", timestamp=int(time.time()))
    status, payload = await _run_middleware(failing, headers=headers, chunks=[body])
    assert status == 503
    assert payload["error"] == "replay_store_error"
    assert captured["called"] is False


async def test_middleware_exempts_only_get_and_head_on_exempt_paths():
    app, captured = _capturing_app()
    middleware = StandardWebhooksAuthMiddleware(app, secret=SECRET)

    status, payload = await _run_middleware(middleware, method="GET", path="/health", chunks=[b""])
    assert status == 200 and payload == {"ok": True}

    status, payload = await _run_middleware(middleware, method="HEAD", path="/health", chunks=[b""])
    assert status == 200 and payload == {"ok": True}

    status, payload = await _run_middleware(middleware, method="POST", path="/health", chunks=[b"{}"])
    assert status == 401 and payload["error"] == "missing_webhook_id"

    status, payload = await _run_middleware(middleware, method="GET", path="/mcp", chunks=[b""])
    assert status == 401 and payload["error"] == "missing_webhook_id"
