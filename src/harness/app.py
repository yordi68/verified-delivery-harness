"""Composition root: builds the harness runtime and the ASGI front door."""

from __future__ import annotations

import inspect
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from harness.config import Settings
from harness.deployment.manager import DeploymentManager
from harness.evidence.ledger import EvidenceLedger
from harness.logging_setup import configure_logging
from harness.mcp.authentication import StandardWebhooksAuthMiddleware, parse_webhook_secret
from harness.mcp.tools import build_mcp_server
from harness.orchestration.orchestrator import Orchestrator
from harness.redaction import register_secret
from harness.runtime.dispatch import select_webhook_handler
from harness.runtime.traffic import TrafficRouter
from harness.service import HarnessService
from harness.storage.database import Database

logger = logging.getLogger("harness.app")


class HarnessRuntime:
    """Owns the long-lived components behind the front door."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        registration_secret = settings.registration_secret.get_secret_value()
        try:
            parse_webhook_secret(registration_secret)
        except ValueError as exc:
            raise ValueError(
                "SIMHOURS_REGISTRATION_SECRET (or SIMHOURS_SIGNING_SECRET) must be a Standard Webhooks "
                f"secret in the form whsec_<base64>: {exc}"
            ) from exc
        settings.ensure_dirs()
        register_secret(registration_secret)
        if settings.model_api_key is not None:
            register_secret(settings.model_api_key.get_secret_value())
        if settings.git_token is not None:
            register_secret(settings.git_token.get_secret_value())
        if settings.github_app_private_key is not None:
            register_secret(settings.github_app_private_key.get_secret_value())
        if settings.github_app_private_key_b64 is not None:
            register_secret(settings.github_app_private_key_b64.get_secret_value())
        if settings.github_app_private_key_path:
            try:
                register_secret(
                    Path(settings.github_app_private_key_path)
                    .expanduser()
                    .read_text(encoding="utf-8")
                )
            except OSError:
                pass
        configure_logging(settings.logs_dir, settings.log_level)

        self.db = Database(settings.db_path)
        self.evidence = EvidenceLedger(settings, self.db)
        self.manager = DeploymentManager(settings, self.db)
        self.orchestrator = Orchestrator(settings, self.db, self.manager, self.evidence)
        self.traffic = TrafficRouter(settings, self.db, self.manager, self.evidence)
        self.service = HarnessService(settings, self.db, self.orchestrator, self.traffic)
        self._started = False
        self._reconciler: Any = None

    async def startup(self) -> None:
        await self.db.initialize()
        await self.manager.reconcile_live_products()
        await self.orchestrator.start()
        try:
            from harness.runtime.delivery_handler import start_global_reconciler

            self._reconciler = start_global_reconciler(str(self.settings.db_path))
        except Exception:
            logger.exception("durable_reconciler_start_failed")
        self._started = True
        logger.info(
            "harness_started",
            extra={"harness_name": self.settings.harness_name, "harness_version": self.settings.harness_version},
        )

    async def shutdown(self) -> None:
        try:
            from harness.runtime.delivery_handler import stop_global_reconciler

            stop_global_reconciler(str(self.settings.db_path))
        except Exception:
            logger.exception("durable_reconciler_stop_failed")
        self._reconciler = None
        await self.orchestrator.stop()
        await self.manager.shutdown()
        await self.db.close()
        self._started = False
        logger.info("harness_stopped")


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or Settings()
    runtime = HarnessRuntime(settings)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        await runtime.startup()
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            await runtime.shutdown()

    mcp_server = build_mcp_server(runtime.service, settings)
    # Creates the Streamable HTTP session manager; DNS-rebinding host checks are
    # disabled because every request is authenticated with a Standard Webhooks
    # HMAC signature and the public hostname is assigned by the tunnel/sandbox,
    # not known here.
    mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=os.environ.get("HARNESS_MCP_STATELESS", "").strip().lower()
        in {"1", "true", "yes"},
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    mcp_asgi = StreamableHTTPASGIApp(mcp_server.session_manager)

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "name": settings.harness_name,
                "version": settings.harness_version,
            }
        )

    async def inbound_webhook(request: Request) -> JSONResponse:
        """Receive Sim Hours app webhooks at ``POST /hooks/{product_id}``.

        This route is intentionally outside the Standard Webhooks front-door
        middleware: the delivery handler verifies the world webhook secret
        carried in the request headers itself.
        """
        product_id = str(request.path_params.get("product_id") or "")
        raw_body = await request.body()
        headers = dict(request.headers)
        try:
            handler_kind = select_webhook_handler(
                db_path=str(settings.db_path),
                product_id=product_id,
            )
            if handler_kind == "blocked":
                return JSONResponse({"ok": False, "error": "unknown_product"}, status_code=404)
            if handler_kind == "generic":
                from harness.runtime.generic_handler import handle_inbound_webhook_generic

                result = await run_in_threadpool(
                    handle_inbound_webhook_generic,
                    product_id,
                    raw_body,
                    headers,
                    db_path=str(settings.db_path),
                )
            else:
                from harness.runtime.delivery_handler import handle_inbound_webhook

                result = await run_in_threadpool(
                    handle_inbound_webhook,
                    product_id,
                    raw_body,
                    headers,
                    db_path=str(settings.db_path),
                )
            if inspect.isawaitable(result):
                result = await result
            status_code, payload = result
        except Exception:
            logger.exception("inbound_webhook_failed", extra={"product_id": product_id})
            return JSONResponse({"error": "webhook_handler_error"}, status_code=500)
        return JSONResponse(payload, status_code=int(status_code))

    async def replay_checker(webhook_id: str) -> bool:
        return await runtime.db.claim_webhook_id(webhook_id)

    # Front-door Standard Webhooks authentication wraps only the MCP routes;
    # /health and the public /hooks/<product_id> webhook route bypass it.
    protected_mcp = StandardWebhooksAuthMiddleware(
        mcp_asgi,
        secret=settings.registration_secret.get_secret_value(),
        max_age_seconds=settings.signature_max_age_seconds,
        exempt_paths=(),
        replay_checker=replay_checker,
    )

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/hooks/{product_id}", inbound_webhook, methods=["POST"]),
        Route("/mcp", protected_mcp, methods=["GET", "POST", "DELETE"]),
        # Also serve MCP at the root so a registered base URL works with or without /mcp.
        Route("/", protected_mcp, methods=["GET", "POST", "DELETE"]),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.runtime = runtime
    app.state.service = runtime.service
    return app
