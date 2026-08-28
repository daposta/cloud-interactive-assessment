"""The USSD session state machine.

Pure logic: no database, no HTTP, no clock. Given where a session is and what
the subscriber just typed, it says what to do next. That makes every branch of
the menu testable without a server, which matters because the branches are where
subscribers get stuck.

The gateway contract this serves:

* Each keypress produces a **new callback** carrying the *entire* input history
  for the session, joined by ``*``. First callback ``text=""``, then ``"1"``,
  then ``"1*08031234567"``, and so on.
* The reply is plain text beginning with ``CON`` (expect more input) or ``END``
  (session over).

Because the gateway resends the accumulated text, the input is *almost* enough
to derive the state. It is not sufficient on its own, for one reason that costs
money: the last step performs a vend, and a retried callback carries identical
text. Deriving state purely from ``text`` would vend twice. So the session is
persisted, and what was already done for a given input is remembered.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum

from src.core.errors import ValidationError
from src.core.money import Money
from src.domain.msisdn import normalise_msisdn


class Step(str, Enum):
    """Where the subscriber is in the menu."""

    MAIN_MENU = "MAIN_MENU"
    ASK_RECIPIENT = "ASK_RECIPIENT"
    ASK_AMOUNT = "ASK_AMOUNT"
    CONFIRM = "CONFIRM"
    DONE = "DONE"

    @property
    def is_terminal(self) -> bool:
        return self is Step.DONE


class Reply(str, Enum):
    CON = "CON"  # more input expected
    END = "END"  # session over


@dataclass(frozen=True, slots=True)
class Prompt:
    """What to send back to the gateway."""

    kind: Reply
    text: str

    def render(self) -> str:
        """The wire format: `CON ...` or `END ...`."""
        return f"{self.kind.value} {self.text}"


@dataclass(frozen=True, slots=True)
class VendIntent:
    """What the subscriber confirmed. The caller turns this into a vend."""

    msisdn: str
    amount: Money


@dataclass(frozen=True, slots=True)
class SessionState:
    """Everything the machine needs to remember between callbacks."""

    step: Step = Step.MAIN_MENU
    recipient: str | None = None
    amount_kobo: int | None = None


@dataclass(frozen=True, slots=True)
class Transition:
    """The whole result of one callback: what to say, and the new state.

    Returning both is what lets the machine stay pure. The caller persists
    ``state`` and sends ``prompt``; nothing here touches a database or a clock.
    """

    prompt: Prompt
    state: SessionState
    #: Set once the subscriber has confirmed. The caller turns it into a vend
    #: and substitutes the real outcome into the reply.
    vend: VendIntent | None = None


# -- copy ----------------------------------------------------------------
# USSD screens are hard-limited (160-182 chars depending on the network) and are
# read on a feature phone by someone standing at a kiosk. Short sentences, the
# number always visible, and never a word the subscriber has to interpret.
MAIN_MENU = "Welcome to Airtime\n1. Buy airtime\n2. Check balance"
ASK_RECIPIENT = "Enter the number to top up\nor press 1 for your own number"
ASK_AMOUNT = "Enter amount in naira"
INVALID_CHOICE = "Sorry, that is not an option."
INVALID_NUMBER = "That does not look like a valid number."
INVALID_AMOUNT = "Enter a whole number of naira, digits only."
CANCELLED = "Cancelled. Nothing has been charged."
EXPIRED = "Your session timed out. Please dial again."
NOT_REGISTERED = "This number is not registered for airtime vending."

#: Placeholders the caller substitutes, because answering them needs the ledger
#: or the operator - neither of which belongs in a pure state machine.
BALANCE_TOKEN = "\x00BALANCE"
VEND_TOKEN = "\x00VEND"


def confirm_prompt(recipient: str, amount: Money) -> str:
    return f"Send {amount} airtime to\n{recipient}?\n1. Confirm\n2. Cancel"


def _latest(text: str) -> str:
    """The most recent keypress. The gateway sends the whole history."""
    return text.rsplit("*", 1)[-1].strip() if text else ""


def derive(text: str, caller_msisdn: str) -> SessionState:
    """Rebuild the session position by replaying the gateway's accumulated text.

    Used only when the stored session is missing - a restart, a deploy, or an
    instance that has never seen this session. The gateway carries the whole
    input history on every callback, so the position is recoverable, and
    recovering it means a subscriber mid-flow sees the screen they expected
    rather than being dropped back to the main menu.

    Only the *position* is rebuilt. Whether a vend already happened is never
    inferred from the text - that lives in the session row and in the vend's
    idempotency key, because inferring it would vend twice.
    """
    state = SessionState()
    if not text:
        return state
    segments = text.split("*")
    for i in range(len(segments)):
        prefix = "*".join(segments[: i + 1])
        state = advance(state, prefix, caller_msisdn).state
        if state.step is Step.DONE:
            break
    return state


def advance(state: SessionState, text: str, caller_msisdn: str) -> Transition:
    """Take the session one step forward.

    ``text`` is the gateway's full accumulated input; only the latest segment is
    consumed, because ``state`` already holds what came before.
    """
    entry = _latest(text)

    if state.step is Step.MAIN_MENU:
        return _from_main_menu(entry)
    if state.step is Step.ASK_RECIPIENT:
        return _from_recipient(state, entry, caller_msisdn)
    if state.step is Step.ASK_AMOUNT:
        return _from_amount(state, entry)
    if state.step is Step.CONFIRM:
        return _from_confirm(state, entry)

    # DONE. A callback after the session ended is the gateway repeating itself;
    # the caller replays the stored reply rather than reaching here.
    return _end("This session has ended.", state)


def _con(text: str, state: SessionState) -> Transition:
    return Transition(Prompt(Reply.CON, text), state)


def _end(text: str, state: SessionState, vend: VendIntent | None = None) -> Transition:
    return Transition(Prompt(Reply.END, text), replace(state, step=Step.DONE), vend)


def _from_main_menu(entry: str) -> Transition:
    if entry == "":
        # The opening callback carries no input: just show the menu.
        return _con(MAIN_MENU, SessionState(step=Step.MAIN_MENU))
    if entry == "1":
        return _con(ASK_RECIPIENT, SessionState(step=Step.ASK_RECIPIENT))
    if entry == "2":
        # Balance is answered by the caller, which is the side with the ledger.
        return _end(BALANCE_TOKEN, SessionState())
    return _end(INVALID_CHOICE, SessionState())


def _from_recipient(state: SessionState, entry: str, caller_msisdn: str) -> Transition:
    raw = caller_msisdn if entry == "1" else entry
    try:
        recipient = normalise_msisdn(raw)
    except ValidationError:
        # Re-prompt rather than end: a mistyped digit should not cost the
        # subscriber the whole session and a fresh dial.
        return _con(f"{INVALID_NUMBER}\n{ASK_RECIPIENT}", state)
    return _con(ASK_AMOUNT, replace(state, step=Step.ASK_AMOUNT, recipient=recipient))


def _from_amount(state: SessionState, entry: str) -> Transition:
    if not entry.isdigit() or int(entry) <= 0:
        return _con(f"{INVALID_AMOUNT}\n{ASK_AMOUNT}", state)

    amount = Money.from_naira(int(entry))
    return _con(
        confirm_prompt(state.recipient or "", amount),
        replace(state, step=Step.CONFIRM, amount_kobo=amount.kobo),
    )


def _from_confirm(state: SessionState, entry: str) -> Transition:
    if entry == "2":
        return _end(CANCELLED, state)
    if entry != "1":
        prompt = confirm_prompt(state.recipient or "", Money(state.amount_kobo or 0))
        return _con(f"{INVALID_CHOICE}\n{prompt}", state)

    return _end(
        VEND_TOKEN,
        state,
        vend=VendIntent(msisdn=state.recipient or "", amount=Money(state.amount_kobo or 0)),
    )
