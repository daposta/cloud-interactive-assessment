"""Operational endpoints: reconciliation, the books, and manual resolution.

These are what make the service accountable rather than merely functional. In a
real deployment they sit behind an internal-only route or an admin scope.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from src.api.deps import get_commands, get_queries
from src.api.schemas import MAX_PAGE_SIZE, ResolveVendRequest, VendIdPath
from src.api.security import require_ops_key
from src.application.commands.manual import ResolveVendManually
from src.application.commands.reconcile import ReconcileDue, ReconcileVend
from src.application.queries.accounts import (
    GetDriftReport,
    GetReviewQueue,
    GetStrandedCheck,
    GetSuspenseReport,
    GetTrialBalance,
)
from src.core.bus import CommandBus, QueryBus

# The guard is declared on the router, not on each route, so a new
# endpoint is protected by default rather than by the author remembering.
router = APIRouter(
    prefix="/ops",
    tags=["ops"],
    dependencies=[Depends(require_ops_key)],
    responses={401: {"description": "Missing or invalid X-API-Key"}},
)


@router.post("/reconcile")
async def reconcile_now(
    # Bounded. Unbounded, a negative value reached SQLite as `LIMIT -1`, which
    # means NO limit - so `?limit=-5` swept the entire backlog in one request,
    # and `?limit=0` was falsy and silently became the configured batch size.
    limit: int | None = Query(default=None, ge=1, le=MAX_PAGE_SIZE),
    commands: CommandBus = Depends(get_commands),
) -> dict:
    """Run a reconciliation sweep immediately, without waiting for the worker."""
    return await commands.dispatch(ReconcileDue(limit=limit))


@router.post("/vends/{vend_id}/reconcile")
async def reconcile_one(
    vend_id: VendIdPath,
    commands: CommandBus = Depends(get_commands),
) -> dict:
    """Force reconciliation of a single vend, ignoring its backoff."""
    return await commands.dispatch(ReconcileVend(vend_id=vend_id))


@router.post("/vends/{vend_id}/resolve")
async def resolve_manually(
    body: ResolveVendRequest,
    vend_id: VendIdPath,
    commands: CommandBus = Depends(get_commands),
) -> dict:
    """Settle or refund a vend that reconciliation could not resolve."""
    return await commands.dispatch(
        ResolveVendManually(
            vend_id=vend_id,
            resolution=body.resolution,
            actor=body.actor,
            note=body.note,
        )
    )


@router.get("/trial-balance")
async def trial_balance(queries: QueryBus = Depends(get_queries)) -> dict:
    """Every account and the debits-equal-credits proof.

    ``balanced: false`` means the books are broken. Nothing else in this service
    is trustworthy until that is explained.
    """
    return await queries.ask(GetTrialBalance())


@router.get("/suspense")
async def suspense_report(queries: QueryBus = Depends(get_queries)) -> dict:
    """Money currently in limbo: how much, whose, and for how long.

    This is the number to alert on. It should trend to zero; a suspense balance
    that only grows means reconciliation is not keeping up with the operator.
    """
    return await queries.ask(GetSuspenseReport())


@router.get("/review-queue")
async def review_queue(
    limit: int = Query(default=100, ge=1, le=MAX_PAGE_SIZE),
    queries: QueryBus = Depends(get_queries),
) -> dict:
    """Vends waiting on a human, with what is needed to resolve each one.

    This is the far end of the resolution path: everything automatic
    reconciliation could not settle arrives here, still holding its money, with
    the operator reference to look up and the failure shape that defeated the
    automatic attempt.
    """
    return await queries.ask(GetReviewQueue(limit=limit))


@router.get("/stranded")
async def stranded_check(queries: QueryBus = Depends(get_queries)) -> dict:
    """Prove that every unresolved vend has a route out of its state.

    ``every_vend_has_a_path_forward`` must always be true. If it is ever false,
    a vend is sitting in a state that neither the reconciler claims nor a human
    is shown - money with nobody responsible for it.
    """
    return await queries.ask(GetStrandedCheck())


@router.get("/drift")
async def drift_report(queries: QueryBus = Depends(get_queries)) -> dict:
    """Check the cached balances against a full replay of the ledger entries."""
    return await queries.ask(GetDriftReport())
