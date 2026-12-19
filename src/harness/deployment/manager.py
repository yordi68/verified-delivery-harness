"""Product process manager: start candidates, health-check them, switch traffic.

Each release runs as an isolated subprocess on its own local port. The active
release is recorded in SQLite and switched atomically, so the traffic router
can resolve the live version without a restart.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from harness.builders.github_app import GitHubAppError, resolve_github_token
from harness.builders.git_remote import resolve_remote_target, verify_remote_commit_exists
from harness.config import Settings
from harness.storage.database import Database

logger = logging.getLogger("harness.deployment")

_HTTPS_URL_RE = re.compile(r"^https://[^\s]{1,492}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_RELEASE_NOTES_MAX_CHARS = 1800
_PRODUCT_SCHEMA = "forge-product-v1"


def _world_webhook_url(product_id: str, world: Any) -> str:
    if not isinstance(world, dict):
        return ""
    raw_candidates: list[str] = []
    for key in (
        "inbound_url",
        "inboundUrl",
        "callback_url",
        "callbackUrl",
        "public_url",
        "publicUrl",
        "public_base_url",
        "harness_public_url",
        "webhook_base_url",
    ):
        value = world.get(key)
        if isinstance(value, str) and value.strip():
            raw_candidates.append(value.strip())
    callback = world.get("callback")
    if isinstance(callback, dict):
        for key in ("url", "base_url", "public_url"):
            value = callback.get(key)
            if isinstance(value, str) and value.strip():
                raw_candidates.append(value.strip())
    mcp_host = ""
    mcp_url = world.get("mcp_url")
    if isinstance(mcp_url, str) and mcp_url.strip():
        try:
            mcp_host = (urlsplit(mcp_url.strip()).hostname or "").lower()
        except ValueError:
            mcp_host = ""
    for raw in raw_candidates:
        candidate = raw.replace("{product_id}", product_id).rstrip("/")
        if "/api/hooks/runs/" in candidate:
            continue
        try:
            candidate_host = (urlsplit(candidate).hostname or "").lower()
        except ValueError:
            candidate_host = ""
        if mcp_host and candidate_host == mcp_host:
            continue
        suffix = f"/hooks/{product_id}"
        if candidate.endswith(suffix):
            webhook = candidate
        elif candidate.endswith("/hooks"):
            webhook = f"{candidate}/{product_id}"
        else:
            webhook = f"{candidate}{suffix}"
        if _HTTPS_URL_RE.fullmatch(webhook):
            return webhook
    return ""


class DeploymentError(RuntimeError):
    pass


class DeploymentManager:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self._procs: dict[int, subprocess.Popen[Any]] = {}
        self._checkouts: dict[int, Path] = {}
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
            if not bool(data.get("ok")) or data.get("version") != release.get("version"):
                return False
            reported_product = data.get("product_id")
            if reported_product is not None and release.get("product_id") is not None:
                if str(reported_product) != str(release.get("product_id")):
                    return False
            return True
        except (httpx.HTTPError, ValueError):
            return False

    def _product_repo(self, product_id: str) -> Path:
        return self.settings.products_dir / str(product_id)

    def _manifest_at_commit(self, repo_path: Path, commit_sha: str) -> dict[str, Any] | None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_path), "show", f"{commit_sha}:product.json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return None
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("schema") != _PRODUCT_SCHEMA:
            return None
        return payload

    def _release_checkout_dir(self, release: dict[str, Any]) -> Path:
        product_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(release["product_id"])) or "product"
        version = re.sub(r"[^A-Za-z0-9._+-]+", "_", str(release["version"])) or "0.0.0"
        commit_sha = str(release.get("commit_sha") or "").strip().lower()
        return self.settings.data_dir / "releases" / product_id / f"v{version}-{commit_sha}"

    def _materialize_release(self, release: dict[str, Any]) -> Path | None:
        product_id = str(release.get("product_id") or "")
        version = str(release.get("version") or "")
        commit_sha = str(release.get("commit_sha") or "").strip().lower()
        if not product_id or not version or not _COMMIT_SHA_RE.fullmatch(commit_sha):
            return None
        repo_path = self._product_repo(product_id)
        if not repo_path.is_dir():
            return None
        manifest = self._manifest_at_commit(repo_path, commit_sha)
        if manifest is None:
            return None
        if manifest.get("schema") != _PRODUCT_SCHEMA:
            return None
        if str(manifest.get("product_id") or "") != product_id or str(manifest.get("version") or "") != version:
            raise DeploymentError(
                f"product manifest for {product_id} v{version} does not match release {commit_sha}"
            )
        mold_ref = str(manifest.get("mold") or f"mold/v{version}.json")
        checkout = self._release_checkout_dir(release)
        if (
            checkout.is_dir()
            and (checkout / "product.json").is_file()
            and (checkout / "app" / "server.py").is_file()
            and (checkout / "app" / "decision.py").is_file()
            and (checkout / mold_ref).is_file()
        ):
            try:
                existing_manifest = json.loads((checkout / "product.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing_manifest = None
            if existing_manifest == manifest:
                return checkout
        try:
            archive = subprocess.run(
                ["git", "-C", str(repo_path), "archive", "--format=tar", commit_sha],
                capture_output=True,
                check=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeploymentError(
                f"cannot export release {product_id} v{version} commit {commit_sha}: {str(exc)[:300]}"
            ) from None
        checkout.parent.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix=".checkout-", dir=str(checkout.parent)))
        try:
            with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tf:
                members = []
                for member in tf.getmembers():
                    target = (temp_dir / member.name).resolve()
                    if not str(target).startswith(str(temp_dir.resolve()) + os.sep) and target != temp_dir.resolve():
                        raise DeploymentError(f"unsafe path in release archive: {member.name}")
                    members.append(member)
                tf.extractall(temp_dir, members=members, filter="data")
            required = [
                temp_dir / "product.json",
                temp_dir / "app" / "server.py",
                temp_dir / "app" / "decision.py",
                temp_dir / mold_ref,
            ]
            missing = [str(path.relative_to(temp_dir)) for path in required if not path.is_file()]
            if missing:
                raise DeploymentError(
                    f"release checkout for {product_id} v{version} is missing: {', '.join(missing)}"
                )
            if checkout.exists():
                shutil.rmtree(checkout)
            temp_dir.rename(checkout)
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        return checkout

    def _requires_product_checkout(self, release: dict[str, Any]) -> bool:
        product_id = str(release.get("product_id") or "")
        version = str(release.get("version") or "")
        db_path = getattr(getattr(self, "db", None), "path", None) or self.settings.db_path
        if not product_id or not version or not Path(db_path).is_file():
            return False
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        except sqlite3.Error:
            return False
        try:
            row = conn.execute(
                "SELECT content_json FROM molds WHERE product_id = ? AND version = ?",
                (product_id, version),
            ).fetchone()
        except sqlite3.Error:
            row = None
        finally:
            conn.close()
        if row is None:
            return False
        try:
            content = json.loads(row[0])
        except (TypeError, ValueError):
            return True
        return not (isinstance(content, dict) and content.get("placeholder") is True)

    def _spawn(self, release: dict[str, Any], port: int) -> subprocess.Popen[Any]:
        product_id = release["product_id"]
        version = release["version"]
        log_dir = self.settings.logs_dir / "products"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{product_id}-{version}.log"
        env = os.environ.copy()
        for secret_key in (
            "SIMHOURS_GIT_TOKEN",
            "SIMHOURS_REGISTRATION_SECRET",
            "SIMHOURS_SIGNING_SECRET",
            "HARNESS_GIT_TOKEN",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "SIMHOURS_GITHUB_APP_ID",
            "SIMHOURS_GITHUB_APP_INSTALLATION_ID",
            "SIMHOURS_GITHUB_APP_PRIVATE_KEY",
            "SIMHOURS_GITHUB_APP_PRIVATE_KEY_B64",
            "SIMHOURS_GITHUB_APP_PRIVATE_KEY_PATH",
        ):
            env.pop(secret_key, None)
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
        checkout = self._materialize_release(release)
        if checkout is None and self._requires_product_checkout(release):
            raise DeploymentError(
                f"release {product_id} v{version} requires an immutable product checkout; "
                "no valid manifest/commit was available"
            )
        command: list[str]
        cwd: str | None = None
        if checkout is not None:
            harness_src = str(Path(__file__).resolve().parents[2])
            env.update(
                {
                    "HARNESS_RELEASE_CHECKOUT": str(checkout),
                    "HARNESS_RELEASE_COMMIT": str(release.get("commit_sha") or "").strip().lower(),
                    "HARNESS_DECISION_MODULE": "app.decision",
                    "PYTHONPATH": f"{checkout}{os.pathsep}{harness_src}",
                }
            )
            command = [sys.executable, "-m", "app.server"]
            cwd = str(checkout)
            self._checkouts[int(release["id"])] = checkout
        else:
            command = [sys.executable, "-m", "harness.placeholder_app"]
            self._checkouts.pop(int(release["id"]), None)
        log_file = log_path.open("a", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                command,
                env=env,
                cwd=cwd,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            log_file.close()
        self._procs[int(release["id"])] = proc
        return proc

    async def verify_remote_commit(self, release: dict[str, Any]) -> bool | None:
        remote = self.settings.git_remote
        if not isinstance(remote, str) or not remote.strip():
            return None
        commit_sha = release.get("commit_sha")
        if not isinstance(commit_sha, str) or not _COMMIT_SHA_RE.fullmatch(commit_sha.strip().lower()):
            return False
        product_id = str(release.get("product_id") or "")
        token = (
            self.settings.git_token.get_secret_value()
            if self.settings.git_token is not None
            else None
        )
        if isinstance(token, str):
            token = token.strip() or None
        if not token:
            try:
                resolved_remote = resolve_remote_target(
                    remote,
                    product_id,
                    fallback_repo_url=self.settings.repo_url,
                )
            except Exception:
                resolved_remote = None
            if (
                resolved_remote is not None
                and resolved_remote.kind == "https"
                and resolved_remote.hostname == "github.com"
            ):
                try:
                    token = resolve_github_token(self.settings)
                except GitHubAppError:
                    token = None
        repo_path = self._product_repo(product_id)

        def _check() -> bool:
            return verify_remote_commit_exists(
                repo_path,
                product_id,
                commit_sha,
                remote,
                token=token,
                fallback_repo_url=self.settings.repo_url,
            )

        return await asyncio.to_thread(_check)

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
                checkout = await asyncio.to_thread(self._materialize_release, release)
                if checkout is None and self._requires_product_checkout(release):
                    raise DeploymentError(
                        f"release {release['product_id']} v{release['version']} is healthy but has no immutable checkout"
                    )
                refreshed = dict(release)
                if checkout is not None:
                    self._checkouts[release_id] = checkout
                    refreshed["release_checkout"] = str(checkout)
                return refreshed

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
                        checkout = self._checkouts.get(release_id)
                        if checkout is not None:
                            refreshed = dict(refreshed)
                            refreshed["release_checkout"] = str(checkout)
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
        self,
        release: dict[str, Any] | None = None,
        *,
        public_url: str | None = None,
        world: dict[str, Any] | None = None,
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
        webhook_url = ""
        if public_url is None and world is not None:
            webhook_url = _world_webhook_url(product_id, world)
        if not webhook_url:
            if public_url is None:
                base = settings.public_url if settings is not None else "https://forge.yautomations.com"
            else:
                base = public_url
            base_text = str(base or "").strip().rstrip("/")
            if _HTTPS_URL_RE.fullmatch(base_text):
                webhook_url = f"{base_text}/hooks/{product_id}"
        if webhook_url and _HTTPS_URL_RE.fullmatch(webhook_url):
            public["webhook_url"] = webhook_url
        notes = release.get("notes")
        if notes:
            public["notes"] = str(notes)[:_RELEASE_NOTES_MAX_CHARS]
        return public
