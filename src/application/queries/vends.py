"""Vend queries. These read the projection, never the write model."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.bus import Query
from src.core.errors import VendNotFound
from src.infrastructure.db.models import VendReadModel
from src.infrastructure.db.session import session_scope
from src.infrastructure.repositories import events as events_repo
from src.infrastructure.repositories import ledger as ledger_repo


@dataclass(frozen=True, slots=True)
class GetVend(Query):
    vend_id: str


@dataclass(frozen=True, slots=True)
class ListVends(Query):
    agent_id: str | None = None
    status: str | None = None
    limit: int = 50
    offset: int = 0


@dataclass(frozen=True, slots=True)
class GetVendAudit(Query):
    """Full history of a vend: every event and every ledger entry it caused."""

    vend_id: str


def _to_dict(rm: VendReadModel) -> dict:
    return {
        "vend_id": rm.vend_id,
        "agent_id": rm.agent_id,
        "msisdn": rm.msisdn,
        "amount_kobo": rm.amount_kobo,
        "status": rm.status,
        "client_reference": rm.client_reference,
        "operator_reference": rm.operator_reference,
        "reconcile_attempts": rm.reconcile_attempts,
        "money_in_suspense_kobo": rm.money_in_suspense,
        "last_error": rm.last_error,
        "last_failure_shape": rm.last_failure_shape,
        "created_at": rm.created_at,
        "updated_at": rm.updated_at,
        "resolved_at": rm.resolved_at,
    }


class GetVendHandler:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, query: GetVend) -> dict:
        async with session_scope(self._sessionmaker) as session:
            rm = await session.get(VendReadModel, query.vend_id)
            if rm is None:
                raise VendNotFound(f"no vend with id {query.vend_id}", vend_id=query.vend_id)
            return _to_dict(rm)


class ListVendsHandler:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, query: ListVends) -> dict:
        limit = max(1, min(query.limit, 200))
        stmt = select(VendReadModel)
        if query.agent_id:
            stmt = stmt.where(VendReadModel.agent_id == query.agent_id)
        if query.status:
            stmt = stmt.where(VendReadModel.status == query.status.upper())
        stmt = stmt.order_by(VendReadModel.created_at.desc()).limit(limit).offset(query.offset)

        async with session_scope(self._sessionmaker) as session:
            rows = (await session.execute(stmt)).scalars().all()
            return {"count": len(rows), "vends": [_to_dict(r) for r in rows]}


class GetVendAuditHandler:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, query: GetVendAudit) -> dict:
        async with session_scope(self._sessionmaker) as session:
            rm = await session.get(VendReadModel, query.vend_id)
            if rm is None:
                raise VendNotFound(f"no vend with id {query.vend_id}", vend_id=query.vend_id)

            events = await events_repo.for_aggregate(session, query.vend_id)
            entries = await ledger_repo.entries_for_vend(session, query.vend_id)

            return {
                "vend": _to_dict(rm),
                "events": events,
                "ledger_entries": [
                    {
                        "entry_id": e.id,
                        "transfer_id": e.transfer_id,
                        "account": e.account,
                        "side": e.side,
                        "amount_kobo": e.amount_kobo,
                        "reason": e.reason,
                        "created_at": e.created_at,
                    }
                    for e in entries
                ],
            }
