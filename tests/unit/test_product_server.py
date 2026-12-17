from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from harness.runtime import product_server
from tests.helpers import SRC_DIR, free_port


def test_product_server_main_delegates_to_placeholder_app(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(product_server.placeholder_app, "main", lambda: called.append("main"))
    product_server.main()
    assert called == ["main"]


def test_generated_checkout_app_server_launches_and_blocks_without_gateway(tmp_path):
    from tests.unit.test_runtime_decision_guardrails import make_db, write_checkout

    checkout = write_checkout(
        tmp_path / "checkout",
        product_id="prod-1",
        version="1.0.0",
        rule_ids=["R1", "R2"],
        evaluate_source="""
def evaluate(delivery, facts):
    return {"status": "handled", "summary": "checkout handled", "requires_approval": False, "actions": []}
""",
    )
    app_dir = checkout / "app"
    (app_dir / "server.py").write_text(
        "from harness.runtime.product_server import main\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    db_path = make_db(tmp_path / "db")
    port = free_port()
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": f"{checkout}{os.pathsep}{SRC_DIR}",
            "HARNESS_PRODUCT_ID": "prod-1",
            "HARNESS_VERSION": "1.0.0",
            "HARNESS_RUN_ID": "run-1",
            "HARNESS_ORDER_ID": "order-1",
            "HARNESS_PRODUCT_HOST": "127.0.0.1",
            "HARNESS_PRODUCT_PORT": str(port),
            "HARNESS_DB_PATH": str(db_path),
            "HARNESS_WORKDIR": str(tmp_path),
            "HARNESS_RELEASE_CHECKOUT": str(checkout),
            "HARNESS_DECISION_MODULE": "app.decision",
        }
    )
    for key in (
        "SIMHOURS_MODEL_OPENAI_BASE_URL",
        "SIMHOURS_MODEL_ANTHROPIC_BASE_URL",
        "SIMHOURS_MODEL_BASE_URL",
        "SIMHOURS_MODEL_API_KEY",
    ):
        env.pop(key, None)
    process = subprocess.Popen(
        [sys.executable, "-m", "app.server"],
        cwd=str(checkout),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        health = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = process.stdout.read() if process.stdout else ""
                raise AssertionError(f"product server exited early: {output}")
            try:
                response = httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.5)
                if response.status_code == 200:
                    health = response.json()
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        assert health == {"ok": True, "product_id": "prod-1", "version": "1.0.0"}
        deliver = httpx.post(
            f"http://127.0.0.1:{port}/deliver",
            json={
                "product_id": "prod-1",
                "request_id": "req-checkout-1",
                "kind": "ticket.created",
                "virtual_now": "2026-12-17T10:00:00Z",
                "payload": {"order_id": "order-1"},
            },
            timeout=10.0,
        )
        assert deliver.status_code == 200
        body = deliver.json()
        assert body["status"] == "deferred"
        assert "not ready" in body["summary"].lower() or "not configured" in body["summary"].lower()
        assert "Placeholder app" not in body["summary"]
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
