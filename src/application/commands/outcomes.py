"""Turning an operator answer into a state change and a money movement.

Every path that learns something about a vend - the initial dispatch, a
reconciliation sweep, a manual resolution - funnels through ``apply_outcome``.
One place decides what an outcome means for the books, so the dispatch path and
the reconcile path cannot drift apart.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from src.application.ports.failures import FailureShape
from src.application.ports.operator import OperatorOutcome
from src.core.errors import ConcurrentTransition
from src.core.money import Money
from src.domain import ledger as ledger_rules
from src.domain.events import DomainEvent, EventType
from src.domain.vend import VendStatus
from src.infrastructure.db.models import Vend as VendRow
from src.infrastructure.projections.read_models import project_vend
from src.infrastructure.repositories import events as events_repo
from src.infrastructure.repositories import ledger as ledger_repo
from src.infrastructure.repositories import vends as vends_repo

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ResolutionPolicy:
    """How hard, and how often, we chase an unresolved vend before parking it."""

    max_attempts: int
    backoff_base_seconds: int = 5
    backoff_cap_seconds: int = 300

    def backoff_for(self, attempts: int) -> int:
        """Exponential: base, 2x base, 4x base ... capped."""
        return min(
            self.backoff_base_seconds * (2 ** max(attempts - 1, 0)),
            self.backoff_cap_seconds,
        )

    @classmethod
    def from_settings(cls, settings) -> ResolutionPolicy:
        return cls(
            max_attempts=settings.reconcile_max_attempts,
            backoff_base_seconds=settings.reconcile_backoff_base_seconds,
            backoff_cap_seconds=settings.reconcile_backoff_cap_seconds,
        )


async def apply_outcome(
    session: AsyncSession,
    row: VendRow,
    outcome: OperatorOutcome,
    *,
    source: str,
    policy: ResolutionPolicy,
) -> VendRow:
    """Record what the operator told us. Idempotent against terminal vends."""
    current = VendStatus(row.status)

    # A vend that is already settled or refunded is never revisited. Late
    # answers, duplicate callbacks and overlapping reconcile runs all land here
    # and are safely ignored - the books have already moved exactly once.
    if current.is_terminal:
        logger.info(
            "ignoring a late outcome for an already-resolved vend",
            extra={
                "vend_event": "late_outcome_ignored",
                "vend_id": row.id,
                "late_outcome": outcome.kind.value,
                "already": current.value,
                "money_moved": False,
            },
        )
        return row

    amount = Money(row.amount_kobo)

    try:
        if outcome.is_delivered:
            return await _settle(session, row, outcome, amount, source=source)

        if outcome.is_failed:
            return await _refund(session, row, outcome, amount, source=source)

        return await _park_unknown(session, row, outcome, source=source, policy=policy)
    except ConcurrentTransition:
        # We lost the race to another writer - a detached operator call landing
        # at the same moment as a sweep, most often. Their outcome stands; the
        # guard fired before any ledger entry was posted, so nothing of ours is
        # half-applied. Re-read and report what actually happened.
        logger.info(
            "lost a concurrent resolution race; deferring to the other writer",
            extra={"vend_id": row.id, "money_moved": False},
        )
        await session.refresh(row)
        return row


async def _settle(
    session: AsyncSession,
    row: VendRow,
    outcome: OperatorOutcome,
    amount: Money,
    *,
    source: str,
) -> VendRow:
    """The airtime landed. Suspense discharges to what we owe the operator."""
    discrepancy: str | None = None
    if outcome.delivered_amount is not None and outcome.delivered_amount != amount:
        # The operator says it delivered a different value than we reserved.
        # We still settle what we committed - the entries must match the money
        # that actually moved through our books - but this is flagged loudly.
        # Correcting it is a deliberate reversing transfer by a human, never a
        # silent adjustment here.
        discrepancy = (
            f"operator reported delivering {outcome.delivered_amount} against a reserved {amount}"
        )
        logger.warning(
            "operator delivered a different amount than we reserved",
            extra={
                "vend_id": row.id,
                "reserved_kobo": amount.kobo,
                "operator_reported_kobo": outcome.delivered_amount.kobo,
                "action": "settling the reserved amount; correction requires a reversing transfer",
            },
        )

    await vends_repo.transition(
        session,
        row,
        VendStatus.DELIVERED,
        operator_reference=outcome.operator_reference,
    )
    if discrepancy:
        row.last_error = discrepancy

    await ledger_repo.post(session, ledger_rules.settle_delivered(amount, row.id))
    logger.info(
        "vend settled",
        extra={
            "vend_event": "settled",
            "vend_id": row.id,
            "amount_kobo": amount.kobo,
            "money": "suspense:in_flight -> operator_payable",
            "operator_reference": outcome.operator_reference,
            "source": source,
        },
    )
    await events_repo.append(
        session,
        DomainEvent(
            type=EventType.VEND_DELIVERED,
            aggregate_id=row.id,
            payload={
                "source": source,
                "operator_reference": outcome.operator_reference,
                "amount_kobo": amount.kobo,
                "discrepancy": discrepancy,
            },
        ),
    )
    await project_vend(session, row)
    return row


async def _refund(
    session: AsyncSession,
    row: VendRow,
    outcome: OperatorOutcome,
    amount: Money,
    *,
    source: str,
) -> VendRow:
    """Confirmed non-delivery. The agent's float is made whole immediately."""
    detail = outcome.detail or outcome.code or "operator reported failure"
    shape = FailureShape.parse(outcome.code)
    await vends_repo.transition(
        session,
        row,
        VendStatus.FAILED,
        operator_reference=outcome.operator_reference,
        last_error=detail,
        failure_shape=shape.value if shape else None,
    )
    await ledger_repo.post(session, ledger_rules.refund_failed(row.agent_id, amount, row.id))
    logger.info(
        "vend refunded in full",
        extra={
            "vend_event": "refunded",
            "vend_id": row.id,
            "amount_kobo": amount.kobo,
            "money": f"suspense:in_flight -> agent_float:{row.agent_id}",
            "failure_shape": outcome.code,
            "reason": detail,
            "source": source,
        },
    )
    await events_repo.append(
        session,
        DomainEvent(
            type=EventType.VEND_FAILED,
            aggregate_id=row.id,
            payload={
                "source": source,
                "code": outcome.code,
                "detail": detail,
                "amount_kobo": amount.kobo,
                "refunded": True,
            },
        ),
    )
    await project_vend(session, row)
    return row


async def _park_unknown(
    session: AsyncSession,
    row: VendRow,
    outcome: OperatorOutcome,
    *,
    source: str,
    policy: ResolutionPolicy,
) -> VendRow:
    """We do not know what happened. No money moves. Nothing is guessed.

    The agent's naira stay in suspense, where they are counted, reported and
    reconcilable. Once attempts are exhausted the vend is handed to a human
    still holding its money - never written off in either direction.
    """
    detail = outcome.detail or "operator outcome could not be established"
    shape = FailureShape.parse(outcome.code)
    shape_value = shape.value if shape else None
    exhausted = row.reconcile_attempts >= policy.max_attempts

    if exhausted:
        await vends_repo.transition(
            session,
            row,
            VendStatus.MANUAL_REVIEW,
            last_error=detail,
            failure_shape=shape_value,
        )
        logger.warning(
            "vend parked for human resolution; money still held",
            extra={
                "vend_event": "parked_for_review",
                "vend_id": row.id,
                "amount_kobo": row.amount_kobo,
                "held_in": "suspense:in_flight",
                "attempts": row.reconcile_attempts,
                "failure_shape": shape_value,
                "reason": detail,
                "next_step": f"GET /ops/review-queue then POST /ops/vends/{row.id}/resolve",
            },
        )
        await events_repo.append(
            session,
            DomainEvent(
                type=EventType.VEND_PARKED_FOR_REVIEW,
                aggregate_id=row.id,
                payload={
                    "source": source,
                    "attempts": row.reconcile_attempts,
                    "detail": detail,
                    "failure_shape": shape_value,
                    "suspense_kobo": row.amount_kobo,
                },
            ),
        )
    else:
        backoff = policy.backoff_for(row.reconcile_attempts)
        await vends_repo.transition(
            session,
            row,
            VendStatus.UNKNOWN,
            last_error=detail,
            failure_shape=shape_value,
            backoff_seconds=backoff,
        )
        logger.warning(
            "outcome not established; money held, nothing refunded or settled",
            extra={
                "vend_event": "held_unknown",
                "vend_id": row.id,
                "amount_kobo": row.amount_kobo,
                "held_in": "suspense:in_flight",
                "failure_shape": shape_value,
                "reason": detail,
                "attempt": row.reconcile_attempts,
                "of_max": policy.max_attempts,
                "recheck_in_s": backoff,
            },
        )
        await events_repo.append(
            session,
            DomainEvent(
                type=EventType.VEND_OUTCOME_UNKNOWN,
                aggregate_id=row.id,
                payload={
                    "source": source,
                    "detail": detail,
                    "failure_shape": shape_value,
                    "attempts": row.reconcile_attempts,
                    "suspense_kobo": row.amount_kobo,
                },
            ),
        )

    await project_vend(session, row)
    return row
