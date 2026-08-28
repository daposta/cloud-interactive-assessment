"""HTTP surface: validation, status codes, and the audit trail."""

from __future__ import annotations

import pytest

from src.core.money import Money
from tests.conftest import assert_books_balance

pytestmark = pytest.mark.asyncio

VEND = Money.from_naira(500).kobo


def _vend(agent_id: str, ref: str = "ref-1", **overrides) -> dict:
    body = {
        "agent_id": agent_id,
        "msisdn": "08031234567",
        "amount_kobo": VEND,
        "client_reference": ref,
    }
    body.update(overrides)
    return body


async def test_health(client):
    assert (await client.get("/health")).json() == {"status": "ok"}


async def test_vending_for_an_unknown_agent_is_404(client, operator):
    r = await client.post("/vends", json=_vend("NOPE"))
    assert r.status_code == 404
    assert r.json()["code"] == "agent_not_found"
    assert operator.deliver_calls == []


async def test_unknown_vend_is_404(client):
    r = await client.get("/vends/vnd_nope")
    assert r.status_code == 404
    assert r.json()["code"] == "vend_not_found"


async def test_invalid_msisdn_is_rejected_before_the_operator(client, funded_agent, operator):
    agent = await funded_agent()
    r = await client.post("/vends", json=_vend(agent, msisdn="0123456789"))
    assert r.status_code == 422
    assert operator.deliver_calls == [], "never spend an operator call on a bad number"


async def test_amount_below_minimum_is_rejected(client, funded_agent, operator):
    agent = await funded_agent()
    r = await client.post("/vends", json=_vend(agent, amount_kobo=100))
    assert r.status_code == 422
    assert operator.deliver_calls == []


async def test_amount_above_maximum_is_rejected(client, funded_agent, operator):
    agent = await funded_agent()
    r = await client.post("/vends", json=_vend(agent, amount_kobo=Money.from_naira(999_999).kobo))
    assert r.status_code == 422
    assert operator.deliver_calls == []


async def test_missing_client_reference_is_rejected(client, funded_agent):
    agent = await funded_agent()
    r = await client.post("/vends", json=_vend(agent, client_reference="   "))
    assert r.status_code == 422


async def test_status_codes_distinguish_resolved_from_unresolved(client, funded_agent, operator):
    """An agent must be able to tell 'done' from 'we do not know yet'."""
    agent = await funded_agent(naira=50_000)

    operator.always_delivers()
    assert (await client.post("/vends", json=_vend(agent, "a"))).status_code == 201

    operator.always_rejects()
    assert (await client.post("/vends", json=_vend(agent, "b"))).status_code == 201

    operator.always_times_out()
    unresolved = await client.post("/vends", json=_vend(agent, "c"))
    assert unresolved.status_code == 202
    assert "do not retry" in unresolved.json()["message"]


async def test_registration_is_idempotent(client):
    first = await client.post("/agents", json={"agent_id": "AGT-X", "name": "Kiosk"})
    second = await client.post("/agents", json={"agent_id": "AGT-X", "name": "Kiosk"})
    assert first.json()["created"] is True
    assert second.json()["created"] is False


async def test_topup_for_unknown_agent_is_404(client):
    r = await client.post("/agents/NOPE/topup", json={"amount_kobo": 1000})
    assert r.status_code == 404


async def test_balance_separates_available_from_held(client, funded_agent, operator):
    agent = await funded_agent(naira=10_000)
    operator.always_times_out()
    await client.post("/vends", json=_vend(agent, "held"))

    body = (await client.get(f"/agents/{agent}/balance")).json()
    assert body["available_kobo"] == Money.from_naira(9_500).kobo
    assert body["in_suspense_kobo"] == VEND
    assert body["available"] == "9500.00"


async def test_listing_filters_by_agent_and_status(client, funded_agent, operator):
    operator.always_delivers()
    a = await funded_agent("AGT-A")
    b = await funded_agent("AGT-B")
    await client.post("/vends", json=_vend(a, "a1"))
    await client.post("/vends", json=_vend(b, "b1"))

    operator.always_times_out()
    await client.post("/vends", json=_vend(a, "a2"))

    assert (await client.get("/vends")).json()["count"] == 3
    assert (await client.get("/vends?agent_id=AGT-A")).json()["count"] == 2
    assert (await client.get("/vends?status=UNKNOWN")).json()["count"] == 1
    assert (await client.get("/vends?agent_id=AGT-B&status=DELIVERED")).json()["count"] == 1


async def test_audit_explains_where_the_money_went(client, funded_agent, operator):
    """The whole history, reconstructed from storage with no logic re-run."""
    agent = await funded_agent()
    operator.silently_delivers("OP-AUDIT")
    vend_id = (await client.post("/vends", json=_vend(agent, "audit"))).json()["vend_id"]
    await client.post(f"/ops/vends/{vend_id}/reconcile")

    audit = (await client.get(f"/vends/{vend_id}/audit")).json()

    assert [e["type"] for e in audit["events"]] == [
        "VEND_SUBMITTED",
        "VEND_DISPATCHING",
        "VEND_OUTCOME_UNKNOWN",
        "RECONCILE_ATTEMPTED",
        "VEND_DELIVERED",
    ]
    assert [e["reason"] for e in audit["ledger_entries"]] == [
        "VEND_RESERVED",
        "VEND_RESERVED",
        "VEND_DELIVERED",
        "VEND_DELIVERED",
    ]
    assert audit["vend"]["operator_reference"] == "OP-AUDIT"
    await assert_books_balance(client)


async def test_trial_balance_reports_balanced_books(client, funded_agent, operator):
    agent = await funded_agent()
    operator.always_delivers()
    await client.post("/vends", json=_vend(agent, "tb"))

    tb = (await client.get("/ops/trial-balance")).json()
    assert tb["balanced"] is True
    assert tb["total_debits_kobo"] == tb["total_credits_kobo"]
    assert (await client.get("/ops/drift")).json()["drift_detected"] is False


async def test_openapi_documents_the_service(client):
    spec = (await client.get("/openapi.json")).json()
    assert "/vends" in spec["paths"]
    assert "/ops/suspense" in spec["paths"]


async def test_startup_is_not_blocked_by_an_absent_operator():
    """Our availability must not be coupled to the operator's.

    The readiness probe is a diagnostic, not a gate. If it were awaited in the
    startup path, a slow or absent operator would hold the listening socket
    closed - /health would not answer and an orchestrator would consider this
    container dead, which is a worse failure than the one being avoided.
    """
    import asyncio
    import socket

    from httpx import ASGITransport, AsyncClient

    from src.config import Settings
    from src.main import create_app

    # A port with nothing on it, so the probe can never succeed.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]

    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        operator_base_url=f"http://127.0.0.1:{dead_port}",
        # Far longer than the test will tolerate, so a blocking probe fails loudly.
        operator_ready_timeout_seconds=30.0,
        reconciler_enabled=False,
    )
    # No operator injected, so the real adapter is built and the probe runs.
    app = create_app(settings=settings)

    loop = asyncio.get_running_loop()
    started = loop.time()
    async with app.router.lifespan_context(app):
        elapsed = loop.time() - started
        assert elapsed < 5.0, (
            f"startup took {elapsed:.1f}s waiting on an absent operator; "
            "the readiness probe is blocking the startup path"
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            assert (await c.get("/health")).status_code == 200


async def test_the_sqlite_directory_is_created_if_missing(tmp_path):
    """The same DATABASE_URL must work on a host and in the container.

    ``./data/vending.db`` is where the compose volume is mounted, so it is the
    value in .env and the default in the code. On a host that directory usually
    does not exist, and SQLite will not create it - it fails with "unable to
    open database file", which is an unhelpful way to learn you needed a mkdir.
    """
    from src.config import Settings
    from src.infrastructure.db.session import build_engine, init_db

    target = tmp_path / "data" / "nested" / "vending.db"
    assert not target.parent.exists()

    engine = build_engine(Settings(database_url=f"sqlite+aiosqlite:///{target}"))
    try:
        await init_db(engine)
        assert target.exists(), "the ledger file was not created"
    finally:
        await engine.dispose()


async def test_an_in_memory_url_does_not_try_to_create_a_directory():
    from src.config import Settings
    from src.infrastructure.db.session import build_engine, init_db

    engine = build_engine(Settings(database_url="sqlite+aiosqlite:///:memory:"))
    try:
        await init_db(engine)  # must not raise
    finally:
        await engine.dispose()
