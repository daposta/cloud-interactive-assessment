"""Read-model projections.

The query side is served entirely from here. Projections are applied inside the
same transaction as the command that produced the event, so a caller who gets
201 from a write can immediately read its own vend back - no eventual-consistency
surprises for the agent standing in front of a customer.

Keeping projection behind an explicit ``project`` call still preserves the CQRS
seam: moving to an async projector later means changing where this is called
from, not changing the read API or the queries.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.vend import VendStatus
from src.infrastructure.db.models import Vend as VendRow
from src.infrastructure.db.models import VendReadModel


async def project_vend(session: AsyncSession, row: VendRow) -> None:
    """Upsert the read model from the current write-model state."""
    status = VendStatus(row.status)
    rm = await session.get(VendReadModel, row.id)
    money_in_suspense = row.amount_kobo if status.holds_suspense else 0

    if rm is None:
        session.add(
            VendReadModel(
                vend_id=row.id,
                agent_id=row.agent_id,
                msisdn=row.msisdn,
                amount_kobo=row.amount_kobo,
                status=row.status,
                client_reference=row.client_reference,
                operator_reference=row.operator_reference,
                reconcile_attempts=row.reconcile_attempts,
                money_in_suspense=money_in_suspense,
                last_error=row.last_error,
                last_failure_shape=row.last_failure_shape,
                created_at=row.created_at,
                updated_at=row.updated_at,
                resolved_at=row.resolved_at,
            )
        )
    else:
        rm.status = row.status
        rm.operator_reference = row.operator_reference
        rm.reconcile_attempts = row.reconcile_attempts
        rm.money_in_suspense = money_in_suspense
        rm.last_error = row.last_error
        rm.last_failure_shape = row.last_failure_shape
        rm.updated_at = row.updated_at
        rm.resolved_at = row.resolved_at

    await session.flush()


async def rebuild_all(session: AsyncSession) -> int:
    """Rebuild every vend projection from the write model.

    A read model must be disposable. If this cannot be run safely at any time,
    the projection has hidden state it should not have.
    """
    await session.execute(text("DELETE FROM vend_read_model"))
    rows = (await session.execute(text("SELECT id FROM vends"))).scalars().all()
    count = 0
    for vend_id in rows:
        row = await session.get(VendRow, vend_id)
        if row is not None:
            await project_vend(session, row)
            count += 1
    return count
