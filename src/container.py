"""Composition root.

Every dependency in the service is constructed here and nowhere else. Handlers
receive what they need through their constructors, which is what makes the whole
application layer testable against a fake operator without a single patch or
monkeypatch in the main code path.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.application.commands import agents as agent_cmds
from src.application.commands import manual as manual_cmds
from src.application.commands import reconcile as reconcile_cmds
from src.application.commands import submit_vend as submit_cmds
from src.application.commands import ussd as ussd_cmds
from src.application.commands.dispatch import VendDispatcher
from src.application.commands.outcomes import ResolutionPolicy
from src.application.ports.operator import OperatorClient
from src.application.queries import accounts as account_queries
from src.application.queries import vends as vend_queries
from src.config import Settings
from src.core.bus import CommandBus, QueryBus
from src.infrastructure.db.session import build_engine, build_sessionmaker
from src.infrastructure.workers.reconciler import ReconciliationWorker


@dataclass
class Container:
    settings: Settings
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    operator: OperatorClient
    commands: CommandBus
    queries: QueryBus
    dispatcher: VendDispatcher
    reconcile_due: reconcile_cmds.ReconcileDueHandler
    worker: ReconciliationWorker


def build_container(settings: Settings, operator: OperatorClient) -> Container:
    """Wire the object graph.

    The operator is injected rather than constructed here so that tests can
    supply a fake without the production adapter ever being reachable from the
    code under test.
    """
    engine = build_engine(settings)
    sessionmaker = build_sessionmaker(engine)

    policy = ResolutionPolicy.from_settings(settings)
    dispatcher = VendDispatcher(
        sessionmaker,
        operator,
        policy=policy,
        operator_timeout_seconds=settings.operator_timeout_seconds,
    )

    reconcile_one = reconcile_cmds.ReconcileVendHandler(
        sessionmaker,
        operator,
        dispatcher,
        policy=policy,
    )
    reconcile_due = reconcile_cmds.ReconcileDueHandler(
        sessionmaker,
        reconcile_one,
        stuck_after_seconds=settings.reconcile_stuck_after_seconds,
        batch_size=settings.reconcile_batch_size,
    )

    submit_vend = submit_cmds.SubmitVendHandler(
        sessionmaker,
        dispatcher,
        min_vend_kobo=settings.min_vend_kobo,
        max_vend_kobo=settings.max_vend_kobo,
        subscriber_deadline_seconds=settings.subscriber_deadline_seconds,
    )

    commands = CommandBus()
    commands.register(agent_cmds.RegisterAgent, agent_cmds.RegisterAgentHandler(sessionmaker))
    commands.register(agent_cmds.CreditFloat, agent_cmds.CreditFloatHandler(sessionmaker))
    commands.register(submit_cmds.SubmitVend, submit_vend)
    commands.register(
        ussd_cmds.UssdCallback,
        ussd_cmds.UssdCallbackHandler(
            sessionmaker,
            submit_vend,
            session_ttl_seconds=settings.ussd_session_ttl_seconds,
            agent_id_prefix=settings.ussd_agent_prefix,
        ),
    )
    commands.register(reconcile_cmds.ReconcileVend, reconcile_one)
    commands.register(reconcile_cmds.ReconcileDue, reconcile_due)
    commands.register(
        manual_cmds.ResolveVendManually, manual_cmds.ResolveVendManuallyHandler(sessionmaker)
    )

    queries = QueryBus()
    queries.register(vend_queries.GetVend, vend_queries.GetVendHandler(sessionmaker))
    queries.register(vend_queries.ListVends, vend_queries.ListVendsHandler(sessionmaker))
    queries.register(vend_queries.GetVendAudit, vend_queries.GetVendAuditHandler(sessionmaker))
    queries.register(
        account_queries.GetAgentBalance, account_queries.GetAgentBalanceHandler(sessionmaker)
    )
    queries.register(
        account_queries.GetTrialBalance, account_queries.GetTrialBalanceHandler(sessionmaker)
    )
    queries.register(
        account_queries.GetSuspenseReport, account_queries.GetSuspenseReportHandler(sessionmaker)
    )
    queries.register(
        account_queries.GetDriftReport, account_queries.GetDriftReportHandler(sessionmaker)
    )
    queries.register(
        account_queries.GetReviewQueue, account_queries.GetReviewQueueHandler(sessionmaker)
    )
    queries.register(
        account_queries.GetStrandedCheck, account_queries.GetStrandedCheckHandler(sessionmaker)
    )

    worker = ReconciliationWorker(
        reconcile_due, interval_seconds=settings.reconcile_interval_seconds
    )

    return Container(
        settings=settings,
        engine=engine,
        sessionmaker=sessionmaker,
        operator=operator,
        commands=commands,
        queries=queries,
        dispatcher=dispatcher,
        reconcile_due=reconcile_due,
        worker=worker,
    )
