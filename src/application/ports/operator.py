"""The operator port.

This is the *only* place the rest of the service knows about a telecom operator.
Everything above it deals in three outcomes and nothing else.

The taxonomy is the important part. A real operator fails in ways that are easy
to collapse into "error", and collapsing them is how a vending service loses
money:

DELIVERED
    The operator positively confirmed the airtime landed. Only a confirmation
    counts - an HTTP 200 with an unparseable body does not.

FAILED
    The operator positively confirmed nothing was delivered, and never will be
    for this reference. Rejected MSISDN, insufficient operator balance, invalid
    denomination. Only this outcome is safe to refund on.

UNKNOWN
    Everything else. Timeout, connection reset, 5xx, garbage body, a response we
    cannot map. The airtime may or may not have landed. It is never safe to
    refund and never safe to settle - the vend goes to reconciliation.

The default for anything unrecognised is UNKNOWN, deliberately. An adapter that
guesses FAILED on an ambiguous signal refunds an agent for airtime the customer
actually received, and the service eats the loss.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable

from src.core.money import Money


class OutcomeKind(str, Enum):
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class VendInstruction:
    """What we ask the operator to do.

    ``idempotency_key`` is our vend id. It is stable across every retry and
    every reconciliation query for this vend, so that a retry after a timeout
    cannot double-deliver *if* the operator honours idempotency keys. If it does
    not honour them, the reconciler's query-before-retry protocol is what keeps
    us safe - see ReconcileVendHandler.
    """

    idempotency_key: str
    msisdn: str
    amount: Money


@dataclass(frozen=True, slots=True)
class OperatorOutcome:
    """The result of an operator interaction, in our vocabulary, not theirs."""

    kind: OutcomeKind
    operator_reference: str | None = None
    # What the operator says it actually delivered. May differ from what we
    # asked for - a partial or over-delivery is a discrepancy we must catch
    # rather than settle blindly.
    delivered_amount: Money | None = None
    code: str | None = None
    detail: str | None = None

    # -- constructors, so adapters read declaratively --------------------
    @classmethod
    def delivered(
        cls,
        operator_reference: str,
        delivered_amount: Money | None = None,
        detail: str | None = None,
    ) -> OperatorOutcome:
        return cls(
            kind=OutcomeKind.DELIVERED,
            operator_reference=operator_reference,
            delivered_amount=delivered_amount,
            detail=detail,
        )

    @classmethod
    def failed(
        cls, code: str, detail: str | None = None, operator_reference: str | None = None
    ) -> OperatorOutcome:
        return cls(
            kind=OutcomeKind.FAILED,
            code=code,
            detail=detail,
            operator_reference=operator_reference,
        )

    @classmethod
    def unknown(cls, detail: str, code: str | None = None) -> OperatorOutcome:
        return cls(kind=OutcomeKind.UNKNOWN, code=code, detail=detail)

    # -- predicates ------------------------------------------------------
    @property
    def is_delivered(self) -> bool:
        return self.kind is OutcomeKind.DELIVERED

    @property
    def is_failed(self) -> bool:
        return self.kind is OutcomeKind.FAILED

    @property
    def is_unknown(self) -> bool:
        return self.kind is OutcomeKind.UNKNOWN


@runtime_checkable
class OperatorClient(Protocol):
    """The contract every operator adapter must satisfy.

    Implementations must never raise for an operator-side problem: a network
    failure is an ``UNKNOWN`` outcome, not an exception. Exceptions escaping an
    adapter are programmer errors, and are treated as UNKNOWN by the caller as a
    last line of defence.
    """

    async def deliver(self, instruction: VendInstruction) -> OperatorOutcome:
        """Attempt to deliver airtime. Safe to call more than once per key."""
        ...

    async def query(self, idempotency_key: str) -> OperatorOutcome:
        """Ask what happened to a previous instruction.

        This is what makes UNKNOWN resolvable. If the operator offers no such
        endpoint, an adapter should return ``UNKNOWN`` here, which correctly
        drives the vend to MANUAL_REVIEW once attempts are exhausted rather than
        inventing an answer.
        """
        ...
