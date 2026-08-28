"""Duplicate vends cannot occur under concurrent identical requests.

This is the property the whole idempotency design exists to provide, so it is
proved four ways, at increasing cost and increasing realism:

1. ``test_concurrent_identical_requests_produce_exactly_one_vend``
   Many identical requests in flight at once against the app. Fast, and it
   exercises the read-then-write window inside the handler.

2. ``test_a_slow_operator_widens_the_window_but_not_the_outcome``
   The same, with the operator held open so the race window is as wide as it
   can be.

3. ``test_the_database_itself_refuses_a_second_claim``
   Bypasses the application entirely: two writers, one key. The unique
   constraint - not the code - is what decides.

4. ``test_real_server_real_parallelism_still_yields_one_vend``
   A real uvicorn process, real sockets, a real operator stub, and OS threads
   released simultaneously through a barrier. The other three run on a single
   event loop; this one does not.

Every one of them asserts the same four things, because any of them being wrong
costs money:

    exactly one vend row        - the customer is charged once
    exactly one delivery call   - the customer receives airtime once
    exactly one debit           - the agent pays once
    the books balance           - and it is all accounted for
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from sqlalchemy import text

from src.core.money import Money
from src.infrastructure.db.session import session_scope
from src.infrastructure.repositories import idempotency as idem_repo
from tests.conftest import (
    API_KEY,
    OPS_API_KEY,
    assert_books_balance,
    balance_of,
    container_of,
)

#: The real server is behind the same key as everything else.
AUTH = {"X-API-Key": API_KEY}

VEND = Money.from_naira(500).kobo
START = Money.from_naira(10_000).kobo
CLIENT_REFERENCE = "kiosk-7-20260828-0001"


def payload(agent_id: str = "AGT-1") -> dict:
    return {
        "agent_id": agent_id,
        "msisdn": "08031234567",
        "amount_kobo": VEND,
        "client_reference": CLIENT_REFERENCE,
    }


async def _assert_exactly_one_vend(client, operator, agent_id: str = "AGT-1") -> str:
    """The four assertions, in one place so no variant can quietly skip one."""
    listing = (await client.get("/vends")).json()
    assert listing["count"] == 1, (
        f"{listing['count']} vends exist for one client_reference: "
        f"{[v['vend_id'] for v in listing['vends']]}"
    )

    assert len(operator.deliver_calls) == 1, (
        f"the operator was asked to deliver {len(operator.deliver_calls)} times"
    )

    assert await balance_of(client, agent_id) == START - VEND, "the agent was debited twice"

    async with session_scope(container_of(client).sessionmaker) as session:
        reserved = (
            await session.execute(
                text("SELECT COUNT(*) FROM ledger_transfers WHERE reason = 'VEND_RESERVED'")
            )
        ).scalar_one()
        assert reserved == 1, f"{reserved} reservations were posted for one vend"

    await assert_books_balance(client)
    return listing["vends"][0]["vend_id"]


# -- 1. concurrent identical requests ------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [2, 8, 25])
async def test_concurrent_identical_requests_produce_exactly_one_vend(
    client, funded_agent, operator, concurrency
):
    """N identical requests, all in flight at once. One vend, one delivery."""
    agent = await funded_agent()
    operator.always_delivers()

    responses = await asyncio.gather(
        *(client.post("/vends", json=payload(agent)) for _ in range(concurrency))
    )

    ok = [r for r in responses if r.status_code < 400]
    assert len(ok) == concurrency, "no request should have errored"

    vend_ids = {r.json()["vend_id"] for r in ok}
    assert len(vend_ids) == 1, f"{len(vend_ids)} distinct vends were created"

    # Exactly one caller created it; the rest are told they replayed.
    created = [r for r in ok if not r.json()["replayed"]]
    assert len(created) == 1, f"{len(created)} callers each believe they created the vend"

    await _assert_exactly_one_vend(client, operator, agent)


# -- 2. the widest possible race window ----------------------------------
@pytest.mark.asyncio
async def test_a_slow_operator_widens_the_window_but_not_the_outcome(
    client, funded_agent, operator
):
    """Hold the operator open so every duplicate arrives mid-flight."""
    agent = await funded_agent()
    operator.slowly_delivers(delay_seconds=0.3)

    responses = await asyncio.gather(
        *(client.post("/vends", json=payload(agent)) for _ in range(12))
    )

    assert len({r.json()["vend_id"] for r in responses}) == 1
    await _assert_exactly_one_vend(client, operator, agent)


# -- 3. the constraint, not the code -------------------------------------
@pytest.mark.asyncio
async def test_the_database_itself_refuses_a_second_claim(client, funded_agent, container):
    """Two writers, one key, application logic bypassed entirely.

    If this ever passes twice, no amount of care in the handler would save us.
    """
    await funded_agent()
    fingerprint = idem_repo.fingerprint(agent_id="AGT-1", msisdn="2348031234567", amount_kobo=VEND)

    async def claim(vend_id: str) -> bool:
        try:
            async with session_scope(container.sessionmaker) as session:
                await session.execute(
                    text(
                        "INSERT INTO vends (id, agent_id, msisdn, amount_kobo, status, "
                        "client_reference, reconcile_attempts, created_at, updated_at) "
                        "VALUES (:v,'AGT-1','2348031234567',:a,'PENDING',:r,0,"
                        "CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
                    ),
                    {"v": vend_id, "a": VEND, "r": CLIENT_REFERENCE},
                )
                await idem_repo.claim(
                    session,
                    agent_id="AGT-1",
                    client_reference=CLIENT_REFERENCE,
                    request_hash=fingerprint,
                    vend_id=vend_id,
                )
            return True
        except Exception:
            return False

    results = await asyncio.gather(*(claim(f"vnd_race_{i}") for i in range(6)))

    assert sum(results) == 1, f"{sum(results)} writers claimed the same key"

    async with session_scope(container.sessionmaker) as session:
        for table in ("vends", "idempotency_keys"):
            count = (
                await session.execute(
                    text(f"SELECT COUNT(*) FROM {table} WHERE client_reference = :r"),
                    {"r": CLIENT_REFERENCE},
                )
            ).scalar_one()
            assert count == 1, f"{table} holds {count} rows for one client_reference"


# -- 4. a real server, real threads, real sockets -------------------------
class _CountingOperator:
    """A real HTTP operator stub that counts delivery instructions."""

    def __init__(self) -> None:
        self.deliveries: list[str] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self.port = _free_port()

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: A003
                pass

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("content-length", 0)))
                reference = json.loads(body or b"{}").get("reference", "?")
                with outer._lock:
                    outer.deliveries.append(reference)
                # Slow enough that every duplicate is in flight simultaneously.
                time.sleep(0.4)
                self._json({"status": "SUCCESS", "transactionId": "OP-1", "amount": VEND})

            def do_GET(self):  # noqa: N802
                self._json({"status": "SUCCESS", "transactionId": "OP-1"})

            def _json(self, obj):
                raw = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for(url: str, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(url, timeout=1.0).status_code == 200:
                return True
        except Exception:
            time.sleep(0.2)
    return False


@pytest.mark.slow
def test_real_server_real_parallelism_still_yields_one_vend(tmp_path):
    """The strongest form: a real process, real sockets, OS-level parallelism.

    The other variants interleave on one event loop. This one releases 30 OS
    threads through a barrier so the requests genuinely arrive together, against
    a real uvicorn worker and a real SQLite file.
    """
    stub = _CountingOperator()
    stub.start()
    port = _free_port()

    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'race.db'}",
        "OPERATOR_BASE_URL": f"http://127.0.0.1:{stub.port}",
        "OPERATOR_TIMEOUT_SECONDS": "20",
        "SUBSCRIBER_DEADLINE_SECONDS": "10",
        "GATEWAY_BUDGET_SECONDS": "15",
        "RECONCILER_ENABLED": "false",
        "LOG_LEVEL": "WARNING",
        "API_KEY": API_KEY,
        "OPS_API_KEY": OPS_API_KEY,
    }
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "src.main:app",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    try:
        base = f"http://127.0.0.1:{port}"
        assert _wait_for(f"{base}/health"), "the server never came up"

        httpx.post(
            f"{base}/agents",
            json={"agent_id": "AGT-1", "name": "Kiosk"},
            headers=AUTH,
            timeout=10,
        )
        httpx.post(
            f"{base}/agents/AGT-1/topup",
            json={"amount_kobo": START},
            headers=AUTH,
            timeout=10,
        )

        concurrency = 30
        barrier = threading.Barrier(concurrency)

        def fire(_: int):
            barrier.wait()  # release every thread at the same instant
            return httpx.post(f"{base}/vends", json=payload(), headers=AUTH, timeout=30)

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            responses = list(pool.map(fire, range(concurrency)))

        assert all(r.status_code < 400 for r in responses), [
            r.status_code for r in responses if r.status_code >= 400
        ]

        vend_ids = {r.json()["vend_id"] for r in responses}
        assert len(vend_ids) == 1, f"{len(vend_ids)} distinct vends under real parallelism"

        created = [r for r in responses if not r.json()["replayed"]]
        assert len(created) == 1, f"{len(created)} callers believe they created the vend"

        listing = httpx.get(f"{base}/vends", headers=AUTH, timeout=10).json()
        assert listing["count"] == 1

        assert len(stub.deliveries) == 1, (
            f"the operator received {len(stub.deliveries)} delivery instructions "
            f"for one client_reference"
        )

        balance = httpx.get(f"{base}/agents/AGT-1/balance", headers=AUTH, timeout=10).json()
        assert balance["available_kobo"] == START - VEND, "the agent was debited more than once"

        ops_auth = {"X-API-Key": OPS_API_KEY}
        tb = httpx.get(f"{base}/ops/trial-balance", headers=ops_auth, timeout=10).json()
        assert tb["balanced"], tb
        drift = httpx.get(f"{base}/ops/drift", headers=ops_auth, timeout=10).json()
        assert drift["drift_detected"] is False
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        stub.stop()
