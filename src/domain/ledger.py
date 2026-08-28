"""Double-entry ledger primitives.

The books are the source of truth for money, not the vend table. Rules:

* Every posting is a *transfer*: a set of entries whose debits equal its credits.
  An unbalanced transfer is never written - it raises instead.
* Entries are append-only. A mistake is corrected by posting a reversing
  transfer, never by editing or deleting an entry.
* Balances are always derivable by replaying entries. Any cached balance is an
  optimisation that must agree with the replay, and there is a drift check that
  proves it.

The account set is deliberately small:

    cash:bank              ASSET      money we actually hold
    agent_float:{id}       LIABILITY  money we owe a specific agent
    suspense:in_flight     LIABILITY  money committed to a vend whose outcome
                                      is not yet established
    operator_payable       LIABILITY  value delivered, owed to the operator

The suspense account is the heart of the design. When the operator gives an
ambiguous answer, money moves *nowhere*: it stays in suspense, where it is
visible, alarmable and reconcilable. It is never optimistically settled and
never optimistically refunded.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import Enum

from src.core.errors import LedgerImbalance, ValidationError
from src.core.money import Money


class Side(str, Enum):
    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


class AccountType(str, Enum):
    ASSET = "ASSET"
    LIABILITY = "LIABILITY"

    @property
    def normal_side(self) -> Side:
        """The side that *increases* this account."""
        return Side.DEBIT if self is AccountType.ASSET else Side.CREDIT


class TransferReason(str, Enum):
    """Why a transfer was posted. Every naira movement has exactly one reason."""

    AGENT_TOPUP = "AGENT_TOPUP"
    VEND_RESERVED = "VEND_RESERVED"
    VEND_DELIVERED = "VEND_DELIVERED"
    VEND_REFUNDED = "VEND_REFUNDED"


# -- accounts ------------------------------------------------------------
CASH_BANK = "cash:bank"
SUSPENSE_IN_FLIGHT = "suspense:in_flight"
OPERATOR_PAYABLE = "operator_payable"
_AGENT_FLOAT_PREFIX = "agent_float:"


def agent_float(agent_id: str) -> str:
    """Canonical account name for an agent's float."""
    if not agent_id or ":" in agent_id:
        raise ValidationError(f"invalid agent id for account name: {agent_id!r}")
    return f"{_AGENT_FLOAT_PREFIX}{agent_id}"


def account_type(account: str) -> AccountType:
    if account == CASH_BANK:
        return AccountType.ASSET
    if account in (SUSPENSE_IN_FLIGHT, OPERATOR_PAYABLE) or account.startswith(_AGENT_FLOAT_PREFIX):
        return AccountType.LIABILITY
    raise ValidationError(f"unknown account {account!r}")


@dataclass(frozen=True, slots=True)
class EntryDraft:
    """One leg of a transfer, before it is persisted."""

    account: str
    side: Side
    amount: Money

    def __post_init__(self) -> None:
        account_type(self.account)  # validates the account exists
        if self.amount.kobo == 0:
            raise ValidationError("a ledger entry may not be for zero")

    def signed_kobo(self) -> int:
        """Amount signed so that a positive number increases the account."""
        return self.amount.kobo if self.side is self.normal_side else -self.amount.kobo

    @property
    def normal_side(self) -> Side:
        return account_type(self.account).normal_side


@dataclass(frozen=True, slots=True)
class TransferDraft:
    """A balanced set of entries, ready to post atomically."""

    reason: TransferReason
    entries: Sequence[EntryDraft]
    vend_id: str | None = None

    def __post_init__(self) -> None:
        if len(self.entries) < 2:
            raise LedgerImbalance("a transfer needs at least two entries")
        debits = sum(e.amount.kobo for e in self.entries if e.side is Side.DEBIT)
        credits = sum(e.amount.kobo for e in self.entries if e.side is Side.CREDIT)
        if debits != credits:
            raise LedgerImbalance(
                f"transfer does not balance: debits={debits} credits={credits}",
                reason=self.reason.value,
                vend_id=self.vend_id,
            )

    @property
    def amount(self) -> Money:
        """Total value moved (one side of the balanced pair)."""
        return Money(sum(e.amount.kobo for e in self.entries if e.side is Side.DEBIT))


# -- posting rules -------------------------------------------------------
# These four functions are the *only* sanctioned money movements. Anything that
# wants to move money must go through one of them, which makes the complete set
# of naira flows in this service readable in one screen.


def topup(agent_id: str, amount: Money) -> TransferDraft:
    """Agent funds their float. Cash comes in, we owe the agent more."""
    return TransferDraft(
        reason=TransferReason.AGENT_TOPUP,
        entries=(
            EntryDraft(CASH_BANK, Side.DEBIT, amount),
            EntryDraft(agent_float(agent_id), Side.CREDIT, amount),
        ),
    )


def reserve_for_vend(agent_id: str, amount: Money, vend_id: str) -> TransferDraft:
    """Commit an agent's float to a vend, before the operator is called.

    Money leaves the agent's float the moment we accept the request. It must not
    be spendable twice while a vend is in flight.
    """
    return TransferDraft(
        reason=TransferReason.VEND_RESERVED,
        vend_id=vend_id,
        entries=(
            EntryDraft(agent_float(agent_id), Side.DEBIT, amount),
            EntryDraft(SUSPENSE_IN_FLIGHT, Side.CREDIT, amount),
        ),
    )


def settle_delivered(amount: Money, vend_id: str) -> TransferDraft:
    """The operator confirmed delivery. Suspense discharges to what we owe them."""
    return TransferDraft(
        reason=TransferReason.VEND_DELIVERED,
        vend_id=vend_id,
        entries=(
            EntryDraft(SUSPENSE_IN_FLIGHT, Side.DEBIT, amount),
            EntryDraft(OPERATOR_PAYABLE, Side.CREDIT, amount),
        ),
    )


def refund_failed(agent_id: str, amount: Money, vend_id: str) -> TransferDraft:
    """The operator confirmed non-delivery. The agent gets their float back."""
    return TransferDraft(
        reason=TransferReason.VEND_REFUNDED,
        vend_id=vend_id,
        entries=(
            EntryDraft(SUSPENSE_IN_FLIGHT, Side.DEBIT, amount),
            EntryDraft(agent_float(agent_id), Side.CREDIT, amount),
        ),
    )


# -- balance computation -------------------------------------------------
@dataclass(frozen=True, slots=True)
class PostedEntry:
    """An entry as read back from storage."""

    account: str
    side: Side
    amount_kobo: int


def balance_of(entries: Iterable[PostedEntry], account: str) -> int:
    """Replay entries to get an account's balance in its natural direction.

    Positive means the account holds what you would expect it to hold: an agent
    float with money in it, a suspense account with money stuck in it.
    """
    normal = account_type(account).normal_side
    total = 0
    for e in entries:
        if e.account != account:
            continue
        total += e.amount_kobo if e.side is normal else -e.amount_kobo
    return total
