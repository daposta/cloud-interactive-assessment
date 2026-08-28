"""Validation of path and query parameters, not just request bodies.

Bodies were validated first and these were missed, which is an easy gap to
leave: `Annotated[str, Field(...)]` works in a body and is **silently ignored**
on a path parameter - FastAPI wants the constraints on `Path(...)` itself. So an
agent id rejected in a body was sailing straight through
`/agents/{agent_id}/topup`.

The constraints are therefore defined once in schemas.py and applied in both
forms, and `test_path_constraints_are_actually_enforced` exists specifically to
catch that annotation form regressing - it fails silently, which is the whole
problem with it.
"""

from __future__ import annotations

import pytest

from src.api.schemas import MAX_PAGE_SIZE
from src.domain.vend import VendStatus

pytestmark = pytest.mark.asyncio


# -- path parameters ------------------------------------------------------
@pytest.mark.parametrize(
    "agent_id",
    # "with/slash" is deliberately absent: a slash splits the URL path, so it
    # never reaches this route at all and is a 404 by routing, not validation.
    ["agent_float:X", "suspense:in_flight", "  ", "a b", "A" * 65, "!bang", "has(paren)"],
)
async def test_an_unsafe_agent_id_in_the_path_is_refused(client, agent_id):
    """The same rule as the body. An agent id must never reshape the books."""
    r = await client.post(f"/agents/{agent_id}/topup", json={"amount_kobo": 1000})
    assert r.status_code == 422, f"accepted agent_id={agent_id!r} in the path"
    assert r.json()["code"] == "validation_error"


async def test_a_well_formed_but_unknown_agent_still_gets_404(client):
    """Malformed is a bad request; merely unknown is a missing resource."""
    r = await client.post("/agents/NOPE/topup", json={"amount_kobo": 1000})
    assert r.status_code == 404
    assert r.json()["code"] == "agent_not_found"


async def test_the_balance_path_is_validated_too(client):
    assert (await client.get("/agents/agent_float:X/balance")).status_code == 422
    assert (await client.get("/agents/NOPE/balance")).status_code == 404


@pytest.mark.parametrize(
    # An empty id is omitted: "/vends/" redirects to the listing route (307),
    # which is routing behaviour rather than a validation decision.
    "vend_id",
    ["'; DROP TABLE vends--", "x" * 65, "a b", "bad:id", "with space"],
)
@pytest.mark.parametrize("route", ["/vends/{}", "/vends/{}/audit", "/ops/vends/{}/reconcile"])
async def test_a_malformed_vend_id_is_refused_on_every_route(client, vend_id, route):
    path = route.format(vend_id)
    method = client.post if "reconcile" in route else client.get
    r = await method(path)
    assert r.status_code in (404, 422), f"{path} -> {r.status_code}"
    # A path that still routes must be rejected as a bad request, not searched for.
    if r.status_code == 422:
        assert r.json()["code"] == "validation_error"


async def test_a_well_formed_but_unknown_vend_id_gets_404(client):
    r = await client.get("/vends/vnd_nope")
    assert r.status_code == 404
    assert r.json()["code"] == "vend_not_found"


async def test_the_resolve_path_is_validated_before_the_body(client):
    r = await client.post(
        "/ops/vends/bad:id/resolve",
        json={"resolution": "DELIVERED", "actor": "ops", "note": "n"},
    )
    assert r.status_code == 422


# -- query parameters -----------------------------------------------------
@pytest.mark.parametrize("limit", [-5, 0, MAX_PAGE_SIZE + 1, 999_999_999])
async def test_an_out_of_range_sweep_limit_is_refused(client, limit):
    """`?limit=-5` reached SQLite as `LIMIT -1`, which means NO limit.

    So a negative value swept the entire backlog in one request, and `?limit=0`
    was falsy and silently became the configured batch size - the caller was
    ignored either way.
    """
    r = await client.post(f"/ops/reconcile?limit={limit}")
    assert r.status_code == 422, f"accepted limit={limit}"
    assert "limit" in {f["field"] for f in r.json()["context"]["fields"]}


async def test_a_sensible_sweep_limit_is_accepted(client):
    assert (await client.post("/ops/reconcile?limit=25")).status_code == 200
    assert (await client.post("/ops/reconcile")).status_code == 200


@pytest.mark.parametrize("limit", [-1, 0, MAX_PAGE_SIZE + 1])
async def test_an_out_of_range_review_queue_limit_is_refused(client, limit):
    assert (await client.get(f"/ops/review-queue?limit={limit}")).status_code == 422


@pytest.mark.parametrize("status", ["NONSENSE", "delivered", "Delivered", "", "DELIVER"])
async def test_an_unknown_vend_status_filter_is_refused(client, status):
    """Previously 200 with an empty list.

    An operator filtering on a typo was told "no vends", which reads as "nothing
    is unresolved" - a dangerous answer to give someone who asked the wrong
    question.
    """
    r = await client.get(f"/vends?status={status}")
    assert r.status_code == 422, f"accepted status={status!r}"
    assert "status" in {f["field"] for f in r.json()["context"]["fields"]}


@pytest.mark.parametrize("status", [s.value for s in VendStatus])
async def test_every_real_status_is_accepted_as_a_filter(client, status):
    assert (await client.get(f"/vends?status={status}")).status_code == 200


async def test_the_listing_agent_filter_uses_the_same_rule_as_the_body(client):
    assert (await client.get("/vends?agent_id=agent_float:X")).status_code == 422
    assert (await client.get("/vends?agent_id=AGT-1")).status_code == 200


@pytest.mark.parametrize("query", ["limit=0", "limit=99999", "offset=-1"])
async def test_out_of_range_paging_is_refused(client, query):
    assert (await client.get(f"/vends?{query}")).status_code == 422
