"""Every operator failure shape, driven through the real adapter and the real service.

Everything else in the suite substitutes a fake at the port. This file does not:
it builds the app around the actual ``HttpOperatorClient`` and simulates only the
socket. So the code under test is the whole production path - HTTP mapping,
outcome application, ledger posting, reconciliation and escalation.

The assertion for each shape is the same, and it is the requirement:

* the books balance;
* the vend is either terminal, or in a state that has an owner;
* no naira is unaccounted for.
"""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio

from src.application.ports.failures import FailureShape
from src.application.ports.operator import OutcomeKind
from src.config import Settings
from src.core.money import Money
from src.infrastructure.operator.http_client import HttpOperatorClient
from src.main import create_app
from tests.conftest import API_KEY, OPS_API_KEY, _ScopedKey

VEND = Money.from_naira(500).kobo
START = Money.from_naira(10_000).kobo


# Wire behaviours that produce each shape, for both endpoints.
def _handler_for(shape: FailureShape):
    def timeout(request):
        raise httpx.ReadTimeout("timed out", request=request)

    def refused(request):
        raise httpx.ConnectError("connection refused", request=request)

    def reset(request):
        raise httpx.RemoteProtocolError("peer closed", request=request)

    responses = {
        FailureShape.CONNECT_REFUSED: refused,
        FailureShape.RESPONSE_TIMEOUT: timeout,
        FailureShape.CONNECTION_RESET: reset,
        FailureShape.SERVER_ERROR: lambda r: httpx.Response(503, json={"message": "busy"}),
        FailureShape.RATE_LIMITED: lambda r: httpx.Response(429, json={"message": "slow"}),
        FailureShape.NOT_AUTHENTICATED: lambda r: httpx.Response(401, text="bad key"),
        FailureShape.DUPLICATE_REFERENCE: lambda r: httpx.Response(409, json={"message": "dup"}),
        FailureShape.REJECTED_BAD_REQUEST: lambda r: httpx.Response(
            400, json={"message": "bad denomination"}
        ),
        FailureShape.REJECTED_BY_OPERATOR: lambda r: httpx.Response(
            200, json={"status": "REJECTED", "message": "not on network"}
        ),
        FailureShape.MALFORMED_BODY: lambda r: httpx.Response(200, text="<html>oops</html>"),
        FailureShape.UNMAPPED_STATUS: lambda r: httpx.Response(200, json={"status": "FLURBLE"}),
        FailureShape.SUCCESS_WITHOUT_REFERENCE: lambda r: httpx.Response(
            200, json={"status": "SUCCESS"}
        ),
        FailureShape.STILL_PROCESSING: lambda r: httpx.Response(200, json={"status": "PENDING"}),
    }
    return responses[shape]


SHAPES_UNDER_TEST = [
    FailureShape.CONNECT_REFUSED,
    FailureShape.RESPONSE_TIMEOUT,
    FailureShape.CONNECTION_RESET,
    FailureShape.SERVER_ERROR,
    FailureShape.RATE_LIMITED,
    FailureShape.NOT_AUTHENTICATED,
    FailureShape.DUPLICATE_REFERENCE,
    FailureShape.REJECTED_BAD_REQUEST,
    FailureShape.REJECTED_BY_OPERATOR,
    FailureShape.MALFORMED_BODY,
    FailureShape.UNMAPPED_STATUS,
    FailureShape.SUCCESS_WITHOUT_REFERENCE,
    FailureShape.STILL_PROCESSING,
]


@pytest_asyncio.fixture
async def live_client(tmp_path, request):
    """The app wired to the REAL adapter, with only the socket simulated."""
    shape: FailureShape = request.param
    settings = Settings(
        api_key=API_KEY,
        ops_api_key=OPS_API_KEY,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'e2e.db'}",
        operator_base_url="http://operator.test",
        gateway_budget_seconds=1.0,
        subscriber_deadline_seconds=0.5,
        operator_timeout_seconds=2.0,
        reconcile_stuck_after_seconds=0,
        reconcile_max_attempts=2,
        reconcile_backoff_base_seconds=0,
        reconcile_backoff_cap_seconds=0,
        reconciler_enabled=False,
        operator_ready_timeout_seconds=0,
    )
    operator = HttpOperatorClient("http://operator.test", timeout_seconds=2.0)
    app = create_app(settings=settings, operator=operator)

    async with app.router.lifespan_context(app):
        # Replace only the transport: every line of mapping logic still runs.
        operator._client = httpx.AsyncClient(
            transport=httpx.MockTransport(_handler_for(shape)),
            base_url="http://operator.test",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            auth=_ScopedKey(),
        ) as client:
            yield client, shape, settings


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live_client", SHAPES_UNDER_TEST, indirect=True, ids=[s.value for s in SHAPES_UNDER_TEST]
)
async def test_no_shape_leaves_money_unaccounted_for(live_client):
    client, shape, settings = live_client

    await client.post("/agents", json={"agent_id": "A", "name": "Kiosk"})
    await client.post("/agents/A/topup", json={"amount_kobo": START})

    r = await client.post(
        "/vends",
        json={
            "agent_id": "A",
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "e2e-1",
        },
    )
    assert r.status_code in (201, 202), r.text
    vend_id = r.json()["vend_id"]

    # Run reconciliation to exhaustion, as the sweeper eventually would.
    for _ in range(settings.reconcile_max_attempts + 2):
        await client.post("/ops/reconcile")

    vend = (await client.get(f"/vends/{vend_id}")).json()
    status = vend["status"]

    # 1. The vend has an ending, or an owner.
    assert status in {"DELIVERED", "FAILED", "MANUAL_REVIEW"}, (
        f"{shape.value} left the vend in {status} with the automatic path exhausted"
    )

    # 2. The classification matches what the shape table promises.
    if shape.classification is OutcomeKind.FAILED:
        assert status == "FAILED", f"{shape.value} is a provable non-delivery; refund it"
        assert vend["last_failure_shape"] == shape.value
    else:
        assert status == "MANUAL_REVIEW", (
            f"{shape.value} is ambiguous and must never self-resolve; got {status}"
        )
        assert vend["last_failure_shape"] == shape.value, (
            "the shape must be stored as a value so the incident is groupable"
        )

    # 3. Nothing is stranded.
    check = (await client.get("/ops/stranded")).json()
    assert check["every_vend_has_a_path_forward"] is True, check["stranded"]

    # 4. The books balance, and every naira is somewhere.
    tb = (await client.get("/ops/trial-balance")).json()
    assert tb["balanced"], tb
    assert (await client.get("/ops/drift")).json()["drift_detected"] is False

    balances = {a["account"]: a["balance_kobo"] for a in tb["accounts"]}
    assert balances["cash:bank"] == (
        balances["agent_float:A"] + balances["suspense:in_flight"] + balances["operator_payable"]
    ), "what we hold must equal what we owe"

    # 5. And the money is where the outcome says it should be.
    if status == "FAILED":
        assert balances["agent_float:A"] == START, "a refund must be complete"
        assert balances["suspense:in_flight"] == 0
    else:
        assert balances["agent_float:A"] == START - VEND
        assert balances["suspense:in_flight"] == VEND, "held, pending a human"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live_client", [FailureShape.RESPONSE_TIMEOUT], indirect=True, ids=["response_timeout"]
)
async def test_the_committed_timeout_is_held_for_a_human_not_guessed(live_client):
    """The case the requirement singles out, end to end through the real adapter.

    The operator may already have vended. Nothing here decides that it did or
    did not: the agent stays debited, the money stays in suspense, and the vend
    arrives on a person's worklist with the shape that caused it.
    """
    client, _, settings = live_client

    await client.post("/agents", json={"agent_id": "A", "name": "Kiosk"})
    await client.post("/agents/A/topup", json={"amount_kobo": START})
    r = await client.post(
        "/vends",
        json={
            "agent_id": "A",
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "timeout-1",
        },
    )
    vend_id = r.json()["vend_id"]
    assert r.status_code == 202
    assert r.json()["status"] == "UNKNOWN", "a timeout is never reported as an outcome"

    for _ in range(settings.reconcile_max_attempts + 1):
        await client.post("/ops/reconcile")

    queue = (await client.get("/ops/review-queue")).json()
    assert queue["count"] == 1
    assert queue["total_held_kobo"] == VEND
    assert queue["by_failure_shape"] == {"response_timeout": {"count": 1, "amount_kobo": VEND}}

    item = queue["items"][0]
    assert item["vend_id"] == vend_id
    assert item["failure_shape"] == "response_timeout"
    assert item["msisdn"] == "2348031234567", "the number to check against their reporting"

    # Never refunded, never settled.
    audit = (await client.get(f"/vends/{vend_id}/audit")).json()
    reasons = {e["reason"] for e in audit["ledger_entries"]}
    assert reasons == {"VEND_RESERVED"}, f"money moved on an unresolved vend: {reasons}"
