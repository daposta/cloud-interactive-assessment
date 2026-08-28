"""Vend write-model persistence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ConcurrentTransition, VendNotFound
from src.core.money import Money
from src.domain.vend import Vend as VendSnapshot
from src.domain.vend import VendStatus, assert_can_transition
from src.infrastructure.db.models import Vend as VendRow
from src.infrastructure.db.models import utcnow


def to_snapshot(row: VendRow) -> VendSnapshot:
    return VendSnapshot(
        id=row.id,
        agent_id=row.agent_id,
        msisdn=row.msisdn,
        amount=Money(row.amount_kobo),
        status=VendStatus(row.status),
        client_reference=row.client_reference,
        operator_reference=row.operator_reference,
        reconcile_attempts=row.reconcile_attempts,
        created_at=row.created_at,
        updated_at=row.updated_at,
        dispatched_at=row.dispatched_at,
        resolved_at=row.resolved_at,
        last_error=row.last_error,
    )


async def create(
    session: AsyncSession,
    *,
    vend_id: str,
    agent_id: str,
    msisdn: str,
    amount: Money,
    client_reference: str,
) -> VendRow:
    row = VendRow(
        id=vend_id,
        agent_id=agent_id,
        msisdn=msisdn,
        amount_kobo=amount.kobo,
        status=VendStatus.PENDING.value,
        client_reference=client_reference,
        reconcile_attempts=0,
    )
    session.add(row)
    await session.flush()
    return row


async def get(session: AsyncSession, vend_id: str) -> VendRow:
    row = await session.get(VendRow, vend_id)
    if row is None:
        raise VendNotFound(f"no vend with id {vend_id}", vend_id=vend_id)
    return row


async def transition(
    session: AsyncSession,
    row: VendRow,
    target: VendStatus,
    *,
    operator_reference: str | None = None,
    last_error: str | None = None,
    failure_shape: str | None = None,
    backoff_seconds: int | None = None,
) -> VendRow:
    """Move a vend to a new state, refusing anything the machine disallows.

    The write is a compare-and-set on the current status: the UPDATE only
    matches while the vend is still in the state we read. If it does not match,
    somebody else resolved this vend between our read and our write, and we
    raise ConcurrentTransition rather than overwrite their outcome.

    That guard matters because three things can now try to resolve one vend at
    once: a detached operator call landing after the subscriber deadline, a
    reconciliation sweep, and an operator callback. Without it, two of them
    could each post a settlement and move the money twice.
    """
    current = VendStatus(row.status)
    assert_can_transition(current, target, vend_id=row.id)

    now = utcnow()
    values: dict[str, object] = {
        "status": target.value,
        "updated_at": now,
        # last_error is cleared on a clean resolution so a stale message does
        # not linger next to a DELIVERED vend.
        "last_error": last_error if target is not VendStatus.DELIVERED else None,
        # A delivered vend carries no outstanding failure. Anything else keeps
        # the shape that last stopped it resolving, so it stays groupable.
        "last_failure_shape": failure_shape if target is not VendStatus.DELIVERED else None,
    }
    if operator_reference is not None:
        values["operator_reference"] = operator_reference
    if target is VendStatus.DISPATCHING:
        values["dispatched_at"] = now
    if target.is_terminal:
        values["resolved_at"] = now
        values["next_attempt_at"] = None
    if backoff_seconds is not None:
        values["next_attempt_at"] = now + timedelta(seconds=backoff_seconds)

    result = await session.execute(
        update(VendRow)
        .where(VendRow.id == row.id, VendRow.status == current.value)
        .values(**values)
    )
    if result.rowcount != 1:
        raise ConcurrentTransition(
            f"vend {row.id} was moved out of {current.value} by another writer",
            vend_id=row.id,
            expected=current.value,
            target=target.value,
        )

    # The row object is stale after a Core UPDATE; reload so callers (and the
    # projection) see what was actually written.
    await session.refresh(row)
    return row


async def record_attempt(session: AsyncSession, row: VendRow) -> None:
    """Count a reconciliation attempt against this vend."""
    await session.execute(
        update(VendRow)
        .where(VendRow.id == row.id)
        .values(reconcile_attempts=VendRow.reconcile_attempts + 1, updated_at=utcnow())
    )
    await session.refresh(row)


async def claim_unresolved(
    session: AsyncSession,
    *,
    stuck_after_seconds: int,
    limit: int,
) -> list[VendRow]:
    """Vends whose money is in suspense and whose outcome is still open.

    Picks up three populations:
      * UNKNOWN            - the operator was ambiguous
      * DISPATCHING stale  - we crashed mid-call; the outcome was never recorded
      * PENDING stale      - we crashed after reserving float, before dispatching

    MANUAL_REVIEW is excluded: it is deliberately out of the automatic loop and
    waits for a human.
    """
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=stuck_after_seconds)

    stmt = (
        select(VendRow)
        .where(
            VendRow.status.in_(
                [
                    VendStatus.UNKNOWN.value,
                    VendStatus.DISPATCHING.value,
                    VendStatus.PENDING.value,
                ]
            ),
            VendRow.updated_at <= cutoff,
            (VendRow.next_attempt_at.is_(None)) | (VendRow.next_attempt_at <= now),
        )
        .order_by(VendRow.updated_at)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def find_by_client_reference(
    session: AsyncSession, agent_id: str, client_reference: str
) -> VendRow | None:
    stmt = select(VendRow).where(
        VendRow.agent_id == agent_id, VendRow.client_reference == client_reference
    )
    return (await session.execute(stmt)).scalars().first()
