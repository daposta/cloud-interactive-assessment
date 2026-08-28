"""Unit tests for the domain rules, with no database and no HTTP."""

from __future__ import annotations

import pytest

from src.core.errors import InvalidStateTransition, LedgerImbalance, ValidationError
from src.core.money import Money, MoneyError
from src.domain import ledger as rules
from src.domain.ledger import EntryDraft, Side, TransferDraft, TransferReason
from src.domain.msisdn import normalise_msisdn
from src.domain.vend import VendStatus, assert_can_transition


# -- money ---------------------------------------------------------------
def test_money_rejects_non_integer_and_negative():
    with pytest.raises(MoneyError):
        Money(-1)
    with pytest.raises(MoneyError):
        Money(1.5)  # type: ignore[arg-type]
    with pytest.raises(MoneyError):
        Money(True)  # bools are ints in Python; not a valid amount


def test_money_subtraction_cannot_go_negative():
    """An underflow is a bug, and must not silently become a negative balance."""
    with pytest.raises(MoneyError):
        Money.from_naira(10) - Money.from_naira(20)


def test_money_formats_kobo_correctly():
    assert Money(50_000).naira == "500.00"
    assert Money(5).naira == "0.05"
    assert Money(123_45).naira == "123.45"


# -- msisdn --------------------------------------------------------------
@pytest.mark.parametrize(
    "raw",
    ["08031234567", "+2348031234567", "2348031234567", "0803 123 4567", "0803-123-4567"],
)
def test_equivalent_numbers_normalise_to_one_form(raw):
    assert normalise_msisdn(raw) == "2348031234567"


@pytest.mark.parametrize("raw", ["", "   ", "0123456789", "080312345", "abcdefghijk"])
def test_invalid_numbers_are_rejected(raw):
    with pytest.raises(ValidationError):
        normalise_msisdn(raw)


# -- ledger --------------------------------------------------------------
def test_an_unbalanced_transfer_cannot_be_constructed():
    with pytest.raises(LedgerImbalance):
        TransferDraft(
            reason=TransferReason.AGENT_TOPUP,
            entries=(
                EntryDraft(rules.CASH_BANK, Side.DEBIT, Money(100)),
                EntryDraft(rules.OPERATOR_PAYABLE, Side.CREDIT, Money(99)),
            ),
        )


def test_a_one_legged_transfer_cannot_be_constructed():
    with pytest.raises(LedgerImbalance):
        TransferDraft(
            reason=TransferReason.AGENT_TOPUP,
            entries=(EntryDraft(rules.CASH_BANK, Side.DEBIT, Money(100)),),
        )


def test_a_zero_entry_is_rejected():
    with pytest.raises(ValidationError):
        EntryDraft(rules.CASH_BANK, Side.DEBIT, Money(0))


def test_unknown_accounts_are_rejected():
    with pytest.raises(ValidationError):
        EntryDraft("petty_cash", Side.DEBIT, Money(100))


@pytest.mark.parametrize(
    "draft",
    [
        rules.topup("A1", Money(50_000)),
        rules.reserve_for_vend("A1", Money(50_000), "vnd_1"),
        rules.settle_delivered(Money(50_000), "vnd_1"),
        rules.refund_failed("A1", Money(50_000), "vnd_1"),
    ],
)
def test_every_sanctioned_posting_rule_balances(draft):
    debits = sum(e.amount.kobo for e in draft.entries if e.side is Side.DEBIT)
    credits = sum(e.amount.kobo for e in draft.entries if e.side is Side.CREDIT)
    assert debits == credits


def test_reserving_moves_float_into_suspense():
    draft = rules.reserve_for_vend("A1", Money(50_000), "vnd_1")
    by_account = {e.account: e.side for e in draft.entries}
    assert by_account[rules.agent_float("A1")] is Side.DEBIT
    assert by_account[rules.SUSPENSE_IN_FLIGHT] is Side.CREDIT


# -- state machine -------------------------------------------------------
@pytest.mark.parametrize(
    ("current", "target"),
    [
        (VendStatus.PENDING, VendStatus.DISPATCHING),
        (VendStatus.PENDING, VendStatus.FAILED),
        (VendStatus.DISPATCHING, VendStatus.DELIVERED),
        (VendStatus.DISPATCHING, VendStatus.FAILED),
        (VendStatus.DISPATCHING, VendStatus.UNKNOWN),
        (VendStatus.UNKNOWN, VendStatus.DELIVERED),
        (VendStatus.UNKNOWN, VendStatus.FAILED),
        (VendStatus.UNKNOWN, VendStatus.MANUAL_REVIEW),
        (VendStatus.MANUAL_REVIEW, VendStatus.DELIVERED),
        (VendStatus.MANUAL_REVIEW, VendStatus.FAILED),
        # The escalation route out of every unresolved state.
        (VendStatus.PENDING, VendStatus.MANUAL_REVIEW),
        (VendStatus.DISPATCHING, VendStatus.MANUAL_REVIEW),
    ],
)
def test_sanctioned_transitions_are_allowed(current, target):
    assert_can_transition(current, target, vend_id="v")


@pytest.mark.parametrize(
    ("current", "target"),
    [
        # A vend must never settle without evidence it was dispatched.
        (VendStatus.PENDING, VendStatus.DELIVERED),
        (VendStatus.PENDING, VendStatus.UNKNOWN),
        # Terminal means terminal. Money moves exactly once.
        (VendStatus.DELIVERED, VendStatus.FAILED),
        (VendStatus.DELIVERED, VendStatus.UNKNOWN),
        (VendStatus.FAILED, VendStatus.DELIVERED),
        (VendStatus.FAILED, VendStatus.MANUAL_REVIEW),
        # A settled vend cannot be re-dispatched.
        (VendStatus.DELIVERED, VendStatus.DISPATCHING),
    ],
)
def test_unsanctioned_transitions_are_refused(current, target):
    with pytest.raises(InvalidStateTransition):
        assert_can_transition(current, target, vend_id="v")


def test_every_unresolved_state_can_reach_a_human():
    """No vend may be stuck in a state with no door to manual resolution.

    A state that cannot reach MANUAL_REVIEW is one where a vend can sit with its
    money held and nobody ever shown it.
    """
    from src.domain.vend import _ALLOWED

    for status in VendStatus:
        if status.is_terminal or status is VendStatus.MANUAL_REVIEW:
            continue
        assert VendStatus.MANUAL_REVIEW in _ALLOWED[status], (
            f"{status.value} cannot escalate to a human"
        )


def test_exactly_the_unresolved_states_hold_suspense():
    holding = {s for s in VendStatus if s.holds_suspense}
    assert holding == {
        VendStatus.PENDING,
        VendStatus.DISPATCHING,
        VendStatus.UNKNOWN,
        VendStatus.MANUAL_REVIEW,
    }
    # The corollary that matters: a resolved vend never holds money.
    assert not VendStatus.DELIVERED.holds_suspense
    assert not VendStatus.FAILED.holds_suspense
