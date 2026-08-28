"""USSD session persistence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.ussd import SessionState, Step
from src.infrastructure.db.models import UssdSession, utcnow


def to_state(row: UssdSession) -> SessionState:
    return SessionState(step=Step(row.step), recipient=row.recipient, amount_kobo=row.amount_kobo)


async def get(session: AsyncSession, session_id: str) -> UssdSession | None:
    return await session.get(UssdSession, session_id)


async def start(
    session: AsyncSession,
    *,
    session_id: str,
    msisdn: str,
    service_code: str,
    ttl_seconds: int,
) -> UssdSession:
    row = UssdSession(
        session_id=session_id,
        msisdn=msisdn,
        service_code=service_code,
        step=Step.MAIN_MENU.value,
        last_text="",
        last_reply="",
        expires_at=utcnow() + timedelta(seconds=ttl_seconds),
    )
    session.add(row)
    await session.flush()
    return row


async def save(
    session: AsyncSession,
    row: UssdSession,
    *,
    state: SessionState,
    text: str,
    reply: str,
    ttl_seconds: int,
    vend_id: str | None = None,
) -> UssdSession:
    row.step = state.step.value
    row.recipient = state.recipient
    row.amount_kobo = state.amount_kobo
    row.last_text = text
    row.last_reply = reply
    row.updated_at = utcnow()
    # Every callback pushes the deadline out: the subscriber is still there.
    row.expires_at = utcnow() + timedelta(seconds=ttl_seconds)
    if vend_id is not None:
        row.vend_id = vend_id
    await session.flush()
    return row


def is_expired(row: UssdSession, *, now: datetime | None = None) -> bool:
    moment = now or datetime.now(UTC)
    expires = row.expires_at
    # SQLite hands back naive datetimes; they are stored as UTC.
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return expires <= moment


async def purge_expired(session: AsyncSession, *, limit: int = 500) -> int:
    """Remove sessions the subscriber walked away from.

    Nothing depends on these rows once they expire - a vend they created lives
    in the ledger, not here - so they are deleted rather than archived.
    """
    now = datetime.now(UTC)
    stale = (
        (
            await session.execute(
                select(UssdSession.session_id).where(UssdSession.expires_at <= now).limit(limit)
            )
        )
        .scalars()
        .all()
    )
    if stale:
        await session.execute(delete(UssdSession).where(UssdSession.session_id.in_(list(stale))))
    return len(stale)
