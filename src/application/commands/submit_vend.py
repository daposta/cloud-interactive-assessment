"""Accepting a vend request.

The money is committed before the operator is ever contacted. An agent's float
is debited into suspense the moment we accept, which means:

* the same naira cannot be spent by two concurrent requests, and
* if anything goes wrong from here on, the money is already on the books in a
  place we can account for.

The alternative - call the operator first, debit on success - loses money every
time a response goes missing after the airtime landed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.application.commands.agents import require_agent
from src.application.commands.dispatch import VendDispatcher
from src.core.bus import Command
from src.core.deadline import Deadline
from src.core.errors import InsufficientFloat, ValidationError
from src.core.ids import new_id
from src.core.logging import bound, mask_msisdn
from src.core.money import Money
from src.domain import ledger as ledger_rules
from src.domain.events import DomainEvent, EventType
from src.domain.msisdn import normalise_msisdn
from src.infrastructure.db.session import session_scope
from src.infrastructure.projections.read_models import project_vend
from src.infrastructure.repositories import events as events_repo
from src.infrastructure.repositories import idempotency as idem_repo
from src.infrastructure.repositories import ledger as ledger_repo
from src.infrastructure.repositories import vends as vends_repo

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SubmitVend(Command):
    agent_id: str
    msisdn: str
    amount_kobo: int
    client_reference: str


@dataclass(frozen=True, slots=True)
class SubmitVendResult:
    vend_id: str
    status: str
    replayed: bool
    # True when we answered inside the subscriber's budget while the operator
    # call was still running. The vend is held, not failed.
    deadline_exceeded: bool = False


class SubmitVendHandler:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        dispatcher: VendDispatcher,
        *,
        min_vend_kobo: int,
        max_vend_kobo: int,
        subscriber_deadline_seconds: float,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._dispatcher = dispatcher
        self._min_vend_kobo = min_vend_kobo
        self._max_vend_kobo = max_vend_kobo
        self._subscriber_deadline_seconds = subscriber_deadline_seconds

    async def handle(self, command: SubmitVend) -> SubmitVendResult:
        # Started here, not at the operator call, so validation and the ledger
        # write are spent from our budget rather than the subscriber's.
        deadline = Deadline.start(self._subscriber_deadline_seconds)

        msisdn = normalise_msisdn(command.msisdn)
        amount = self._validate_amount(command.amount_kobo)
        client_reference = self._validate_reference(command.client_reference)

        request_hash = idem_repo.fingerprint(
            agent_id=command.agent_id, msisdn=msisdn, amount_kobo=amount.kobo
        )

        # Bound for the rest of the request. Everything below - including the
        # detached operator call, which inherits this context when its task is
        # created - carries these fields.
        with bound(
            agent_id=command.agent_id,
            client_reference=client_reference,
            msisdn=mask_msisdn(msisdn),
        ):
            try:
                reserved = await self._reserve(
                    command.agent_id, msisdn, amount, client_reference, request_hash
                )
            except InsufficientFloat as exc:
                # Re-raise with the actual numbers. "Insufficient" on its own
                # sends an agent to go and look; "you have 0.00 and this needs
                # 500.00" tells them to top up, which is the whole content of
                # the answer.
                raise await self._explain_shortfall(command.agent_id, amount) from exc

            if reserved.replayed:
                # The original request already exists. Do not call the operator
                # again and do not touch the books - just report where it got to.
                logger.info(
                    "replayed an existing vend",
                    extra={
                        "vend_event": "replayed",
                        "vend_id": reserved.vend_id,
                        "status": reserved.status,
                        "outcome": "no second delivery, no second debit",
                    },
                )
                return reserved

            with bound(vend_id=reserved.vend_id):
                result = await self._dispatcher.dispatch(reserved.vend_id, deadline=deadline)
                logger.info(
                    "vend request answered",
                    extra={
                        "vend_event": "answered",
                        "status": result.row.status,
                        "deadline_exceeded": result.deadline_exceeded,
                        "budget_spent_s": round(deadline.spent(), 3),
                    },
                )
                return SubmitVendResult(
                    vend_id=result.row.id,
                    status=result.row.status,
                    replayed=False,
                    deadline_exceeded=result.deadline_exceeded,
                )

    # -- validation ------------------------------------------------------
    def _validate_amount(self, amount_kobo: int) -> Money:
        amount = Money(amount_kobo)
        if amount.kobo < self._min_vend_kobo:
            raise ValidationError(
                f"vend amount below the minimum of {Money(self._min_vend_kobo)}",
                min_kobo=self._min_vend_kobo,
            )
        if amount.kobo > self._max_vend_kobo:
            raise ValidationError(
                f"vend amount above the maximum of {Money(self._max_vend_kobo)}",
                max_kobo=self._max_vend_kobo,
            )
        return amount

    @staticmethod
    def _validate_reference(client_reference: str) -> str:
        ref = (client_reference or "").strip()
        if not ref:
            raise ValidationError("client_reference is required - it is what makes a retry safe")
        if len(ref) > 128:
            raise ValidationError("client_reference may not exceed 128 characters")
        return ref

    # -- the committed reservation ---------------------------------------
    async def _reserve(
        self,
        agent_id: str,
        msisdn: str,
        amount: Money,
        client_reference: str,
        request_hash: str,
    ) -> SubmitVendResult:
        """Create the vend and move its money into suspense, atomically."""
        async with session_scope(self._sessionmaker) as session:
            await require_agent(session, agent_id)

            existing_id = await idem_repo.lookup(
                session,
                agent_id=agent_id,
                client_reference=client_reference,
                request_hash=request_hash,
            )
            if existing_id is not None:
                row = await vends_repo.get(session, existing_id)
                return SubmitVendResult(vend_id=row.id, status=row.status, replayed=True)

            vend_id = new_id("vend")
            try:
                row = await vends_repo.create(
                    session,
                    vend_id=vend_id,
                    agent_id=agent_id,
                    msisdn=msisdn,
                    amount=amount,
                    client_reference=client_reference,
                )
                await idem_repo.claim(
                    session,
                    agent_id=agent_id,
                    client_reference=client_reference,
                    request_hash=request_hash,
                    vend_id=vend_id,
                )
            except IntegrityError:
                # Two identical requests raced and the other one won the unique
                # constraint. Fall through to whatever it created.
                await session.rollback()
                logger.info(
                    "lost the race for this client_reference; deferring to the winner",
                    extra={
                        "vend_event": "duplicate_suppressed",
                        "outcome": "exactly one vend exists for this key",
                    },
                )
                return await self._read_back_race_winner(agent_id, client_reference)

            # Debit float into suspense. Raises InsufficientFloat (via the
            # database CHECK) if the agent cannot cover it, which aborts this
            # whole transaction - no vend row, no idempotency key, no money moved.
            await ledger_repo.post(
                session, ledger_rules.reserve_for_vend(agent_id, amount, vend_id)
            )
            await events_repo.append(
                session,
                DomainEvent(
                    type=EventType.VEND_SUBMITTED,
                    aggregate_id=vend_id,
                    payload={
                        "agent_id": agent_id,
                        "msisdn": msisdn,
                        "amount_kobo": amount.kobo,
                        "client_reference": client_reference,
                    },
                ),
            )
            await project_vend(session, row)
            logger.info(
                "vend accepted and float reserved",
                extra={
                    "vend_event": "accepted",
                    "vend_id": vend_id,
                    "amount_kobo": amount.kobo,
                    "held_in": "suspense:in_flight",
                },
            )
            return SubmitVendResult(vend_id=vend_id, status=row.status, replayed=False)

    async def _explain_shortfall(self, agent_id: str, amount: Money) -> InsufficientFloat:
        """Build the error the caller actually needs, reading a fresh balance.

        The reservation's transaction has been rolled back by the time we get
        here, so the balance is read separately. A slightly stale number in an
        error message is fine; a message with no number in it is not.
        """
        async with session_scope(self._sessionmaker) as session:
            available_kobo = await ledger_repo.balance(
                session, ledger_rules.agent_float(agent_id)
            )

        available = Money(max(available_kobo, 0))
        shortfall = Money(max(amount.kobo - available.kobo, 0))
        logger.info(
            "vend refused: not enough float",
            extra={
                "agent_id": agent_id,
                "available_kobo": available.kobo,
                "required_kobo": amount.kobo,
                "shortfall_kobo": shortfall.kobo,
            },
        )
        return InsufficientFloat(
            f"agent {agent_id} has {available} available; this vend needs {amount}",
            agent_id=agent_id,
            available_kobo=available.kobo,
            available=available.naira,
            required_kobo=amount.kobo,
            required=amount.naira,
            shortfall_kobo=shortfall.kobo,
            shortfall=shortfall.naira,
            remedy=f"POST /agents/{agent_id}/topup",
        )

    async def _read_back_race_winner(
        self, agent_id: str, client_reference: str
    ) -> SubmitVendResult:
        async with session_scope(self._sessionmaker) as session:
            row = await vends_repo.find_by_client_reference(session, agent_id, client_reference)
            if row is None:  # pragma: no cover - would mean the constraint lied
                raise ValidationError(
                    "concurrent submit could not be resolved; retry the request",
                    client_reference=client_reference,
                )
            return SubmitVendResult(vend_id=row.id, status=row.status, replayed=True)
