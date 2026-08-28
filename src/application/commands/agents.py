"""Agent lifecycle and float top-ups."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.bus import Command
from src.core.errors import AgentNotFound, ValidationError
from src.core.money import Money
from src.domain import ledger as ledger_rules
from src.domain.events import DomainEvent, EventType
from src.infrastructure.db.models import Agent
from src.infrastructure.db.session import session_scope
from src.infrastructure.repositories import events as events_repo
from src.infrastructure.repositories import ledger as ledger_repo


@dataclass(frozen=True, slots=True)
class RegisterAgent(Command):
    agent_id: str
    name: str


@dataclass(frozen=True, slots=True)
class CreditFloat(Command):
    agent_id: str
    amount_kobo: int


async def require_agent(session: AsyncSession, agent_id: str) -> Agent:
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise AgentNotFound(f"no agent with id {agent_id}", agent_id=agent_id)
    return agent


class RegisterAgentHandler:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, command: RegisterAgent) -> dict:
        if not command.agent_id or ":" in command.agent_id:
            raise ValidationError("agent_id must be non-empty and contain no ':'")

        async with session_scope(self._sessionmaker) as session:
            existing = await session.get(Agent, command.agent_id)
            if existing is not None:
                # Registration is idempotent - re-registering is not an error.
                return {"agent_id": existing.id, "name": existing.name, "created": False}

            session.add(Agent(id=command.agent_id, name=command.name))
            await session.flush()
            await events_repo.append(
                session,
                DomainEvent(
                    type=EventType.AGENT_REGISTERED,
                    aggregate_id=command.agent_id,
                    payload={"name": command.name},
                ),
            )
            return {"agent_id": command.agent_id, "name": command.name, "created": True}


class CreditFloatHandler:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, command: CreditFloat) -> dict:
        amount = Money(command.amount_kobo)
        if not amount:
            raise ValidationError("top-up amount must be greater than zero")

        async with session_scope(self._sessionmaker) as session:
            await require_agent(session, command.agent_id)
            transfer_id = await ledger_repo.post(
                session, ledger_rules.topup(command.agent_id, amount)
            )
            await events_repo.append(
                session,
                DomainEvent(
                    type=EventType.FLOAT_CREDITED,
                    aggregate_id=command.agent_id,
                    payload={"amount_kobo": amount.kobo, "transfer_id": transfer_id},
                ),
            )
            balance = await ledger_repo.balance(session, ledger_rules.agent_float(command.agent_id))
            return {
                "agent_id": command.agent_id,
                "transfer_id": transfer_id,
                "balance_kobo": balance,
            }
