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
import re
import subprocess
from pathlib import Path
from typing import Any

from harness.config import Settings
from harness.storage.database import Database, utcnow

logger = logging.getLogger("harness.builder")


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

    def _release_repo_url(self) -> str | None:
        """Return a valid public https repo URL for the release, or None.

        The world release JSON schema only accepts an ``https://`` URL (or
        null); local ``file://`` paths are kept out of public world calls.
        """
        for candidate in (self.settings.git_remote, self.settings.repo_url):
            if not isinstance(candidate, str):
                continue
            value = candidate.strip()
            if re.fullmatch(r"https://[^\s]{1,492}", value):
                return value
        return None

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
            sha = self._git(repo_path, "rev-parse", "HEAD").strip()
            return sha, self._release_repo_url()
        except (OSError, subprocess.CalledProcessError) as exc:
            # Keep the placeholder pipeline runnable even without a git binary.
            digest = hashlib.sha256(mold_path.read_bytes()).hexdigest()
            logger.warning("git_unavailable_using_content_hash", extra={"error": str(exc), "product_id": product_id})
            return digest, self._release_repo_url()

    @staticmethod
    def _git(repo_path: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout
