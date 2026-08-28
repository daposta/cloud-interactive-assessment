"""Properties the books must satisfy no matter what the operator does.

These run a mixed workload through the service - successes, rejections,
timeouts, silent deliveries, replays, overdrafts - and then check the invariants
that make the service accountable rather than merely working.
"""

from __future__ import annotations

import pytest

from src.application.ports.operator import OperatorOutcome
from src.core.money import Money
from src.domain.ledger import (
    CASH_BANK,
    OPERATOR_PAYABLE,
    SUSPENSE_IN_FLIGHT,
    agent_float,
)
from tests.conftest import assert_books_balance, balance_of
from tests.fakes.operator import Behaviour

pytestmark = pytest.mark.asyncio

VEND = Money.from_naira(500).kobo
START = Money.from_naira(10_000).kobo


async def test_insufficient_float_is_refused_and_moves_nothing(client, funded_agent, operator):
    agent = await funded_agent("AGT-POOR", naira=100)
    operator.always_delivers()

    r = await client.post(
        "/vends",
        json={
            "agent_id": agent,
            "msisdn": "08031234567",
            "amount_kobo": Money.from_naira(500).kobo,
            "client_reference": "too-big",
        },
    )

    assert r.status_code == 402
    body = r.json()
    assert body["code"] == "insufficient_float"

    # The error must carry the numbers, not just the verdict. "Insufficient"
    # alone sends an agent to go and look; the shortfall tells them to top up.
    ctx = body["context"]
    assert ctx["available_kobo"] == Money.from_naira(100).kobo
    assert ctx["required_kobo"] == Money.from_naira(500).kobo
    assert ctx["shortfall_kobo"] == Money.from_naira(400).kobo
    assert ctx["available"] == "100.00"
    assert ctx["required"] == "500.00"
    assert ctx["shortfall"] == "400.00"
    assert ctx["remedy"] == f"POST /agents/{agent}/topup"
    assert "100.00" in body["message"] and "500.00" in body["message"]
    assert operator.deliver_calls == [], "never call the operator on money we do not have"
    assert await balance_of(client, agent) == Money.from_naira(100).kobo
    assert (await client.get("/vends")).json()["count"] == 0, "no vend record is left behind"
    await assert_books_balance(client)


async def test_float_cannot_be_spent_twice_concurrently(client, funded_agent, operator):
    """Exactly enough float for one vend; two requests race for it."""
    import asyncio

    agent = await funded_agent("AGT-TIGHT", naira=500)
    operator.always_delivers()

    responses = await asyncio.gather(
        *(
            client.post(
                "/vends",
                json={
                    "agent_id": agent,
                    "msisdn": "08031234567",
                    "amount_kobo": VEND,
                    "client_reference": f"race-{i}",
                },
            )
            for i in range(4)
        )
    )

    accepted = [r for r in responses if r.status_code < 400]
    assert len(accepted) == 1, "the same naira must not fund two vends"
    assert await balance_of(client, agent) == 0
    await assert_books_balance(client)


async def test_books_balance_under_a_mixed_workload(client, funded_agent, operator):
    """Every operator behaviour in one run; the ledger still balances."""
    agent = await funded_agent("AGT-MIX", naira=50_000)

    operator.always_delivers()
    for i in range(3):
        await client.post("/vends", json=_vend(agent, f"ok-{i}"))

    operator.always_rejects()
    for i in range(2):
        await client.post("/vends", json=_vend(agent, f"bad-{i}"))

    operator.always_times_out()
    stays_unknown = [
        (await client.post("/vends", json=_vend(agent, f"unknown-{i}"))).json()["vend_id"]
        for i in range(2)
    ]
    # Pin these two so they stay ambiguous even after the default changes below.
    # They are the population that must still be holding money at the end.
    for vend_id in stays_unknown:
        operator.override(
            vend_id,
            Behaviour(
                on_deliver=OperatorOutcome.unknown("read timeout", code="timeout"),
                on_query=OperatorOutcome.unknown("still processing", code="timeout"),
                actually_delivered=False,
            ),
        )

    operator.silently_delivers()
    for i in range(2):
        await client.post("/vends", json=_vend(agent, f"silent-{i}"))

    # Replays of everything submitted so far.
    for ref in ("ok-0", "bad-0", "unknown-0", "silent-0"):
        await client.post("/vends", json=_vend(agent, ref))

    await client.post("/ops/reconcile")
    await assert_books_balance(client)

    tb = (await client.get("/ops/trial-balance")).json()
    balances = {a["account"]: a["balance_kobo"] for a in tb["accounts"]}

    delivered = 3 + 2  # 3 clean successes + 2 silent deliveries found by reconcile
    unresolved = 2  # the two that stayed ambiguous

    assert balances[OPERATOR_PAYABLE] == delivered * VEND
    assert balances[SUSPENSE_IN_FLIGHT] == unresolved * VEND
    assert balances[CASH_BANK] == Money.from_naira(50_000).kobo
    assert (
        balances[agent_float(agent)]
        == Money.from_naira(50_000).kobo - (delivered + unresolved) * VEND
    )

    # The accounting identity: what we hold equals what we owe.
    assert balances[CASH_BANK] == (
        balances[agent_float(agent)] + balances[SUSPENSE_IN_FLIGHT] + balances[OPERATOR_PAYABLE]
    )


async def test_every_naira_is_in_exactly_one_place(client, funded_agent, operator):
    """No vend's money is ever in two accounts, or in none."""
    agent = await funded_agent("AGT-TRACE", naira=5_000)
    operator.silently_delivers()

    vend_id = (await client.post("/vends", json=_vend(agent, "trace-1"))).json()["vend_id"]

    # Ambiguous: the money is in suspense, and nowhere else.
    audit = (await client.get(f"/vends/{vend_id}/audit")).json()
    reasons = [e["reason"] for e in audit["ledger_entries"]]
    assert reasons.count("VEND_RESERVED") == 2
    assert "VEND_DELIVERED" not in reasons and "VEND_REFUNDED" not in reasons

    await client.post(f"/ops/vends/{vend_id}/reconcile")

    # Resolved: settled exactly once, and never also refunded.
    audit = (await client.get(f"/vends/{vend_id}/audit")).json()
    reasons = [e["reason"] for e in audit["ledger_entries"]]
    assert reasons.count("VEND_DELIVERED") == 2
    assert "VEND_REFUNDED" not in reasons, "a vend may be settled or refunded, never both"

    # Each transfer's two legs cancel out across accounts.
    net = sum(
        e["amount_kobo"] if e["side"] == "DEBIT" else -e["amount_kobo"]
        for e in audit["ledger_entries"]
    )
    assert net == 0
    await assert_books_balance(client)


def _vend(agent_id: str, ref: str, amount: int = VEND) -> dict:
    return {
        "agent_id": agent_id,
        "msisdn": "08031234567",
        "amount_kobo": amount,
        "client_reference": ref,
    }
