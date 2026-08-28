"""The subscriber's budget.

The gateway allows eight seconds for the whole request. A slow operator must not
cost the subscriber their session - but it must not cost anyone their money
either. These tests hold both halves of that at once.

The test budget is compressed (see conftest: 0.5s subscriber deadline, 2s
operator timeout) so the behaviour is observable in milliseconds. The ordering
the service depends on is the same as production.
"""

from __future__ import annotations

import asyncio

import pytest
from httpx import AsyncClient

from src.core.money import Money
from tests.conftest import assert_books_balance, balance_of, suspense_total

pytestmark = pytest.mark.asyncio

VEND = Money.from_naira(500).kobo
START = Money.from_naira(10_000).kobo

# From the conftest fixture.
DEADLINE = 0.5


async def submit(client: AsyncClient, agent_id: str, ref: str):
    return await client.post(
        "/vends",
        json={
            "agent_id": agent_id,
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": ref,
        },
    )


async def _until(predicate, timeout: float = 5.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.02)
    return False


async def _status(client: AsyncClient, vend_id: str) -> str:
    return (await client.get(f"/vends/{vend_id}")).json()["status"]


async def test_a_slow_operator_does_not_cost_the_subscriber_their_session(
    client, funded_agent, operator
):
    """The whole point: we answer on our clock, not the operator's."""
    agent = await funded_agent()
    operator.slowly_delivers(delay_seconds=DEADLINE * 6)

    loop = asyncio.get_running_loop()
    started = loop.time()
    r = await submit(client, agent, "slow-1")
    elapsed = loop.time() - started

    assert elapsed < DEADLINE * 2, f"answered in {elapsed:.2f}s; the budget was {DEADLINE}s"
    assert r.status_code == 202
    assert r.json()["status"] == "UNKNOWN"
    assert "held against this vend" in r.json()["message"]
    assert "do not retry" in r.json()["message"]


async def test_the_money_is_held_not_lost_while_the_operator_is_slow(
    client, funded_agent, operator
):
    agent = await funded_agent()
    operator.slowly_delivers(delay_seconds=DEADLINE * 6)

    r = await submit(client, agent, "slow-2")
    vend_id = r.json()["vend_id"]

    # Answered, but nothing decided: the naira are in suspense, visible.
    assert await balance_of(client, agent) == START - VEND
    assert await suspense_total(client) == VEND

    report = (await client.get("/ops/suspense")).json()
    assert report["by_status"]["UNKNOWN"]["amount_kobo"] == VEND
    assert report["oldest"][0]["vend_id"] == vend_id
    await assert_books_balance(client)


async def test_the_detached_call_settles_the_vend_with_no_reconciliation(
    client, funded_agent, operator
):
    """Stopping the wait is not stopping the call.

    The operator's answer still arrives and is still applied - no sweep, no
    query, no second delivery. Cancelling at the deadline would have thrown this
    answer away and forced a reconciliation to go and ask for it again.
    """
    agent = await funded_agent()
    operator.slowly_delivers(delay_seconds=DEADLINE * 2, reference="OP-LATE-BUT-REAL")

    vend_id = (await submit(client, agent, "slow-3")).json()["vend_id"]
    assert await _status(client, vend_id) == "UNKNOWN"

    assert await _until(lambda: _is(client, vend_id, "DELIVERED")), "the detached call never landed"

    assert operator.query_calls == [], "no reconciliation was needed"
    assert operator.deliveries_for(vend_id) == 1, "and certainly no second delivery"

    vend = (await client.get(f"/vends/{vend_id}")).json()
    assert vend["operator_reference"] == "OP-LATE-BUT-REAL"
    assert await suspense_total(client) == 0
    assert await balance_of(client, agent) == START - VEND, "settled, not refunded"
    await assert_books_balance(client)


async def test_a_late_rejection_refunds_the_agent(client, funded_agent, operator):
    """The same path, opposite outcome. A late 'no' is still a definitive no."""
    agent = await funded_agent()
    operator.slowly_rejects(delay_seconds=DEADLINE * 2)

    vend_id = (await submit(client, agent, "slow-4")).json()["vend_id"]
    assert await _status(client, vend_id) == "UNKNOWN"

    assert await _until(lambda: _is(client, vend_id, "FAILED"))

    assert await balance_of(client, agent) == START, "a confirmed failure refunds in full"
    assert await suspense_total(client) == 0
    await assert_books_balance(client)


async def test_a_fast_operator_still_gets_a_definitive_answer(client, funded_agent, operator):
    """The deadline is a ceiling, not a floor. Nothing is deferred needlessly."""
    agent = await funded_agent()
    operator.always_delivers()

    r = await submit(client, agent, "fast-1")
    assert r.status_code == 201
    assert r.json()["status"] == "DELIVERED"
    assert await suspense_total(client) == 0
    await assert_books_balance(client)


async def test_the_deadline_does_not_spend_a_reconciliation_attempt(client, funded_agent, operator):
    """A slow reply is not a failed attempt.

    Charging the vend an attempt here would burn its quota for something the
    operator never got a chance to answer, pushing it toward manual review for
    no reason.
    """
    agent = await funded_agent()
    operator.slowly_delivers(delay_seconds=DEADLINE * 6)

    vend_id = (await submit(client, agent, "slow-5")).json()["vend_id"]
    vend = (await client.get(f"/vends/{vend_id}")).json()

    assert vend["status"] == "UNKNOWN"
    assert vend["reconcile_attempts"] == 0


async def test_the_sweeper_leaves_an_in_flight_call_alone(client, funded_agent, operator):
    """Do not ask the operator what happened to a call that is still happening."""
    agent = await funded_agent()
    operator.slowly_delivers(delay_seconds=DEADLINE * 6)

    await submit(client, agent, "slow-6")

    swept = (await client.post("/ops/reconcile")).json()
    assert swept["examined"] == 0, "the vend is backed off until the call could have finished"
    assert operator.query_calls == []


async def test_the_deadline_is_measured_from_arrival_not_from_the_operator_call(
    client, funded_agent, operator
):
    """Our own work is spent from our budget, not the subscriber's.

    Two vends submitted back to back must each answer within the budget; the
    second must not inherit slack from the first.
    """
    agent = await funded_agent(naira=50_000)
    operator.slowly_delivers(delay_seconds=DEADLINE * 6)

    loop = asyncio.get_running_loop()
    for i in range(2):
        started = loop.time()
        r = await submit(client, agent, f"slow-seq-{i}")
        elapsed = loop.time() - started
        assert elapsed < DEADLINE * 2, f"vend {i} answered in {elapsed:.2f}s"
        assert r.status_code == 202


async def test_shutdown_drains_in_flight_calls(client, funded_agent, operator, container):
    """A deploy should let detached calls finish rather than orphan the money."""
    agent = await funded_agent()
    operator.slowly_delivers(delay_seconds=DEADLINE * 2)

    vend_id = (await submit(client, agent, "slow-7")).json()["vend_id"]
    assert await _status(client, vend_id) == "UNKNOWN"

    abandoned = await container.dispatcher.drain(timeout=5.0)

    assert abandoned == 0, "the call had time to finish"
    assert await _status(client, vend_id) == "DELIVERED"
    assert await suspense_total(client) == 0
    await assert_books_balance(client)


async def test_shutdown_abandons_calls_it_cannot_wait_for(
    client, funded_agent, operator, container
):
    """And when it cannot wait, the money is still safe on disk.

    An abandoned call leaves the vend UNKNOWN with its naira in suspense, which
    is exactly the state reconciliation is built to resolve on the next boot.
    """
    agent = await funded_agent()
    operator.slowly_delivers(delay_seconds=5.0)

    vend_id = (await submit(client, agent, "slow-8")).json()["vend_id"]

    abandoned = await container.dispatcher.drain(timeout=0.05)

    assert abandoned == 1
    assert await _status(client, vend_id) == "UNKNOWN"
    assert await suspense_total(client) == VEND, "the money is held, not lost"
    await assert_books_balance(client)


async def _is(client: AsyncClient, vend_id: str, status: str) -> bool:
    return await _status(client, vend_id) == status
