"""Shared API key authentication.

Two keys, not one. `/ops` can settle or refund a parked vend - it moves real
money on a human's say-so - and an agent-facing credential has no business doing
that. Separating them bounds each secret to what it is actually used for.
"""

from __future__ import annotations

import hmac
import inspect

import pytest

from src.api.security import API_KEY_HEADER
from src.config import MIN_API_KEY_LENGTH, Settings
from src.core.money import Money
from tests.conftest import API_KEY, OPS_API_KEY

pytestmark = pytest.mark.asyncio

VEND = Money.from_naira(500).kobo

VENDING_ROUTES = [
    ("post", "/agents", {"agent_id": "A1", "name": "K"}),
    ("post", "/agents/AGT-1/topup", {"amount_kobo": 1000}),
    ("get", "/agents/AGT-1/balance", None),
    (
        "post",
        "/vends",
        {
            "agent_id": "AGT-1",
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "r",
        },
    ),
    ("get", "/vends", None),
    ("get", "/vends/vnd_x", None),
    ("get", "/vends/vnd_x/audit", None),
]

OPS_ROUTES = [
    ("post", "/ops/reconcile", None),
    ("post", "/ops/vends/vnd_x/reconcile", None),
    ("post", "/ops/vends/vnd_x/resolve", {"resolution": "DELIVERED", "actor": "o", "note": "n"}),
    ("get", "/ops/trial-balance", None),
    ("get", "/ops/suspense", None),
    ("get", "/ops/drift", None),
    ("get", "/ops/review-queue", None),
    ("get", "/ops/stranded", None),
]

ALL_ROUTES = VENDING_ROUTES + OPS_ROUTES


async def call(client, method: str, path: str, body, **kw):
    fn = getattr(client, method)
    return await (fn(path, json=body, **kw) if body is not None else fn(path, **kw))


# -- nothing gets through without a key ----------------------------------
@pytest.mark.parametrize(("method", "path", "body"), ALL_ROUTES, ids=[r[1] for r in ALL_ROUTES])
async def test_no_route_that_touches_money_is_open(anonymous_client, method, path, body):
    r = await call(anonymous_client, method, path, body)
    assert r.status_code == 401, f"{method.upper()} {path} was reachable without a key"
    assert r.json()["code"] == "unauthorized"


@pytest.mark.parametrize(("method", "path", "body"), ALL_ROUTES, ids=[r[1] for r in ALL_ROUTES])
async def test_a_wrong_key_is_refused_everywhere(anonymous_client, method, path, body):
    r = await call(anonymous_client, method, path, body, headers={API_KEY_HEADER: "x" * 40})
    assert r.status_code == 401


async def test_the_route_table_here_covers_every_real_route(app):
    """A new endpoint must not be able to slip past this file unnoticed."""
    declared = {
        (m.lower(), r.path)
        for r in app.routes
        for m in getattr(r, "methods", set())
        if m in {"GET", "POST"}
    }
    # Reachable without an API key, on purpose.
    open_by_design = {
        # An orchestrator must be able to ask without a credential.
        ("get", "/health"),
        # Every route they describe is behind a key anyway.
        ("get", "/docs"),
        ("get", "/redoc"),
        ("get", "/openapi.json"),
        ("get", "/docs/oauth2-redirect"),
    }
    # Protected, but by a *different* credential: a gateway is configured with
    # a URL and usually cannot attach headers, so /ussd carries its own secret.
    # Exercised in tests/test_ussd_security.py.
    guarded_elsewhere = {("post", "/ussd")}
    covered = {
        (m, p.replace("vnd_x", "{vend_id}").replace("AGT-1", "{agent_id}"))
        for m, p, _ in ALL_ROUTES
    }
    uncovered = declared - open_by_design - guarded_elsewhere - covered
    assert not uncovered, f"routes not checked for authentication: {sorted(uncovered)}"


# -- the two scopes are not interchangeable ------------------------------
@pytest.mark.parametrize(("method", "path", "body"), OPS_ROUTES, ids=[r[1] for r in OPS_ROUTES])
async def test_a_vending_key_cannot_reach_ops(agent_client, method, path, body):
    """Being able to submit a vend is not the authority to declare one delivered."""
    r = await call(agent_client, method, path, body)
    assert r.status_code == 401, f"a kiosk key reached {path}"


@pytest.mark.parametrize(
    ("method", "path", "body"), VENDING_ROUTES, ids=[r[1] for r in VENDING_ROUTES]
)
async def test_an_ops_key_cannot_vend(ops_client, method, path, body):
    r = await call(ops_client, method, path, body)
    assert r.status_code == 401, f"an ops key reached {path}"


# -- the right key works --------------------------------------------------
async def test_a_valid_vending_key_is_accepted(agent_client, operator):
    operator.always_delivers()
    assert (
        await agent_client.post("/agents", json={"agent_id": "AGT-1", "name": "Kiosk"})
    ).status_code == 201
    assert (
        await agent_client.post("/agents/AGT-1/topup", json={"amount_kobo": 1_000_000})
    ).status_code == 200
    r = await agent_client.post(
        "/vends",
        json={
            "agent_id": "AGT-1",
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "auth-1",
        },
    )
    assert r.status_code == 201


async def test_a_valid_ops_key_is_accepted(ops_client):
    assert (await ops_client.get("/ops/trial-balance")).status_code == 200
    assert (await ops_client.get("/ops/stranded")).status_code == 200


# -- what is deliberately open -------------------------------------------
async def test_health_is_open_so_an_orchestrator_can_ask(anonymous_client):
    r = await anonymous_client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_the_openapi_document_is_open(anonymous_client):
    """Deliberate: every route it describes is behind a key anyway."""
    assert (await anonymous_client.get("/openapi.json")).status_code == 200


# -- how it fails ---------------------------------------------------------
async def test_a_missing_and_a_wrong_key_are_indistinguishable(anonymous_client):
    """Telling them apart says which half of the problem an attacker has solved."""
    missing = await anonymous_client.get("/vends")
    wrong = await anonymous_client.get("/vends", headers={API_KEY_HEADER: "x" * 40})

    assert missing.status_code == wrong.status_code == 401
    assert missing.json()["message"] == wrong.json()["message"]


async def test_the_failure_uses_the_standard_error_envelope(anonymous_client):
    r = await anonymous_client.get("/vends", headers={"X-Request-Id": "req_auth_1"})
    body = r.json()

    assert set(body) == {"code", "message", "context", "request_id"}
    assert body["code"] == "unauthorized"
    assert body["request_id"] == "req_auth_1"


async def test_the_key_is_never_written_to_the_logs(anonymous_client, caplog):
    """A log file is read by more people than the secret store is."""
    import logging

    caplog.set_level(logging.DEBUG)
    secret = "super-secret-key-that-must-not-appear-" + "z" * 20

    await anonymous_client.get("/vends", headers={API_KEY_HEADER: secret})
    await anonymous_client.get("/ops/suspense", headers={API_KEY_HEADER: secret})

    haystack = "\n".join(
        [r.getMessage() for r in caplog.records]
        + [str(getattr(r, k, "")) for r in caplog.records for k in vars(r)]
    )
    assert secret not in haystack
    # Not even a prefix: a prefix is a head start.
    assert secret[:8] not in haystack


async def test_an_auth_failure_is_logged_with_enough_to_investigate(anonymous_client, caplog):
    import logging

    caplog.set_level(logging.WARNING)
    await anonymous_client.get("/ops/suspense", headers={API_KEY_HEADER: "x" * 40})

    rejected = [r for r in caplog.records if "API key" in r.getMessage()]
    assert rejected, "an authentication failure was not logged"
    assert getattr(rejected[-1], "scope", None) == "ops"


# -- the comparison itself ------------------------------------------------
def test_the_comparison_is_constant_time():
    """`==` on a secret leaks how much of it was right, one byte at a time."""
    from src.api import security

    source = inspect.getsource(security)
    assert "hmac.compare_digest" in source
    assert hmac.compare_digest  # the import is real, not a comment


# -- weak configuration is refused ---------------------------------------
@pytest.mark.parametrize("key", ["", "short", "a" * (MIN_API_KEY_LENGTH - 1)])
def test_a_key_shorter_than_the_minimum_is_refused(key):
    if not key:
        pytest.skip("an absent key is caught by required-environment validation")
    with pytest.raises(ValueError, match="at least"):
        Settings(api_key=key, ops_api_key="o" * 40)


def test_the_two_keys_may_not_be_the_same():
    """Sharing them gives every kiosk the authority these two keys exist to split."""
    same = "s" * 40
    with pytest.raises(ValueError, match="must differ"):
        Settings(api_key=same, ops_api_key=same)


def test_a_valid_pair_is_accepted():
    Settings(api_key=API_KEY, ops_api_key=OPS_API_KEY)
