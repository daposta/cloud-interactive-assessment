"""The operator's failure shapes, and what each one means for the money.

This is the single place that answers "which failure is this, and how do we
treat it?". Every shape the operator can present is named, classified, and
carries the reason for its classification. If you want to know how this service
reacts to an operator misbehaving, read the table at the bottom of this file and
nothing else.

The classification has only three possible values, and the split is asymmetric
on purpose:

    FAILED     we can PROVE nothing was delivered
    DELIVERED  the operator positively said so, citably
    UNKNOWN    everything else

A shape is only classified FAILED when non-delivery is a property of the
mechanism, not an inference about likelihood. "The connection was refused, so no
request bytes were ever sent" is a proof. "A 401 probably means they rejected it
before processing" is a guess, and guesses about other people's money are how
this service would lose it.

The consequence is deliberate: UNKNOWN is a large bucket. That is not
indecision. Every UNKNOWN has a defined path out of it - query, then escalate to
a human - whereas a wrong FAILED silently refunds airtime a customer is already
holding, and nothing ever catches it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from src.application.ports.operator import OutcomeKind


class FailureShape(str, Enum):
    """Every distinct way an operator interaction can go wrong."""

    # -- provably not delivered -----------------------------------------
    CONNECT_REFUSED = "connect_refused"
    REJECTED_BAD_REQUEST = "rejected_bad_request"
    REJECTED_BY_OPERATOR = "rejected_by_operator"

    # -- outcome genuinely unknown --------------------------------------
    RESPONSE_TIMEOUT = "response_timeout"
    CONNECTION_RESET = "connection_reset"
    TRANSPORT_ERROR = "transport_error"
    SERVER_ERROR = "server_error"
    RATE_LIMITED = "rate_limited"
    NOT_AUTHENTICATED = "not_authenticated"
    DUPLICATE_REFERENCE = "duplicate_reference"
    MALFORMED_BODY = "malformed_body"
    UNMAPPED_STATUS = "unmapped_status"
    SUCCESS_WITHOUT_REFERENCE = "success_without_reference"
    STILL_PROCESSING = "still_processing"
    NO_RECORD_ON_QUERY = "no_record_on_query"
    ADAPTER_EXCEPTION = "adapter_exception"

    @classmethod
    def parse(cls, code: str | None) -> FailureShape | None:
        """Return the shape a code names, or None if it is not one.

        Not every outcome code is an operator failure shape - a manual
        resolution carries its own - so this is deliberately lenient and the
        caller stores NULL rather than inventing a shape.
        """
        if not code:
            return None
        try:
            return cls(code)
        except ValueError:
            return None

    @property
    def spec(self) -> ShapeSpec:
        return SHAPES[self]

    @property
    def classification(self) -> OutcomeKind:
        return SHAPES[self].classification

    @property
    def rationale(self) -> str:
        return SHAPES[self].rationale


@dataclass(frozen=True, slots=True)
class ShapeSpec:
    classification: OutcomeKind
    #: What the operator did, in plain terms.
    means: str
    #: Why it is classified the way it is. This is the part worth arguing about.
    rationale: str


_D = OutcomeKind.DELIVERED
_F = OutcomeKind.FAILED
_U = OutcomeKind.UNKNOWN


SHAPES: dict[FailureShape, ShapeSpec] = {
    # ---------------------------------------------------------------
    # PROVABLY NOT DELIVERED - safe to refund the agent immediately.
    # ---------------------------------------------------------------
    FailureShape.CONNECT_REFUSED: ShapeSpec(
        classification=_F,
        means="the TCP connection was never established",
        rationale=(
            "No request bytes can have been sent before a connection exists, so the "
            "operator cannot have seen the instruction. This is the only network "
            "failure that proves non-delivery rather than merely suggesting it."
        ),
    ),
    FailureShape.REJECTED_BAD_REQUEST: ShapeSpec(
        classification=_F,
        means="the operator returned 400 / 404 / 422 to a delivery instruction",
        rationale=(
            "The operator refused to accept the instruction at all - a malformed "
            "request, an unknown endpoint, an invalid denomination. It never entered "
            "their vending pipeline."
        ),
    ),
    FailureShape.REJECTED_BY_OPERATOR: ShapeSpec(
        classification=_F,
        means="the operator answered 2xx with an explicit failure status",
        rationale=(
            "A positive, cited statement of non-delivery - REJECTED, DECLINED, "
            "INVALID_MSISDN. This is the operator telling us in their own words, "
            "which is the only kind of failure we act on from a successful HTTP call."
        ),
    ),
    # ---------------------------------------------------------------
    # OUTCOME UNKNOWN - money stays in suspense, reconciliation owns it.
    # ---------------------------------------------------------------
    FailureShape.RESPONSE_TIMEOUT: ShapeSpec(
        classification=_U,
        means="the request was sent and no response came back in time",
        rationale=(
            "THE DANGEROUS ONE. The vend may already have committed on the operator's "
            "side and the airtime may already be on the customer's phone; we simply "
            "never heard. Treating this as a failure refunds an agent for airtime the "
            "customer is holding, and the loss is ours and silent. It is resolved by "
            "asking the operator what happened - never by assuming."
        ),
    ),
    FailureShape.CONNECTION_RESET: ShapeSpec(
        classification=_U,
        means="the connection dropped after the request was sent",
        rationale=(
            "Indistinguishable from a timeout in what it tells us: the instruction "
            "left our process and we do not know what became of it."
        ),
    ),
    FailureShape.TRANSPORT_ERROR: ShapeSpec(
        classification=_U,
        means="some other transport-level failure after the request began",
        rationale="We cannot establish whether the instruction was acted on.",
    ),
    FailureShape.SERVER_ERROR: ShapeSpec(
        classification=_U,
        means="the operator returned 5xx",
        rationale=(
            "A 500 can be raised after the vend has been written on their side and "
            "before the response is composed. The status code describes their "
            "response, not their side effects."
        ),
    ),
    FailureShape.RATE_LIMITED: ShapeSpec(
        classification=_U,
        means="the operator returned 429",
        rationale=(
            "Almost certainly rejected at the edge before processing - but almost "
            "certainly is not proof, and a shared rate limiter may sit behind the "
            "point where a vend is accepted. Not worth guessing over."
        ),
    ),
    FailureShape.NOT_AUTHENTICATED: ShapeSpec(
        classification=_U,
        means="the operator returned 401 / 403",
        rationale=(
            "Very likely rejected before processing, but we cannot prove where in "
            "their pipeline the check sits. Classified UNKNOWN so no vend is refunded "
            "on an assumption. Operationally this is a credentials incident: fix the "
            "credential and the pending reconciliation queries will resolve every "
            "affected vend correctly, with no guessing and no manual work."
        ),
    ),
    FailureShape.DUPLICATE_REFERENCE: ShapeSpec(
        classification=_U,
        means="the operator returned 409 for a reference it has seen before",
        rationale=(
            "A duplicate rejection usually means the FIRST attempt succeeded, which "
            "makes this closer to delivered than to failed. But 'usually' is not a "
            "basis for settling, so we query for the original outcome instead."
        ),
    ),
    FailureShape.MALFORMED_BODY: ShapeSpec(
        classification=_U,
        means="a 2xx response whose body could not be parsed",
        rationale=(
            "A 200 with an HTML error page or truncated JSON says nothing about the "
            "vend. HTTP success is not vend success."
        ),
    ),
    FailureShape.UNMAPPED_STATUS: ShapeSpec(
        classification=_U,
        means="a 2xx response with a status we do not recognise",
        rationale=(
            "An operator that adds a new status must not have it silently read as "
            "either success or failure. Unrecognised means unknown, and the vend "
            "surfaces for a human who can then extend the mapping."
        ),
    ),
    FailureShape.SUCCESS_WITHOUT_REFERENCE: ShapeSpec(
        classification=_U,
        means="the operator claimed success but gave no transaction reference",
        rationale=(
            "A success we cannot cite is a success we cannot defend in a dispute or "
            "reconcile against their settlement file. We do not settle on it."
        ),
    ),
    FailureShape.STILL_PROCESSING: ShapeSpec(
        classification=_U,
        means="the operator explicitly said the vend is still in progress",
        rationale=(
            "The operator is telling us the outcome does not exist yet. This is the "
            "most honest UNKNOWN there is, and the one most likely to resolve on the "
            "next query."
        ),
    ),
    FailureShape.NO_RECORD_ON_QUERY: ShapeSpec(
        classification=_U,
        means="a query for a reference returned 404",
        rationale=(
            "On a delivery instruction a 404 is a definitive rejection. On a QUERY it "
            "is not: it may mean 'never delivered', or merely 'we do not retain "
            "references that long'. Refunding on it would be a guess about their "
            "retention policy."
        ),
    ),
    FailureShape.ADAPTER_EXCEPTION: ShapeSpec(
        classification=_U,
        means="our own adapter raised where it should have returned an outcome",
        rationale=(
            "A bug on our side tells us nothing about the operator's side. Defaulting "
            "to UNKNOWN means our bug costs a reconciliation query, not a wrong refund."
        ),
    ),
}

# Every shape must be specified. A new enum member without a spec is a bug, and
# this catches it at import time rather than at the first production timeout.
assert set(SHAPES) == set(FailureShape), (
    f"unspecified failure shapes: {sorted(s.value for s in set(FailureShape) - set(SHAPES))}"
)

DEFINITIVE_FAILURES = frozenset(s for s in FailureShape if s.classification is _F)
AMBIGUOUS = frozenset(s for s in FailureShape if s.classification is _U)


#: Rendered for the schema CHECK, so the column cannot drift from this enum.
ALL_SHAPE_VALUES = tuple(s.value for s in FailureShape)
