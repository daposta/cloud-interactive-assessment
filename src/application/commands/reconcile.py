"""Reconciling vends whose outcome was never established.

The protocol is **query before retry**, and which of the two we do depends on
what the write model proves about how far the vend got:

PENDING
    The DISPATCHING marker was never committed, so the operator was provably
    never called. It is safe - and correct - to simply dispatch it now.

DISPATCHING or UNKNOWN
    We may have reached the operator. Re-sending could double-deliver, and the
    customer's airtime is not ours to spend twice. So we *ask* what happened
    instead, and only act on a definitive answer.

We never blind-retry a vend that might already have been delivered, even though
we pass a stable idempotency key. The key protects us only if the operator
honours it, and an unreliable operator is exactly the one whose idempotency
guarantees should not be taken on faith.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.application.commands.dispatch import VendDispatcher
from src.application.commands.outcomes import ResolutionPolicy, apply_outcome
from src.application.ports.failures import FailureShape
from src.application.ports.operator import OperatorClient, OperatorOutcome
from src.core.bus import Command
from src.domain.events import DomainEvent, EventType
from src.domain.vend import VendStatus
from src.infrastructure.db.session import session_scope
from src.infrastructure.projections.read_models import project_vend
from src.infrastructure.repositories import events as events_repo
from src.infrastructure.repositories import vends as vends_repo

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ReconcileVend(Command):
    vend_id: str


@dataclass(frozen=True, slots=True)
class ReconcileDue(Command):
    """Sweep every vend currently eligible for reconciliation."""

    limit: int | None = None


class ReconcileVendHandler:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        operator: OperatorClient,
        dispatcher: VendDispatcher,
        *,
        policy: ResolutionPolicy,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._operator = operator
        self._dispatcher = dispatcher
        self._policy = policy

    async def handle(self, command: ReconcileVend) -> dict:
        async with session_scope(self._sessionmaker) as session:
            row = await vends_repo.get(session, command.vend_id)
            status = VendStatus(row.status)

            if status.is_terminal:
                return {"vend_id": row.id, "status": row.status, "action": "already_resolved"}

            # THE ESCALATION BACKSTOP.
            #
            # A vend that has spent its whole attempt budget goes to a human,
            # whatever state it is in. Without this, a vend that fails somewhere
            # other than the UNKNOWN path - a dispatch that keeps throwing, a row
            # the operator will never answer about - would be retried by the
            # sweeper forever, never escalating and never reaching anyone. That
            # is the definition of stranded, and it is the one shape of stranding
            # this design could otherwise produce.
            if status is not VendStatus.MANUAL_REVIEW and (
                row.reconcile_attempts >= self._policy.max_attempts
            ):
                logger.warning(
                    "reconciliation budget exhausted; escalating to a human",
                    extra={
                        "vend_event": "escalated",
                        "vend_id": row.id,
                        "from_status": status.value,
                        "attempts": row.reconcile_attempts,
                        "amount_kobo": row.amount_kobo,
                    },
                )
                await self._escalate(session, row)
                return {"vend_id": row.id, "status": row.status, "action": "escalated"}

            # Count the attempt BEFORE doing anything that can fail, and commit
            # it in this transaction. If the work below throws, the budget has
            # still been spent, so repeated failures converge on the backstop
            # above instead of looping.
            #
            # A forced reconciliation of an already-parked vend is a deliberate
            # human act and does not consume budget.
            if status is not VendStatus.MANUAL_REVIEW:
                await vends_repo.record_attempt(session, row)
                await events_repo.append(
                    session,
                    DomainEvent(
                        type=EventType.RECONCILE_ATTEMPTED,
                        aggregate_id=row.id,
                        payload={"attempt": row.reconcile_attempts, "from_status": row.status},
                    ),
                )
                await project_vend(session, row)

            # PENDING proves the operator was never called, so finishing the job
            # is safe. Anything else may already have been delivered, so we ask.
            action = "dispatch" if status is VendStatus.PENDING else "query"
            logger.info(
                "reconciling",
                extra={
                    "vend_event": "reconciling",
                    "vend_id": row.id,
                    "from_status": status.value,
                    "action": action,
                    "why": (
                        "PENDING proves the operator was never called, so it is safe to send"
                        if action == "dispatch"
                        else "may already have been delivered, so we ask instead of re-sending"
                    ),
                    "attempt": row.reconcile_attempts,
                },
            )

        if action == "dispatch":
            # No subscriber is waiting on a recovery dispatch, so no deadline:
            # the operator gets its full timeout to answer.
            resolved = await self._dispatcher.dispatch(command.vend_id, deadline=None)
            return {
                "vend_id": resolved.row.id,
                "status": resolved.row.status,
                "action": "dispatched",
            }

        outcome = await self._query_operator(command.vend_id)

        async with session_scope(self._sessionmaker) as session:
            row = await vends_repo.get(session, command.vend_id)
            row = await apply_outcome(
                session,
                row,
                outcome,
                source="reconcile",
                policy=self._policy,
            )
            return {"vend_id": row.id, "status": row.status, "action": "queried"}

    async def _escalate(self, session, row) -> None:
        """Hand a vend to a human, still holding its money."""
        await vends_repo.transition(
            session,
            row,
            VendStatus.MANUAL_REVIEW,
            last_error=(
                f"exhausted {self._policy.max_attempts} reconciliation attempts "
                f"from {row.status}; awaiting human resolution"
            ),
        )
        await events_repo.append(
            session,
            DomainEvent(
                type=EventType.VEND_PARKED_FOR_REVIEW,
                aggregate_id=row.id,
                payload={
                    "source": "reconcile_backstop",
                    "attempts": row.reconcile_attempts,
                    "suspense_kobo": row.amount_kobo,
                },
            ),
        )
        await project_vend(session, row)

    async def _query_operator(self, vend_id: str) -> OperatorOutcome:
        try:
            outcome = await self._operator.query(vend_id)
            logger.info(
                "operator answered a reconciliation query",
                extra={
                    "vend_event": "operator_queried",
                    "vend_id": vend_id,
                    "outcome": outcome.kind.value,
                    "failure_shape": outcome.code,
                    "operator_reference": outcome.operator_reference,
                },
            )
            return outcome
        except Exception as exc:  # noqa: BLE001 - deliberate catch-all
            logger.exception("operator query raised", extra={"vend_id": vend_id})
            return OperatorOutcome.unknown(
                f"operator query raised {type(exc).__name__}: {exc}",
                code=FailureShape.ADAPTER_EXCEPTION.value,
            )


class ReconcileDueHandler:
    """Finds everything eligible and reconciles it one vend at a time."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        reconcile_one: ReconcileVendHandler,
        *,
        stuck_after_seconds: int,
        batch_size: int,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._reconcile_one = reconcile_one
        self._stuck_after_seconds = stuck_after_seconds
        self._batch_size = batch_size

    async def handle(self, command: ReconcileDue) -> dict:
        limit = command.limit or self._batch_size

        async with session_scope(self._sessionmaker) as session:
            due = await vends_repo.claim_unresolved(
                session, stuck_after_seconds=self._stuck_after_seconds, limit=limit
            )
            vend_ids = [row.id for row in due]

        results: list[dict] = []
        for vend_id in vend_ids:
            try:
                results.append(await self._reconcile_one.handle(ReconcileVend(vend_id=vend_id)))
            except Exception:  # noqa: BLE001
                # One poisoned vend must not stop the sweep for everyone else.
                logger.exception("reconciliation failed", extra={"vend_id": vend_id})
                results.append({"vend_id": vend_id, "action": "error"})

        return {"examined": len(vend_ids), "results": results}
