"""Append-only domain event log."""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.ids import new_id
from src.domain.events import DomainEvent
from src.infrastructure.db.models import DomainEventRow


async def append(session: AsyncSession, event: DomainEvent) -> DomainEventRow:
    row = DomainEventRow(
        id=new_id("event"),
        type=event.type.value,
        aggregate_id=event.aggregate_id,
        payload_json=json.dumps(event.payload, default=str, sort_keys=True),
    )
    session.add(row)
    await session.flush()
    return row


async def for_aggregate(session: AsyncSession, aggregate_id: str) -> list[dict]:
    rows = (
        (
            await session.execute(
                select(DomainEventRow)
                .where(DomainEventRow.aggregate_id == aggregate_id)
                .order_by(DomainEventRow.seq)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "seq": r.seq,
            "type": r.type,
            "payload": json.loads(r.payload_json),
            "created_at": r.created_at,
        }
        for r in rows
    ]
