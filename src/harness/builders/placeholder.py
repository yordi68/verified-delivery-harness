"""Placeholder product builder used in Sprint 1 and 2.

Creates a real local Git repository per product and commits a versioned
placeholder artifact so ``commit_sha`` in release records is a genuine commit.
The builder is replaced by the agent-driven generator in later sprints; the
release and repository contracts stay the same.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import subprocess
from pathlib import Path
from typing import Any

from harness.builders.git_remote import (
    GitRemoteError,
    default_public_repo_url,
    normalize_public_repo_url,
    push_product_repo,
)
from harness.config import Settings
from harness.storage.database import Database, utcnow

logger = logging.getLogger("harness.builder")


class BuilderError(RuntimeError):
    """Raised when a release cannot be built or published."""


class PlaceholderBuilder:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db

    async def build(self, order: dict[str, Any], active_release: dict[str, Any] | None) -> dict[str, Any]:
        """Create (or reuse) a candidate release for this order."""
        existing = await self.db.get_candidate_release_for_order(order["order_id"])
        if existing is not None:
            return existing

        product_id = order["product_id"]
        version = self._next_version(order, active_release)
        repo_path = self.settings.products_dir / product_id
        repo_path.mkdir(parents=True, exist_ok=True)

        mold_row = await self.db.get_mold(product_id, version)
        using_discovery_mold = mold_row is not None
        if mold_row is not None:
            mold_content = mold_row["content"]
        else:
            mold_content = {
                "product_id": product_id,
                "version": version,
                "placeholder": True,
                "order_id": order["order_id"],
                "run_id": order["run_id"],
                "kind": order["kind"],
                "client_name": order.get("client_name"),
                "request_text": order.get("request_text"),
                "rules": [],
                "note": "Placeholder mold from Sprint 1-2; replaced by discovery/mold generation in later sprints.",
                "created_at": utcnow(),
            }
        commit_sha, repo_url = await asyncio.to_thread(
            self._write_and_commit,
            repo_path,
            order,
            product_id,
            version,
            mold_content,
            using_discovery_mold,
        )
        notes = (
            f"Release {version} from mold {version} for order {order['order_id']}"
            if using_discovery_mold
            else f"Placeholder release {version} from mold {version} for order {order['order_id']}"
        )
        release = await self.db.create_candidate_release(
            product_id=product_id,
            version=version,
            order_id=order["order_id"],
            run_id=order["run_id"],
            commit_sha=commit_sha,
            repo_url=repo_url,
            notes=notes,
        )
        logger.info(
            "candidate_built",
            extra={
                "product_id": product_id,
                "version": version,
                "commit_sha": commit_sha,
                "order_id": order["order_id"],
            },
        )
        return release

    @staticmethod
    def _next_version(order: dict[str, Any], active_release: dict[str, Any] | None) -> str:
        if order["kind"] != "change":
            return "1.0.0"
        if not active_release:
            return "1.0.0"
        version = str(active_release.get("version") or "1.0.0")
        major = version.split(".")[0]
        try:
            next_major = int(major) + 1
        except ValueError:
            next_major = 2
        return f"{next_major}.0.0"

    def _release_repo_url(self, resolved_repo_url: str | None = None) -> str | None:
        """Return a valid public https repo URL for the release.

        ``resolved_repo_url`` is the credential-free public URL resolved from a
        configured product remote. Without one (local-only builds), fall back to
        the sanitized ``HARNESS_REPO_URL`` and finally the actual harness repo.
        The world release JSON schema only accepts an ``https://`` URL.
        """
        if isinstance(resolved_repo_url, str):
            normalized = normalize_public_repo_url(resolved_repo_url)
            if normalized:
                return normalized
        return default_public_repo_url(self.settings.repo_url)

    def _git_remote_configured(self) -> bool:
        remote = self.settings.git_remote
        return isinstance(remote, str) and bool(remote.strip())

    def _publish_product_repo(self, repo_path: Path, product_id: str) -> str:
        """Push the local product commit and return its public release repo URL."""
        if not self._git_remote_configured():
            resolved = self._release_repo_url()
            assert resolved is not None
            return resolved
        remote = str(self.settings.git_remote or "").strip()
        token = (
            self.settings.git_token.get_secret_value()
            if self.settings.git_token is not None
            else None
        )
        try:
            public_url = push_product_repo(
                repo_path,
                product_id,
                remote,
                token=token,
                auto_create=self.settings.git_auto_create,
                fallback_repo_url=self.settings.repo_url,
            )
        except GitRemoteError as exc:
            safe_message = str(exc)
            logger.error(
                "product_repo_publish_failed",
                extra={"product_id": product_id, "error": safe_message[:300]},
            )
            raise BuilderError(safe_message) from None
        resolved = self._release_repo_url(public_url)
        assert resolved is not None
        logger.info(
            "product_repo_published",
            extra={"product_id": product_id, "repo_url": resolved},
        )
        return resolved

    def _write_and_commit(
        self,
        repo_path: Path,
        order: dict[str, Any],
        product_id: str,
        version: str,
        mold_content: dict[str, Any],
        using_discovery_mold: bool = False,
    ) -> tuple[str, str | None]:
        (repo_path / "mold").mkdir(parents=True, exist_ok=True)
        (repo_path / "app").mkdir(parents=True, exist_ok=True)
        mold_path = repo_path / "mold" / f"v{version}.json"
        mold_path.write_text(json.dumps(mold_content, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (repo_path / "app" / "placeholder.txt").write_text(
            f"Placeholder product {product_id} version {version}\n", encoding="utf-8"
        )
        readme = repo_path / "README.md"
        if not readme.exists():
            readme.write_text(
                f"# product-{product_id}\n\nGenerated product workspace for {order.get('client_name') or product_id}.\n",
                encoding="utf-8",
            )
        subject = (
            f"feat: release {version} from mold {version}"
            if using_discovery_mold
            else f"feat: placeholder release {version}"
        )
        message = (
            f"{subject}\n\n"
            f"Issue: #1\n"
            f"Run: {order['run_id']}\n"
            f"Order: {order['order_id']}\n"
            f"Stage: build\n"
            f"Mold: {version}\n"
        )
        try:
            if not (repo_path / ".git").exists():
                self._git(repo_path, "init", "-q", "-b", "main")
                self._git(repo_path, "config", "user.name", "Forge Harness")
                self._git(repo_path, "config", "user.email", "forge@harness.local")
            self._git(repo_path, "add", "-A")
            status = subprocess.run(
                ["git", "-C", str(repo_path), "diff", "--cached", "--quiet"],
                capture_output=True,
                check=False,
            )
            if status.returncode != 0:
                self._git(repo_path, "commit", "-q", "-m", message)
            sha = self._git(repo_path, "rev-parse", "HEAD").strip().lower()
        except (OSError, subprocess.CalledProcessError) as exc:
            if self._git_remote_configured():
                logger.error(
                    "git_unavailable_with_remote",
                    extra={"product_id": product_id, "error": str(exc)[:300]},
                )
                raise BuilderError(
                    "local git commit failed; cannot publish product repository"
                ) from None
            # Keep the placeholder pipeline runnable even without a git binary
            # when no product remote is configured.
            digest = hashlib.sha256(mold_path.read_bytes()).hexdigest()
            logger.warning("git_unavailable_using_content_hash", extra={"error": str(exc), "product_id": product_id})
            return digest, self._release_repo_url()
        return sha, self._publish_product_repo(repo_path, product_id)

    @staticmethod
    def _git(repo_path: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout
