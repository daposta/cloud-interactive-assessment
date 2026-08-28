"""A bounded wait for the operator to start accepting connections.

Under ``docker compose up`` our container will usually win the race to start.
Without this, the first vends of a deployment hit a dead socket, are correctly
classified ``connect_refused``, and are correctly refunded - safe, but a poor
first impression and a confusing one to debug.

The probe is a plain TCP connect rather than an HTTP health check, because we do
not know the operator's health endpoint and should not have to.

It runs as a **background task**, never in the startup path. Awaiting it would
hold our listening socket closed until it finished, so a slow operator would make
``/health`` unanswerable and this container look dead to its orchestrator - which
is a worse failure than the one being avoided. An operator that is down is
already handled correctly: those vends are classified ``connect_refused`` and
refunded in full. So this is a diagnostic, not a gate.
"""

from __future__ import annotations

import asyncio
import logging
import time
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


async def wait_for_operator(base_url: str, timeout_seconds: float) -> bool:
    """Poll the operator's TCP port. Returns whether it became reachable."""
    if timeout_seconds <= 0:
        return False

    # Cancellation at shutdown is normal and not worth logging as a failure.

    parsed = urlparse(base_url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not host:
        logger.warning("cannot probe operator: unparseable base url", extra={"url": base_url})
        return False

    started = time.perf_counter()
    deadline = started + timeout_seconds
    attempt = 0

    while time.perf_counter() < deadline:
        attempt += 1
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=2.0)
            writer.close()
            await writer.wait_closed()
            logger.info(
                "operator is reachable",
                extra={
                    "host": host,
                    "port": port,
                    "waited_s": round(time.perf_counter() - started, 1),
                    "attempts": attempt,
                },
            )
            return True
        except (TimeoutError, OSError):
            await asyncio.sleep(0.5)

    logger.warning(
        "operator not reachable; starting anyway",
        extra={
            "host": host,
            "port": port,
            "waited_s": round(timeout_seconds, 1),
            "consequence": (
                "vends will be classified connect_refused and refunded in full "
                "until it comes up - no money is at risk"
            ),
        },
    )
    return False
