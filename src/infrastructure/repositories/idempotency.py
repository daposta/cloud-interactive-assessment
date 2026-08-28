"""Idempotency key storage.

An agent retrying a vend after a network blip must not create a second vend.
The key is ``(agent_id, client_reference)``, unique in the database, so two
concurrent replays cannot both win a read-then-write race - one gets an
IntegrityError and re-reads the winner's vend id.
"""

from __future__ import annotations

import hashlib

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import IdempotencyConflict
from src.infrastructure.db.models import IdempotencyKey


def fingerprint(*, agent_id: str, msisdn: str, amount_kobo: int) -> str:
    """Hash of the fields that make a vend request meaningfully distinct."""
    raw = f"{agent_id}|{msisdn}|{amount_kobo}".encode()
    return hashlib.sha256(raw).hexdigest()


async def lookup(
    session: AsyncSession, *, agent_id: str, client_reference: str, request_hash: str
) -> str | None:
    """Return the vend id this key already created, if any.

    Raises IdempotencyConflict when the key was used for a *different* request.
    Silently returning the old vend there would tell the agent their new request
    succeeded when it was never executed.
    """
    stmt = select(IdempotencyKey).where(
        IdempotencyKey.agent_id == agent_id,
        IdempotencyKey.client_reference == client_reference,
    )
    row = (await session.execute(stmt)).scalars().first()
    if row is None:
        return None
    if row.request_hash != request_hash:
        raise IdempotencyConflict(
            "this client_reference was already used for a different vend request",
            client_reference=client_reference,
            existing_vend_id=row.vend_id,
        )
    return row.vend_id


async def claim(
    session: AsyncSession,
    *,
    agent_id: str,
    client_reference: str,
    request_hash: str,
    vend_id: str,
) -> None:
    session.add(
        IdempotencyKey(
            agent_id=agent_id,
            client_reference=client_reference,
            request_hash=request_hash,
            vend_id=vend_id,
        )
    )
    await session.flush()
