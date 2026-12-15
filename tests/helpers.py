"""Shared helpers for integration tests: launch harness processes on free ports."""

from __future__ import annotations

import base64
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

TEST_SECRET = "whsec_" + base64.b64encode(b"forge-test-registration-key-1234").decode("ascii")
SRC_DIR = Path(__file__).resolve().parent.parent / "src"


def with_src_on_pythonpath(env: dict[str, str]) -> dict[str, str]:
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing}" if existing else str(SRC_DIR)
    return env


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class HarnessProcess:
    def __init__(
        self,
        workdir: Path,
        *,
        secret: str = TEST_SECRET,
        port: int | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self.workdir = Path(workdir)
        self.secret = secret
        self.port = port or free_port()
        self.extra_env = extra_env or {}
        self.process: subprocess.Popen[Any] | None = None
        self.log_path = self.workdir / f"server-{self.port}.log"
        base = 20000 + (self.port % 20000)
        self.product_port_min = base
        self.product_port_max = base + 50

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp"

    def start(self, timeout: float = 20.0) -> "HarnessProcess":
        self.workdir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.update(
            {
                "SIMHOURS_REGISTRATION_SECRET": self.secret,
                "SIMHOURS_WORKDIR": str(self.workdir),
                "HOST": "127.0.0.1",
                "PORT": str(self.port),
                "PRODUCT_PORT_MIN": str(self.product_port_min),
                "PRODUCT_PORT_MAX": str(self.product_port_max),
                "PYTHONUNBUFFERED": "1",
            }
        )
        env.update(self.extra_env)
        with_src_on_pythonpath(env)
        log_file = self.log_path.open("a", encoding="utf-8")
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "harness.main", "--host", "127.0.0.1", "--port", str(self.port)],
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        finally:
            log_file.close()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"harness exited early:\n{self.logs()}")
            try:
                response = httpx.get(self.base_url + "/health", timeout=0.5)
                if response.status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        raise RuntimeError(f"harness did not become healthy:\n{self.logs()}")

    def stop(self) -> None:
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.process = None

    def logs(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8")[-4000:]
        except OSError:
            return ""

    def __enter__(self) -> "HarnessProcess":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()
