"""The USSD channel.

Every test here is a failure mode seen on live short codes: the gateway resends
a callback whose response it did not get, a subscriber taps *Confirm* twice
because nothing happened fast enough, an operator takes longer than the session
is allowed to last.

The property that matters throughout: **one session produces at most one vend.**
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from src.core.money import Money
from src.domain import ussd as menu
from tests.conftest import assert_books_balance

pytestmark = pytest.mark.asyncio

VEND = Money.from_naira(500).kobo
SUBSCRIBER = "2348031234567"
RECIPIENT = "08079998877"
AGENT = f"MSISDN-{SUBSCRIBER}"


def callback(session_id: str, text: str, phone: str = SUBSCRIBER) -> dict:
    return {
        "sessionId": session_id,
        "serviceCode": "*384#",
        "phoneNumber": phone,
        "text": text,
    }


async def ussd(client, session_id: str, text: str, phone: str = SUBSCRIBER):
    return await client.post("/ussd", data=callback(session_id, text, phone))


@pytest_asyncio.fixture
async def subscriber(client):
    """A subscriber whose MSISDN-derived account holds float."""
    await client.post("/agents", json={"agent_id": AGENT, "name": "Subscriber"})
    await client.post(f"/agents/{AGENT}/topup", json={"amount_kobo": Money.from_naira(10_000).kobo})
    return AGENT


WALK = ["", "1", f"1*{RECIPIENT}", f"1*{RECIPIENT}*500"]
CONFIRM = f"1*{RECIPIENT}*500*1"


async def walk_to_confirm(client, session_id: str):
    for text in WALK:
        r = await ussd(client, session_id, text)
        assert r.status_code == 200
        assert r.text.startswith("CON "), r.text


# -- the gateway contract -------------------------------------------------
async def test_the_reply_is_plain_text_and_always_200(client, subscriber, operator):
    operator.always_delivers()
    r = await ussd(client, "s-1", "")

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text.startswith("CON ")


async def test_a_refusal_is_still_200_with_an_END_body(client, operator):
    """A 4xx would show the subscriber a network error instead of our words."""
    for text in WALK:
        await ussd(client, "s-unreg", text, phone="2349011111111")
    r = await ussd(client, "s-unreg", CONFIRM, phone="2349011111111")

    assert r.status_code == 200
    assert r.text.startswith("END ")
    assert "not registered" in r.text


async def test_a_lost_session_is_rebuilt_from_the_gateways_history(client, subscriber, operator):
    """A restart mid-flow must not drop the subscriber back to the main menu.

    The gateway carries the whole input history on every callback, so the
    position is recoverable. Only the position - whether a vend already
    happened is never inferred from text.
    """
    operator.always_delivers()

    # No prior callbacks for this session id: the service has never seen it.
    r = await ussd(client, "s-lost", f"1*{RECIPIENT}*500")

    assert r.text.startswith("CON ")
    assert "Confirm" in r.text, "should have resumed at the confirm screen"

    done = await ussd(client, "s-lost", CONFIRM)
    assert "Airtime sent" in done.text
    assert (await client.get("/vends")).json()["count"] == 1
    await assert_books_balance(client)


async def test_the_menu_walks_to_a_delivered_vend(client, subscriber, operator):
    operator.always_delivers("OP-USSD-1")
    await walk_to_confirm(client, "s-walk")

    r = await ussd(client, "s-walk", CONFIRM)
    assert r.text.startswith("END ")
    assert "Airtime sent" in r.text
    assert "500.00" in r.text

    listing = (await client.get("/vends")).json()
    assert listing["count"] == 1
    assert listing["vends"][0]["status"] == "DELIVERED"
    await assert_books_balance(client)


# -- THE property: one session, one vend ---------------------------------
async def test_a_gateway_retry_of_confirm_does_not_vend_twice(client, subscriber, operator):
    """The gateway resends a callback whose response it never received."""
    operator.always_delivers()
    await walk_to_confirm(client, "s-retry")

    first = await ussd(client, "s-retry", CONFIRM)
    retry = await ussd(client, "s-retry", CONFIRM)

    assert first.text == retry.text, "a retry must get the same screen"
    assert (await client.get("/vends")).json()["count"] == 1
    assert len(operator.deliver_calls) == 1
    await assert_books_balance(client)


async def test_a_double_tapped_confirm_does_not_vend_twice(client, subscriber, operator):
    """Two identical callbacks in flight at once - the subscriber tapped twice."""
    operator.slowly_delivers(delay_seconds=0.3)
    await walk_to_confirm(client, "s-tap")

    a, b = await asyncio.gather(ussd(client, "s-tap", CONFIRM), ussd(client, "s-tap", CONFIRM))

    assert a.status_code == b.status_code == 200
    assert (await client.get("/vends")).json()["count"] == 1, "a double tap vended twice"
    assert len(operator.deliver_calls) == 1
    await assert_books_balance(client)


@pytest.mark.parametrize("taps", [3, 5, 8])
async def test_many_rapid_taps_still_produce_one_vend(client, subscriber, operator, taps):
    operator.slowly_delivers(delay_seconds=0.25)
    await walk_to_confirm(client, "s-many")

    await asyncio.gather(*(ussd(client, "s-many", CONFIRM) for _ in range(taps)))

    assert (await client.get("/vends")).json()["count"] == 1
    assert len(operator.deliver_calls) == 1
    await assert_books_balance(client)


async def test_every_callback_retried_still_produces_one_vend(client, subscriber, operator):
    """The gateway repeating itself at every step, not just the last."""
    operator.always_delivers()
    for text in [*WALK, CONFIRM]:
        first = await ussd(client, "s-all", text)
        again = await ussd(client, "s-all", text)
        assert first.text == again.text, f"replay differed at {text!r}"

    assert (await client.get("/vends")).json()["count"] == 1
    assert len(operator.deliver_calls) == 1
    await assert_books_balance(client)


async def test_two_sessions_from_one_subscriber_are_separate_vends(client, subscriber, operator):
    """Idempotency is per session, not per subscriber - a second dial is a second vend."""
    operator.always_delivers()
    for sid in ("s-a", "s-b"):
        await walk_to_confirm(client, sid)
        assert (await ussd(client, sid, CONFIRM)).text.startswith("END ")

    assert (await client.get("/vends")).json()["count"] == 2
    assert len(operator.deliver_calls) == 2
    await assert_books_balance(client)


# -- the eight seconds ----------------------------------------------------
async def test_a_slow_operator_does_not_cost_the_subscriber_the_session(
    client, subscriber, operator
):
    """We stop waiting; we do not stop the vend."""
    operator.slowly_delivers(delay_seconds=2.0)  # the test deadline is 0.5s
    await walk_to_confirm(client, "s-slow")

    loop = asyncio.get_running_loop()
    started = loop.time()
    r = await ussd(client, "s-slow", CONFIRM)
    elapsed = loop.time() - started

    assert elapsed < 1.5, f"the subscriber waited {elapsed:.2f}s"
    assert r.text.startswith("END ")
    assert "held" in r.text and "SMS" in r.text
    assert "Do not try again" in r.text
    # Never claimed delivered, never claimed failed.
    assert "sent to" not in r.text and "not been charged" not in r.text


async def test_the_held_money_is_visible_and_the_vend_resolves_itself(client, subscriber, operator):
    operator.slowly_delivers(delay_seconds=0.8)
    await walk_to_confirm(client, "s-held")
    await ussd(client, "s-held", CONFIRM)

    suspense = (await client.get("/ops/suspense")).json()
    assert suspense["suspense_balance_kobo"] == VEND, "the money must be held, not lost"

    vend_id = (await client.get("/vends")).json()["vends"][0]["vend_id"]
    for _ in range(100):
        if (await client.get(f"/vends/{vend_id}")).json()["status"] == "DELIVERED":
            break
        await asyncio.sleep(0.05)

    assert (await client.get(f"/vends/{vend_id}")).json()["status"] == "DELIVERED"
    assert (await client.get("/ops/suspense")).json()["suspense_balance_kobo"] == 0
    assert len(operator.deliver_calls) == 1
    await assert_books_balance(client)


async def test_a_retry_during_the_held_window_is_not_a_second_vend(client, subscriber, operator):
    """The worst timing: the gateway retries while the operator is still working."""
    operator.slowly_delivers(delay_seconds=1.0)
    await walk_to_confirm(client, "s-race")

    a, b, c = await asyncio.gather(
        ussd(client, "s-race", CONFIRM),
        ussd(client, "s-race", CONFIRM),
        ussd(client, "s-race", CONFIRM),
    )

    assert all(r.text.startswith("END ") for r in (a, b, c))
    assert (await client.get("/vends")).json()["count"] == 1
    assert len(operator.deliver_calls) == 1
    await assert_books_balance(client)


# -- the operator says no -------------------------------------------------
async def test_a_rejected_vend_tells_the_subscriber_they_were_not_charged(
    client, subscriber, operator
):
    operator.always_rejects()
    await walk_to_confirm(client, "s-reject")

    r = await ussd(client, "s-reject", CONFIRM)
    assert "not been charged" in r.text

    balance = (await client.get(f"/agents/{AGENT}/balance")).json()
    assert balance["available_kobo"] == Money.from_naira(10_000).kobo, "refund incomplete"
    await assert_books_balance(client)


# -- input the subscriber gets wrong -------------------------------------
async def test_a_mistyped_number_re_prompts_rather_than_ending(client, subscriber):
    await ussd(client, "s-bad", "")
    await ussd(client, "s-bad", "1")

    r = await ussd(client, "s-bad", "1*abcdef")
    assert r.text.startswith("CON "), "a mistyped digit must not cost the whole session"
    assert "valid number" in r.text


@pytest.mark.parametrize("entry", ["abc", "0", "-5", "12.5", ""])
async def test_a_bad_amount_re_prompts(client, subscriber, entry):
    for text in ["", "1", f"1*{RECIPIENT}"]:
        await ussd(client, "s-amt", text)

    r = await ussd(client, "s-amt", f"1*{RECIPIENT}*{entry}")
    assert r.text.startswith("CON ")
    assert (await client.get("/vends")).json()["count"] == 0


async def test_cancelling_charges_nothing(client, subscriber, operator):
    operator.always_delivers()
    await walk_to_confirm(client, "s-cancel")

    r = await ussd(client, "s-cancel", f"1*{RECIPIENT}*500*2")
    assert r.text.startswith("END ")
    assert "Cancelled" in r.text
    assert (await client.get("/vends")).json()["count"] == 0
    assert operator.deliver_calls == []


async def test_an_unknown_main_menu_choice_ends_politely(client, subscriber):
    await ussd(client, "s-menu", "")
    r = await ussd(client, "s-menu", "9")
    assert r.text.startswith("END ")
    assert "not an option" in r.text


async def test_the_balance_option_reads_the_ledger(client, subscriber):
    await ussd(client, "s-bal", "")
    r = await ussd(client, "s-bal", "2")
    assert r.text.startswith("END ")
    assert "10000.00" in r.text


async def test_an_unregistered_subscriber_is_told_so(client, operator):
    for text in WALK:
        await ussd(client, "s-nope", text, phone="2349011111111")
    r = await ussd(client, "s-nope", CONFIRM, phone="2349011111111")

    assert r.text.startswith("END ")
    assert "not registered" in r.text
    assert operator.deliver_calls == []


async def test_a_subscriber_without_enough_float_is_told_the_number(client, operator):
    await client.post("/agents", json={"agent_id": "MSISDN-2349022222222", "name": "Poor"})
    await client.post("/agents/MSISDN-2349022222222/topup", json={"amount_kobo": 10_000})

    for text in WALK:
        await ussd(client, "s-poor", text, phone="2349022222222")
    r = await ussd(client, "s-poor", CONFIRM, phone="2349022222222")

    assert r.text.startswith("END ")
    assert "100.00" in r.text and "500.00" in r.text, "tell them the shortfall, not just 'no'"
    assert operator.deliver_calls == []


# -- walking away ---------------------------------------------------------
async def test_an_expired_session_ends_rather_than_silently_restarting(
    client, subscriber, container
):
    """Showing a main menu to someone who thought they were confirming is worse."""
    from src.infrastructure.db.session import session_scope
    from src.infrastructure.repositories import ussd_sessions

    await walk_to_confirm(client, "s-exp")

    async with session_scope(container.sessionmaker) as session:
        row = await ussd_sessions.get(session, "s-exp")
        row.expires_at = row.created_at  # already in the past

    r = await ussd(client, "s-exp", CONFIRM)
    assert r.text.startswith("END ")
    assert "timed out" in r.text
    assert (await client.get("/vends")).json()["count"] == 0, "an expired session vended"


async def test_abandoned_sessions_are_purged(client, subscriber, container):
    from src.infrastructure.db.session import session_scope
    from src.infrastructure.repositories import ussd_sessions

    await ussd(client, "s-gone", "")
    async with session_scope(container.sessionmaker) as session:
        row = await ussd_sessions.get(session, "s-gone")
        row.expires_at = row.created_at

    async with session_scope(container.sessionmaker) as session:
        purged = await ussd_sessions.purge_expired(session)
    assert purged == 1

    async with session_scope(container.sessionmaker) as session:
        assert await ussd_sessions.get(session, "s-gone") is None


# -- the state machine on its own ----------------------------------------
def test_the_machine_needs_no_database_to_be_checked():
    state = menu.SessionState()
    for text in ["", "1", f"1*{RECIPIENT}", f"1*{RECIPIENT}*500"]:
        t = menu.advance(state, text, SUBSCRIBER)
        state = t.state
        assert t.prompt.kind is menu.Reply.CON
        assert t.vend is None

    final = menu.advance(state, CONFIRM, SUBSCRIBER)
    assert final.prompt.kind is menu.Reply.END
    assert final.vend == menu.VendIntent(msisdn="2348079998877", amount=Money.from_naira(500))
    assert final.state.step is menu.Step.DONE
