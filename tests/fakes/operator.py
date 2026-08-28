"""A programmable operator, for TESTS ONLY.

This never appears on the main code path. Production has exactly one operator
implementation - the HTTP adapter - and the application layer only ever sees the
port, which is what lets this exist without touching the service under test.

It speaks the same vocabulary as the real adapter - every outcome carries a
FailureShape code - so a test that passes here reflects what production will
actually store and group by.

What it models is the point. The dangerous operator behaviours are not "returns
an error"; they are the ones where what the operator *says* and what it *did*
come apart:

    silently_delivered  the airtime landed, but we were told UNKNOWN. Refunding
                        here is a real loss. This is the scenario the whole
                        suspense design exists for.

    lies_then_confirms  ambiguous on the first call, truthful when queried later
                        - the ordinary shape of a timeout followed by a
                        successful reconciliation.

It also counts calls, so tests can assert the thing that matters most: that we
never sent a second delivery for a vend that might already have been delivered.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from src.application.ports.failures import FailureShape
from src.application.ports.operator import OperatorOutcome, VendInstruction
from src.core.money import Money


@dataclass
class Behaviour:
    """What the operator does for one vend reference."""

    # Outcome returned from deliver().
    on_deliver: OperatorOutcome
    # Outcome returned from query(). Defaults to mirroring on_deliver.
    on_query: OperatorOutcome | None = None
    # The truth, regardless of what was reported. Used only by assertions.
    actually_delivered: bool = False
    # How long the operator takes to answer. This is what pushes a vend past the
    # subscriber's deadline.
    delay_seconds: float = 0.0


@dataclass
class FakeOperator:
    """Implements the OperatorClient port with scripted behaviour.

    Set ``default`` to make every vend behave a given way, or override a single
    vend by its id once you know it. Most tests only need the default.
    """

    default: Behaviour = field(
        default_factory=lambda: Behaviour(
            on_deliver=OperatorOutcome.delivered("OP-OK"),
            on_query=OperatorOutcome.delivered("OP-OK"),
            actually_delivered=True,
        )
    )
    behaviours: dict[str, Behaviour] = field(default_factory=dict)

    deliver_calls: list[str] = field(default_factory=list)
    query_calls: list[str] = field(default_factory=list)
    # Deliveries whose call actually ran to completion, as opposed to merely
    # having been started. The gap between the two is where detached calls live.
    completed_deliveries: list[str] = field(default_factory=list)

    # -- scripting -------------------------------------------------------
    def always_delivers(self, reference: str = "OP-OK") -> None:
        self.default = Behaviour(
            on_deliver=OperatorOutcome.delivered(reference),
            on_query=OperatorOutcome.delivered(reference),
            actually_delivered=True,
        )

    def always_rejects(self, operator_code: str = "INVALID_MSISDN") -> None:
        """A cited, positive rejection - the only 2xx failure we refund on."""
        outcome = OperatorOutcome.failed(
            FailureShape.REJECTED_BY_OPERATOR.value,
            f"{operator_code}: operator rejected the request",
        )
        self.default = Behaviour(on_deliver=outcome, on_query=outcome, actually_delivered=False)

    def always_times_out(self) -> None:
        """Ambiguous on deliver and still ambiguous when queried."""
        outcome = OperatorOutcome.unknown(
            "the request was sent and no response came back in time",
            code=FailureShape.RESPONSE_TIMEOUT.value,
        )
        self.default = Behaviour(on_deliver=outcome, on_query=outcome, actually_delivered=False)

    def silently_delivers(self, reference: str = "OP-SILENT") -> None:
        """The airtime lands; the response is lost. A query reveals the truth.

        Refunding this vend would hand an agent back money for airtime the
        customer is already holding. It is the most expensive mistake this
        service can make, and the reason UNKNOWN is never treated as failure.
        """
        self.default = Behaviour(
            on_deliver=OperatorOutcome.unknown(
                "the connection dropped after the request was sent",
                code=FailureShape.CONNECTION_RESET.value,
            ),
            on_query=OperatorOutcome.delivered(reference),
            actually_delivered=True,
        )

    def ambiguous_then_confirms_failure(self) -> None:
        """Ambiguous on deliver; a query confirms nothing was delivered."""
        self.default = Behaviour(
            on_deliver=OperatorOutcome.unknown(
                "the operator returned 5xx", code=FailureShape.SERVER_ERROR.value
            ),
            on_query=OperatorOutcome.failed(
                FailureShape.REJECTED_BY_OPERATOR.value, "NOT_FOUND: no such transaction"
            ),
            actually_delivered=False,
        )

    def delivers_wrong_amount(self, delivered: Money, reference: str = "OP-MISMATCH") -> None:
        outcome = OperatorOutcome.delivered(reference, delivered_amount=delivered)
        self.default = Behaviour(on_deliver=outcome, on_query=outcome, actually_delivered=True)

    def slowly_delivers(self, delay_seconds: float, reference: str = "OP-SLOW") -> None:
        """Delivers successfully, but too late for the subscriber's session."""
        outcome = OperatorOutcome.delivered(reference)
        self.default = Behaviour(
            on_deliver=outcome,
            on_query=outcome,
            actually_delivered=True,
            delay_seconds=delay_seconds,
        )

    def slowly_rejects(self, delay_seconds: float, code: str = "INVALID_MSISDN") -> None:
        """Rejects, but too late for the subscriber's session."""
        outcome = OperatorOutcome.failed(code, "operator rejected the request")
        self.default = Behaviour(
            on_deliver=outcome,
            on_query=outcome,
            actually_delivered=False,
            delay_seconds=delay_seconds,
        )

    def override(self, vend_id: str, behaviour: Behaviour) -> None:
        self.behaviours[vend_id] = behaviour

    # -- port implementation ---------------------------------------------
    async def deliver(self, instruction: VendInstruction) -> OperatorOutcome:
        self.deliver_calls.append(instruction.idempotency_key)
        behaviour = self._for(instruction.idempotency_key)
        if behaviour.delay_seconds:
            await asyncio.sleep(behaviour.delay_seconds)
        self.completed_deliveries.append(instruction.idempotency_key)
        return behaviour.on_deliver

    async def query(self, idempotency_key: str) -> OperatorOutcome:
        self.query_calls.append(idempotency_key)
        behaviour = self._for(idempotency_key)
        return behaviour.on_query or behaviour.on_deliver

    # -- assertions ------------------------------------------------------
    def _for(self, key: str) -> Behaviour:
        return self.behaviours.get(key, self.default)

    def deliveries_for(self, key: str) -> int:
        return self.deliver_calls.count(key)

    def truly_delivered(self, key: str) -> bool:
        return self._for(key).actually_delivered
