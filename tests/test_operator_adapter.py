"""The operator's failure shapes, mapped.

Exercised through a real httpx transport, so the code under test is the code
that will talk to the operator - only the socket is simulated.

The table below is the contract: every shape the operator can present, the wire
behaviour that produces it, and the classification it must receive. If a change
to the adapter would silently reclassify a failure, this table fails.
"""

from __future__ import annotations

import httpx
import pytest

from src.application.ports.failures import SHAPES, FailureShape
from src.application.ports.operator import OutcomeKind, VendInstruction
from src.core.money import Money
from src.infrastructure.operator.http_client import HttpOperatorClient

INSTRUCTION = VendInstruction(
    idempotency_key="vnd_test", msisdn="2348031234567", amount=Money.from_naira(500)
)


def client_with(handler) -> HttpOperatorClient:
    client = HttpOperatorClient("http://operator.test", timeout_seconds=1.0)
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://operator.test"
    )
    return client


def responding(status: int, **kwargs):
    return lambda request: httpx.Response(status, **kwargs)


def raising(exc_type, message: str = "boom"):
    def _raise(request):
        raise exc_type(message, request=request)

    return _raise


# -- the taxonomy itself -------------------------------------------------
def test_every_shape_is_specified():
    """A new shape without a spec is a bug caught at import, not in production."""
    assert set(SHAPES) == set(FailureShape)
    for shape, spec in SHAPES.items():
        assert spec.classification is not OutcomeKind.DELIVERED, (
            f"{shape.value} claims to be a success; failure shapes never settle money"
        )
        assert spec.means and spec.rationale, f"{shape.value} is undocumented"


def test_only_provable_non_delivery_is_classified_failed():
    """The FAILED set is small and every member is justified by a mechanism."""
    failed = {s for s in FailureShape if s.classification is OutcomeKind.FAILED}
    assert failed == {
        FailureShape.CONNECT_REFUSED,
        FailureShape.REJECTED_BAD_REQUEST,
        FailureShape.REJECTED_BY_OPERATOR,
    }, "a shape was added to or removed from the refund-on-sight set - justify it"


# -- wire behaviour -> shape --------------------------------------------
DELIVER_CASES = [
    # (label, handler, expected shape)
    ("connection refused", raising(httpx.ConnectError, "refused"), FailureShape.CONNECT_REFUSED),
    ("connect timeout", raising(httpx.ConnectTimeout, "no route"), FailureShape.CONNECT_REFUSED),
    ("read timeout", raising(httpx.ReadTimeout, "timed out"), FailureShape.RESPONSE_TIMEOUT),
    ("write timeout", raising(httpx.WriteTimeout, "timed out"), FailureShape.RESPONSE_TIMEOUT),
    ("pool timeout", raising(httpx.PoolTimeout, "no conn"), FailureShape.RESPONSE_TIMEOUT),
    (
        "connection reset",
        raising(httpx.RemoteProtocolError, "peer closed"),
        FailureShape.CONNECTION_RESET,
    ),
    ("read error", raising(httpx.ReadError, "reset"), FailureShape.CONNECTION_RESET),
    ("500", responding(500, text="boom"), FailureShape.SERVER_ERROR),
    ("502", responding(502, text="bad gateway"), FailureShape.SERVER_ERROR),
    ("503", responding(503, json={"message": "overloaded"}), FailureShape.SERVER_ERROR),
    ("429", responding(429, json={"message": "slow down"}), FailureShape.RATE_LIMITED),
    ("401", responding(401, text="bad key"), FailureShape.NOT_AUTHENTICATED),
    ("403", responding(403, text="forbidden"), FailureShape.NOT_AUTHENTICATED),
    ("409", responding(409, json={"message": "duplicate"}), FailureShape.DUPLICATE_REFERENCE),
    (
        "400",
        responding(400, json={"message": "bad denomination"}),
        FailureShape.REJECTED_BAD_REQUEST,
    ),
    ("404", responding(404, text="no such endpoint"), FailureShape.REJECTED_BAD_REQUEST),
    ("422", responding(422, json={"message": "invalid"}), FailureShape.REJECTED_BAD_REQUEST),
    ("418", responding(418, text="teapot"), FailureShape.UNMAPPED_STATUS),
    ("200 html", responding(200, text="<html>maintenance</html>"), FailureShape.MALFORMED_BODY),
    ("200 list", responding(200, json=[1, 2, 3]), FailureShape.MALFORMED_BODY),
    ("200 no status", responding(200, json={"foo": "bar"}), FailureShape.UNMAPPED_STATUS),
    ("200 novel status", responding(200, json={"status": "FLURBLE"}), FailureShape.UNMAPPED_STATUS),
    ("200 PENDING", responding(200, json={"status": "PENDING"}), FailureShape.STILL_PROCESSING),
    (
        "200 PROCESSING",
        responding(200, json={"status": "PROCESSING"}),
        FailureShape.STILL_PROCESSING,
    ),
    (
        "200 REJECTED",
        responding(200, json={"status": "REJECTED", "message": "not on network"}),
        FailureShape.REJECTED_BY_OPERATOR,
    ),
    (
        "200 success, no reference",
        responding(200, json={"status": "SUCCESS"}),
        FailureShape.SUCCESS_WITHOUT_REFERENCE,
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "handler", "shape"), DELIVER_CASES, ids=[c[0] for c in DELIVER_CASES]
)
async def test_each_wire_behaviour_maps_to_its_shape(label, handler, shape):
    outcome = await client_with(handler).deliver(INSTRUCTION)

    assert outcome.code == shape.value, f"{label} was classified as {outcome.code}"
    assert outcome.kind is shape.classification, (
        f"{label} -> {shape.value} must be {shape.classification.value}: {shape.rationale}"
    )


@pytest.mark.asyncio
async def test_every_shape_reachable_from_deliver_is_covered():
    """The table above must exercise every shape the delivery path can produce."""
    covered = {shape for _, _, shape in DELIVER_CASES}
    # These three cannot arise from a single deliver() call.
    not_from_deliver = {
        FailureShape.NO_RECORD_ON_QUERY,  # query-only
        FailureShape.TRANSPORT_ERROR,  # generic httpx.HTTPError fallback
        FailureShape.ADAPTER_EXCEPTION,  # raised above the adapter
    }
    missing = set(FailureShape) - covered - not_from_deliver
    assert not missing, f"unexercised shapes: {sorted(s.value for s in missing)}"


# -- the case that must never be guessed ---------------------------------
@pytest.mark.asyncio
async def test_a_timeout_after_the_operator_committed_is_never_called_a_failure():
    """The vend may already be on the customer's phone. We do not decide.

    This is the single most expensive misclassification available: a refund here
    hands the agent back money for airtime the customer is holding, and nothing
    downstream ever catches it.
    """
    outcome = await client_with(raising(httpx.ReadTimeout, "timed out")).deliver(INSTRUCTION)

    assert outcome.kind is OutcomeKind.UNKNOWN
    assert outcome.kind is not OutcomeKind.FAILED, "a timeout is not a failure"
    assert outcome.code == FailureShape.RESPONSE_TIMEOUT.value
    assert "DANGEROUS" in FailureShape.RESPONSE_TIMEOUT.rationale


@pytest.mark.asyncio
async def test_a_duplicate_rejection_is_queried_not_assumed():
    """409 probably means the first attempt worked - probably is not enough."""
    outcome = await client_with(responding(409, json={"message": "duplicate"})).deliver(INSTRUCTION)
    assert outcome.kind is OutcomeKind.UNKNOWN
    assert outcome.code == FailureShape.DUPLICATE_REFERENCE.value


# -- successes -----------------------------------------------------------
@pytest.mark.asyncio
async def test_explicit_cited_success_is_delivered():
    outcome = await client_with(
        responding(200, json={"status": "SUCCESS", "transactionId": "OP-1", "amount": 50000})
    ).deliver(INSTRUCTION)

    assert outcome.kind is OutcomeKind.DELIVERED
    assert outcome.operator_reference == "OP-1"
    assert outcome.delivered_amount == Money.from_naira(500)


@pytest.mark.asyncio
async def test_a_float_amount_is_refused_rather_than_rounded():
    outcome = await client_with(
        responding(200, json={"status": "SUCCESS", "transactionId": "OP-2", "amount": 500.7})
    ).deliver(INSTRUCTION)

    assert outcome.kind is OutcomeKind.DELIVERED
    assert outcome.delivered_amount is None, "a float must never become a balance"


# -- query differs from deliver ------------------------------------------
@pytest.mark.asyncio
async def test_a_404_means_different_things_on_the_two_endpoints():
    """Definitive on deliver; not definitive on query."""
    op = client_with(responding(404, json={"message": "not found"}))

    on_deliver = await op.deliver(INSTRUCTION)
    assert on_deliver.kind is OutcomeKind.FAILED
    assert on_deliver.code == FailureShape.REJECTED_BAD_REQUEST.value

    on_query = await op.query("vnd_test")
    assert on_query.kind is OutcomeKind.UNKNOWN
    assert on_query.code == FailureShape.NO_RECORD_ON_QUERY.value


@pytest.mark.asyncio
async def test_the_request_carries_the_stable_idempotency_key():
    seen: list[dict] = []

    def capture(request):
        import json

        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "SUCCESS", "transactionId": "OP-3"})

    await client_with(capture).deliver(INSTRUCTION)
    assert seen[0]["reference"] == "vnd_test"
    assert seen[0]["amount"] == 50000, "amounts cross the wire as integer kobo"
