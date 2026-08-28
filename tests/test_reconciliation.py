"""Resolving vends the operator left ambiguous.

These are the tests the whole design exists for. Each one describes a way a real
operator loses money for you, and asserts that it does not.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from src.core.money import Money
from tests.conftest import assert_books_balance, balance_of, suspense_total

pytestmark = pytest.mark.asyncio

VEND = Money.from_naira(500).kobo
START = Money.from_naira(10_000).kobo


async def submit(client: AsyncClient, agent_id: str, ref: str, amount: int = VEND):
    return await client.post(
        "/vends",
        json={
            "agent_id": agent_id,
            "msisdn": "08031234567",
            "amount_kobo": amount,
            "client_reference": ref,
        },
    )


async def test_silent_delivery_is_never_refunded(client, funded_agent, operator):
    """The expensive case: airtime landed, the response did not.

    If we refunded here, the customer keeps the airtime and the agent keeps the
    money, and the loss is ours. Reconciliation must discover the delivery and
    settle it.
    """
    agent = await funded_agent()
    operator.silently_delivers("OP-777")

    r = await submit(client, agent, "ref-silent")
    vend_id = r.json()["vend_id"]

    # Immediately after the ambiguous response: money held, nothing decided.
    assert r.json()["status"] == "UNKNOWN"
    assert await suspense_total(client) == VEND
    assert await balance_of(client, agent) == START - VEND

    # Reconciliation asks the operator what actually happened.
    result = await client.post(f"/ops/vends/{vend_id}/reconcile")
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "DELIVERED"

    # Settled, not refunded. The agent stays debited because they really did vend.
    assert await balance_of(client, agent) == START - VEND
    assert await suspense_total(client) == 0
    assert operator.deliveries_for(vend_id) == 1, "must never re-send a possible delivery"
    await assert_books_balance(client)


async def test_ambiguous_then_confirmed_failure_refunds(client, funded_agent, operator):
    """A timeout that turns out to be a genuine non-delivery. Refund in full."""
    agent = await funded_agent()
    operator.ambiguous_then_confirms_failure()

    r = await submit(client, agent, "ref-amb")
    vend_id = r.json()["vend_id"]
    assert r.json()["status"] == "UNKNOWN"
    assert await balance_of(client, agent) == START - VEND

    result = await client.post(f"/ops/vends/{vend_id}/reconcile")
    assert result.json()["status"] == "FAILED"

    assert await balance_of(client, agent) == START, "confirmed failure must refund in full"
    assert await suspense_total(client) == 0
    assert operator.deliveries_for(vend_id) == 1
    await assert_books_balance(client)


async def test_reconciliation_queries_it_never_redelivers(client, funded_agent, operator):
    """A vend that might have been delivered is asked about, never re-sent."""
    agent = await funded_agent()
    operator.always_times_out()

    r = await submit(client, agent, "ref-q")
    vend_id = r.json()["vend_id"]

    for _ in range(3):
        await client.post(f"/ops/vends/{vend_id}/reconcile")

    assert operator.deliveries_for(vend_id) == 1, "deliver() must be called exactly once"
    assert operator.query_calls.count(vend_id) == 3, "reconciliation must query instead"
    await assert_books_balance(client)


async def test_exhausted_attempts_park_the_money_never_write_it_off(client, funded_agent, operator):
    """When the operator will not say, a human gets the vend - still holding its money."""
    agent = await funded_agent()
    operator.always_times_out()

    r = await submit(client, agent, "ref-park")
    vend_id = r.json()["vend_id"]

    # settings.reconcile_max_attempts == 3
    for _ in range(4):
        await client.post(f"/ops/vends/{vend_id}/reconcile")

    vend = (await client.get(f"/vends/{vend_id}")).json()
    assert vend["status"] == "MANUAL_REVIEW"

    # The critical assertion: the money is still there, attributed to this vend.
    assert await suspense_total(client) == VEND
    assert vend["money_in_suspense_kobo"] == VEND
    assert await balance_of(client, agent) == START - VEND

    report = (await client.get("/ops/suspense")).json()
    assert report["by_status"]["MANUAL_REVIEW"]["amount_kobo"] == VEND
    await assert_books_balance(client)


async def test_manual_resolution_settles_a_parked_vend(client, funded_agent, operator):
    agent = await funded_agent()
    operator.always_times_out()
    vend_id = (await submit(client, agent, "ref-manual")).json()["vend_id"]
    for _ in range(4):
        await client.post(f"/ops/vends/{vend_id}/reconcile")

    r = await client.post(
        f"/ops/vends/{vend_id}/resolve",
        json={
            "resolution": "DELIVERED",
            "actor": "ops.chinedu",
            "note": "Confirmed on the operator portal, txn OP-88213",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "DELIVERED"

    assert await suspense_total(client) == 0
    assert await balance_of(client, agent) == START - VEND
    await assert_books_balance(client)


async def test_manual_resolution_can_refund(client, funded_agent, operator):
    agent = await funded_agent()
    operator.always_times_out()
    vend_id = (await submit(client, agent, "ref-manual-refund")).json()["vend_id"]
    for _ in range(4):
        await client.post(f"/ops/vends/{vend_id}/reconcile")

    r = await client.post(
        f"/ops/vends/{vend_id}/resolve",
        json={
            "resolution": "FAILED",
            "actor": "ops.chinedu",
            "note": "Operator statement shows no such transaction",
        },
    )
    assert r.status_code == 200, r.text
    assert await balance_of(client, agent) == START, "manual refund must make the agent whole"
    assert await suspense_total(client) == 0
    await assert_books_balance(client)


async def test_manual_resolution_refused_on_a_live_vend(client, funded_agent, operator):
    """A human must not race the reconciler for the same naira."""
    agent = await funded_agent()
    operator.always_times_out()
    vend_id = (await submit(client, agent, "ref-live")).json()["vend_id"]

    r = await client.post(
        f"/ops/vends/{vend_id}/resolve",
        json={"resolution": "DELIVERED", "actor": "ops", "note": "hunch"},
    )
    assert r.status_code == 409
    assert r.json()["code"] == "invalid_state_transition"
    await assert_books_balance(client)


async def test_settled_vend_ignores_a_late_operator_answer(client, funded_agent, operator):
    """Late callbacks and duplicate sweeps must not move money twice."""
    agent = await funded_agent()
    operator.always_delivers()
    vend_id = (await submit(client, agent, "ref-late")).json()["vend_id"]
    assert await suspense_total(client) == 0

    # A duplicate reconciliation arrives after the vend is already settled.
    r = await client.post(f"/ops/vends/{vend_id}/reconcile")
    assert r.json()["action"] == "already_resolved"

    assert await balance_of(client, agent) == START - VEND, "no second debit"
    tb = (await client.get("/ops/trial-balance")).json()
    payable = next(a for a in tb["accounts"] if a["account"] == "operator_payable")
    assert payable["balance_kobo"] == VEND, "must not settle twice"
    await assert_books_balance(client)


async def test_sweep_resolves_everything_outstanding(client, funded_agent, operator):
    """The background sweep, driven explicitly."""
    agent = await funded_agent()
    operator.silently_delivers()

    vend_ids = [(await submit(client, agent, f"ref-sweep-{i}")).json()["vend_id"] for i in range(3)]
    assert await suspense_total(client) == 3 * VEND

    result = (await client.post("/ops/reconcile")).json()
    assert result["examined"] == 3

    for vend_id in vend_ids:
        assert (await client.get(f"/vends/{vend_id}")).json()["status"] == "DELIVERED"
    assert await suspense_total(client) == 0
    await assert_books_balance(client)
