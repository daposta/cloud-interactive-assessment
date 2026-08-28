"""Ledger persistence.

``post`` is the only way entries enter the database. It writes the transfer
header, all of its entries, and the balance updates inside the caller's
transaction, so a transfer is all-or-nothing by construction.
"""

from __future__ import annotations

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import InsufficientFloat, LedgerImbalance
from src.core.ids import new_id
from src.domain.ledger import Side, TransferDraft, account_type
from src.infrastructure.db.models import AccountBalance, LedgerEntry, LedgerTransfer


async def _ensure_account(session: AsyncSession, account: str) -> None:
    """Create the balance row for an account the first time it is touched."""
    await session.execute(
        text(
            "INSERT INTO account_balances (account, balance_kobo, updated_at) "
            "VALUES (:a, 0, CURRENT_TIMESTAMP) ON CONFLICT(account) DO NOTHING"
        ),
        {"a": account},
    )


async def post(session: AsyncSession, transfer: TransferDraft) -> str:
    """Write a balanced transfer. Returns the transfer id.

    Raises InsufficientFloat if the posting would drive an account negative -
    which the database, not this function, decides.
    """
    transfer_id = new_id("transfer")

    debits = sum(e.amount.kobo for e in transfer.entries if e.side is Side.DEBIT)
    credits = sum(e.amount.kobo for e in transfer.entries if e.side is Side.CREDIT)

    # Declared here and constrained equal by the database. TransferDraft has
    # already refused to exist unbalanced; this is the same rule stated again
    # where it cannot be bypassed by writing to the table directly.
    header = LedgerTransfer(
        id=transfer_id,
        reason=transfer.reason.value,
        vend_id=transfer.vend_id,
        total_debits_kobo=debits,
        total_credits_kobo=credits,
    )

    for entry in transfer.entries:
        await _ensure_account(session, entry.account)
        # Appended to the relationship rather than added standalone, so the
        # header is guaranteed to be inserted first.
        header.entries.append(
            LedgerEntry(
                id=new_id("entry"),
                account=entry.account,
                side=entry.side.value,
                amount_kobo=entry.amount.kobo,
                vend_id=transfer.vend_id,
                reason=transfer.reason.value,
            )
        )

    session.add(header)

    # Push the header and entries so constraint violations surface here.
    await session.flush()

    # Read the transfer back and prove it nets to zero. The generated
    # signed_kobo column means this is the ledger's defining property expressed
    # directly in SQL, checked against what was actually written rather than
    # against what we intended to write.
    net = (
        await session.execute(
            text("SELECT COALESCE(SUM(signed_kobo), 0) FROM ledger_entries WHERE transfer_id = :t"),
            {"t": transfer_id},
        )
    ).scalar_one()
    if net != 0:
        raise LedgerImbalance(
            f"transfer {transfer_id} netted {net} kobo instead of zero",
            transfer_id=transfer_id,
            reason=transfer.reason.value,
        )

    # Apply balance deltas. The CHECK (balance_kobo >= 0) constraint is what
    # actually prevents an overspend; we translate its violation into a
    # domain error rather than leaking an IntegrityError.
    for entry in transfer.entries:
        delta = entry.signed_kobo()
        try:
            await session.execute(
                text(
                    "UPDATE account_balances "
                    "SET balance_kobo = balance_kobo + :d, updated_at = CURRENT_TIMESTAMP "
                    "WHERE account = :a"
                ),
                {"d": delta, "a": entry.account},
            )
        except IntegrityError as exc:
            # Do not roll back here - the caller's session_scope owns the
            # transaction and will abort the whole command atomically.
            if entry.account.startswith("agent_float:"):
                # Deliberately sparse: this transaction has already failed, so
                # the balance cannot be read here. SubmitVendHandler catches
                # this and adds the numbers from a fresh session.
                raise InsufficientFloat(
                    "agent float cannot cover this vend",
                    account=entry.account,
                    required_kobo=entry.amount.kobo,
                ) from exc
            raise LedgerImbalance(
                f"posting would drive {entry.account} negative",
                account=entry.account,
                delta=delta,
            ) from exc

    return transfer_id


async def balance(session: AsyncSession, account: str) -> int:
    """Cached balance for an account, in its natural direction."""
    row = await session.get(AccountBalance, account)
    return row.balance_kobo if row else 0


async def replay_balance(session: AsyncSession, account: str) -> int:
    """Recompute a balance from the entries themselves. The tiebreaker.

    Sums the generated ``signed_kobo`` column, then flips the sign for accounts
    whose natural direction is CREDIT, so the result reads positive when the
    account holds what you would expect it to hold.
    """
    total = (
        await session.execute(
            text("SELECT COALESCE(SUM(signed_kobo), 0) FROM ledger_entries WHERE account = :a"),
            {"a": account},
        )
    ).scalar_one()
    normal = account_type(account).normal_side
    return int(total) if normal is Side.DEBIT else -int(total)


async def all_accounts(session: AsyncSession) -> list[str]:
    rows = (await session.execute(select(AccountBalance.account))).scalars().all()
    return sorted(rows)


async def global_totals(session: AsyncSession) -> tuple[int, int]:
    """Total debits and total credits across the entire ledger.

    These must be equal. If they ever diverge, the books are broken and the
    service should be considered untrustworthy until it is explained.
    """
    debits = (
        await session.execute(
            text("SELECT COALESCE(SUM(amount_kobo),0) FROM ledger_entries WHERE side='DEBIT'")
        )
    ).scalar_one()
    credits = (
        await session.execute(
            text("SELECT COALESCE(SUM(amount_kobo),0) FROM ledger_entries WHERE side='CREDIT'")
        )
    ).scalar_one()
    return int(debits), int(credits)


async def entries_for_vend(session: AsyncSession, vend_id: str) -> list[LedgerEntry]:
    rows = (
        (
            await session.execute(
                select(LedgerEntry)
                .where(LedgerEntry.vend_id == vend_id)
                .order_by(LedgerEntry.created_at, LedgerEntry.id)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)
