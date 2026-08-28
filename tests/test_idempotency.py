"""Retry safety.

An agent on a bad connection retries. A mobile app retries. A load balancer
retries. None of those may vend twice or move money twice.
"""

from __future__ import annotations

import asyncio

import pytest

from src.core.money import Money
from tests.conftest import assert_books_balance, balance_of

pytestmark = pytest.mark.asyncio

VEND = Money.from_naira(500).kobo
START = Money.from_naira(10_000).kobo


def payload(agent_id: str, ref: str, amount: int = VEND, msisdn: str = "08031234567") -> dict:
    return {
        "agent_id": agent_id,
        "msisdn": msisdn,
        "amount_kobo": amount,
        "client_reference": ref,
    }


async def test_replaying_a_reference_returns_the_original_vend(client, funded_agent, operator):
    agent = await funded_agent()
    operator.always_delivers()

    first = await client.post("/vends", json=payload(agent, "ref-1"))
    second = await client.post("/vends", json=payload(agent, "ref-1"))

    assert first.status_code == 201
    assert second.status_code == 200, "a replay is not a creation"
    assert second.json()["replayed"] is True
    assert second.json()["vend_id"] == first.json()["vend_id"]

    # The operator was contacted once, and the agent was debited once.
    assert len(operator.deliver_calls) == 1
    assert await balance_of(client, agent) == START - VEND
    await assert_books_balance(client)


async def test_replay_of_an_unresolved_vend_does_not_resend(client, funded_agent, operator):
    """Retrying a timed-out vend must not become a second delivery attempt."""
    agent = await funded_agent()
    operator.silently_delivers()

    first = await client.post("/vends", json=payload(agent, "ref-timeout"))
    assert first.json()["status"] == "UNKNOWN"

    second = await client.post("/vends", json=payload(agent, "ref-timeout"))
    assert second.json()["replayed"] is True
    assert second.json()["vend_id"] == first.json()["vend_id"]

    assert len(operator.deliver_calls) == 1, "a replay must never re-deliver"
    assert await balance_of(client, agent) == START - VEND, "and must never debit twice"
    await assert_books_balance(client)


async def test_same_reference_different_amount_is_a_conflict(client, funded_agent, operator):
    """Reusing a key for a different request is a bug in the caller, not a replay."""
    agent = await funded_agent()
    operator.always_delivers()

    await client.post("/vends", json=payload(agent, "ref-1", amount=VEND))
    clash = await client.post(
        "/vends", json=payload(agent, "ref-1", amount=Money.from_naira(1000).kobo)
    )

    assert clash.status_code == 409
    assert clash.json()["code"] == "idempotency_conflict"
    assert len(operator.deliver_calls) == 1
    await assert_books_balance(client)


async def test_same_reference_different_msisdn_is_a_conflict(client, funded_agent, operator):
    agent = await funded_agent()
    operator.always_delivers()

    await client.post("/vends", json=payload(agent, "ref-1", msisdn="08031234567"))
    clash = await client.post("/vends", json=payload(agent, "ref-1", msisdn="08079999999"))

    assert clash.status_code == 409
    assert len(operator.deliver_calls) == 1
    await assert_books_balance(client)


async def test_equivalent_msisdn_formats_are_the_same_request(client, funded_agent, operator):
    """'08031234567' and '+2348031234567' are one phone, so one vend."""
    agent = await funded_agent()
    operator.always_delivers()

    first = await client.post("/vends", json=payload(agent, "ref-1", msisdn="08031234567"))
    second = await client.post("/vends", json=payload(agent, "ref-1", msisdn="+234 803 123 4567"))

    assert second.status_code == 200
    assert second.json()["vend_id"] == first.json()["vend_id"]
    assert len(operator.deliver_calls) == 1
    await assert_books_balance(client)


async def test_two_agents_may_use_the_same_reference(client, funded_agent, operator):
    """Keys are scoped per agent - two kiosks both using 'txn-1' is fine."""
    operator.always_delivers()
    a = await funded_agent("AGT-A")
    b = await funded_agent("AGT-B")

    first = await client.post("/vends", json=payload(a, "txn-1"))
    second = await client.post("/vends", json=payload(b, "txn-1"))

    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["vend_id"] != second.json()["vend_id"]
    assert await balance_of(client, a) == START - VEND
    assert await balance_of(client, b) == START - VEND
    await assert_books_balance(client)


async def test_concurrent_duplicates_create_exactly_one_vend(client, funded_agent, operator):
    """The read-then-write race, forced."""
    agent = await funded_agent()
    operator.always_delivers()

    responses = await asyncio.gather(
        *(client.post("/vends", json=payload(agent, "ref-race")) for _ in range(8))
    )

    vend_ids = {r.json()["vend_id"] for r in responses if r.status_code < 400}
    assert len(vend_ids) == 1, f"concurrent replays created {len(vend_ids)} vends"
    assert len(operator.deliver_calls) == 1, "the operator must be called once"
    assert await balance_of(client, agent) == START - VEND, "and the agent debited once"
    await assert_books_balance(client)


async def test_a_replay_of_an_in_flight_vend_reports_it_as_unresolved(
    client, funded_agent, operator
):
    """A replay is not automatically a 200.

    Found by firing 40 concurrent duplicates at a running service: 39 of them
    arrived while the first was still dispatching. Reporting those as 200 would
    let a caller that treats 200 as terminal tell the customer the airtime had
    landed before the operator had answered.
    """
    agent = await funded_agent()
    # Longer than the 0.5s test deadline, so the first request is answered while
    # the operator call is still running.
    operator.slowly_delivers(delay_seconds=1.5)

    first = await client.post("/vends", json=payload(agent, "inflight"))
    assert first.status_code == 202, "the original is unresolved"
    assert first.json()["status"] == "UNKNOWN"

    replay = await client.post("/vends", json=payload(agent, "inflight"))

    assert replay.json()["replayed"] is True
    assert replay.status_code == 202, (
        "a replay of an unresolved vend must not be reported as resolved"
    )
    assert replay.json()["vend_id"] == first.json()["vend_id"]
    assert len(operator.deliver_calls) == 1


async def test_a_replay_of_a_resolved_vend_is_200(client, funded_agent, operator):
    """Once it is settled, a replay is a plain 'here it is'."""
    agent = await funded_agent()
    operator.always_delivers()

    first = await client.post("/vends", json=payload(agent, "settled"))
    assert first.status_code == 201

    replay = await client.post("/vends", json=payload(agent, "settled"))
    assert replay.status_code == 200
    assert replay.json()["replayed"] is True
    assert replay.json()["status"] == "DELIVERED"
