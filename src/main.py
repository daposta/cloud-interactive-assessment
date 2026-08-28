"""Airtime vending service.

An agent in the field tops up a customer's phone. We take the request, call the
operator, and keep the books. The operator is unreliable; the books are not
allowed to be.

The whole design turns on one idea: an operator response that does not clearly
say "delivered" or "not delivered" means we do not know, and *not knowing is a
state we store, report and resolve* rather than a coin we flip. Money for an
unresolved vend sits in a suspense account where it is counted and visible,
until either the operator tells us what happened or a human does.

Layout
    src/domain          money, ledger rules, the vend state machine
    src/application     commands, queries, and the operator port
    src/infrastructure  database, repositories, projections, the operator adapter
    src/api             HTTP surface
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from src.api.middleware import REQUEST_ID_HEADER, RequestContextMiddleware
from src.api.routes import agents, ops, ussd, vends
from src.application.ports.operator import OperatorClient
from src.config import Settings, get_settings
from src.container import build_container
from src.core.errors import AppError
from src.core.logging import configure_logging
from src.infrastructure.db.session import init_db
from src.infrastructure.operator.http_client import HttpOperatorClient
from src.infrastructure.operator.readiness import wait_for_operator

logger = logging.getLogger("vending")


def create_app(settings: Settings | None = None, operator: OperatorClient | None = None) -> FastAPI:
    """Build the app.

    ``operator`` is injectable so tests can supply a fake. In production it is
    always the real HTTP adapter - there is no in-process stand-in for the
    operator anywhere on the main code path.
    """
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)

    # An injected operator is a test double; there is no socket to wait for.
    probe_operator = operator is None
    operator = operator or HttpOperatorClient(
        settings.operator_base_url, timeout_seconds=settings.operator_timeout_seconds
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Before anything else, and before the port is opened: refuse to run on
        # a half-configured environment. A vending service that starts happily
        # and then refunds every vend because OPERATOR_BASE_URL pointed at
        # localhost is worse than one that will not start.
        settings.require_complete_environment()

        if hasattr(operator, "start"):
            await operator.start()
        container = build_container(settings, operator)
        app.state.container = container
        await init_db(container.engine)

        # Probe the operator in the BACKGROUND, never in the startup path.
        #
        # Awaiting it here would hold the socket closed until it finished, so a
        # slow or absent operator would make /health unanswerable and the
        # container look dead to its orchestrator. Our availability must not be
        # coupled to a dependency's, particularly one whose absence is already
        # handled correctly: vends attempted before it is up are classified
        # connect_refused and refunded in full.
        readiness: asyncio.Task | None = None
        if probe_operator:
            readiness = asyncio.create_task(
                wait_for_operator(
                    settings.operator_base_url, settings.operator_ready_timeout_seconds
                ),
                name="operator-readiness-probe",
            )

        if not settings.ussd_shared_secret:
            logger.warning(
                "/ussd has no shared secret configured and is open; restrict it "
                "by IP at the edge, or set USSD_SHARED_SECRET",
                extra={"endpoint": "/ussd"},
            )

        if settings.reconciler_enabled:
            await container.worker.start()
        else:
            logger.warning("reconciliation worker disabled by configuration")

        logger.info(
            "service ready",
            extra={
                "operator_base_url": settings.operator_base_url,
                "subscriber_deadline_s": settings.subscriber_deadline_seconds,
                "gateway_budget_s": settings.gateway_budget_seconds,
                "operator_timeout_s": settings.operator_timeout_seconds,
                "reconciler_enabled": settings.reconciler_enabled,
                "reconcile_max_attempts": settings.reconcile_max_attempts,
            },
        )
        try:
            yield
        finally:
            if readiness is not None and not readiness.done():
                readiness.cancel()
            await container.worker.stop()
            # Let detached operator calls finish before the HTTP client goes
            # away. Anything still running is abandoned to the reconciler, which
            # is correct but more expensive than simply waiting.
            await container.dispatcher.drain(settings.detached_grace_seconds)
            if hasattr(operator, "close"):
                await operator.close()
            await container.engine.dispose()

    app = FastAPI(
        title="Airtime Vending Service",
        version="1.0.0",
        summary="Vends airtime through an unreliable operator without losing track of a naira.",
        lifespan=lifespan,
    )

    app.add_middleware(RequestContextMiddleware)

    @app.exception_handler(AppError)
    async def _app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        log = logger.error if exc.status_code >= 500 else logger.info
        log(
            "request rejected",
            extra={"code": exc.code, "reason": exc.message, **exc.context},
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": exc.code,
                "message": exc.message,
                "context": exc.context,
                # Quoted back so a caller reporting a problem hands us the one
                # string that finds everything about it.
                "request_id": request_id,
            },
            headers={REQUEST_ID_HEADER: request_id} if request_id else None,
        )

    @app.exception_handler(RequestValidationError)
    async def _schema_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        """Report schema rejections in the same shape as every other error.

        FastAPI's default body is a bare ``detail`` array with no request id, so
        an agent reporting "I got a 422" has nothing to quote. This gives schema
        errors the same envelope as application errors - code, message, context,
        request_id - so a caller only has to understand one shape.
        """
        request_id = getattr(request.state, "request_id", None)
        fields = [
            {
                # Drop the leading "body"/"query" segment: the caller cares
                # which field, not which part of the request it came from.
                "field": ".".join(str(p) for p in error["loc"][1:]) or str(error["loc"][0]),
                "problem": error["msg"],
                "type": error["type"],
            }
            for error in exc.errors()
        ]
        logger.info(
            "request rejected by the schema",
            extra={
                "code": "validation_error",
                # Field names only. The values are the caller's and may be
                # personal data; they are echoed back to them, not written here.
                "fields": [f["field"] for f in fields],
            },
        )
        return JSONResponse(
            status_code=422,
            content={
                "code": "validation_error",
                "message": f"{len(fields)} field(s) failed validation",
                "context": {"fields": fields},
                "request_id": request_id,
            },
            headers={REQUEST_ID_HEADER: request_id} if request_id else None,
        )

    app.include_router(agents.router)
    app.include_router(vends.router)
    app.include_router(ops.router)
    app.include_router(ussd.router)

    @app.get("/health", tags=["ops"])
    async def health() -> dict:
        return {"status": "ok"}

    return app


app = create_app()
