"""Shared test fixtures.

Each test gets its own database file and its own app instance, so nothing leaks
between tests and every assertion about the books is about that test alone.

The reconciler is disabled by default: a background sweeper racing the
assertions makes failures non-deterministic. Tests that exercise reconciliation
drive it explicitly, which is also a better test - it says exactly when the
sweep happened.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient, Auth

from src.config import Settings
from src.core.money import Money
from src.main import create_app
from tests.fakes.operator import FakeOperator


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def operator() -> FakeOperator:
    return FakeOperator()


class _ScopedKey(Auth):
    """Presents whichever key the target surface expects.

    The two keys are deliberately not interchangeable in the service, so a test
    client driving both surfaces has to choose per request. httpx's Auth hook
    sees the fully built request, which is the reliable place to set a header.
    """

    def auth_flow(self, request):
        path = request.url.path
        request.headers["X-API-Key"] = OPS_API_KEY if path.startswith("/ops") else API_KEY
        yield request


#: Test keys. Distinct, and long enough to satisfy MIN_API_KEY_LENGTH.
API_KEY = "test-vending-key-" + "v" * 32
OPS_API_KEY = "test-ops-key-" + "o" * 32


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        api_key=API_KEY,
        ops_api_key=OPS_API_KEY,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        operator_base_url="http://operator.invalid",
        # A compressed but coherent budget, so deadline behaviour is testable in
        # milliseconds rather than seconds. The ordering the service requires -
        # subscriber deadline < gateway budget, operator timeout > deadline - is
        # preserved exactly as in production.
        gateway_budget_seconds=1.0,
        subscriber_deadline_seconds=0.5,
        operator_timeout_seconds=2.0,
        reconcile_interval_seconds=1,
        # Tests drive reconciliation explicitly; nothing is "stuck" by age.
        reconcile_stuck_after_seconds=0,
        reconcile_max_attempts=3,
        reconcile_batch_size=50,
        # No backoff by default so tests can sweep immediately. Backoff itself
        # is asserted in tests/test_backoff.py, which overrides this.
        reconcile_backoff_base_seconds=0,
        reconcile_backoff_cap_seconds=0,
        reconciler_enabled=False,
        min_vend_kobo=5000,
        max_vend_kobo=5_000_000,
    )


@pytest_asyncio.fixture
async def app(settings: Settings, operator: FakeOperator):
    application = create_app(settings=settings, operator=operator)
    async with application.router.lifespan_context(application):
        yield application


@pytest_asyncio.fixture
async def client(app) -> AsyncIterator[AsyncClient]:
    """An authenticated caller, presenting whichever key the surface expects.

    Tests that care about the boundary between the two surfaces use
    `agent_client`, `ops_client` or `anonymous_client` instead.
    """
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", auth=_ScopedKey()
    ) as http_client:
        yield http_client


@pytest_asyncio.fixture
async def anonymous_client(app) -> AsyncIterator[AsyncClient]:
    """No credential at all."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
        yield http_client


@pytest_asyncio.fixture
async def agent_client(app) -> AsyncIterator[AsyncClient]:
    """Holds only the vending key. Must not reach /ops."""
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-API-Key": API_KEY},
    ) as http_client:
        yield http_client


@pytest_asyncio.fixture
async def ops_client(app) -> AsyncIterator[AsyncClient]:
    """Holds only the ops key. Must not be able to vend."""
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-API-Key": OPS_API_KEY},
    ) as http_client:
        yield http_client


@pytest_asyncio.fixture
async def container(app):
    return app.state.container


# -- helpers -------------------------------------------------------------
@pytest_asyncio.fixture
async def funded_agent(client: AsyncClient):
    """An agent with NGN 10,000 of float, ready to vend."""

    async def _make(agent_id: str = "AGT-1", naira: int = 10_000) -> str:
        r = await client.post("/agents", json={"agent_id": agent_id, "name": f"Agent {agent_id}"})
        assert r.status_code == 201, r.text
        r = await client.post(
            f"/agents/{agent_id}/topup", json={"amount_kobo": Money.from_naira(naira).kobo}
        )
        assert r.status_code == 200, r.text
        return agent_id

    return _make


async def balance_of(client: AsyncClient, agent_id: str) -> int:
    r = await client.get(f"/agents/{agent_id}/balance")
    assert r.status_code == 200, r.text
    return r.json()["available_kobo"]


async def suspense_total(client: AsyncClient) -> int:
    r = await client.get("/ops/suspense")
    assert r.status_code == 200, r.text
    return r.json()["suspense_balance_kobo"]


async def assert_books_balance(client: AsyncClient) -> None:
    """The invariant that must hold after every single test."""
    tb = (await client.get("/ops/trial-balance")).json()
    assert tb["balanced"], (
        f"ledger does not balance: debits={tb['total_debits_kobo']} "
        f"credits={tb['total_credits_kobo']}"
    )
    drift = (await client.get("/ops/drift")).json()
    assert not drift["drift_detected"], f"cached balances drifted: {drift['drifts']}"

    suspense = (await client.get("/ops/suspense")).json()
    assert suspense["reconciles"], (
        "suspense account and open vends disagree: "
        f"{suspense['suspense_balance_kobo']} vs open vends"
    )


def container_of(client):
    """Reach the container behind an httpx ASGI client."""
    return client._transport.app.state.container
