"""The three operator outcomes, and what each one does to the books."""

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


async def test_delivered_settles_and_debits_the_agent(client, funded_agent, operator):
    agent = await funded_agent()
    operator.always_delivers()

    r = await submit(client, agent, "ref-1")
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "DELIVERED"

    assert await balance_of(client, agent) == START - VEND
    assert await suspense_total(client) == 0, "settled vends must not leave money in suspense"

    tb = (await client.get("/ops/trial-balance")).json()
    payable = next(a for a in tb["accounts"] if a["account"] == "operator_payable")
    assert payable["balance_kobo"] == VEND
    await assert_books_balance(client)


async def test_rejection_path_returns_every_naira(client, funded_agent, operator):
    agent = await funded_agent()
    operator.always_rejects("INVALID_MSISDN")

    r = await submit(client, agent, "ref-fail")
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "FAILED"

    assert await balance_of(client, agent) == START, "a confirmed failure must refund in full"
    assert await suspense_total(client) == 0
    await assert_books_balance(client)


async def test_unknown_holds_the_money_and_refunds_nothing(client, funded_agent, operator):
    """The core guarantee. An ambiguous operator must not move money either way."""
    agent = await funded_agent()
    operator.always_times_out()

    r = await submit(client, agent, "ref-unknown")
    assert r.status_code == 202, "an unresolved outcome must not be reported as success"
    assert r.json()["status"] == "UNKNOWN"

    # The agent has been debited...
    assert await balance_of(client, agent) == START - VEND
    # ...and the money is parked where it can be seen and counted.
    assert await suspense_total(client) == VEND

    report = (await client.get("/ops/suspense")).json()
    assert report["unresolved_vend_count"] == 1
    assert report["by_status"]["UNKNOWN"]["amount_kobo"] == VEND
    await assert_books_balance(client)


async def test_amount_discrepancy_is_flagged_not_swallowed(client, funded_agent, operator):
    agent = await funded_agent()
    operator.delivers_wrong_amount(Money.from_naira(100))

    r = await submit(client, agent, "ref-mismatch")
    vend = (await client.get(f"/vends/{r.json()['vend_id']}")).json()

    assert vend["status"] == "DELIVERED"
    assert "100.00" in (vend["last_error"] or ""), "the discrepancy must be recorded"
    await assert_books_balance(client)
