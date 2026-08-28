"""Handling one USSD callback.

Three things have to be true at once, and they pull against each other:

1. **The gateway retries.** A callback that is slow or whose response is lost
   is sent again, byte-identical. A subscriber double-tapping *Confirm*
   produces the same thing. Neither may vend twice.

2. **The subscriber has one screen.** Whatever we answer is the entire
   interaction. There is no second chance to correct it, and no callback to
   send later.

3. **Eight seconds, total.** The operator does not know that.

The resolution is the same shape used everywhere else in this service: never
guess, and make the safe path the structural one.

    retry safety   two independent layers - a reply cache keyed on the exact
                   input, and the vend's own idempotency key derived from the
                   session id. Either alone would do; both means a miss in one
                   is caught by the other.

    the deadline   we stop waiting, we do not stop the vend. If the operator
                   has not answered in time the subscriber is told the truth -
                   held, confirmation by SMS - and the detached call resolves
                   the vend exactly as it would have done.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.application.commands.submit_vend import SubmitVend, SubmitVendHandler
from src.core.bus import Command
from src.core.errors import AgentNotFound, AppError
from src.core.logging import bound, mask_msisdn
from src.core.money import Money
from src.domain import ledger as ledger_rules
from src.domain import ussd as menu
from src.domain.vend import VendStatus
from src.infrastructure.db.session import session_scope
from src.infrastructure.repositories import ledger as ledger_repo
from src.infrastructure.repositories import ussd_sessions as sessions

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class UssdCallback(Command):
    session_id: str
    service_code: str
    phone_number: str
    text: str


# What the subscriber sees for each vend outcome. Every line is written for
# someone holding a feature phone who will not get a second screen.
_OUTCOME = {
    VendStatus.DELIVERED.value: "Airtime sent to {recipient}. Amount {amount}.",
    VendStatus.FAILED.value: ("Sorry, that did not go through. You have not been charged."),
    # Held, not failed and not delivered. Saying "failed" here would be a lie
    # that the reconciler then contradicts by taking the money.
    VendStatus.UNKNOWN.value: (
        "Your request is being confirmed. {amount} is held and you will get an "
        "SMS shortly. Do not try again."
    ),
}
_OUTCOME[VendStatus.MANUAL_REVIEW.value] = _OUTCOME[VendStatus.UNKNOWN.value]
_OUTCOME[VendStatus.PENDING.value] = _OUTCOME[VendStatus.UNKNOWN.value]
_OUTCOME[VendStatus.DISPATCHING.value] = _OUTCOME[VendStatus.UNKNOWN.value]


class UssdCallbackHandler:
    """Turns one gateway callback into one plain-text reply."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        submit_vend: SubmitVendHandler,
        *,
        session_ttl_seconds: int,
        agent_id_prefix: str,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._submit_vend = submit_vend
        self._ttl = session_ttl_seconds
        self._agent_prefix = agent_id_prefix

    async def handle(self, command: UssdCallback) -> str:
        with bound(
            ussd_session_id=command.session_id,
            msisdn=mask_msisdn(command.phone_number),
        ):
            return await self._dispatch(command)

    async def _dispatch(self, command: UssdCallback) -> str:
        replayed = await self._replay_if_seen(command)
        if replayed is not None:
            return replayed

        state, row_exists = await self._load_state(command)
        if state is None:
            # Expired between callbacks. Ending is honest: the flow it was
            # partway through no longer exists, and silently restarting would
            # show a main menu to someone who thought they were confirming.
            return await self._finish(
                command, menu.Prompt(menu.Reply.END, menu.EXPIRED).render(), None, restart=True
            )

        transition = menu.advance(state, command.text, command.phone_number)
        reply = transition.prompt.render()
        vend_id = None

        if transition.prompt.text == menu.BALANCE_TOKEN:
            reply = menu.Prompt(menu.Reply.END, await self._balance_line(command)).render()
        elif transition.vend is not None:
            reply, vend_id = await self._vend(command, transition.vend)

        return await self._finish(
            command, reply, transition.state, vend_id=vend_id, create=not row_exists
        )

    # -- retry safety, layer one -----------------------------------------
    async def _replay_if_seen(self, command: UssdCallback) -> str | None:
        """Return the stored reply if this exact input was already answered.

        The gateway resends the full accumulated text, so a retry is
        byte-identical to the original. Answering from the cache means the state
        machine is never re-run and the confirm step never vends twice.
        """
        async with session_scope(self._sessionmaker) as session:
            row = await sessions.get(session, command.session_id)
            if row is None or row.last_reply == "":
                return None
            if row.last_text != command.text:
                return None

            logger.info(
                "replaying the stored reply for a repeated callback",
                extra={
                    "ussd_event": "replayed",
                    "text": command.text,
                    "vend_id": row.vend_id,
                    "outcome": "no second vend",
                },
            )
            return row.last_reply

    async def _load_state(self, command: UssdCallback) -> tuple[menu.SessionState | None, bool]:
        async with session_scope(self._sessionmaker) as session:
            row = await sessions.get(session, command.session_id)
            if row is None:
                # No stored session: rebuild the position from the gateway's
                # accumulated text so a restart does not strand the subscriber.
                derived = menu.derive(command.text, command.phone_number)
                if derived.step is not menu.Step.MAIN_MENU:
                    logger.info(
                        "rebuilt a lost session from the gateway's input history",
                        extra={"ussd_event": "recovered", "step": derived.step.value},
                    )
                return derived, False
            if sessions.is_expired(row):
                logger.info(
                    "session expired before this callback",
                    extra={"ussd_event": "expired", "step": row.step},
                )
                return None, True
            return sessions.to_state(row), True

    # -- retry safety, layer two -----------------------------------------
    async def _vend(self, command: UssdCallback, intent: menu.VendIntent) -> tuple[str, str | None]:
        """Perform the vend the subscriber confirmed.

        ``client_reference`` is derived from the session id, so a double-tap or
        a retry that slips past the reply cache still lands on the *same* vend.
        The idempotency layer that protects the HTTP API protects this too,
        without a second mechanism to keep in step.
        """
        agent_id = f"{self._agent_prefix}{command.phone_number}"
        try:
            result = await self._submit_vend.handle(
                SubmitVend(
                    agent_id=agent_id,
                    msisdn=intent.msisdn,
                    amount_kobo=intent.amount.kobo,
                    client_reference=f"ussd:{command.session_id}",
                )
            )
        except AgentNotFound:
            return (
                menu.Prompt(menu.Reply.END, menu.NOT_REGISTERED).render(),
                None,
            )
        except AppError as exc:
            # Insufficient float, an amount outside the limits, a bad number the
            # domain rejected. The subscriber gets the reason, not a stack trace.
            logger.info(
                "vend refused during a USSD session",
                extra={"ussd_event": "refused", "code": exc.code, "reason": exc.message},
            )
            return menu.Prompt(menu.Reply.END, _subscriber_text(exc)).render(), None

        template = _OUTCOME.get(result.status, _OUTCOME[VendStatus.UNKNOWN.value])
        text = template.format(recipient=intent.msisdn, amount=intent.amount)
        logger.info(
            "USSD vend answered",
            extra={
                "ussd_event": "vended",
                "vend_id": result.vend_id,
                "status": result.status,
                "replayed": result.replayed,
            },
        )
        return menu.Prompt(menu.Reply.END, text).render(), result.vend_id

    async def _balance_line(self, command: UssdCallback) -> str:
        agent_id = f"{self._agent_prefix}{command.phone_number}"
        async with session_scope(self._sessionmaker) as session:
            balance = await ledger_repo.balance(session, ledger_rules.agent_float(agent_id))
        return f"Your balance is {Money(max(balance, 0))}."

    async def _finish(
        self,
        command: UssdCallback,
        reply: str,
        state: menu.SessionState | None,
        *,
        vend_id: str | None = None,
        create: bool = False,
        restart: bool = False,
    ) -> str:
        async with session_scope(self._sessionmaker) as session:
            row = await sessions.get(session, command.session_id)
            if row is None or create and row is None:
                row = await sessions.start(
                    session,
                    session_id=command.session_id,
                    msisdn=command.phone_number,
                    service_code=command.service_code,
                    ttl_seconds=self._ttl,
                )
            await sessions.save(
                session,
                row,
                state=state or menu.SessionState(step=menu.Step.DONE),
                text=command.text,
                reply=reply,
                ttl_seconds=self._ttl,
                vend_id=vend_id,
            )
        return reply


def _subscriber_text(exc: AppError) -> str:
    """Turn an application error into one line a subscriber can act on."""
    ctx = exc.context
    if exc.code == "insufficient_float":
        return (
            f"Your balance is {ctx.get('available', '0.00')}. "
            f"You need {ctx.get('required', '')} for this. Please top up."
        )
    if exc.code == "validation_error":
        return "Sorry, that request was not valid. Please dial again."
    return "Sorry, we could not complete that. You have not been charged."
