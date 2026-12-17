"""Product application process for each live release.

Level 1 traffic dedupe and blue-green routing are handled by the harness.  This
process answers ``GET /health`` and ``POST /deliver``.  For the real Halden Trail
world it runs the interim deterministic delivery handler; otherwise (local
contract check, missing DB/world, non-Halden order, or world tools unavailable)
it falls back to the original placeholder response used by Sprint 1-2 tests.

Protocol:

* ``GET /health`` -> ``{"ok": true, "product_id": ..., "version": ...}``
* ``POST /deliver`` with ``{product_id, request_id, kind, virtual_now, payload}``
  -> ``{"status": "handled"|"deferred"|"rejected", "summary": ...}``
"""

from __future__ import annotations

import json
import os
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from harness.runtime.app_state import resolve_db_path
from harness.runtime.delivery_handler import HaldenRuntime
from harness.runtime.dispatch import select_product_runtime
from harness.runtime.generic_handler import GenericRuntime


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
        try:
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
        except Exception:
            try:
                self._send_json(200, {"ok": False})
            except Exception:
                pass

    def _fallback_response(self, request: dict[str, Any]) -> dict[str, Any]:
        kind = request.get("kind") or "unknown"
        request_id = request.get("request_id") or "unknown"
        return {
            "status": "handled",
            "summary": (
                f"Placeholder app {self.server.product_id} v{self.server.version} "
                f"handled {kind} for request {request_id}"
            ),
        }

    def _clean_response(self, response: Any, request: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(response, dict):
            return self._fallback_response(request)
        status = response.get("status")
        if status not in {"handled", "deferred", "rejected"}:
            status = "handled"
        summary = response.get("summary")
        if not isinstance(summary, str):
            summary = str(summary or "")
        return {"status": status, "summary": summary[:2000]}

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        if self.path != "/deliver":
            self._send_json(404, {"error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                request = json.loads(raw.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"error": "invalid_json"})
                return
            if not isinstance(request, dict):
                request = {}
            runtime = _select_runtime(self.server, request)
            if runtime is None:
                response = self._fallback_response(request)
            else:
                try:
                    response = runtime.handle_delivery(request)
                except Exception:
                    response = {
                        "status": "deferred",
                        "summary": "Temporary problem while handling the delivery; no unsafe action was taken.",
                    }
            self._send_json(200, self._clean_response(response, request))
        except Exception:
            try:
                self._send_json(
                    200,
                    {
                        "status": "deferred",
                        "summary": "Temporary problem while handling the delivery; no unsafe action was taken.",
                    },
                )
            except Exception:
                pass


class PlaceholderServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    runtime: HaldenRuntime | None = None
    halden_runtime: HaldenRuntime | None = None
    generic_runtime: GenericRuntime | None = None
    db_path: str | None = None


def _select_runtime(server: Any, request: dict[str, Any]) -> Any | None:
    legacy_runtime = getattr(server, "runtime", None)
    if not (hasattr(server, "halden_runtime") or hasattr(server, "generic_runtime")):
        return legacy_runtime
    runtime = select_product_runtime(
        halden_runtime=getattr(server, "halden_runtime", None),
        generic_runtime=getattr(server, "generic_runtime", None),
        db_path=getattr(server, "db_path", None),
        product_id=str(request.get("product_id") or getattr(server, "product_id", "")),
        order_id=str(request.get("order_id") or ""),
        run_id=str(request.get("run_id") or ""),
    )
    if runtime is None:
        return legacy_runtime
    return runtime


def main() -> None:
    host = os.environ.get("HARNESS_PRODUCT_HOST", "127.0.0.1")
    port = int(os.environ.get("HARNESS_PRODUCT_PORT", "0"))
    product_id = os.environ.get("HARNESS_PRODUCT_ID", "unknown")
    version = os.environ.get("HARNESS_VERSION", "0.0.0")
    run_id = os.environ.get("HARNESS_RUN_ID", "")
    order_id = os.environ.get("HARNESS_ORDER_ID", "")

    db_path = resolve_db_path()
    halden_runtime: HaldenRuntime | None = None
    try:
        halden_runtime = HaldenRuntime(
            product_id=product_id,
            version=version,
            run_id=run_id,
            order_id=order_id,
            db_path=db_path,
            enable_background_retry=True,
        )
        halden_runtime.start_background_reconciler()
    except Exception:
        halden_runtime = None
    generic_runtime: GenericRuntime | None = None
    try:
        generic_runtime = GenericRuntime(
            product_id=product_id,
            version=version,
            run_id=run_id,
            order_id=order_id,
            db_path=db_path,
            enable_background_retry=True,
        )
        generic_runtime.start_background_reconciler()
    except Exception:
        generic_runtime = None

    server = PlaceholderServer((host, port), PlaceholderHandler)
    server.product_id = product_id  # type: ignore[attr-defined]
    server.version = version  # type: ignore[attr-defined]
    server.runtime = None
    server.halden_runtime = halden_runtime
    server.generic_runtime = generic_runtime
    server.db_path = db_path

    def _shutdown(*_args: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        server.serve_forever(poll_interval=0.2)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        # Stop accepting/closing the listening socket before joining background
        # work so a replacement process can bind the port promptly.
        try:
            server.server_close()
        except Exception:
            pass
        if halden_runtime is not None:
            try:
                halden_runtime.stop_background_reconciler()
            except Exception:
                pass
        if generic_runtime is not None:
            try:
                generic_runtime.stop_background_reconciler()
            except Exception:
                pass
        sys.exit(0)


if __name__ == "__main__":
    main()
