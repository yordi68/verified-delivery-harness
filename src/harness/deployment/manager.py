"""Product process manager: start candidates, health-check them, switch traffic.

Each release runs as an isolated subprocess on its own local port. The active
release is recorded in SQLite and switched atomically, so the traffic router
can resolve the live version without a restart.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from harness.config import Settings
from harness.storage.database import Database

logger = logging.getLogger("harness.deployment")


class DeploymentError(RuntimeError):
    pass


class DeploymentManager:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self._procs: dict[int, subprocess.Popen[Any]] = {}
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------- helpers

    def _base_url(self, port: int) -> str:
        return f"http://{self.settings.product_host}:{port}"

    def _pick_port(self) -> int:
        for port in range(self.settings.product_port_min, self.settings.product_port_max + 1):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind((self.settings.product_host, port))
                except OSError:
                    continue
                return port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((self.settings.product_host, 0))
            return int(sock.getsockname()[1])

    async def check_health(self, release: dict[str, Any]) -> bool:
        port = release.get("port")
        if not port:
            return False
        url = self._base_url(int(port)) + "/health"
        try:
            async with httpx.AsyncClient(timeout=self.settings.product_health_timeout_seconds) as client:
                response = await client.get(url)
            if response.status_code != 200:
                return False
            data = response.json()
            return bool(data.get("ok")) and data.get("version") == release.get("version")
        except (httpx.HTTPError, ValueError):
            return False

    def _spawn(self, release: dict[str, Any], port: int) -> subprocess.Popen[Any]:
        product_id = release["product_id"]
        version = release["version"]
        log_dir = self.settings.logs_dir / "products"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{product_id}-{version}.log"
        env = os.environ.copy()
        env.update(
            {
                "HARNESS_PRODUCT_ID": product_id,
                "HARNESS_VERSION": version,
                "HARNESS_RUN_ID": release.get("run_id") or "",
                "HARNESS_ORDER_ID": release.get("order_id") or "",
                "HARNESS_PRODUCT_HOST": self.settings.product_host,
                "HARNESS_PRODUCT_PORT": str(port),
            }
        )
        log_file = log_path.open("a", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", "harness.placeholder_app"],
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            log_file.close()
        self._procs[int(release["id"])] = proc
        return proc

    # ------------------------------------------------------- public actions

    async def start_candidate(self, release: dict[str, Any]) -> dict[str, Any]:
        """Ensure the release has a healthy process; return the refreshed release."""
        async with self._lock:
            release_id = int(release["id"])
            if release.get("port") and await self.check_health(release):
                return release

            port = int(release["port"]) if release.get("port") else self._pick_port()
            old_proc = self._procs.get(release_id)
            if old_proc is not None and old_proc.poll() is None:
                old_proc.terminate()
            proc = self._spawn(release, port)
            await self.db.update_release(release_id, port=port, pid=proc.pid)
            refreshed = await self.db.get_release(release_id)
            assert refreshed is not None

            deadline = time.monotonic() + self.settings.product_startup_timeout_seconds
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                if await self.check_health(refreshed):
                    logger.info(
                        "candidate_healthy",
                        extra={"product_id": refreshed["product_id"], "version": refreshed["version"], "port": port},
                    )
                    return refreshed
                await asyncio.sleep(0.1)

            # Startup failed: stop the process and report a sanitized error.
            if proc.poll() is None:
                proc.terminate()
            self._procs.pop(release_id, None)
            tail = self._log_tail(refreshed)
            raise DeploymentError(
                f"candidate {refreshed['product_id']} v{refreshed['version']} failed health check: {tail}"
            )

    def _log_tail(self, release: dict[str, Any], limit: int = 400) -> str:
        path = self.settings.logs_dir / "products" / f"{release['product_id']}-{release['version']}.log"
        try:
            text = Path(path).read_text(encoding="utf-8")[-limit:]
            return text.strip() or "no log output"
        except OSError:
            return "no log output"

    async def activate(self, release: dict[str, Any]) -> dict[str, Any]:
        """Atomically switch the product's active version to this release."""
        await self.db.activate_release(
            product_id=release["product_id"],
            release_id=int(release["id"]),
            version=release["version"],
        )
        refreshed = await self.db.get_release(int(release["id"]))
        assert refreshed is not None
        logger.info(
            "release_activated",
            extra={
                "product_id": refreshed["product_id"],
                "version": refreshed["version"],
                "commit_sha": refreshed["commit_sha"],
            },
        )
        return refreshed

    async def reconcile_live_products(self) -> None:
        """At startup, make sure every active release has a healthy process."""
        releases = [r for r in await self.db.list_releases() if r.get("status") == "active"]
        for release in releases:
            if await self.check_health(release):
                continue
            logger.warning(
                "active_release_unhealthy_restarting",
                extra={"product_id": release["product_id"], "version": release["version"]},
            )
            try:
                await self.start_candidate(release)
            except DeploymentError as exc:
                logger.error(
                    "active_release_restart_failed",
                    extra={"product_id": release["product_id"], "version": release["version"], "error": str(exc)},
                )

    async def shutdown(self) -> None:
        for release_id, proc in list(self._procs.items()):
            if proc.poll() is None:
                proc.terminate()
                try:
                    await asyncio.to_thread(proc.wait, 3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            self._procs.pop(release_id, None)

    def product_base_url(self, release: dict[str, Any]) -> str:
        return self._base_url(int(release["port"]))

    @staticmethod
    def release_to_public_dict(release: dict[str, Any]) -> dict[str, Any]:
        public: dict[str, Any] = {
            "product_id": release["product_id"],
            "version": release["version"],
            "repo_url": release.get("repo_url") or "",
            "commit_sha": release.get("commit_sha") or "",
        }
        if release.get("image_digest"):
            public["image_digest"] = release["image_digest"]
        if release.get("notes"):
            public["notes"] = release["notes"]
        return public
