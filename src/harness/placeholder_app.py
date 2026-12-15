"""Placeholder product application for Sprint 1 and 2.

This stands in for a generated product until the builder/examiner pipeline
exists. It is launched as its own subprocess per release so the traffic
channel, health checks and blue-green switching are exercised for real.

Protocol (both the placeholder and future generated products implement it):

* ``GET /health`` -> ``{"ok": true, "product_id": ..., "version": ...}``
* ``POST /deliver`` with the ``deliver`` tool payload -> ``{"status": ..., "summary": ...}``
"""

from __future__ import annotations

import json
import os
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class PlaceholderHandler(BaseHTTPRequestHandler):
    server_version = "ForgePlaceholder/0.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return  # keep subprocess output quiet; the harness records every delivery itself

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if self.path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "product_id": self.server.product_id,
                    "version": self.server.version,
                },
            )
        else:
            self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        if self.path != "/deliver":
            self._send_json(404, {"error": "not_found"})
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            request = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            self._send_json(400, {"error": "invalid_json"})
            return
        kind = request.get("kind") or "unknown"
        request_id = request.get("request_id") or "unknown"
        status = "handled"
        summary = (
            f"Placeholder app {self.server.product_id} v{self.server.version} "
            f"handled {kind} for request {request_id}"
        )
        self._send_json(200, {"status": status, "summary": summary})


class PlaceholderServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    host = os.environ.get("HARNESS_PRODUCT_HOST", "127.0.0.1")
    port = int(os.environ.get("HARNESS_PRODUCT_PORT", "0"))
    product_id = os.environ.get("HARNESS_PRODUCT_ID", "unknown")
    version = os.environ.get("HARNESS_VERSION", "0.0.0")

    server = PlaceholderServer((host, port), PlaceholderHandler)
    server.product_id = product_id  # type: ignore[attr-defined]
    server.version = version  # type: ignore[attr-defined]

    def _shutdown(*_args: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        server.serve_forever(poll_interval=0.2)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.server_close()
        sys.exit(0)


if __name__ == "__main__":
    main()
