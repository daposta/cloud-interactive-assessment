"""Vend submission and lookup."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response, status

from src.api.deps import get_commands, get_queries
from src.api.schemas import (
    MAX_PAGE_SIZE,
    AgentId,
    SubmitVendRequest,
    SubmitVendResponse,
    VendIdPath,
    VendListResponse,
    VendResponse,
)
from src.api.security import require_api_key
from src.application.commands.submit_vend import SubmitVend
from src.application.queries.vends import GetVend, GetVendAudit, ListVends
from src.core.bus import CommandBus, QueryBus
from src.domain.vend import VendStatus

# The guard is declared on the router, not on each route, so a new
# endpoint is protected by default rather than by the author remembering.
router = APIRouter(
    prefix="/vends",
    tags=["vends"],
    dependencies=[Depends(require_api_key)],
    responses={401: {"description": "Missing or invalid X-API-Key"}},
)

# What the caller should tell the customer standing in front of them.
_MESSAGES = {
    VendStatus.DELIVERED.value: "Airtime delivered.",
    VendStatus.FAILED.value: "Not delivered. The agent's float has been refunded in full.",
    VendStatus.UNKNOWN.value: (
        "Outcome not yet confirmed by the operator. The amount is held and will be "
        "settled or refunded once established - do not retry this vend."
    ),
    VendStatus.MANUAL_REVIEW.value: (
        "Outcome could not be established automatically and is now with our team. "
        "The amount is still held against this vend."
    ),
    VendStatus.PENDING.value: "Accepted, not yet sent to the operator.",
    VendStatus.DISPATCHING.value: "Sent to the operator, awaiting confirmation.",
}

# Said when we answered inside the subscriber's budget while the operator was
# still working. Distinct from a plain UNKNOWN because the caller should expect
# this one to resolve on its own shortly, without any action from them.
_DEADLINE_MESSAGE = (
    "The operator has not confirmed within the time available for this session. "
    "The amount is held against this vend and will be settled or refunded once "
    "the operator responds - do not retry this vend."
)

# A vend whose outcome is still open is reported as 202, not 200. The agent must
# be able to tell "done" from "we do not know yet" from the status code alone.
_PENDING_STATUSES = {
    VendStatus.PENDING.value,
    VendStatus.DISPATCHING.value,
    VendStatus.UNKNOWN.value,
    VendStatus.MANUAL_REVIEW.value,
}


@router.post("", response_model=SubmitVendResponse)
async def submit_vend(
    body: SubmitVendRequest, response: Response, commands: CommandBus = Depends(get_commands)
) -> SubmitVendResponse:
    """Vend airtime.

    Safe to retry with the same ``client_reference``: a replay never vends twice
    and never moves money a second time.
    """
    result = await commands.dispatch(
        SubmitVend(
            agent_id=body.agent_id,
            msisdn=body.msisdn,
            amount_kobo=body.amount_kobo,
            client_reference=body.client_reference,
        )
    )

    # Resolvedness is checked BEFORE replayed-ness, deliberately.
    #
    # A replay of a vend that is still in flight is still an unresolved
    # outcome, and must say so. Answering 200 because the request was a replay
    # would let a caller who treats 2xx-not-202 as terminal tell the customer
    # "done" while the operator has not answered. Under concurrent retries that
    # is the common case, not the rare one: 39 of 40 duplicates in a live run
    # arrived while the first was still dispatching.
    if result.status in _PENDING_STATUSES:
        response.status_code = status.HTTP_202_ACCEPTED
    elif result.replayed:
        response.status_code = status.HTTP_200_OK
    else:
        response.status_code = status.HTTP_201_CREATED

    if result.deadline_exceeded:
        message = _DEADLINE_MESSAGE
    else:
        message = _MESSAGES.get(result.status, result.status)
    return SubmitVendResponse(
        vend_id=result.vend_id,
        status=result.status,
        replayed=result.replayed,
        message=message,
    )


@router.get("", response_model=VendListResponse)
async def list_vends(
    agent_id: AgentId | None = Query(default=None),
    # Typed as the enum, not a string. A caller filtering on a typo or the wrong
    # case previously got 200 with an empty list, which reads as "nothing is
    # unresolved" - a dangerous answer to give an operator who asked the wrong
    # question. Now it is a 422 that names the valid values.
    vend_status: VendStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
    queries: QueryBus = Depends(get_queries),
) -> VendListResponse:
    result = await queries.ask(
        ListVends(
            agent_id=agent_id,
            status=vend_status.value if vend_status else None,
            limit=limit,
            offset=offset,
        )
    )
    return VendListResponse(**result)


@router.get("/{vend_id}", response_model=VendResponse)
async def get_vend(
    vend_id: VendIdPath,
    queries: QueryBus = Depends(get_queries),
) -> VendResponse:
    return VendResponse(**await queries.ask(GetVend(vend_id=vend_id)))


@router.get("/{vend_id}/audit")
async def get_vend_audit(
    vend_id: VendIdPath,
    queries: QueryBus = Depends(get_queries),
) -> dict:
    """Every event and every ledger entry this vend caused.

    This is the answer to "where did my money go?" - reconstructed from storage
    alone, with no need to re-run any logic.
    """
    return await queries.ask(GetVendAudit(vend_id=vend_id))
