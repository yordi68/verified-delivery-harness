"""Composition root: builds the harness runtime and the ASGI front door."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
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
        configure_logging(settings.logs_dir, settings.log_level)

        self.db = Database(settings.db_path)
        self.evidence = EvidenceLedger(settings, self.db)
        self.manager = DeploymentManager(settings, self.db)
        self.orchestrator = Orchestrator(settings, self.db, self.manager, self.evidence)
        self.traffic = TrafficRouter(settings, self.db, self.manager, self.evidence)
        self.service = HarnessService(settings, self.db, self.orchestrator, self.traffic)
        self._started = False

    async def startup(self) -> None:
        await self.db.initialize()
        await self.manager.reconcile_live_products()
        await self.orchestrator.start()
        self._started = True
        logger.info(
            "harness_started",
            extra={"harness_name": self.settings.harness_name, "harness_version": self.settings.harness_version},
        )

    async def shutdown(self) -> None:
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
        stateless_http=False,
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

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/mcp", mcp_asgi, methods=["GET", "POST", "DELETE"]),
        # Also serve MCP at the root so a registered base URL works with or without /mcp.
        Route("/", mcp_asgi, methods=["GET", "POST", "DELETE"]),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.runtime = runtime
    app.state.service = runtime.service

    async def replay_checker(webhook_id: str) -> bool:
        return await runtime.db.claim_webhook_id(webhook_id)

    app.add_middleware(
        StandardWebhooksAuthMiddleware,
        secret=settings.registration_secret.get_secret_value(),
        max_age_seconds=settings.signature_max_age_seconds,
        exempt_paths=("/health",),
        replay_checker=replay_checker,
    )
    return app
