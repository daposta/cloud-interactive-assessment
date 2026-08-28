"""Balance and books queries."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.bus import Query
from src.core.money import Money
from src.domain import ledger as ledger_rules
from src.domain.vend import VendStatus
from src.infrastructure.db.models import Agent, VendReadModel
from src.infrastructure.db.session import session_scope
from src.infrastructure.repositories import ledger as ledger_repo


@dataclass(frozen=True, slots=True)
class GetAgentBalance(Query):
    agent_id: str


@dataclass(frozen=True, slots=True)
class GetTrialBalance(Query):
    """Every account, plus the debits-equal-credits proof."""


@dataclass(frozen=True, slots=True)
class GetSuspenseReport(Query):
    """What is stuck, whose money it is, and how long it has been stuck."""


@dataclass(frozen=True, slots=True)
class GetReviewQueue(Query):
    """The worklist: vends waiting on a human, oldest first."""

    limit: int = 100


@dataclass(frozen=True, slots=True)
class GetStrandedCheck(Query):
    """Proof that every unresolved vend has a path forward. Must always be empty."""


@dataclass(frozen=True, slots=True)
class GetDriftReport(Query):
    """Prove the cached balances still agree with a full replay of the entries."""


class GetAgentBalanceHandler:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, query: GetAgentBalance) -> dict:
        from src.core.errors import AgentNotFound

        async with session_scope(self._sessionmaker) as session:
            agent = await session.get(Agent, query.agent_id)
            if agent is None:
                raise AgentNotFound(f"no agent with id {query.agent_id}", agent_id=query.agent_id)

            account = ledger_rules.agent_float(query.agent_id)
            available = await ledger_repo.balance(session, account)

            # How much of this agent's money is currently tied up in vends whose
            # outcome is not yet established.
            stuck_states = [s.value for s in VendStatus if s.holds_suspense]
            in_suspense = (
                await session.execute(
                    select(func.coalesce(func.sum(VendReadModel.amount_kobo), 0)).where(
                        VendReadModel.agent_id == query.agent_id,
                        VendReadModel.status.in_(stuck_states),
                    )
                )
            ).scalar_one()

            return {
                "agent_id": query.agent_id,
                "name": agent.name,
                "available_kobo": available,
                "available": Money(available).naira,
                "in_suspense_kobo": int(in_suspense),
                "in_suspense": Money(int(in_suspense)).naira,
            }


class GetTrialBalanceHandler:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, query: GetTrialBalance) -> dict:
        async with session_scope(self._sessionmaker) as session:
            accounts = await ledger_repo.all_accounts(session)
            balances = {a: await ledger_repo.balance(session, a) for a in accounts}
            debits, credits = await ledger_repo.global_totals(session)
            return {
                "accounts": [
                    {
                        "account": a,
                        "type": ledger_rules.account_type(a).value,
                        "balance_kobo": b,
                        "balance": Money(b).naira if b >= 0 else str(b),
                    }
                    for a, b in balances.items()
                ],
                "total_debits_kobo": debits,
                "total_credits_kobo": credits,
                # The single number that says whether the books are trustworthy.
                "balanced": debits == credits,
            }


class GetSuspenseReportHandler:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, query: GetSuspenseReport) -> dict:
        stuck_states = [s.value for s in VendStatus if s.holds_suspense]
        async with session_scope(self._sessionmaker) as session:
            suspense_kobo = await ledger_repo.balance(session, ledger_rules.SUSPENSE_IN_FLIGHT)

            rows = (
                (
                    await session.execute(
                        select(VendReadModel)
                        .where(VendReadModel.status.in_(stuck_states))
                        .order_by(VendReadModel.created_at)
                    )
                )
                .scalars()
                .all()
            )

            by_status: dict[str, dict] = {}
            by_shape: dict[str, dict] = {}
            for r in rows:
                bucket = by_status.setdefault(r.status, {"count": 0, "amount_kobo": 0})
                bucket["count"] += 1
                bucket["amount_kobo"] += r.amount_kobo

                if r.last_failure_shape:
                    shape = by_shape.setdefault(
                        r.last_failure_shape, {"count": 0, "amount_kobo": 0}
                    )
                    shape["count"] += 1
                    shape["amount_kobo"] += r.amount_kobo

            return {
                "suspense_balance_kobo": suspense_kobo,
                "suspense_balance": Money(suspense_kobo).naira,
                "unresolved_vend_count": len(rows),
                "by_status": by_status,
                # Live incident view: which operator problem is holding up money
                # right now. A spike in one shape is one thing to go and fix.
                "by_failure_shape": by_shape,
                # The suspense account and the open vends must account for the
                # same money. If they disagree, something moved that should not have.
                "reconciles": suspense_kobo == sum(r.amount_kobo for r in rows),
                "oldest": [
                    {
                        "vend_id": r.vend_id,
                        "agent_id": r.agent_id,
                        "amount_kobo": r.amount_kobo,
                        "status": r.status,
                        "attempts": r.reconcile_attempts,
                        "created_at": r.created_at,
                        "failure_shape": r.last_failure_shape,
                        "last_error": r.last_error,
                    }
                    for r in rows[:20]
                ],
            }


class GetDriftReportHandler:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, query: GetDriftReport) -> dict:
        async with session_scope(self._sessionmaker) as session:
            accounts = await ledger_repo.all_accounts(session)
            drifts = []
            for account in accounts:
                cached = await ledger_repo.balance(session, account)
                replayed = await ledger_repo.replay_balance(session, account)
                if cached != replayed:
                    drifts.append(
                        {"account": account, "cached_kobo": cached, "replayed_kobo": replayed}
                    )
            return {
                "accounts_checked": len(accounts),
                "drift_detected": bool(drifts),
                "drifts": drifts,
            }


# Every non-terminal state must be resolvable by exactly one of these two routes.
_AUTOMATIC = frozenset(
    s.value for s in (VendStatus.PENDING, VendStatus.DISPATCHING, VendStatus.UNKNOWN)
)
_BY_HAND = frozenset({VendStatus.MANUAL_REVIEW.value})


class GetReviewQueueHandler:
    """What a human needs to resolve a parked vend, in one response."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, query: GetReviewQueue) -> dict:
        async with session_scope(self._sessionmaker) as session:
            rows = (
                (
                    await session.execute(
                        select(VendReadModel)
                        .where(VendReadModel.status == VendStatus.MANUAL_REVIEW.value)
                        .order_by(VendReadModel.created_at)
                        .limit(max(1, min(query.limit, 500)))
                    )
                )
                .scalars()
                .all()
            )

            total_held = sum(r.amount_kobo for r in rows)

            # The operational question is rarely "what happened to vend X" - it
            # is "what is the ONE problem holding up these forty vends". Grouping
            # by shape turns a queue of individual judgement calls into a short
            # list of incidents, most of which have a single fix.
            by_shape: dict[str, dict] = {}
            for r in rows:
                shape = r.last_failure_shape or "unclassified"
                bucket = by_shape.setdefault(shape, {"count": 0, "amount_kobo": 0})
                bucket["count"] += 1
                bucket["amount_kobo"] += r.amount_kobo

            return {
                "count": len(rows),
                "total_held_kobo": total_held,
                "total_held": Money(total_held).naira,
                "by_failure_shape": by_shape,
                "resolve_with": "POST /ops/vends/{vend_id}/resolve",
                "items": [
                    {
                        "vend_id": r.vend_id,
                        "agent_id": r.agent_id,
                        "msisdn": r.msisdn,
                        "amount_kobo": r.amount_kobo,
                        "amount": Money(r.amount_kobo).naira,
                        # What to look up in the operator's own reporting.
                        "operator_reference": r.operator_reference,
                        "attempts": r.reconcile_attempts,
                        # Why the automatic path gave up.
                        "failure_shape": r.last_failure_shape,
                        "last_error": r.last_error,
                        "created_at": r.created_at,
                        "held_since": r.updated_at,
                        "audit": f"/vends/{r.vend_id}/audit",
                    }
                    for r in rows
                ],
            }


class GetStrandedCheckHandler:
    """Assert that no vend is sitting outside both resolution routes.

    Derived from first principles rather than by re-running the sweeper's own
    query: every vend that is not terminal must be either in a state the sweeper
    claims, or parked for a human. A new VendStatus added without wiring it into
    one of those two routes shows up here instead of silently accumulating.
    """

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def handle(self, query: GetStrandedCheck) -> dict:
        terminal = [s.value for s in VendStatus if s.is_terminal]
        has_a_route = list(_AUTOMATIC | _BY_HAND)

        async with session_scope(self._sessionmaker) as session:
            stranded = (
                (
                    await session.execute(
                        select(VendReadModel).where(
                            VendReadModel.status.not_in(terminal),
                            VendReadModel.status.not_in(has_a_route),
                        )
                    )
                )
                .scalars()
                .all()
            )

            counts = dict(
                (
                    await session.execute(
                        select(VendReadModel.status, func.count())
                        .where(VendReadModel.status.not_in(terminal))
                        .group_by(VendReadModel.status)
                    )
                ).all()
            )

            return {
                "stranded_count": len(stranded),
                "stranded": [
                    {"vend_id": r.vend_id, "status": r.status, "amount_kobo": r.amount_kobo}
                    for r in stranded
                ],
                "unresolved_by_status": counts,
                "routes": {
                    "automatic_reconciliation": sorted(_AUTOMATIC),
                    "human_resolution": sorted(_BY_HAND),
                },
                # The assertion this endpoint exists to make.
                "every_vend_has_a_path_forward": not stranded,
            }
