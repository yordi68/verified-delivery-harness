"""Product process manager: start candidates, health-check them, switch traffic.

Each release runs as an isolated subprocess on its own local port. The active
release is recorded in SQLite and switched atomically, so the traffic router
can resolve the live version without a restart.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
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

_HTTPS_URL_RE = re.compile(r"^https://[^\s]{1,492}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_RELEASE_NOTES_MAX_CHARS = 1800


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
                "HARNESS_DB_PATH": str(self.settings.db_path),
                "HARNESS_WORKDIR": str(self.settings.data_dir),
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

    async def _wait_for_process_exit(
        self, proc: subprocess.Popen[Any], timeout: float
    ) -> None:
        if proc.poll() is not None:
            return
        try:
            await asyncio.to_thread(proc.wait, max(0.0, float(timeout)))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await asyncio.to_thread(proc.wait, 1.0)
            except Exception:
                pass
        except Exception:
            pass

    # ------------------------------------------------------- public actions

    async def start_candidate(
        self, release: dict[str, Any], *, timeout_seconds: float | None = None
    ) -> dict[str, Any]:
        """Ensure the release has a healthy process; return the refreshed release."""
        async with self._lock:
            release_id = int(release["id"])
            if release.get("port") and await self.check_health(release):
                return release

            started = time.monotonic()
            budget = float(self.settings.product_startup_timeout_seconds)
            if timeout_seconds is not None:
                budget = min(budget, max(0.0, float(timeout_seconds)))
            deadline = started + budget
            if deadline <= started:
                raise DeploymentError(
                    f"candidate {release.get('product_id')} v{release.get('version')} startup budget exhausted"
                )

            port = int(release["port"]) if release.get("port") else self._pick_port()
            old_proc = self._procs.get(release_id)
            if old_proc is not None and old_proc.poll() is None:
                old_proc.terminate()
                # Wait briefly for the old process to release the port before
                # spawning its replacement.
                wait_budget = min(2.0, max(0.0, deadline - time.monotonic()))
                await self._wait_for_process_exit(old_proc, wait_budget)
            if time.monotonic() >= deadline:
                raise DeploymentError(
                    f"candidate {release.get('product_id')} v{release.get('version')} startup budget exhausted"
                )
            proc = self._spawn(release, port)
            await self.db.update_release(release_id, port=port, pid=proc.pid)
            refreshed = await self.db.get_release(release_id)
            assert refreshed is not None

            try:
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        break
                    if await self.check_health(refreshed):
                        logger.info(
                            "candidate_healthy",
                            extra={"product_id": refreshed["product_id"], "version": refreshed["version"], "port": port},
                        )
                        return refreshed
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(0.1, remaining))
            except BaseException:
                if proc.poll() is None:
                    proc.terminate()
                    await self._wait_for_process_exit(proc, 1.0)
                self._procs.pop(release_id, None)
                raise

            # Startup failed: stop the process and report a sanitized error.
            if proc.poll() is None:
                proc.terminate()
                await self._wait_for_process_exit(proc, 1.0)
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

    def release_to_public_dict(
        self, release: dict[str, Any] | None = None, *, public_url: str | None = None
    ) -> dict[str, Any]:
        """Return the contract-valid release dict sent to the world.

        Callable as ``manager.release_to_public_dict(release)`` or, for
        compatibility with the old static helper, directly on the class.
        """
        settings = getattr(self, "settings", None)
        if release is None and isinstance(self, dict):
            release = self
        if release is None:
            raise TypeError("release_to_public_dict requires a release dict")
        product_id = str(release["product_id"])
        public: dict[str, Any] = {
            "product_id": product_id,
            "version": release["version"],
        }
        repo_url = release.get("repo_url")
        if isinstance(repo_url, str):
            candidate = repo_url.strip()
            if _HTTPS_URL_RE.fullmatch(candidate):
                public["repo_url"] = candidate
        commit_sha = release.get("commit_sha")
        if isinstance(commit_sha, str):
            candidate = commit_sha.strip().lower()
            if _COMMIT_SHA_RE.fullmatch(candidate):
                public["commit_sha"] = candidate
        image_digest = release.get("image_digest")
        if isinstance(image_digest, str):
            candidate = image_digest.strip()
            if _IMAGE_DIGEST_RE.fullmatch(candidate):
                public["image_digest"] = candidate
        if public_url is None:
            base = settings.public_url if settings is not None else "https://forge.yautomations.com"
        else:
            base = public_url
        webhook_url = ""
        base_text = str(base or "").strip().rstrip("/")
        if _HTTPS_URL_RE.fullmatch(base_text):
            webhook_url = f"{base_text}/hooks/{product_id}"
        if webhook_url and _HTTPS_URL_RE.fullmatch(webhook_url):
            public["webhook_url"] = webhook_url
        notes = release.get("notes")
        if notes:
            public["notes"] = str(notes)[:_RELEASE_NOTES_MAX_CHARS]
        return public
