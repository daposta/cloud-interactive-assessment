"""The background reconciliation worker.

Everything else drives reconciliation explicitly so the assertions are
deterministic. This test proves the loop that does it unattended in production
actually runs, survives failures, and stops cleanly.
"""

from __future__ import annotations

import asyncio

import pytest

from src.config import Settings
from src.core.money import Money
from src.infrastructure.workers.reconciler import ReconciliationWorker
from tests.conftest import API_KEY, OPS_API_KEY, assert_books_balance, suspense_total

VEND = Money.from_naira(500).kobo


@pytest.fixture
def settings(tmp_path) -> Settings:
    """A worker that wakes constantly, so the test does not have to wait."""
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
        reconcile_stuck_after_seconds=0,
        reconcile_max_attempts=3,
        reconcile_interval_seconds=1,
        reconcile_backoff_base_seconds=0,
        reconcile_backoff_cap_seconds=0,
        # Started by hand inside the test, so the vend exists before it sweeps.
        reconciler_enabled=False,
    )


async def _until(predicate, timeout: float = 5.0) -> bool:
    """Poll until predicate holds, rather than sleeping a fixed guess."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.05)
    return False


@pytest.mark.asyncio
async def test_worker_resolves_an_unknown_vend_unattended(
    client, funded_agent, operator, container
):
    agent = await funded_agent()
    operator.silently_delivers("OP-WORKER")

    r = await client.post(
        "/vends",
        json={
            "agent_id": agent,
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "worker-1",
        },
    )
    vend_id = r.json()["vend_id"]
    assert r.json()["status"] == "UNKNOWN"
    assert await suspense_total(client) == VEND

    await container.worker.start()
    try:
        resolved = await _until(lambda: _is_delivered(client, vend_id))
    finally:
        await container.worker.stop()

    assert resolved, "the worker should have resolved the vend without being asked"
    assert await suspense_total(client) == 0
    await assert_books_balance(client)


async def _is_delivered(client, vend_id: str) -> bool:
    return (await client.get(f"/vends/{vend_id}")).json()["status"] == "DELIVERED"


@pytest.mark.asyncio
async def test_worker_survives_a_failing_sweep(container):
    """A sweep that raises must not kill the loop.

    If it did, money would sit in suspense indefinitely with nothing watching.
    """

    calls: list[int] = []

    class ExplodingHandler:
        async def handle(self, _command):
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("database went away")
            return {"examined": 0, "results": []}

    worker = ReconciliationWorker(ExplodingHandler(), interval_seconds=0)
    await worker.start()
    try:
        assert await _until(lambda: _at_least(calls, 3))
    finally:
        await worker.stop()

    assert len(calls) >= 3, "the loop kept going after two consecutive failures"


async def _at_least(calls: list, n: int) -> bool:
    return len(calls) >= n


@pytest.mark.asyncio
async def test_worker_stop_is_idempotent_and_clean(container):
    await container.worker.start()
    await container.worker.stop()
    await container.worker.stop()  # must not raise
