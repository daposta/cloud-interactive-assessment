"""Request correlation.

Every request gets an id - taken from the caller's ``X-Request-Id`` if they sent
one, so a trace crosses the gateway boundary, otherwise generated. It is bound
into the log context for the life of the request, returned in the response
header, and included in error bodies.

That last part is what makes an agent's complaint actionable: they quote the id
their app showed them, and it is the first thing to grep.
"""

from __future__ import annotations

import logging
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from src.core.logging import bound

logger = logging.getLogger("vending.http")

REQUEST_ID_HEADER = "X-Request-Id"


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        request_id = request.headers.get(REQUEST_ID_HEADER) or f"req_{uuid.uuid4().hex[:16]}"
        request.state.request_id = request_id

        started = time.perf_counter()
        with bound(request_id=request_id):
            logger.info(
                "request started",
                extra={"method": request.method, "path": request.url.path},
            )
            try:
                response = await call_next(request)
            except Exception:
                # Logged here so the request id is still bound; re-raised so
                # FastAPI's handlers still produce the response.
                logger.exception(
                    "request failed",
                    extra={
                        "method": request.method,
                        "path": request.url.path,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    },
                )
                raise

            duration_ms = round((time.perf_counter() - started) * 1000, 1)
            logger.info(
                "request finished",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "duration_ms": duration_ms,
                },
            )
            response.headers[REQUEST_ID_HEADER] = request_id
            return response
