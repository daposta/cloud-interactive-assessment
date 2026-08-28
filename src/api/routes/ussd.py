"""The USSD gateway callback.

The contract is the gateway's, not ours:

    POST /ussd
    Content-Type: application/x-www-form-urlencoded
    sessionId=...&serviceCode=...&phoneNumber=...&text=...

    200 OK
    Content-Type: text/plain
    CON <what to show, more input expected>
    -- or --
    END <what to show, session over>

Two deliberate departures from the rest of this API:

* **Always 200.** A gateway reads the body, not the status. A 4xx or 5xx shows
  the subscriber a network error instead of our message, so every outcome -
  including a refusal - is a 200 whose body begins with ``END``.

* **Its own credential.** The gateway is configured with a URL, and most
  gateways cannot attach arbitrary headers, so the shared secret may also
  arrive as a query parameter. It is optional: with none configured the
  endpoint is open, which is only safe behind an IP allowlist, and the service
  says so loudly at startup.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import PlainTextResponse

from src.api.deps import get_commands
from src.api.security import require_ussd_secret
from src.application.commands.ussd import UssdCallback
from src.core.bus import CommandBus
from src.domain.ussd import Prompt, Reply

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ussd"], dependencies=[Depends(require_ussd_secret)])


@router.post("/ussd", response_class=PlainTextResponse)
async def ussd_callback(
    request: Request,
    sessionId: str = Form(..., max_length=128),  # noqa: N803 - the gateway's spelling
    serviceCode: str = Form("", max_length=32),  # noqa: N803
    phoneNumber: str = Form(..., max_length=20),  # noqa: N803
    text: str = Form(""),
    commands: CommandBus = Depends(get_commands),
) -> PlainTextResponse:
    """One keypress in, one screen out."""
    try:
        reply = await commands.dispatch(
            UssdCallback(
                session_id=sessionId,
                service_code=serviceCode,
                phone_number=phoneNumber,
                text=text,
            )
        )
    except Exception:
        # Nothing may escape as a 5xx: the subscriber would see a network error
        # rather than anything we wrote. Log it, end the session honestly, and
        # say nothing about money - if a vend did happen, the ledger has it and
        # reconciliation owns it.
        logger.exception("USSD callback failed", extra={"ussd_session_id": sessionId, "text": text})
        reply = Prompt(
            Reply.END, "Sorry, the service is unavailable. Please try again shortly."
        ).render()

    return PlainTextResponse(content=reply, status_code=200)
