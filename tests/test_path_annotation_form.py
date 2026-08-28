"""A guard on the annotation form itself.

`Annotated[str, Field(...)]` validates a request body and is **silently ignored**
on a path parameter - FastAPI wants the constraints on `Path(...)`. The broken
form looks identical to the working one and simply lets everything through, so
it has to be checked rather than reviewed. That is exactly how an agent id
rejected in a body ended up sailing through `/agents/{agent_id}/topup`.

Deliberately no `from __future__ import annotations` here: it would turn the
annotations into forward references that a locally-built FastAPI app cannot
resolve, which is itself a small demonstration of how easily this breaks.
"""

import asyncio

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api.schemas import AGENT_ID, VEND_ID, AgentId, AgentIdPath, VendIdPath


def test_path_constraints_are_actually_enforced():
    app = FastAPI()

    @app.get("/agent/{v}")
    async def _agent(v: AgentIdPath):
        return {"v": v}

    @app.get("/vend/{v}")
    async def _vend(v: VendIdPath):
        return {"v": v}

    async def check():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            assert (await c.get("/agent/AGT-1")).status_code == 200
            assert (await c.get("/agent/bad:id")).status_code == 422, (
                "AgentIdPath is not enforcing its pattern - is it declared with "
                "Field(...) instead of Path(...)? That form fails silently."
            )
            assert (await c.get("/agent/" + "A" * 65)).status_code == 422
            assert (await c.get("/vend/vnd_ok")).status_code == 200
            assert (await c.get("/vend/bad id")).status_code == 422

    asyncio.run(check())


def _constraints(annotated) -> dict:
    """Read the constraints off either a Field(...) or a Path(...) annotation.

    Both expose them the same way - as a list of pydantic metadata objects -
    which is what makes comparing the two forms possible at all.
    """
    found: dict = {}
    for item in annotated.__metadata__[0].metadata:
        for attr in ("min_length", "max_length", "pattern"):
            value = getattr(item, attr, None)
            if value is not None:
                found[attr] = value
    return found


def test_body_and_path_share_one_set_of_constraints():
    """They must not drift: that divergence is what let the gap open."""
    assert _constraints(AgentId) == AGENT_ID
    assert _constraints(AgentIdPath) == AGENT_ID
    assert _constraints(VendIdPath) == VEND_ID
