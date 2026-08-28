"""Database engine and session management."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.config import Settings
from src.infrastructure.db.models import Base


def _ensure_sqlite_directory(database_url: str) -> None:
    """Create the directory a SQLite file lives in, if it does not exist.

    The same ``DATABASE_URL`` is used on the host and in the container
    (``./data/vending.db``, which is where the durable volume is mounted). On a
    host that path usually does not exist yet, and SQLite will not create it -
    it fails with "unable to open database file", which is an unhelpful way to
    learn you needed one ``mkdir``.
    """
    prefix = "sqlite+aiosqlite:///"
    if not database_url.startswith(prefix):
        return

    raw = database_url[len(prefix) :]
    if not raw or raw.startswith(":"):  # :memory:
        return

    parent = Path(raw).expanduser().parent
    if str(parent) not in ("", "."):
        parent.mkdir(parents=True, exist_ok=True)


def build_engine(settings: Settings) -> AsyncEngine:
    is_sqlite = settings.database_url.startswith("sqlite")
    if is_sqlite:
        _ensure_sqlite_directory(settings.database_url)
    engine = create_async_engine(
        settings.database_url,
        echo=False,
        future=True,
        # SQLite + aiosqlite: a single writer at a time. WAL plus a busy timeout
        # turns "database is locked" into a short wait instead of an error.
        connect_args={"timeout": 30} if is_sqlite else {},
    )

    if is_sqlite:

        @event.listens_for(engine.sync_engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # type: ignore[no-untyped-def]
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=FULL")  # money: durability over speed
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

    return engine


def build_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


# Ledger guards, enforced by the database rather than by the code that writes
# to it. SQLite syntax; on PostgreSQL these become BEFORE/AFTER triggers calling
# a PL/pgSQL function, with the balance check DEFERRABLE INITIALLY DEFERRED so it
# fires once at commit instead of once per leg.
_LEDGER_GUARDS = (
    # An entry may never take its transfer past the totals the header declared.
    # Combined with the header's CHECK (debits = credits) and the read-back
    # assertion in ledger.post(), a transfer can only ever be exactly balanced.
    """
    CREATE TRIGGER IF NOT EXISTS trg_entry_within_declared_transfer
    AFTER INSERT ON ledger_entries
    BEGIN
        SELECT RAISE(ABORT, 'ledger entry would take its transfer out of balance')
        WHERE (
            SELECT COALESCE(SUM(CASE WHEN side = 'DEBIT' THEN amount_kobo ELSE 0 END), 0)
            FROM ledger_entries WHERE transfer_id = NEW.transfer_id
        ) > (SELECT total_debits_kobo FROM ledger_transfers WHERE id = NEW.transfer_id)
        OR (
            SELECT COALESCE(SUM(CASE WHEN side = 'CREDIT' THEN amount_kobo ELSE 0 END), 0)
            FROM ledger_entries WHERE transfer_id = NEW.transfer_id
        ) > (SELECT total_credits_kobo FROM ledger_transfers WHERE id = NEW.transfer_id);
    END
    """,
    # Append-only, enforced. A mistake is corrected by posting a reversing
    # transfer - never by editing history. A ledger you can edit is not evidence.
    """
    CREATE TRIGGER IF NOT EXISTS trg_entries_are_immutable
    BEFORE UPDATE ON ledger_entries
    BEGIN
        SELECT RAISE(ABORT, 'ledger entries are append-only: post a reversing transfer instead');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_entries_are_undeletable
    BEFORE DELETE ON ledger_entries
    BEGIN
        SELECT RAISE(ABORT, 'ledger entries are append-only: post a reversing transfer instead');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_transfers_are_immutable
    BEFORE UPDATE ON ledger_transfers
    BEGIN
        SELECT RAISE(ABORT, 'ledger transfers are append-only: post a reversing transfer instead');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_transfers_are_undeletable
    BEFORE DELETE ON ledger_transfers
    BEGIN
        SELECT RAISE(ABORT, 'ledger transfers are append-only: post a reversing transfer instead');
    END
    """,
)


async def init_db(engine: AsyncEngine) -> None:
    """Create tables, install the ledger guards, and seed the fixed accounts."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        if engine.dialect.name == "sqlite":
            for guard in _LEDGER_GUARDS:
                await conn.execute(text(guard))
        # Seed the singleton accounts at zero so balance updates are pure UPDATEs.
        for account in ("cash:bank", "suspense:in_flight", "operator_payable"):
            await conn.execute(
                text(
                    "INSERT INTO account_balances (account, balance_kobo, updated_at) "
                    "VALUES (:a, 0, CURRENT_TIMESTAMP) ON CONFLICT(account) DO NOTHING"
                ),
                {"a": account},
            )


@asynccontextmanager
async def session_scope(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """One session, one transaction, committed on clean exit."""
    session = sessionmaker()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()
