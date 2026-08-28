"""Reconciliation backoff.

An operator that returns ambiguous answers is usually an operator under strain.
Retrying it in a tight loop makes that worse for every agent, so unresolved
vends are re-checked on an exponential schedule and the sweep skips anything not
yet due. The per-vend force endpoint deliberately ignores backoff, because that
is a human asking on purpose.
"""

from __future__ import annotations

import pytest

from src.application.commands.outcomes import ResolutionPolicy
from src.config import Settings
from src.core.money import Money
from tests.conftest import API_KEY, OPS_API_KEY, assert_books_balance, suspense_total

VEND = Money.from_naira(500).kobo


@pytest.fixture
def settings(tmp_path) -> Settings:
    """Override: a real backoff, so 'not yet due' is observable."""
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
        reconciler_enabled=False,
        reconcile_backoff_base_seconds=60,
        reconcile_backoff_cap_seconds=300,
    )


def test_backoff_doubles_and_caps():
    policy = ResolutionPolicy(max_attempts=10, backoff_base_seconds=5, backoff_cap_seconds=60)
    assert [policy.backoff_for(n) for n in range(1, 7)] == [5, 10, 20, 40, 60, 60]


@pytest.mark.asyncio
async def test_sweep_skips_a_vend_still_in_backoff(client, funded_agent, operator):
    agent = await funded_agent()
    operator.always_times_out()

    r = await client.post(
        "/vends",
        json={
            "agent_id": agent,
            "msisdn": "08031234567",
            "amount_kobo": VEND,
            "client_reference": "ref-backoff",
        },
    )
    vend_id = r.json()["vend_id"]
    assert r.json()["status"] == "UNKNOWN"

    # The sweep respects the 60s backoff and leaves it alone.
    assert (await client.post("/ops/reconcile")).json()["examined"] == 0
    assert operator.query_calls == []

    # Forcing a single vend deliberately ignores backoff.
    await client.post(f"/ops/vends/{vend_id}/reconcile")
    assert operator.query_calls == [vend_id]

    # Money stayed put throughout.
    assert await suspense_total(client) == VEND
    await assert_books_balance(client)
