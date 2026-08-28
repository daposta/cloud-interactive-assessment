"""Structural validation at the API edge.

Two layers, deliberately separated:

* **Schema** - is this structurally a vend request? A positive integer number of
  kobo, an agent id that can safely become a ledger account name, something that
  could be a phone number. These are properties of the protocol.
* **Handler** - business limits. MIN_VEND_KOBO and MAX_VEND_KOBO are
  configuration, so a deployment can tighten them without changing the contract.

Everything here tests the first layer, and asserts it rejects the request before
any handler, any database write, or any operator call.
"""

from __future__ import annotations

import pytest

from src.api.schemas import MAX_SAFE_JSON_INT
from src.core.money import Money

VEND = Money.from_naira(500).kobo


def vend(**overrides) -> dict:
    body = {
        "agent_id": "AGT-1",
        "msisdn": "08031234567",
        "amount_kobo": VEND,
        "client_reference": "ref-1",
    }
    body.update(overrides)
    return body


async def assert_rejected(client, operator, body, field: str | None = None):
    r = await client.post("/vends", json=body)
    assert r.status_code == 422, f"accepted: {body}"
    assert r.json()["code"] == "validation_error"
    if field:
        fields = {f["field"] for f in r.json()["context"]["fields"]}
        assert field in fields, f"expected {field} to be flagged, got {fields}"
    assert operator.deliver_calls == [], "a malformed request reached the operator"
    return r


# -- amounts --------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [0, -1, -50_000, -1_000_000_000])
async def test_zero_and_negative_amounts_are_refused(client, funded_agent, operator, amount):
    """Zero is not a vend, and a negative amount would run the ledger backwards."""
    await funded_agent()
    await assert_rejected(client, operator, vend(amount_kobo=amount), "amount_kobo")


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [0, -1, -50_000])
async def test_zero_and_negative_topups_are_refused(client, funded_agent, operator, amount):
    agent = await funded_agent()
    r = await client.post(f"/agents/{agent}/topup", json={"amount_kobo": amount})
    assert r.status_code == 422
    assert r.json()["code"] == "validation_error"


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [500.0, 500.5, -500.5, True, False, "50000", None, [50000]])
async def test_non_integer_amounts_are_refused(client, funded_agent, operator, amount):
    """A float must never become a balance. `true` must never become 1."""
    await funded_agent()
    await assert_rejected(client, operator, vend(amount_kobo=amount), "amount_kobo")


@pytest.mark.asyncio
async def test_an_amount_beyond_exact_json_representation_is_refused(
    client, funded_agent, operator
):
    """Above 2**53-1 a JSON number may already have lost precision in the client.

    We refuse it rather than store a number we cannot trust. The *business*
    ceiling is MAX_VEND_KOBO and lives in the handler.
    """
    await funded_agent()
    await assert_rejected(client, operator, vend(amount_kobo=MAX_SAFE_JSON_INT + 1), "amount_kobo")


@pytest.mark.asyncio
async def test_the_business_ceiling_is_still_the_handlers_job(client, funded_agent, operator):
    """A structurally valid amount that exceeds configuration is a handler concern."""
    await funded_agent()
    r = await client.post("/vends", json=vend(amount_kobo=Money.from_naira(999_999).kobo))
    assert r.status_code == 422
    assert operator.deliver_calls == []


# -- agent id -------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agent_id",
    [
        "AGT:1",  # ':' is the separator in agent_float:{id}
        "agent_float:AGT-1",  # would collide with another agent's account
        "suspense:in_flight",  # would name a system account
        "a b",
        "   ",
        "",
        "-leading-punctuation",
        "with/slash",
        "with\nnewline",
        "A" * 65,
    ],
)
async def test_an_agent_id_that_could_reshape_the_books_is_refused(
    client, funded_agent, operator, agent_id
):
    """An agent id becomes part of a ledger account name, so it is constrained.

    A colon would make `agent_float:{id}` ambiguous, and an id like
    `agent_float:AGT-1` could collide with a real account.
    """
    await funded_agent()
    await assert_rejected(client, operator, vend(agent_id=agent_id), "agent_id")


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_id", ["AGT-1", "AGT_001", "AGT.1", "a", "A1"])
async def test_ordinary_agent_ids_are_accepted(client, operator, agent_id):
    operator.always_delivers()
    r = await client.post("/agents", json={"agent_id": agent_id, "name": "Kiosk"})
    assert r.status_code == 201, r.text


@pytest.mark.asyncio
async def test_registering_an_unsafe_agent_id_is_refused(client):
    r = await client.post("/agents", json={"agent_id": "agent_float:X", "name": "Kiosk"})
    assert r.status_code == 422
    assert r.json()["code"] == "validation_error"


# -- msisdn ---------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "msisdn", ["abcdefghijk", "!!!!!!!!!!!", "<script>alert(1)</script>", "   ", ""]
)
async def test_structurally_impossible_numbers_are_refused(client, funded_agent, operator, msisdn):
    await funded_agent()
    await assert_rejected(client, operator, vend(msisdn=msisdn), "msisdn")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "msisdn", ["08031234567", "+234 803 123 4567", "0803-123-4567", "2348031234567"]
)
async def test_the_shapes_people_actually_type_are_accepted(client, funded_agent, operator, msisdn):
    """Normalisation is the domain's job; the schema only rejects non-numbers."""
    agent = await funded_agent()
    operator.always_delivers()
    r = await client.post(
        "/vends", json=vend(agent_id=agent, msisdn=msisdn, client_reference=f"ok-{msisdn}")
    )
    assert r.status_code == 201, r.text


# -- client reference -----------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("ref", ["", "   ", "\t\n", "has\nnewline", "x" * 129])
async def test_an_unusable_idempotency_key_is_refused(client, funded_agent, operator, ref):
    """The key is stored and echoed in logs; control characters have no place in it."""
    await funded_agent()
    await assert_rejected(client, operator, vend(client_reference=ref), "client_reference")


# -- unknown fields -------------------------------------------------------
@pytest.mark.asyncio
async def test_an_unknown_field_is_refused_not_ignored(client, funded_agent, operator):
    """Silence is the wrong answer to "I do not understand this".

    A client sending amount_naira alongside amount_kobo believes the first
    matters. Dropping it quietly tells them everything was fine.
    """
    await funded_agent()
    r = await assert_rejected(client, operator, vend(amount_naira=5), "amount_naira")
    assert "extra" in str(r.json()["context"]["fields"])


@pytest.mark.asyncio
async def test_a_misspelled_amount_field_is_refused(client, funded_agent, operator):
    body = vend()
    body["amount_kobos"] = body.pop("amount_kobo")
    await assert_rejected(client, operator, body)


@pytest.mark.asyncio
async def test_an_unknown_field_on_topup_is_refused(client, funded_agent):
    agent = await funded_agent()
    r = await client.post(f"/agents/{agent}/topup", json={"amount_kobo": 1000, "currency": "USD"})
    assert r.status_code == 422


# -- manual resolution ----------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", ["MAYBE", "delivered", "", "PARTIAL", "DELIVERED "])
async def test_only_the_two_real_resolutions_are_accepted(client, resolution):
    """Settle or refund. There is no third answer, and the schema says so."""
    r = await client.post(
        "/ops/vends/vnd_x/resolve",
        json={"resolution": resolution, "actor": "ops", "note": "n"},
    )
    assert r.status_code == 422, f"accepted resolution={resolution!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize(("actor", "note"), [("   ", "n"), ("ops", "   "), ("", "n"), ("ops", "")])
async def test_a_manual_resolution_needs_an_attributable_actor_and_evidence(client, actor, note):
    r = await client.post(
        "/ops/vends/vnd_x/resolve",
        json={"resolution": "DELIVERED", "actor": actor, "note": note},
    )
    assert r.status_code == 422


# -- the error envelope ---------------------------------------------------
@pytest.mark.asyncio
async def test_schema_errors_use_the_same_envelope_as_application_errors(client):
    """One shape for every error, so a caller only has to understand one."""
    r = await client.post(
        "/vends",
        headers={"X-Request-Id": "req_complaint_9"},
        json=vend(agent_id="AGT:1", amount_kobo=0, client_reference="  "),
    )

    body = r.json()
    assert r.status_code == 422
    assert set(body) == {"code", "message", "context", "request_id"}
    assert body["code"] == "validation_error"
    assert body["request_id"] == "req_complaint_9", "a caller must be able to quote one id"
    assert r.headers["X-Request-Id"] == "req_complaint_9"


@pytest.mark.asyncio
async def test_every_bad_field_is_reported_at_once(client):
    """Fixing them one round trip at a time is its own small cruelty."""
    r = await client.post(
        "/vends",
        json={
            "agent_id": "AGT:1",
            "msisdn": "nope",
            "amount_kobo": 0,
            "client_reference": "  ",
            "surprise": 1,
        },
    )
    flagged = {f["field"] for f in r.json()["context"]["fields"]}
    assert flagged == {"agent_id", "msisdn", "amount_kobo", "client_reference", "surprise"}


@pytest.mark.asyncio
async def test_nothing_invalid_ever_reaches_the_ledger(client, funded_agent, operator):
    """The point of all of it: bad data moves no money."""
    agent = await funded_agent()
    for body in [
        vend(amount_kobo=0),
        vend(amount_kobo=-50_000),
        vend(amount_kobo=500.5),
        vend(agent_id="agent_float:X"),
        vend(msisdn="!!!!"),
        vend(client_reference="   "),
        vend(amount_naira=5),
    ]:
        assert (await client.post("/vends", json=body)).status_code == 422

    assert (await client.get("/vends")).json()["count"] == 0
    assert operator.deliver_calls == []

    balance = (await client.get(f"/agents/{agent}/balance")).json()
    assert balance["available_kobo"] == Money.from_naira(10_000).kobo
    assert balance["in_suspense_kobo"] == 0

    tb = (await client.get("/ops/trial-balance")).json()
    assert tb["balanced"]
    suspense = [a for a in tb["accounts"] if a["account"] == "suspense:in_flight"]
    assert all(a["balance_kobo"] == 0 for a in suspense)
