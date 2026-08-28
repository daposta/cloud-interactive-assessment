"""The /ussd credential.

The gateway is a machine-to-machine caller configured with a *URL*. Most
gateways cannot attach an arbitrary header, so the shared secret is accepted as
a header **or** a query parameter, and the endpoint carries its own secret
rather than the vending API key - a leaked gateway URL should not also be a
credential for the vending API.

It is optional, and that is a decision rather than an oversight: a gateway that
cannot present a credential has to be restricted by network instead, and
refusing to start would leave a service that cannot be integrated at all. The
service warns loudly at startup when none is set.
"""

from __future__ import annotations

import pytest

from src.config import Settings
from tests.conftest import API_KEY, OPS_API_KEY

pytestmark = pytest.mark.asyncio

SECRET = "ussd-secret-" + "s" * 30
FORM = {
    "sessionId": "sec-1",
    "serviceCode": "*384#",
    "phoneNumber": "2348031234567",
    "text": "",
}


@pytest.fixture
def settings(tmp_path) -> Settings:
    """Override: a secret IS configured, so the guard is active."""
    return Settings(
        api_key=API_KEY,
        ops_api_key=OPS_API_KEY,
        ussd_shared_secret=SECRET,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        operator_base_url="http://operator.invalid",
        gateway_budget_seconds=1.0,
        subscriber_deadline_seconds=0.5,
        operator_timeout_seconds=2.0,
        reconciler_enabled=False,
    )


async def test_without_the_secret_the_gateway_is_refused(anonymous_client):
    r = await anonymous_client.post("/ussd", data=FORM)
    assert r.status_code == 401


async def test_the_secret_is_accepted_as_a_header(anonymous_client):
    r = await anonymous_client.post("/ussd", data=FORM, headers={"X-USSD-Secret": SECRET})
    assert r.status_code == 200
    assert r.text.startswith("CON ")


async def test_the_secret_is_accepted_as_a_query_parameter(anonymous_client):
    """Because a gateway is configured with a URL, not with headers."""
    r = await anonymous_client.post(f"/ussd?key={SECRET}", data=FORM)
    assert r.status_code == 200
    assert r.text.startswith("CON ")


async def test_a_wrong_secret_is_refused(anonymous_client):
    r = await anonymous_client.post("/ussd", data=FORM, headers={"X-USSD-Secret": "x" * 40})
    assert r.status_code == 401


async def test_the_vending_api_key_does_not_open_the_gateway(agent_client):
    """A leaked kiosk credential must not let someone drive the menu."""
    r = await agent_client.post("/ussd", data=FORM)
    assert r.status_code == 401


async def test_the_gateway_secret_does_not_open_the_vending_api(anonymous_client):
    r = await anonymous_client.post(
        "/vends",
        headers={"X-API-Key": SECRET},
        json={
            "agent_id": "AGT-1",
            "msisdn": "08031234567",
            "amount_kobo": 50000,
            "client_reference": "x",
        },
    )
    assert r.status_code == 401


async def test_the_secret_is_never_logged(anonymous_client, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    await anonymous_client.post("/ussd", data=FORM, headers={"X-USSD-Secret": SECRET})

    blob = "\n".join(
        [r.getMessage() for r in caplog.records]
        + [str(getattr(r, k, "")) for r in caplog.records for k in vars(r)]
    )
    assert SECRET not in blob
    assert SECRET[:10] not in blob
