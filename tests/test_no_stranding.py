"""Every vend reaches a terminal state, or sits somewhere with a way out.

The requirement is that nothing is stranded. These tests take it literally:
they walk every state, drive a mixed workload of every operator failure shape,
and assert that at no point does a vend exist which neither the reconciler will
claim nor a human is shown.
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


async def submit(client, agent_id: str, ref: str):
    return await client.post(
        "/vends",
        json={
            "agent_id": agent_id,
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": ref,
        },
    )


# -- the structural guarantee --------------------------------------------
def test_every_vend_state_is_terminal_or_has_a_named_route():
    """No state may exist that is neither an ending nor a route to one."""
    from src.application.queries.accounts import _AUTOMATIC, _BY_HAND

    for status in VendStatus:
        routed = status.value in _AUTOMATIC or status.value in _BY_HAND
        assert status.is_terminal or routed, (
            f"{status.value} is neither terminal nor routed to a resolution mechanism"
        )

    # And the two routes must not overlap - one owner per state.
    assert not (_AUTOMATIC & _BY_HAND)


async def test_nothing_is_stranded_under_every_failure_shape(client, funded_agent, operator):
    """Drive one vend into each outcome, then assert the invariant holds."""
    agent = await funded_agent(naira=100_000)

    operator.always_delivers()
    await submit(client, agent, "s-delivered")

    operator.always_rejects()
    await submit(client, agent, "s-failed")

    operator.always_times_out()
    ambiguous = (await submit(client, agent, "s-unknown")).json()["vend_id"]

    operator.silently_delivers()
    await submit(client, agent, "s-silent")

    operator.slowly_delivers(delay_seconds=5.0)
    await submit(client, agent, "s-slow")

    # Exhaust one vend into manual review.
    operator.always_times_out()
    for _ in range(5):
        await client.post(f"/ops/vends/{ambiguous}/reconcile")

    check = (await client.get("/ops/stranded")).json()
    assert check["every_vend_has_a_path_forward"] is True, check["stranded"]
    assert check["stranded_count"] == 0

    # Everything unresolved is in a state one of the two routes owns.
    owned = set(check["routes"]["automatic_reconciliation"]) | set(
        check["routes"]["human_resolution"]
    )
    assert set(check["unresolved_by_status"]) <= owned


# -- the escalation backstop ---------------------------------------------
async def test_a_vend_that_burns_its_budget_is_escalated_not_retried_forever(
    client, funded_agent, operator, container
):
    """The stranding this design could otherwise produce, closed.

    A vend whose attempts are already spent must go to a human on the next
    touch, whatever state it is in - not go round the loop again.
    """
    agent = await funded_agent()
    operator.always_times_out()

    # Craft a vend that has spent its budget while still DISPATCHING: the shape
    # a repeatedly-failing dispatch would leave behind.
    vend_id = new_id("vend")
    async with session_scope(container.sessionmaker) as session:
        row = await vends_repo.create(
            session,
            vend_id=vend_id,
            agent_id=agent,
            msisdn="2348031234567",
            amount=Money(VEND),
            client_reference="burnt",
        )
        await ledger_repo.post(session, rules.reserve_for_vend(agent, Money(VEND), vend_id))
        await vends_repo.transition(session, row, VendStatus.DISPATCHING)
        for _ in range(container.settings.reconcile_max_attempts):
            await vends_repo.record_attempt(session, row)
        await project_vend(session, row)

    result = (await client.post(f"/ops/vends/{vend_id}/reconcile")).json()

    assert result["action"] == "escalated"
    assert result["status"] == "MANUAL_REVIEW"
    assert operator.query_calls == [], "an exhausted vend is escalated, not queried again"

    # The money is still held and now visible to a human.
    assert await suspense_total(client) == VEND
    queue = (await client.get("/ops/review-queue")).json()
    assert queue["count"] == 1
    assert queue["items"][0]["vend_id"] == vend_id
    await assert_books_balance(client)


async def test_every_reconciliation_touch_spends_budget(client, funded_agent, operator):
    """Including the dispatch path.

    Attempts used to be counted only on the query path, so a vend that kept
    failing before its state changed never escalated. Now every touch counts.
    """
    agent = await funded_agent()
    operator.always_times_out()
    vend_id = (await submit(client, agent, "budget")).json()["vend_id"]

    seen = []
    for _ in range(3):
        await client.post(f"/ops/vends/{vend_id}/reconcile")
        seen.append((await client.get(f"/vends/{vend_id}")).json()["reconcile_attempts"])

    assert seen == [1, 2, 3], f"attempts did not increase monotonically: {seen}"
    assert (await client.get(f"/vends/{vend_id}")).json()["status"] == "MANUAL_REVIEW"


async def test_forcing_a_parked_vend_does_not_spend_budget(client, funded_agent, operator):
    """A human re-asking the operator is a deliberate act, not a failed attempt."""
    agent = await funded_agent()
    operator.always_times_out()
    vend_id = (await submit(client, agent, "parked")).json()["vend_id"]
    for _ in range(4):
        await client.post(f"/ops/vends/{vend_id}/reconcile")

    parked = (await client.get(f"/vends/{vend_id}")).json()
    assert parked["status"] == "MANUAL_REVIEW"
    attempts_when_parked = parked["reconcile_attempts"]

    await client.post(f"/ops/vends/{vend_id}/reconcile")
    after = (await client.get(f"/vends/{vend_id}")).json()

    assert after["reconcile_attempts"] == attempts_when_parked
    assert after["status"] == "MANUAL_REVIEW"


# -- the door left open ---------------------------------------------------
async def test_the_review_queue_carries_what_is_needed_to_resolve(client, funded_agent, operator):
    """A human should not have to go digging to settle a parked vend."""
    agent = await funded_agent()
    operator.always_times_out()
    vend_id = (await submit(client, agent, "queue-1")).json()["vend_id"]
    for _ in range(4):
        await client.post(f"/ops/vends/{vend_id}/reconcile")

    queue = (await client.get("/ops/review-queue")).json()

    assert queue["count"] == 1
    assert queue["total_held_kobo"] == VEND
    assert queue["resolve_with"] == "POST /ops/vends/{vend_id}/resolve"

    item = queue["items"][0]
    assert item["vend_id"] == vend_id
    assert item["msisdn"] == "2348031234567", "the number to check with the operator"
    assert item["amount"] == "500.00"
    assert item["attempts"] >= 1
    assert item["last_error"], "why the automatic path gave up"
    assert item["audit"] == f"/vends/{vend_id}/audit"


async def test_the_queue_empties_when_a_human_resolves(client, funded_agent, operator):
    """End to end: the door is open and leads somewhere."""
    agent = await funded_agent()
    operator.always_times_out()
    vend_id = (await submit(client, agent, "queue-2")).json()["vend_id"]
    for _ in range(4):
        await client.post(f"/ops/vends/{vend_id}/reconcile")

    assert (await client.get("/ops/review-queue")).json()["count"] == 1

    await client.post(
        f"/ops/vends/{vend_id}/resolve",
        json={
            "resolution": "DELIVERED",
            "actor": "ops.chinedu",
            "note": "Operator settlement file line 4471 shows this vend delivered",
        },
    )

    assert (await client.get("/ops/review-queue")).json()["count"] == 0
    assert await suspense_total(client) == 0
    assert await balance_of(client, agent) == START - VEND
    assert (await client.get("/ops/stranded")).json()["every_vend_has_a_path_forward"] is True
    await assert_books_balance(client)


async def test_no_unresolved_vend_ever_lacks_an_owner(client, funded_agent, operator):
    """Sampled after every step of a long mixed run, not just at the end."""
    agent = await funded_agent(naira=200_000)
    behaviours = [
        operator.always_delivers,
        operator.always_rejects,
        operator.always_times_out,
        operator.silently_delivers,
        operator.ambiguous_then_confirms_failure,
    ]

    for i, behaviour in enumerate(behaviours):
        behaviour()
        await submit(client, agent, f"mixed-{i}")
        await client.post("/ops/reconcile")

        check = (await client.get("/ops/stranded")).json()
        assert check["every_vend_has_a_path_forward"] is True, (
            f"stranded after step {i}: {check['stranded']}"
        )
        await assert_books_balance(client)


# -- the automatic path, not just the force endpoint ---------------------
async def test_the_background_sweep_escalates_and_then_lets_go(
    client, funded_agent, operator, container
):
    """Escalation must work on the path that actually runs in production.

    Everything else here drives reconciliation by hand. This drives the sweep,
    because that is what runs unattended, and then asserts the sweep *stops*
    claiming the vend once a human owns it - otherwise the sweeper and the
    person would both be working the same naira.
    """
    agent = await funded_agent()
    operator.always_times_out()
    vend_id = (await submit(client, agent, "swept")).json()["vend_id"]

    max_attempts = container.settings.reconcile_max_attempts
    for _ in range(max_attempts + 1):
        await client.post("/ops/reconcile")

    vend = (await client.get(f"/vends/{vend_id}")).json()
    assert vend["status"] == "MANUAL_REVIEW", "the sweep never escalated it"

    # And now the sweeper leaves it alone: it belongs to a person.
    before = len(operator.query_calls)
    swept = (await client.post("/ops/reconcile")).json()
    assert swept["examined"] == 0
    assert len(operator.query_calls) == before, "the sweeper kept working a parked vend"

    assert await suspense_total(client) == VEND
    await assert_books_balance(client)


async def test_the_failure_shape_is_a_value_not_prose(client, funded_agent, operator):
    """'Which one problem is holding up these vends' must be a GROUP BY.

    The shape is stored in its own column so an incident can be counted, not
    grepped out of an error message.
    """
    agent = await funded_agent(naira=100_000)
    operator.always_times_out()

    vend_ids = [(await submit(client, agent, f"shape-{i}")).json()["vend_id"] for i in range(3)]

    for vend_id in vend_ids:
        assert (await client.get(f"/vends/{vend_id}")).json()["last_failure_shape"] == (
            "response_timeout"
        )

    report = (await client.get("/ops/suspense")).json()
    assert report["by_failure_shape"] == {"response_timeout": {"count": 3, "amount_kobo": 3 * VEND}}

    # Once parked, the review queue groups the same way.
    for vend_id in vend_ids:
        for _ in range(4):
            await client.post(f"/ops/vends/{vend_id}/reconcile")

    queue = (await client.get("/ops/review-queue")).json()
    assert queue["by_failure_shape"]["response_timeout"]["count"] == 3
    assert queue["items"][0]["failure_shape"] == "response_timeout"
    await assert_books_balance(client)


async def test_a_delivered_vend_carries_no_outstanding_failure(client, funded_agent, operator):
    """The shape is cleared on resolution, so the queue never shows stale problems."""
    agent = await funded_agent()
    operator.silently_delivers()
    vend_id = (await submit(client, agent, "cleared")).json()["vend_id"]

    assert (await client.get(f"/vends/{vend_id}")).json()["last_failure_shape"] is not None

    await client.post(f"/ops/vends/{vend_id}/reconcile")

    vend = (await client.get(f"/vends/{vend_id}")).json()
    assert vend["status"] == "DELIVERED"
    assert vend["last_failure_shape"] is None
    assert (await client.get("/ops/suspense")).json()["by_failure_shape"] == {}
