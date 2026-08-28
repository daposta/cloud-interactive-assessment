"""The vend aggregate and its state machine.

    PENDING ──dispatch──> DISPATCHING ──┬──> DELIVERED   (terminal, settled)
       │                                ├──> FAILED      (terminal, refunded)
       └──abandon──> FAILED             └──> UNKNOWN
                                              │
                          ┌───────────────────┼───────────────────┐
                          v                   v                   v
                      DELIVERED            FAILED          MANUAL_REVIEW
                                                                  │
                                                    ┌─────────────┴────────────┐
                                                    v                          v
                                                DELIVERED                   FAILED

The states that matter:

UNKNOWN
    The operator did not tell us what happened - a timeout, a connection reset
    mid-flight, a 5xx, a malformed body. The airtime may or may not have landed
    on the customer's phone. We do not guess. The agent's money stays in
    suspense and the reconciler owns the vend until the truth is established.

MANUAL_REVIEW
    Reconciliation ran out of attempts. This is not a write-off: the money is
    still sitting in suspense, the vend is still on the books, and it is now
    surfaced for a human. A vending service that silently resolves these in
    either direction is either stealing from agents or from itself.

DISPATCHING
    Set and committed *before* the operator call, so that a process that dies
    mid-call leaves evidence. On restart the reconciler finds it stuck and
    resolves it. Without this state a crash is indistinguishable from a vend
    that was never sent.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from src.core.errors import InvalidStateTransition
from src.core.money import Money


class VendStatus(str, Enum):
    PENDING = "PENDING"
    DISPATCHING = "DISPATCHING"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    MANUAL_REVIEW = "MANUAL_REVIEW"

    @property
    def is_terminal(self) -> bool:
        """Terminal states never change again and never move money again."""
        return self in _TERMINAL

    @property
    def is_unresolved(self) -> bool:
        """The vend still holds money in suspense and needs an outcome."""
        return self in _UNRESOLVED

    @property
    def holds_suspense(self) -> bool:
        """True while this vend's money sits in the suspense account."""
        return self in _HOLDS_SUSPENSE


_TERMINAL = frozenset({VendStatus.DELIVERED, VendStatus.FAILED})
_UNRESOLVED = frozenset({VendStatus.UNKNOWN, VendStatus.MANUAL_REVIEW})
_HOLDS_SUSPENSE = frozenset(
    {VendStatus.PENDING, VendStatus.DISPATCHING, VendStatus.UNKNOWN, VendStatus.MANUAL_REVIEW}
)

# Explicit adjacency. Anything not listed here is rejected, loudly.
# MANUAL_REVIEW is reachable from every non-terminal state, deliberately. It is
# the escalation route, and a state that cannot reach it is a state a vend can be
# stranded in: one where the automatic path keeps failing and no human is ever
# shown the money. Every unresolved state therefore has a door to a person.
_ALLOWED: dict[VendStatus, frozenset[VendStatus]] = {
    VendStatus.PENDING: frozenset(
        {VendStatus.DISPATCHING, VendStatus.FAILED, VendStatus.MANUAL_REVIEW}
    ),
    VendStatus.DISPATCHING: frozenset(
        {
            VendStatus.DELIVERED,
            VendStatus.FAILED,
            VendStatus.UNKNOWN,
            VendStatus.MANUAL_REVIEW,
        }
    ),
    # UNKNOWN -> UNKNOWN is allowed: a reconciliation attempt that came back
    # ambiguous again is a real event worth recording, not an error.
    VendStatus.UNKNOWN: frozenset(
        {VendStatus.DELIVERED, VendStatus.FAILED, VendStatus.UNKNOWN, VendStatus.MANUAL_REVIEW}
    ),
    # A parked vend can still be resolved - by a human, or by a late operator
    # answer that finally arrives.
    VendStatus.MANUAL_REVIEW: frozenset(
        {VendStatus.DELIVERED, VendStatus.FAILED, VendStatus.MANUAL_REVIEW}
    ),
    VendStatus.DELIVERED: frozenset(),
    VendStatus.FAILED: frozenset(),
}


def assert_can_transition(current: VendStatus, target: VendStatus, *, vend_id: str) -> None:
    """Raise unless ``current -> target`` is a sanctioned move."""
    if target not in _ALLOWED[current]:
        raise InvalidStateTransition(
            f"vend cannot move from {current.value} to {target.value}",
            vend_id=vend_id,
            current=current.value,
            target=target.value,
        )


@dataclass(frozen=True, slots=True)
class Vend:
    """Read-only snapshot of a vend as it stands in the write model."""

    id: str
    agent_id: str
    msisdn: str
    amount: Money
    status: VendStatus
    client_reference: str
    operator_reference: str | None
    reconcile_attempts: int
    created_at: datetime
    updated_at: datetime
    dispatched_at: datetime | None = None
    resolved_at: datetime | None = None
    last_error: str | None = None

    def can_transition_to(self, target: VendStatus) -> bool:
        return target in _ALLOWED[self.status]
