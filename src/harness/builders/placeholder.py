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
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from harness.builders.github_app import GitHubAppError, resolve_github_token
from harness.builders.git_remote import (
    GitRemoteError,
    default_public_repo_url,
    ensure_github_repository,
    find_or_create_github_issue,
    normalize_public_repo_url,
    push_product_repo,
    resolve_remote_target,
)
from harness.builders.product_codegen import (
    build_codegen_messages,
    derive_mold_policy,
    extract_decision_source,
    generate_decision_source,
    is_clinic_mold,
    public_contract,
    validate_decision_source,
)
from harness.config import Settings
from harness.redaction import redact_text
from harness.runtime.model_gateway import ModelGateway, ModelResult
from harness.storage.database import Database, utcnow

logger = logging.getLogger("harness.builder")

_DECISION_MODULE = "app.decision"
_ENTRYPOINT = "app.server"
_PRODUCT_SCHEMA = "forge-product-v1"
_SERVER_SOURCE = (
    "try:\n"
    "    from harness.runtime.product_server import main\n"
    "except ImportError:\n"
    "    from harness.builders.fallback_server import main\n"
    "\n"
    "if __name__ == \"__main__\":\n"
    "    main()\n"
)


class BuilderError(RuntimeError):
    """Raised when a release cannot be built or published."""


class PlaceholderBuilder:
    def __init__(self, settings: Settings, db: Database, codegen_gateway: Any | None = None) -> None:
        self.settings = settings
        self.db = db
        self.codegen_gateway = codegen_gateway
        self._build_github_token: str | None = None
        self._build_installation_info: dict[str, Any] | None = None
        self._build_installation_resolved = False

    async def build(self, order: dict[str, Any], active_release: dict[str, Any] | None) -> dict[str, Any]:
        """Create (or reuse) a candidate release for this order."""
        self._build_github_token = None
        self._build_installation_info = None
        self._build_installation_resolved = False
        existing = await self.db.get_candidate_release_for_order(order["order_id"])
        if existing is not None:
            metadata = await self._load_metadata(existing["product_id"], existing["version"])
            issue = await self._find_issue(
                order["product_id"],
                self._order_marker(order["order_id"], order.get("run_id")),
            )
            if metadata:
                merged = dict(metadata)
                if issue is None:
                    issue_ref = str(merged.get("issue_ref") or "").strip()
                    if issue_ref:
                        issue = await self._find_issue(
                            order["product_id"], None, issue_ref=issue_ref
                        )
                changed = False
                if "issue_url" not in merged:
                    merged["issue_url"] = ""
                    changed = True
                if issue is not None:
                    issue_fields = self._issue_metadata_fields(issue)
                    for key in ("issue_ref", "issue_number", "issue_url", "issue_file", "issue_title"):
                        value = issue_fields.get(key)
                        current = merged.get(key)
                        if key == "issue_url":
                            if value and current != value:
                                merged[key] = value
                                changed = True
                        elif not current and value not in (None, ""):
                            merged[key] = value
                            changed = True
                if changed:
                    sidecar_payload = {
                        key: value
                        for key, value in merged.items()
                        if key != "build_metadata_path"
                    }
                    await self._save_metadata(
                        existing["product_id"], existing["version"], sidecar_payload
                    )
                return self._merge_metadata(existing, merged)
            if issue is not None:
                return self._merge_metadata(existing, self._issue_metadata_fields(issue))
            return existing

        product_id = order["product_id"]
        existing_releases = await self.db.list_releases(product_id)
        version = self._next_version(order, active_release, existing_releases)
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

        issue, repo_ensured = await self._ensure_issue(order, product_id, using_discovery_mold)
        decision_source = ""
        codegen_metadata: dict[str, Any] = {}
        manifest: dict[str, Any] | None = None
        if using_discovery_mold:
            codegen = await self._generate_decision(order, product_id, version, mold_content)
            decision_source = codegen["source_code"]
            codegen_metadata = codegen["metadata"]
            policy = derive_mold_policy(mold_content)
            manifest = {
                "schema": _PRODUCT_SCHEMA,
                "product_id": product_id,
                "version": version,
                "entrypoint": _ENTRYPOINT,
                "decision_module": _DECISION_MODULE,
                "mold": f"mold/v{version}.json",
                "rules": [str(rule_id) for rule_id in policy.get("rule_ids") or []],
                "issue_ref": issue["ref"],
            }
        else:
            codegen_metadata = {
                "source": "deterministic_template_legacy_placeholder",
                "model": "deterministic-template",
                "provider": None,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
                "duration_ms": 0,
                "outcome": "placeholder_fallback_no_gateway",
                "model_called": False,
                "gateway_configured": False,
                "prompt_inputs": [],
                "rules_count": 0,
                "decision_sha256": None,
            }

        commit_sha, repo_url = await asyncio.to_thread(
            self._write_and_commit,
            repo_path,
            order,
            product_id,
            version,
            mold_content,
            using_discovery_mold,
            issue,
            decision_source,
            manifest,
            repo_ensured,
        )
        issue_number = issue.get("number")
        issue_file = f"issues/issue-{issue_number}.md" if issue_number is not None else None
        metadata = {
            "issue_ref": issue["ref"],
            "issue_number": issue_number,
            "issue_url": issue.get("url") or "",
            "issue_file": issue_file,
            "issue_title": issue.get("title") or "",
            "codegen": codegen_metadata,
            "manifest": manifest,
            "entrypoint": _ENTRYPOINT if using_discovery_mold else "harness.placeholder_app",
            "decision_module": _DECISION_MODULE if using_discovery_mold else None,
            "decision_sha256": codegen_metadata.get("decision_sha256"),
            "manifest_sha256": (
                hashlib.sha256(
                    (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
                ).hexdigest()
                if manifest is not None
                else None
            ),
            "remote_verified": self._git_remote_configured(),
            "placeholder": not using_discovery_mold,
            "generated_files": self._generated_files(version, issue_number, using_discovery_mold),
            "commit_sha": commit_sha,
            "repo_url": repo_url,
            "product_id": product_id,
            "version": version,
            "order_id": order["order_id"],
            "run_id": order["run_id"],
        }
        sidecar = await self._save_metadata(product_id, version, metadata)
        metadata["build_metadata_path"] = str(sidecar)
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
                "issue_ref": issue["ref"],
                "codegen_source": codegen_metadata.get("source"),
                "model": codegen_metadata.get("model"),
            },
        )
        enriched = self._merge_metadata(release, metadata)
        return enriched

    @staticmethod
    def _order_marker(order_id: str, run_id: str | None = None) -> str:
        marker = f"<!-- forge-issue order_id={order_id} -->"
        if isinstance(run_id, str) and run_id.strip():
            marker += f"\n<!-- forge-issue run_id={run_id.strip()} -->"
        return marker

    @staticmethod
    def _marker_matches(body: str, marker: str, *, allow_legacy: bool = False) -> bool:
        text = str(body or "")
        if not marker:
            return False
        if marker in text:
            return True
        lines = [line.strip() for line in marker.splitlines() if line.strip()]
        if len(lines) < 2:
            return False
        order_marker = lines[0]
        run_marker = lines[1]
        if order_marker in text and run_marker in text:
            return True
        if allow_legacy and order_marker in text and "<!-- forge-issue run_id=" not in text:
            return True
        return False

    @staticmethod
    def _generated_files(version: str, issue_number: Any, forge_product: bool) -> list[str]:
        files = [f"mold/v{version}.json", "README.md"]
        if issue_number is not None:
            files.append(f"issues/issue-{issue_number}.md")
        if forge_product:
            files.extend(
                [
                    "product.json",
                    "app/__init__.py",
                    "app/decision.py",
                    "app/server.py",
                ]
            )
        else:
            files.append("app/placeholder.txt")
        return files

    def _metadata_path(self, product_id: str, version: str) -> Path:
        safe_product = re.sub(r"[^A-Za-z0-9._-]+", "_", str(product_id)) or "product"
        safe_version = re.sub(r"[^A-Za-z0-9._+-]+", "_", str(version)) or "0.0.0"
        return self.settings.data_dir / "builds" / f"{safe_product}-v{safe_version}.json"

    async def _save_metadata(self, product_id: str, version: str, metadata: dict[str, Any]) -> Path:
        path = self._metadata_path(product_id, version)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.loads(json.dumps(metadata, default=str))
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return path

    async def _load_metadata(self, product_id: str, version: str) -> dict[str, Any] | None:
        path = self._metadata_path(product_id, version)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        data["build_metadata_path"] = str(path)
        return data

    @staticmethod
    def _merge_metadata(release: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
        merged = dict(release)
        for key, value in metadata.items():
            if key in {"product_id", "version", "commit_sha", "repo_url", "order_id", "run_id"}:
                continue
            merged[key] = value
        return merged

    @staticmethod
    def _issue_metadata_fields(issue: dict[str, Any]) -> dict[str, Any]:
        number = issue.get("number")
        return {
            "issue_ref": issue.get("ref"),
            "issue_number": number,
            "issue_url": issue.get("url") or "",
            "issue_file": f"issues/issue-{number}.md" if number is not None else None,
            "issue_title": issue.get("title") or "",
        }

    @staticmethod
    def _issue_from_row(row: Any) -> dict[str, Any] | None:
        ref = str(row["issue_ref"] or "").strip()
        match = re.fullmatch(r"#(\d+)", ref)
        if match is None:
            return None
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        return {
            "row_id": int(row["id"]),
            "number": int(match.group(1)),
            "ref": ref,
            "title": str(row["title"] or ""),
            "body": str(row["body"] or ""),
            "url": str(row["url"] or "") if "url" in keys else "",
        }

    async def _find_issue(
        self,
        product_id: str,
        marker: str | None = None,
        issue_ref: str | None = None,
        *,
        allow_legacy_issue_marker: bool = False,
    ) -> dict[str, Any] | None:
        try:
            rows = await self.db._fetchall(
                "SELECT * FROM issues WHERE product_id = ? ORDER BY id ASC", (product_id,)
            )
        except Exception:
            return None
        marker_text = str(marker or "")
        normalized_ref = str(issue_ref or "").strip()
        if marker_text:
            for row in rows:
                body = str(row["body"] or "")
                if not self._marker_matches(
                    body, marker_text, allow_legacy=allow_legacy_issue_marker
                ):
                    continue
                issue = self._issue_from_row(row)
                if issue is not None:
                    return issue
        if normalized_ref:
            for row in rows:
                if str(row["issue_ref"] or "").strip() != normalized_ref:
                    continue
                issue = self._issue_from_row(row)
                if issue is not None:
                    return issue
        return None

    async def _persist_issue(
        self,
        *,
        product_id: str,
        issue_ref: str | None,
        title: str,
        body: str,
        url: str = "",
        status: str = "open",
    ) -> int:
        return await self.db._write(
            "INSERT INTO issues (product_id, issue_ref, title, body, status, url, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (product_id, issue_ref, title, body, status, url or "", utcnow()),
        )

    async def _update_issue(
        self,
        row_id: int,
        *,
        issue_ref: str | None,
        title: str,
        body: str,
        url: str = "",
    ) -> None:
        await self.db._write(
            "UPDATE issues SET issue_ref = ?, title = ?, body = ?, url = ? WHERE id = ?",
            (issue_ref, title, body, url or "", row_id),
        )

    async def _ensure_issue(
        self,
        order: dict[str, Any],
        product_id: str,
        using_discovery_mold: bool,
    ) -> tuple[dict[str, Any], bool]:
        order_id = str(order["order_id"])
        run_id = str(order.get("run_id") or "")
        marker = self._order_marker(order_id, run_id)
        existing = await self._find_issue(product_id, marker, allow_legacy_issue_marker=True)
        if existing is not None and str(existing.get("url") or "").strip():
            return existing, False
        subject = f"{product_id}: {order.get('kind') or 'order'} {order_id}"
        request_text = redact_text(str(order.get("request_text") or ""))[:4000]
        body = (
            f"# {subject}\n\n"
            f"Order: {order_id}\n"
            f"Run: {order['run_id']}\n"
            f"Product: {product_id}\n"
            f"Kind: {order.get('kind') or 'new_product'}\n"
            f"Request: {request_text}\n\n"
            f"{marker}\n"
        )
        repo_ensured = False
        github_info: dict[str, Any] | None = None
        if self._git_remote_configured() and self.settings.git_auto_create:
            remote = str(self.settings.git_remote or "").strip()
            try:
                resolved = resolve_remote_target(
                    remote,
                    product_id,
                    fallback_repo_url=self.settings.repo_url,
                )
            except GitRemoteError as exc:
                raise BuilderError(redact_text(str(exc))[:500]) from None
            if (
                resolved.kind == "https"
                and resolved.hostname == "github.com"
                and resolved.owner
                and resolved.repo
            ):
                token_text, github_app, metadata = self._resolve_github_remote_auth(
                    resolved
                )
                if token_text:
                    self._validate_installation_owner(resolved, metadata)
                    account_type = (
                        str(metadata.get("account_type") or "") or None
                        if metadata
                        else None
                    )
                    try:
                        if github_app:
                            ensure_github_repository(
                                resolved.owner,
                                resolved.repo,
                                token_text,
                                account_type=account_type,
                                github_app=True,
                            )
                        else:
                            ensure_github_repository(
                                resolved.owner, resolved.repo, token_text
                            )
                    except GitRemoteError as exc:
                        raise BuilderError(redact_text(str(exc))[:500]) from None
                    repo_ensured = True
                    try:
                        legacy_existing = bool(
                            existing is not None
                            and "<!-- forge-issue run_id=" not in str(existing.get("body") or "")
                        )
                        github_info = find_or_create_github_issue(
                            resolved.owner,
                            resolved.repo,
                            token_text,
                            title=subject,
                            body=body,
                            marker=marker,
                            allow_legacy_order_marker=legacy_existing,
                        )
                    except GitRemoteError as exc:
                        raise BuilderError(redact_text(str(exc))[:500]) from None
        if github_info is not None:
            ref = str(github_info["ref"])
            number = int(github_info["number"])
            url = str(github_info.get("url") or "")
            target_row_id = existing.get("row_id") if existing is not None else None
            if target_row_id is None:
                by_ref = await self._find_issue(product_id, None, issue_ref=ref)
                if by_ref is not None:
                    target_row_id = by_ref.get("row_id")
            if target_row_id is not None:
                await self._update_issue(
                    int(target_row_id),
                    issue_ref=ref,
                    title=subject,
                    body=body,
                    url=url,
                )
            else:
                await self._persist_issue(
                    product_id=product_id,
                    issue_ref=ref,
                    title=subject,
                    body=body,
                    url=url,
                )
            return {
                "number": number,
                "ref": ref,
                "title": subject,
                "body": body,
                "url": url,
            }, repo_ensured
        if existing is not None:
            existing_body = str(existing.get("body") or "")
            if run_id and f"<!-- forge-issue run_id={run_id} -->" not in existing_body:
                updated_body = existing_body.rstrip() + "\n" + f"<!-- forge-issue run_id={run_id} -->\n"
                await self._update_issue(
                    int(existing["row_id"]),
                    issue_ref=str(existing.get("ref") or ""),
                    title=str(existing.get("title") or subject),
                    body=updated_body,
                    url=str(existing.get("url") or ""),
                )
                existing = dict(existing)
                existing["body"] = updated_body
            return existing, False
        max_number = 0
        try:
            rows = await self.db._fetchall(
                "SELECT issue_ref FROM issues WHERE product_id = ?", (product_id,)
            )
        except Exception:
            rows = []
        for row in rows:
            match = re.fullmatch(r"#(\d+)", str(row["issue_ref"] or "").strip())
            if match is not None:
                max_number = max(max_number, int(match.group(1)))
        number = max_number + 1
        ref = f"#{number}"
        await self._persist_issue(
            product_id=product_id,
            issue_ref=ref,
            title=subject,
            body=body,
            url="",
        )
        return {
            "number": number,
            "ref": ref,
            "title": subject,
            "body": body,
            "url": "",
        }, repo_ensured

    async def _record_model_call(
        self,
        order: dict[str, Any],
        *,
        model: str | None,
        provider: str | None = None,
        input_tokens: int | None,
        output_tokens: int | None,
        cost_usd: float | None,
        pricing_status: str | None = None,
        latency_ms: int,
        outcome: str,
        request_id: str | None = None,
    ) -> None:
        normalized_cost = cost_usd
        if normalized_cost is not None:
            try:
                normalized_cost = float(normalized_cost)
            except (TypeError, ValueError):
                normalized_cost = None
        status = pricing_status or ("unknown" if normalized_cost is None else "known")
        if normalized_cost is None:
            status = "unknown" if pricing_status is None else pricing_status
        try:
            await self.db._write(
                "INSERT INTO model_calls (run_id, product_id, order_id, stage, request_id, model, provider, "
                "input_tokens, output_tokens, cost_usd, pricing_status, latency_ms, outcome, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    order.get("run_id"),
                    order.get("product_id"),
                    order.get("order_id"),
                    "build",
                    request_id or f"codegen:{order.get('order_id')}",
                    model,
                    provider,
                    input_tokens,
                    output_tokens,
                    normalized_cost,
                    status,
                    latency_ms,
                    outcome,
                    utcnow(),
                ),
            )
        except Exception:
            logger.warning(
                "build_model_call_record_failed",
                extra={"order_id": order.get("order_id"), "product_id": order.get("product_id")},
            )

    @staticmethod
    def _call_gateway(gateway: Any, messages: list[dict[str, str]]) -> Any:
        complete = getattr(gateway, "complete")
        try:
            return complete(messages, max_tokens=8192, temperature=0.0)
        except TypeError:
            return complete(messages)

    async def _generate_decision(
        self,
        order: dict[str, Any],
        product_id: str,
        version: str,
        mold_content: dict[str, Any],
    ) -> dict[str, Any]:
        policy = derive_mold_policy(mold_content)
        rule_ids = [str(rule_id) for rule_id in policy.get("rule_ids") or []]
        clinic_domain = is_clinic_mold(mold_content)
        request_id = f"codegen:{order.get('order_id')}"
        try:
            contract = public_contract(rule_ids, mold=mold_content)
        except Exception as exc:
            raise BuilderError(
                "decision module tool contract is invalid: " + redact_text(str(exc))[:500]
            ) from None
        gateway = self.codegen_gateway
        gateway_configured = gateway is not None and getattr(gateway, "configured", True) is not False
        if gateway is None:
            candidate_gateway = ModelGateway(
                order.get("model_gateway"),
                environ=os.environ,
                db_path=self.db.path,
                run_id=order.get("run_id"),
                product_id=product_id,
                order_id=order.get("order_id"),
                stage="build",
                request_id=request_id,
                timeout_seconds=120.0,
            )
            if candidate_gateway.configured:
                gateway = candidate_gateway
                gateway_configured = True
        auto_records = bool(getattr(gateway, "records_model_calls", False)) if gateway is not None else False
        started = time.perf_counter()
        if gateway is None or not gateway_configured:
            if not clinic_domain:
                raise BuilderError(
                    "code generation model gateway is not configured for non-clinic product "
                    f"{product_id!r}; refusing to substitute a clinic deterministic template"
                )
            try:
                source = generate_decision_source(mold_content)
                validate_decision_source(
                    source,
                    product_id=product_id,
                    version=version,
                    rule_ids=rule_ids,
                    mold=mold_content,
                    contract=contract,
                )
            except Exception as exc:
                raise BuilderError(
                    "clinic deterministic decision template is invalid: " + redact_text(str(exc))[:500]
                ) from None
            duration_ms = int((time.perf_counter() - started) * 1000)
            metadata = {
                "source": "deterministic_template",
                "model": "deterministic-template",
                "provider": None,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
                "duration_ms": duration_ms,
                "outcome": "fallback_no_gateway",
                "model_called": False,
                "gateway_configured": False,
                "prompt_inputs": ["client_mold", "public_contract"],
                "rules_count": len(rule_ids),
                "decision_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            }
            return {"source_code": source, "metadata": metadata}

        try:
            messages = build_codegen_messages(
                mold=mold_content,
                product_id=product_id,
                version=version,
                rule_ids=rule_ids,
            )
        except Exception as exc:
            raise BuilderError(
                "decision module tool contract is invalid: " + redact_text(str(exc))[:500]
            ) from None
        def parse_result(result: Any) -> dict[str, Any]:
            if isinstance(result, dict):
                text = str(result.get("text") or "")
                model = result.get("model")
                provider = result.get("provider")
                input_tokens = int(result.get("input_tokens") or 0)
                output_tokens = int(result.get("output_tokens") or 0)
                raw_cost = result.get("cost_usd")
                pricing_status = result.get("pricing_status")
            elif isinstance(result, ModelResult) or hasattr(result, "text"):
                text = str(getattr(result, "text", "") or "")
                model = getattr(result, "model", None)
                provider = getattr(result, "provider", None)
                input_tokens = int(getattr(result, "input_tokens", 0) or 0)
                output_tokens = int(getattr(result, "output_tokens", 0) or 0)
                raw_cost = getattr(result, "cost_usd", None)
                pricing_status = getattr(result, "pricing_status", None)
            else:
                text = str(result or "")
                model = getattr(gateway, "model", None)
                provider = getattr(gateway, "provider", None)
                input_tokens = 0
                output_tokens = 0
                raw_cost = None
                pricing_status = None
            cost_usd: float | None
            if raw_cost is None or isinstance(raw_cost, bool):
                cost_usd = None
            else:
                try:
                    cost_usd = float(raw_cost)
                except (TypeError, ValueError):
                    cost_usd = None
            if cost_usd is None:
                pricing_status = "unknown"
            elif not pricing_status:
                pricing_status = "explicit"
            return {
                "text": text,
                "model": model,
                "provider": provider,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": cost_usd,
                "pricing_status": pricing_status,
            }

        async def call_once(messages_to_send: list[dict[str, str]]) -> dict[str, Any]:
            try:
                result = await asyncio.to_thread(self._call_gateway, gateway, messages_to_send)
            except Exception as exc:
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                safe_error = redact_text(str(exc))[:500]
                if not auto_records:
                    await self._record_model_call(
                        order,
                        model=getattr(gateway, "model", None),
                        provider=getattr(gateway, "provider", None),
                        input_tokens=0,
                        output_tokens=0,
                        cost_usd=None,
                        pricing_status="unknown",
                        latency_ms=elapsed_ms,
                        outcome="failed",
                        request_id=request_id,
                    )
                logger.error(
                    "build_codegen_model_failed",
                    extra={
                        "order_id": order.get("order_id"),
                        "product_id": product_id,
                        "error": safe_error[:300],
                    },
                )
                raise BuilderError(
                    f"code generation model call failed: {safe_error}"
                ) from None
            return parse_result(result)

        attempts: list[dict[str, Any]] = []
        repair_attempts = 0

        def aggregate() -> tuple[int, int, float | None, str]:
            input_total = sum(int(item["input_tokens"]) for item in attempts)
            output_total = sum(int(item["output_tokens"]) for item in attempts)
            costs = [item["cost_usd"] for item in attempts]
            cost_total: float | None
            if any(cost is None for cost in costs):
                cost_total = None
                status = "unknown"
            else:
                cost_total = sum(float(cost) for cost in costs if cost is not None)
                statuses = [str(item.get("pricing_status") or "explicit") for item in attempts]
                non_default = [status for status in statuses if status != "explicit"]
                status = non_default[0] if non_default else "explicit"
            return input_total, output_total, cost_total, status

        async def record_outcome(outcome_value: str) -> None:
            input_total, output_total, cost_total, status = aggregate()
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            if not auto_records:
                await self._record_model_call(
                    order,
                    model=str(attempts[-1]["model"] or getattr(gateway, "model", "") or "unknown"),
                    provider=attempts[-1]["provider"],
                    input_tokens=input_total,
                    output_tokens=output_total,
                    cost_usd=cost_total,
                    pricing_status=status,
                    latency_ms=elapsed_ms,
                    outcome=outcome_value,
                    request_id=request_id,
                )
                return
            if outcome_value == "succeeded":
                return
            try:
                await self.db._write(
                    "UPDATE model_calls SET outcome = ? WHERE run_id = ? AND stage = 'build' AND request_id = ?",
                    (outcome_value, order.get("run_id"), request_id),
                )
            except Exception:
                pass

        parsed = await call_once(messages)
        attempts.append(parsed)
        try:
            source = extract_decision_source(parsed["text"])
            validate_decision_source(
                source,
                product_id=product_id,
                version=version,
                rule_ids=rule_ids,
                mold=mold_content,
                contract=contract,
            )
            outcome = "succeeded"
            codegen_source = "model"
            model_call_outcome = "succeeded"
            error_text = ""
        except Exception as exc:
            error_text = redact_text(str(exc))[:300]
            if not clinic_domain:
                repair_messages = messages + [
                    {"role": "assistant", "content": parsed["text"]},
                    {
                        "role": "user",
                        "content": (
                            "The previous decision module was rejected: "
                            + error_text
                            + ". Return only the corrected complete executable pure Python source code "
                            "for app/decision.py. lookup and actions must be JSON arrays of entry objects "
                            "or omitted, and every tool and argument must satisfy the public contract."
                        ),
                    },
                ]
                repaired = await call_once(repair_messages)
                repair_attempts = 1
                attempts.append(repaired)
                try:
                    source = extract_decision_source(repaired["text"])
                    validate_decision_source(
                        source,
                        product_id=product_id,
                        version=version,
                        rule_ids=rule_ids,
                        mold=mold_content,
                        contract=contract,
                    )
                    outcome = "succeeded"
                    codegen_source = "model"
                    model_call_outcome = "succeeded"
                    error_text = ""
                except Exception as repair_exc:
                    error_text = redact_text(str(repair_exc))[:300]
                    await record_outcome("invalid_output")
                    raise BuilderError(
                        f"model code generation for non-clinic product {product_id!r} was invalid: {error_text}"
                    ) from None
            else:
                try:
                    source = generate_decision_source(mold_content)
                    validate_decision_source(
                        source,
                        product_id=product_id,
                        version=version,
                        rule_ids=rule_ids,
                        mold=mold_content,
                        contract=contract,
                    )
                except Exception as fallback_exc:
                    fallback_error = redact_text(str(fallback_exc))[:300]
                    await record_outcome("invalid_output")
                    raise BuilderError(
                        "model code generation was invalid and clinic deterministic fallback was invalid: "
                        + error_text
                        + "; fallback: "
                        + fallback_error
                    ) from None
                outcome = "invalid_model_output_fallback"
                codegen_source = "deterministic_template_after_invalid_model_output"
                model_call_outcome = "invalid_output"
        await record_outcome(model_call_outcome)
        input_tokens, output_tokens, cost_usd, pricing_status = aggregate()
        duration_ms = int((time.perf_counter() - started) * 1000)
        metadata = {
            "source": codegen_source,
            "model": str(attempts[-1]["model"] or getattr(gateway, "model", "") or "unknown"),
            "provider": attempts[-1]["provider"],
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "pricing_status": pricing_status,
            "request_id": request_id,
            "duration_ms": duration_ms,
            "outcome": outcome,
            "model_called": True,
            "gateway_configured": True,
            "prompt_inputs": ["client_mold", "public_contract"],
            "rules_count": len(rule_ids),
            "decision_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        }
        if repair_attempts:
            metadata["repair_attempts"] = repair_attempts
        if error_text:
            metadata["error"] = error_text
        return {"source_code": source, "metadata": metadata}

    @staticmethod
    def _next_version(
        order: dict[str, Any],
        active_release: dict[str, Any] | None,
        existing_releases: list[dict[str, Any]] | None = None,
    ) -> str:
        if order["kind"] != "change":
            return "1.0.0"
        if not active_release:
            return "1.0.0"
        majors: list[int] = []
        versions: list[str] = []
        versions.append(str(active_release.get("version") or "1.0.0"))
        for release in existing_releases or []:
            if isinstance(release, dict) and release.get("version"):
                versions.append(str(release["version"]))
        for version in versions:
            major = version.split(".")[0]
            try:
                majors.append(int(major))
            except ValueError:
                continue
        if not majors:
            return "2.0.0"
        next_major = max(majors) + 1
        next_version = f"{next_major}.0.0"
        while next_version in versions:
            next_major += 1
            next_version = f"{next_major}.0.0"
        return next_version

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

    def _explicit_git_token(self) -> str | None:
        token = self.settings.git_token
        if token is None:
            return None
        value = token.get_secret_value() if hasattr(token, "get_secret_value") else str(token)
        stripped = value.strip() if isinstance(value, str) else ""
        return stripped or None

    def _resolve_github_remote_auth(
        self, resolved: Any
    ) -> tuple[str | None, bool, dict[str, Any] | None]:
        explicit = self._explicit_git_token()
        if explicit:
            return explicit, False, None
        if (
            resolved is None
            or getattr(resolved, "kind", "") != "https"
            or getattr(resolved, "hostname", "") != "github.com"
        ):
            return None, False, None
        token_value = self._build_github_token
        if token_value is None:
            try:
                token_value = resolve_github_token(self.settings)
            except GitHubAppError as exc:
                raise BuilderError(redact_text(str(exc))[:500]) from None
            if token_value:
                self._build_github_token = token_value
        if not token_value:
            return None, False, None
        token_text = str(token_value)
        auth = getattr(token_value, "auth", None)
        github_app = bool(
            getattr(token_value, "source", "") == "app"
            or auth is not None
            or getattr(self.settings, "github_app_configured", False)
        )
        if self._build_installation_resolved:
            metadata = self._build_installation_info
        else:
            metadata = getattr(token_value, "installation", None)
            if auth is not None and not (
                isinstance(metadata, dict)
                and (metadata.get("account_login") or metadata.get("account_type"))
            ):
                try:
                    metadata = auth.installation_info()
                except Exception:
                    metadata = None
            self._build_installation_info = metadata if isinstance(metadata, dict) else None
            self._build_installation_resolved = True
            metadata = self._build_installation_info
        return token_text, github_app, metadata

    def _validate_installation_owner(
        self, resolved: Any, metadata: dict[str, Any] | None
    ) -> None:
        owner = getattr(resolved, "owner", None)
        if not owner or not metadata:
            return
        login = str(metadata.get("account_login") or "").strip()
        if login and login.lower() != str(owner).strip().lower():
            raise BuilderError(
                f"configured git remote owner '{owner}' does not match GitHub App "
                f"installation account '{login}'"
            )

    def _publish_product_repo(
        self,
        repo_path: Path,
        product_id: str,
        *,
        repo_ensured: bool = False,
    ) -> str:
        """Push the local product commit and return its public release repo URL."""
        if not self._git_remote_configured():
            resolved = self._release_repo_url()
            assert resolved is not None
            return resolved
        remote = str(self.settings.git_remote or "").strip()
        try:
            resolved_remote = resolve_remote_target(
                remote,
                product_id,
                fallback_repo_url=self.settings.repo_url,
            )
        except GitRemoteError as exc:
            safe_message = redact_text(str(exc))
            logger.error(
                "product_repo_publish_failed",
                extra={"product_id": product_id, "error": safe_message[:300]},
            )
            raise BuilderError(safe_message) from None
        token, github_app, metadata = self._resolve_github_remote_auth(resolved_remote)
        if github_app and token:
            self._validate_installation_owner(resolved_remote, metadata)
        account_type = (
            str(metadata.get("account_type") or "") or None if metadata else None
        )
        try:
            if github_app:
                public_url = push_product_repo(
                    repo_path,
                    product_id,
                    remote,
                    token=token,
                    auto_create=self.settings.git_auto_create and not repo_ensured,
                    fallback_repo_url=self.settings.repo_url,
                    account_type=account_type,
                    github_app=True,
                )
            else:
                public_url = push_product_repo(
                    repo_path,
                    product_id,
                    remote,
                    token=token,
                    auto_create=self.settings.git_auto_create and not repo_ensured,
                    fallback_repo_url=self.settings.repo_url,
                )
        except GitRemoteError as exc:
            safe_message = redact_text(str(exc))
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

    def _write_readme(
        self,
        repo_path: Path,
        order: dict[str, Any],
        product_id: str,
        version: str,
        using_discovery_mold: bool,
        issue: dict[str, Any],
    ) -> None:
        readme = repo_path / "README.md"
        if using_discovery_mold:
            client = order.get("client_name") or product_id
            content = (
                f"# {client}\n\n"
                f"Product `{product_id}` version `{version}` built by Forge from `mold/v{version}.json`.\n\n"
                f"Issue: {issue['ref']}\n\n"
                "## Layout\n\n"
                "- `product.json` — product manifest\n"
                f"- `mold/v{version}.json` — discovered mold committed with this release\n"
                "- `app/decision.py` — executable decision module generated from the mold\n"
                "- `app/server.py` — shared runtime launcher\n"
                f"- `issues/issue-{issue['number']}.md` — order issue record\n\n"
                "## Launch\n\n"
                "Install the harness runtime on `PYTHONPATH`, then start the product from this checkout:\n\n"
                "```bash\n"
                "PYTHONPATH=<checkout>:<harness-src> python -m app.server\n"
                "```\n\n"
                "The deployment manager sets the required environment variables:\n"
                "`HARNESS_PRODUCT_ID`, `HARNESS_VERSION`, `HARNESS_RUN_ID`, `HARNESS_ORDER_ID`, "
                "`HARNESS_PRODUCT_HOST`, `HARNESS_PRODUCT_PORT`, `HARNESS_DB_PATH`, `HARNESS_WORKDIR`, "
                "`HARNESS_RELEASE_CHECKOUT`, `HARNESS_RELEASE_COMMIT`, and `HARNESS_DECISION_MODULE`.\n"
            )
            readme.write_text(content, encoding="utf-8")
            return
        if not readme.exists():
            readme.write_text(
                f"# product-{product_id}\n\nGenerated product workspace for {order.get('client_name') or product_id}.\n",
                encoding="utf-8",
            )

    def _write_and_commit(
        self,
        repo_path: Path,
        order: dict[str, Any],
        product_id: str,
        version: str,
        mold_content: dict[str, Any],
        using_discovery_mold: bool = False,
        issue: dict[str, Any] | None = None,
        decision_source: str = "",
        manifest: dict[str, Any] | None = None,
        repo_ensured: bool = False,
    ) -> tuple[str, str | None]:
        issue = issue or {"number": 1, "ref": "#1", "title": "", "body": ""}
        (repo_path / "mold").mkdir(parents=True, exist_ok=True)
        (repo_path / "app").mkdir(parents=True, exist_ok=True)
        (repo_path / "issues").mkdir(parents=True, exist_ok=True)
        mold_path = repo_path / "mold" / f"v{version}.json"
        mold_path.write_text(json.dumps(mold_content, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        issue_path = repo_path / "issues" / f"issue-{issue['number']}.md"
        issue_body = str(issue.get("body") or f"# {issue.get('title') or product_id}\n")
        issue_path.write_text(issue_body, encoding="utf-8")
        if using_discovery_mold:
            manifest_doc = manifest or {
                "schema": _PRODUCT_SCHEMA,
                "product_id": product_id,
                "version": version,
                "entrypoint": _ENTRYPOINT,
                "decision_module": _DECISION_MODULE,
                "mold": f"mold/v{version}.json",
                "rules": [],
                "issue_ref": issue["ref"],
            }
            (repo_path / "product.json").write_text(
                json.dumps(manifest_doc, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            (repo_path / "app" / "__init__.py").write_text("", encoding="utf-8")
            (repo_path / "app" / "decision.py").write_text(decision_source, encoding="utf-8")
            (repo_path / "app" / "server.py").write_text(_SERVER_SOURCE, encoding="utf-8")
            placeholder_file = repo_path / "app" / "placeholder.txt"
            if placeholder_file.exists():
                try:
                    placeholder_file.unlink()
                except OSError:
                    pass
        else:
            (repo_path / "app" / "placeholder.txt").write_text(
                f"Placeholder product {product_id} version {version}\n", encoding="utf-8"
            )
        self._write_readme(repo_path, order, product_id, version, using_discovery_mold, issue)
        subject = (
            f"feat: release {version} from mold {version}"
            if using_discovery_mold
            else f"feat: placeholder release {version}"
        )
        message = (
            f"{subject}\n\n"
            f"Issue: {issue['ref']}\n"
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
            digest = hashlib.sha256(mold_path.read_bytes()).hexdigest()
            logger.warning("git_unavailable_using_content_hash", extra={"error": str(exc), "product_id": product_id})
            return digest, self._release_repo_url()
        return sha, self._publish_product_repo(
            repo_path,
            product_id,
            repo_ensured=repo_ensured,
        )

    @staticmethod
    def _git(repo_path: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout
