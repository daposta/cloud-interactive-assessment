"""Agent registration, float top-ups, and balances."""

from __future__ import annotations

from fastapi import APIRouter, Depends, status

from src.api.deps import get_commands, get_queries
from src.api.schemas import (
    AgentIdPath,
    AgentResponse,
    BalanceResponse,
    RegisterAgentRequest,
    TopUpRequest,
    TopUpResponse,
)
from src.api.security import require_api_key
from src.application.commands.agents import CreditFloat, RegisterAgent
from src.application.queries.accounts import GetAgentBalance
from src.core.bus import CommandBus, QueryBus

# The guard is declared on the router, not on each route, so a new
# endpoint is protected by default rather than by the author remembering.
router = APIRouter(
    prefix="/agents",
    tags=["agents"],
    dependencies=[Depends(require_api_key)],
    responses={401: {"description": "Missing or invalid X-API-Key"}},
)


@router.post("", response_model=AgentResponse, status_code=status.HTTP_201_CREATED)
async def register_agent(
    body: RegisterAgentRequest, commands: CommandBus = Depends(get_commands)
) -> AgentResponse:
    result = await commands.dispatch(RegisterAgent(agent_id=body.agent_id, name=body.name))
    return AgentResponse(**result)


@router.post("/{agent_id}/topup", response_model=TopUpResponse)
async def top_up(
    body: TopUpRequest,
    agent_id: AgentIdPath,
    commands: CommandBus = Depends(get_commands),
) -> TopUpResponse:
    result = await commands.dispatch(CreditFloat(agent_id=agent_id, amount_kobo=body.amount_kobo))
    return TopUpResponse(**result)


@router.get("/{agent_id}/balance", response_model=BalanceResponse)
async def get_balance(
    agent_id: AgentIdPath,
    queries: QueryBus = Depends(get_queries),
) -> BalanceResponse:
    result = await queries.ask(GetAgentBalance(agent_id=agent_id))
    return BalanceResponse(**result)
