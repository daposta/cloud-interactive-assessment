"""Recovering from a process that died mid-vend.

Each test reconstructs the exact committed state a crash leaves on disk at a
specific instant, then asserts the reconciler does the right - and only the
right - thing with it.

The distinction being tested is the one that keeps us honest:

    died before the operator was called  -> provably not delivered -> send it
    died while the operator was called   -> maybe delivered       -> ask, never resend
"""

from __future__ import annotations

import pytest

from src.core.ids import new_id
from src.core.money import Money
from src.domain import ledger as rules
from src.domain.vend import VendStatus
from src.infrastructure.db.session import session_scope
from src.infrastructure.projections.read_models import project_vend
from src.infrastructure.repositories import ledger as ledger_repo
from src.infrastructure.repositories import vends as vends_repo
from tests.conftest import assert_books_balance, balance_of, suspense_total

pytestmark = pytest.mark.asyncio

VEND = Money.from_naira(500).kobo
START = Money.from_naira(10_000).kobo


async def crashed_vend(container, agent_id: str, status: VendStatus) -> str:
    """Recreate what is on disk after a crash at a given point.

    Both crash points share the same committed money movement - the float has
    already been reserved into suspense - and differ only in how far the vend
    status got before the process died.
    """
    vend_id = new_id("vend")
    async with session_scope(container.sessionmaker) as session:
        row = await vends_repo.create(
            session,
            vend_id=vend_id,
            agent_id=agent_id,
            msisdn="2348031234567",
            amount=Money(VEND),
            client_reference=f"crash-{vend_id}",
        )
        await ledger_repo.post(session, rules.reserve_for_vend(agent_id, Money(VEND), vend_id))
        if status is VendStatus.DISPATCHING:
            await vends_repo.transition(session, row, VendStatus.DISPATCHING)
        await project_vend(session, row)
    return vend_id


async def test_crash_before_dispatch_is_finished_not_abandoned(
    client, funded_agent, operator, container
):
    """PENDING on disk means the operator was provably never called.

    The DISPATCHING marker is committed before the network call, so its absence
    is proof. Completing the vend is safe and is what the agent asked for.
    """
    agent = await funded_agent()
    operator.always_delivers("OP-RECOVERED")
    vend_id = await crashed_vend(container, agent, VendStatus.PENDING)

    assert await suspense_total(client) == VEND, "the reservation survived the crash"

    result = (await client.post("/ops/reconcile")).json()
    assert result["examined"] == 1
    assert result["results"][0]["action"] == "dispatched"

    vend = (await client.get(f"/vends/{vend_id}")).json()
    assert vend["status"] == "DELIVERED"
    assert operator.deliveries_for(vend_id) == 1
    assert await suspense_total(client) == 0
    assert await balance_of(client, agent) == START - VEND
    await assert_books_balance(client)


async def test_crash_during_dispatch_is_queried_never_resent(
    client, funded_agent, operator, container
):
    """DISPATCHING on disk means the vend may already have been delivered.

    Re-sending would risk vending the customer's airtime twice at our expense.
    The only safe move is to ask.
    """
    agent = await funded_agent()
    operator.silently_delivers("OP-WAS-DELIVERED")
    vend_id = await crashed_vend(container, agent, VendStatus.DISPATCHING)

    result = (await client.post("/ops/reconcile")).json()
    assert result["results"][0]["action"] == "queried"

    vend = (await client.get(f"/vends/{vend_id}")).json()
    assert vend["status"] == "DELIVERED", "the query found the delivery that really happened"

    assert operator.deliveries_for(vend_id) == 0, "a possible delivery must never be re-sent"
    assert operator.query_calls == [vend_id]
    assert await suspense_total(client) == 0
    assert await balance_of(client, agent) == START - VEND, "settled, not refunded"
    await assert_books_balance(client)


async def test_crash_during_dispatch_that_never_happened_is_refunded(
    client, funded_agent, operator, container
):
    """Same crash, opposite truth: the query proves nothing was delivered."""
    agent = await funded_agent()
    operator.ambiguous_then_confirms_failure()
    vend_id = await crashed_vend(container, agent, VendStatus.DISPATCHING)

    await client.post("/ops/reconcile")

    vend = (await client.get(f"/vends/{vend_id}")).json()
    assert vend["status"] == "FAILED"
    assert operator.deliveries_for(vend_id) == 0
    assert await balance_of(client, agent) == START, "the agent is made whole"
    assert await suspense_total(client) == 0
    await assert_books_balance(client)


async def test_recovery_is_itself_idempotent(client, funded_agent, operator, container):
    """Two workers sweeping at once must not resolve the same vend twice."""
    agent = await funded_agent()
    operator.silently_delivers()
    vend_id = await crashed_vend(container, agent, VendStatus.DISPATCHING)

    await client.post("/ops/reconcile")
    second = (await client.post("/ops/reconcile")).json()

    assert second["examined"] == 0, "a resolved vend is no longer outstanding"
    entries = (await client.get(f"/vends/{vend_id}/audit")).json()["ledger_entries"]
    settlements = [e for e in entries if e["reason"] == "VEND_DELIVERED"]
    assert len(settlements) == 2, "exactly one settlement transfer, two legs"
    assert await balance_of(client, agent) == START - VEND
    await assert_books_balance(client)
