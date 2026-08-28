"""Logging, tested as a feature rather than assumed.

The requirement is that someone else, at three in the morning, can work out what
happened to a specific transaction. That is a property worth asserting: it
breaks silently the moment a handler stops binding context, and nobody notices
until the night they need it.
"""

from __future__ import annotations

import json
import logging

import pytest

from src.core.logging import JsonFormatter, TextFormatter, bound, configure_logging, mask_msisdn
from src.core.money import Money

VEND = Money.from_naira(500).kobo


@pytest.fixture
def captured(caplog):
    caplog.set_level(logging.INFO)
    return caplog


# -- the context machinery -----------------------------------------------
def test_bound_fields_land_on_every_record_underneath():
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    configure_logging("INFO", "text")
    handler = Capture()
    from src.core.logging import ContextFilter

    handler.addFilter(ContextFilter())
    logging.getLogger().addHandler(handler)
    try:
        with bound(request_id="req_1"):
            logging.getLogger("t").info("outer")
            with bound(vend_id="vnd_1"):
                logging.getLogger("t").info("inner")
        logging.getLogger("t").info("after")
    finally:
        logging.getLogger().removeHandler(handler)

    outer, inner, after = records
    assert outer.request_id == "req_1" and not hasattr(outer, "vend_id")
    # Nesting merges rather than replaces: the request id survives.
    assert inner.request_id == "req_1" and inner.vend_id == "vnd_1"
    assert not hasattr(after, "request_id"), "context must not leak past its block"


def test_none_values_are_not_rendered():
    """`failure_shape=None` on a healthy vend is noise, and noise stops people reading."""
    record = logging.LogRecord("t", logging.INFO, "", 0, "settled", (), None)
    record.failure_shape = None
    record.vend_id = "vnd_1"

    assert "failure_shape" not in TextFormatter().format(record)
    assert "failure_shape" not in json.loads(JsonFormatter().format(record))


def test_json_lines_are_one_valid_object_each():
    record = logging.LogRecord("vending", logging.WARNING, "", 0, "held", (), None)
    record.vend_id = "vnd_1"
    record.amount_kobo = VEND

    payload = json.loads(JsonFormatter().format(record))
    assert payload["event"] == "held"
    assert payload["level"] == "WARNING"
    assert payload["vend_id"] == "vnd_1"
    assert payload["amount_kobo"] == VEND
    assert payload["ts"].startswith("20"), f"unparseable timestamp: {payload['ts']}"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("2348031234567", "234803***4567"), ("08031234567", "080312***4567"), ("123", "***")],
)
def test_msisdns_are_masked(raw, expected):
    """A log file is read by more people than the audit API is."""
    assert mask_msisdn(raw) == expected


# -- the actual guarantee -------------------------------------------------
@pytest.mark.asyncio
async def test_one_vend_id_recovers_the_whole_story(client, funded_agent, operator, captured):
    """grep by vend id, get the narrative, in order, with nothing missing."""
    agent = await funded_agent()
    operator.silently_delivers("OP-NIGHT")

    r = await client.post(
        "/vends",
        json={
            "agent_id": agent,
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "night-1",
        },
    )
    vend_id = r.json()["vend_id"]
    await client.post(f"/ops/vends/{vend_id}/reconcile")

    story = [
        rec.vend_event
        for rec in captured.records
        if getattr(rec, "vend_id", None) == vend_id and hasattr(rec, "vend_event")
    ]

    assert story == [
        "accepted",  # float debited into suspense
        "operator_called",  # instruction sent, with the idempotency key
        "operator_replied",  # ...ambiguously
        "held_unknown",  # so no money moved
        "answered",  # subscriber told, honestly
        "reconciling",  # asked rather than re-sent
        "operator_queried",  # what the operator actually said
        "settled",  # suspense -> operator_payable
    ], f"the story has gaps: {story}"


@pytest.mark.asyncio
async def test_the_money_movement_is_stated_not_implied(client, funded_agent, operator, captured):
    """'Where did the naira go' must be answerable from the line itself."""
    agent = await funded_agent()
    operator.always_rejects()

    await client.post(
        "/vends",
        json={
            "agent_id": agent,
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "money-1",
        },
    )

    moves = [getattr(r, "money", None) for r in captured.records if hasattr(r, "money")]
    assert f"suspense:in_flight -> agent_float:{agent}" in moves, moves


@pytest.mark.asyncio
async def test_a_held_vend_says_where_the_money_is_and_what_happens_next(
    client, funded_agent, operator, captured
):
    agent = await funded_agent()
    operator.always_times_out()

    await client.post(
        "/vends",
        json={
            "agent_id": agent,
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "held-1",
        },
    )

    held = next(r for r in captured.records if getattr(r, "vend_event", None) == "held_unknown")
    assert held.held_in == "suspense:in_flight"
    assert held.failure_shape == "response_timeout"
    assert held.amount_kobo == VEND
    assert hasattr(held, "recheck_in_s"), "must say when it will be looked at again"
    assert held.of_max, "must say how many attempts remain before a human is involved"


@pytest.mark.asyncio
async def test_a_parked_vend_names_the_next_step(client, funded_agent, operator, captured):
    """The line a person reads at 3am should tell them what to do."""
    agent = await funded_agent()
    operator.always_times_out()
    r = await client.post(
        "/vends",
        json={
            "agent_id": agent,
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "park-1",
        },
    )
    vend_id = r.json()["vend_id"]
    for _ in range(4):
        await client.post(f"/ops/vends/{vend_id}/reconcile")

    parked = next(
        r for r in captured.records if getattr(r, "vend_event", None) == "parked_for_review"
    )
    assert "review-queue" in parked.next_step
    assert vend_id in parked.next_step
    assert parked.held_in == "suspense:in_flight"


# -- correlation across the boundary -------------------------------------
@pytest.mark.asyncio
async def test_the_callers_request_id_is_honoured_and_returned(client, funded_agent, operator):
    """A trace that starts at the gateway should not restart at our door."""
    agent = await funded_agent()
    operator.always_delivers()

    r = await client.post(
        "/vends",
        headers={"X-Request-Id": "req_from_the_gateway"},
        json={
            "agent_id": agent,
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "corr-1",
        },
    )
    assert r.headers["X-Request-Id"] == "req_from_the_gateway"


@pytest.mark.asyncio
async def test_a_request_id_is_generated_when_the_caller_sends_none(client):
    r = await client.get("/health")
    assert r.headers["X-Request-Id"].startswith("req_")


@pytest.mark.asyncio
async def test_errors_carry_the_request_id_so_a_complaint_is_actionable(client):
    """The agent quotes one string, and it finds everything."""
    r = await client.post(
        "/vends",
        headers={"X-Request-Id": "req_complaint_1"},
        json={
            "agent_id": "NOBODY",
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "err-1",
        },
    )
    assert r.status_code == 404
    assert r.json()["request_id"] == "req_complaint_1"
    assert r.headers["X-Request-Id"] == "req_complaint_1"


@pytest.mark.asyncio
async def test_the_request_id_reaches_the_detached_operator_call(
    client, funded_agent, operator, captured
):
    """The call outlives the request; the trace must outlive it too.

    asyncio copies the context when a task is created, so work that finishes
    after the subscriber has been answered still logs under their request id.
    """
    agent = await funded_agent()
    operator.slowly_delivers(delay_seconds=0.6)

    r = await client.post(
        "/vends",
        headers={"X-Request-Id": "req_detached_1"},
        json={
            "agent_id": agent,
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "detached-1",
        },
    )
    assert r.json()["status"] == "UNKNOWN"
    vend_id = r.json()["vend_id"]

    import asyncio

    for _ in range(100):
        if (await client.get(f"/vends/{vend_id}")).json()["status"] == "DELIVERED":
            break
        await asyncio.sleep(0.05)

    settled = next(r for r in captured.records if getattr(r, "vend_event", None) == "settled")
    assert settled.request_id == "req_detached_1", (
        "the detached call lost the request id; a 3am trace would stop at the deadline"
    )
