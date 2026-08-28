"""Dispatching a vend to the operator, inside the subscriber's budget.

The gateway allows eight seconds for the whole request. The operator has no such
manners. So the dispatch path answers two different parties on two different
clocks, and the gap between them is the interesting part of this file.

    txn: mark DISPATCHING, commit      <- evidence that a call is about to happen
    ---- no transaction held ----
    start the operator call as a task
    wait for it, but only for what is left of the subscriber's deadline
      ├─ it finished in time  -> apply the real outcome, answer definitively
      └─ the deadline expired -> park the vend as UNKNOWN and answer NOW,
                                 leaving the call running detached; when it
                                 lands, it applies its outcome exactly as it
                                 would have done had it been quick
    ---- new transaction ----
    txn: apply the outcome, commit

Three rules produce it:

1. **Never hold a database transaction across a network call.** An operator that
   takes 30 seconds would otherwise hold a write lock for 30 seconds and stall
   every other agent's vend.

2. **Commit the intent before the call, not after.** If the process is killed
   mid-flight, the vend is on disk as DISPATCHING with a timestamp. The
   reconciler finds it and asks the operator what actually happened. Without
   that commit, a crash leaves a vend that looks like it was never sent while
   the customer may already have their airtime.

3. **The deadline bounds how long we WAIT, never how long the operator gets.**
   Cancelling the call at the deadline would throw away the one thing that
   resolves the vend cheaply - its answer - and manufacture an ambiguity we
   would then have to reconcile. So we stop waiting; we do not stop the call.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.application.commands.outcomes import ResolutionPolicy, apply_outcome
from src.application.ports.failures import FailureShape
from src.application.ports.operator import OperatorClient, OperatorOutcome, VendInstruction
from src.core.deadline import Deadline
from src.core.errors import ConcurrentTransition
from src.core.logging import mask_msisdn
from src.core.money import Money
from src.domain.events import DomainEvent, EventType
from src.domain.vend import VendStatus
from src.infrastructure.db.models import Vend as VendRow
from src.infrastructure.db.session import session_scope
from src.infrastructure.projections.read_models import project_vend
from src.infrastructure.repositories import events as events_repo
from src.infrastructure.repositories import vends as vends_repo

logger = logging.getLogger(__name__)

# Extra seconds added to the reconciler's backoff when a vend is parked at the
# deadline, so the sweeper does not query the operator about a call that is
# still in flight. Answering "what happened to X?" while X is still happening
# wastes a query and invites a confusing answer.
_IN_FLIGHT_MARGIN_SECONDS = 5


@dataclass(frozen=True, slots=True)
class DispatchResult:
    row: VendRow
    # True when we answered the subscriber before the operator answered us.
    deadline_exceeded: bool = False


class VendDispatcher:
    """Application service that owns the operator round-trip for one vend."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        operator: OperatorClient,
        *,
        policy: ResolutionPolicy,
        operator_timeout_seconds: float,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._operator = operator
        self._policy = policy
        self._operator_timeout_seconds = operator_timeout_seconds
        # Strong references to detached calls. Without this the event loop may
        # garbage-collect a task that is the only thing still able to resolve a
        # vend cheaply.
        self._inflight: set[asyncio.Task] = set()

    async def dispatch(self, vend_id: str, deadline: Deadline | None = None) -> DispatchResult:
        """Send a vend, waiting at most as long as the deadline allows.

        ``deadline`` is None for background work - reconciliation, recovery -
        where no subscriber is waiting and the only sensible thing is to let the
        operator take as long as it takes.
        """
        instruction = await self._mark_dispatching(vend_id)
        if instruction is None:
            # Already resolved by someone else (a concurrent reconcile, a replay).
            return DispatchResult(row=await self._read(vend_id))

        task = asyncio.create_task(
            self._call_and_apply(instruction), name=f"vend-dispatch:{vend_id}"
        )
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)

        timeout = deadline.remaining() if deadline is not None else None
        done, _ = await asyncio.wait({task}, timeout=timeout)

        if task in done:
            # The operator answered inside the budget. The task has already
            # applied the outcome; read back what it decided.
            return DispatchResult(row=await self._read(vend_id))

        # Out of time. Answer the subscriber now and let the call finish.
        logger.info(
            "subscriber budget spent before the operator replied",
            extra={
                "vend_event": "deadline_exceeded",
                "vend_id": vend_id,
                "budget_s": deadline.budget_seconds if deadline else None,
                "action": "answering now; operator call continues detached",
            },
        )
        return DispatchResult(row=await self._park_at_deadline(vend_id), deadline_exceeded=True)

    async def drain(self, timeout: float) -> int:
        """Let detached calls finish on shutdown. Returns how many were abandoned.

        Abandoned calls are not lost money - the vend is on disk as DISPATCHING
        or UNKNOWN and the reconciler will resolve it on the next boot. Waiting
        here is simply cheaper than reconciling.
        """
        pending = {t for t in self._inflight if not t.done()}
        if not pending:
            return 0

        logger.info("waiting up to %.1fs for %d detached operator call(s)", timeout, len(pending))
        _, still_pending = await asyncio.wait(pending, timeout=timeout)
        for task in still_pending:
            task.cancel()
        if still_pending:
            logger.warning(
                "abandoned %d in-flight operator call(s) at shutdown; "
                "the reconciler will resolve them",
                len(still_pending),
            )
        return len(still_pending)

    # -- internals --------------------------------------------------------
    async def _read(self, vend_id: str) -> VendRow:
        async with session_scope(self._sessionmaker) as session:
            return await vends_repo.get(session, vend_id)

    async def _mark_dispatching(self, vend_id: str) -> VendInstruction | None:
        """Commit the DISPATCHING marker. Returns None if there is nothing to do."""
        async with session_scope(self._sessionmaker) as session:
            row = await vends_repo.get(session, vend_id)
            if VendStatus(row.status) is not VendStatus.PENDING:
                return None

            await vends_repo.transition(session, row, VendStatus.DISPATCHING)
            await events_repo.append(
                session,
                DomainEvent(
                    type=EventType.VEND_DISPATCHING,
                    aggregate_id=row.id,
                    payload={"msisdn": row.msisdn, "amount_kobo": row.amount_kobo},
                ),
            )
            await project_vend(session, row)

            logger.info(
                "calling operator",
                extra={
                    "vend_event": "operator_called",
                    "vend_id": row.id,
                    "msisdn": mask_msisdn(row.msisdn),
                    "amount_kobo": row.amount_kobo,
                    "idempotency_key": row.id,
                },
            )
            return VendInstruction(
                idempotency_key=row.id,
                msisdn=row.msisdn,
                amount=Money(row.amount_kobo),
            )

    async def _call_and_apply(self, instruction: VendInstruction) -> None:
        """Call the operator and record the outcome. Never raises.

        This runs as its own task so that the caller can stop waiting on it
        without stopping it. Whether it finishes in 200ms or 9s, it takes the
        same path and applies the same outcome - the only difference is whether
        anyone is still listening.
        """
        vend_id = instruction.idempotency_key
        started = time.perf_counter()
        try:
            outcome = await self._call_operator(instruction)
            logger.info(
                "operator replied",
                extra={
                    "vend_event": "operator_replied",
                    "vend_id": vend_id,
                    "outcome": outcome.kind.value,
                    "failure_shape": outcome.code,
                    "operator_reference": outcome.operator_reference,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
            async with session_scope(self._sessionmaker) as session:
                row = await vends_repo.get(session, vend_id)
                await apply_outcome(session, row, outcome, source="dispatch", policy=self._policy)
        except asyncio.CancelledError:
            # Shutdown. The vend stays on disk unresolved and the reconciler
            # owns it from here.
            logger.warning("detached operator call for vend %s cancelled at shutdown", vend_id)
            raise
        except Exception:  # noqa: BLE001 - a detached task must never die silently
            logger.exception("failed to apply the operator outcome for vend %s", vend_id)

    async def _call_operator(self, instruction: VendInstruction) -> OperatorOutcome:
        """Call the operator, converting any escaping exception into UNKNOWN.

        Adapters are contractually required not to raise for operator-side
        problems. This is the backstop: if one does anyway, the safe reading is
        that we do not know what happened - never that the vend failed.
        """
        try:
            return await self._operator.deliver(instruction)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - deliberate catch-all
            logger.exception("operator adapter raised for vend %s", instruction.idempotency_key)
            return OperatorOutcome.unknown(
                f"operator adapter raised {type(exc).__name__}: {exc}",
                code=FailureShape.ADAPTER_EXCEPTION.value,
            )

    async def _park_at_deadline(self, vend_id: str) -> VendRow:
        """Hold the money and answer the subscriber, without closing the vend.

        Deliberately does NOT count a reconciliation attempt: no attempt was
        spent and no ambiguity was reported. The operator simply has not replied
        yet, and the vend should get its full quota of attempts if it later
        turns out to need them.
        """
        backoff = math.ceil(self._operator_timeout_seconds) + _IN_FLIGHT_MARGIN_SECONDS

        async with session_scope(self._sessionmaker) as session:
            row = await vends_repo.get(session, vend_id)
            if VendStatus(row.status) is not VendStatus.DISPATCHING:
                # The call landed in the gap between our timeout firing and this
                # transaction opening. Its outcome stands.
                return row

            try:
                await vends_repo.transition(
                    session,
                    row,
                    VendStatus.UNKNOWN,
                    last_error=(
                        "not confirmed within the subscriber budget; "
                        "the operator call is still in progress"
                    ),
                    # Not an operator failure shape: the operator has not failed,
                    # it simply has not answered yet.
                    failure_shape=None,
                    backoff_seconds=backoff,
                )
            except ConcurrentTransition:
                await session.refresh(row)
                return row

            await events_repo.append(
                session,
                DomainEvent(
                    type=EventType.VEND_DEADLINE_EXCEEDED,
                    aggregate_id=row.id,
                    payload={
                        "detail": "subscriber answered before the operator replied",
                        "suspense_kobo": row.amount_kobo,
                        "recheck_after_seconds": backoff,
                    },
                ),
            )
            await project_vend(session, row)
            return row
