"""Shared API key authentication.

Two keys, not one. The endpoints under ``/ops`` can settle or refund a parked
vend - they move real money on a human's say-so - and an agent-facing credential
has no business doing that. Separating them means a leaked kiosk key cannot
resolve vends in someone's favour, and the blast radius of each secret is the
thing it is actually used for.

    API_KEY       /agents/*  /vends/*      the vending API
    OPS_API_KEY   /ops/*                    reconciliation and manual resolution

Unauthenticated, deliberately: ``/health`` (an orchestrator must be able to ask
without a credential) and the OpenAPI documents. Every route that touches money
or reveals a balance is behind a key.

The comparison is ``hmac.compare_digest``. A naive ``==`` on a shared secret
returns as soon as it finds a differing byte, so the time it takes leaks how
much of the key was correct - enough, over many attempts, to recover it a byte
at a time.
"""

from __future__ import annotations

import hmac
import logging

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader

from src.config import Settings
from src.core.errors import Unauthorized

logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"

# auto_error=False so a missing header reaches our handler and gets the same
# error envelope as everything else, rather than FastAPI's own 403 shape.
_header = APIKeyHeader(name=API_KEY_HEADER, auto_error=False)


def _settings(request: Request) -> Settings:
    return request.app.state.container.settings


def _check(presented: str | None, expected: str, *, scope: str) -> None:
    """Compare in constant time, and say nothing useful when it fails."""
    if not presented:
        logger.warning(
            "request rejected: no API key",
            extra={"scope": scope, "header": API_KEY_HEADER},
        )
        raise Unauthorized(f"{API_KEY_HEADER} header is required", scope=scope)

    if not hmac.compare_digest(presented, expected):
        # The key itself is never logged, not even a prefix: a log file is read
        # by more people than the secret store is, and a prefix is a head start.
        logger.warning(
            "request rejected: invalid API key",
            extra={"scope": scope, "presented_length": len(presented)},
        )
        # Same message as the missing-key case. Distinguishing "absent" from
        # "wrong" tells an attacker which half of the problem they have solved.
        raise Unauthorized(f"{API_KEY_HEADER} header is required", scope=scope)


async def require_api_key(request: Request, presented: str | None = Depends(_header)) -> None:
    """Guard the vending API."""
    _check(presented, _settings(request).api_key, scope="vending")


async def require_ops_key(request: Request, presented: str | None = Depends(_header)) -> None:
    """Guard the operational API.

    A vending key is not accepted here. Being able to submit a vend is not the
    same authority as being able to declare one delivered.
    """
    _check(presented, _settings(request).ops_api_key, scope="ops")


USSD_SECRET_HEADER = "X-USSD-Secret"
_ussd_header = APIKeyHeader(name=USSD_SECRET_HEADER, auto_error=False)


async def require_ussd_secret(
    request: Request, presented: str | None = Depends(_ussd_header)
) -> None:
    """Guard /ussd, if a secret is configured.

    Accepts the secret as a header **or** a ``?key=`` query parameter, because a
    gateway is configured with a URL and many cannot attach arbitrary headers.

    When no secret is configured the endpoint is open. That is a real choice
    rather than an oversight: a gateway that cannot present a credential has to
    be restricted by network, and refusing to start would leave a service that
    cannot be integrated at all. The service warns about it at startup.
    """
    expected = _settings(request).ussd_shared_secret
    if not expected:
        return
    _check(presented or request.query_params.get("key"), expected, scope="ussd")
