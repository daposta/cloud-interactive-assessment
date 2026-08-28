"""Storage schema.

Write side : agents, vends, ledger_transfers, ledger_entries, account_balances,
             idempotency_keys
Read side  : vend_read_model  (projected from domain_events)
Audit      : domain_events    (append-only, ordered by seq)

Invariants pushed into the database itself, so they hold even when application
code is wrong:

* ``account_balances.balance_kobo >= 0`` - no account in this design may ever go
  negative, so an agent physically cannot overspend their float. A bug in the
  command handler becomes a failed INSERT, not a silent shortfall.
* ``ledger_entries.amount_kobo > 0`` - direction is carried by ``side``, never by
  a negative amount. One representation for one concept.
* unique ``(agent_id, client_reference)`` on both vends and idempotency_keys -
  a replayed request cannot become a second vend, enforced by the storage engine
  rather than by a read-then-write race.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from src.application.ports.failures import ALL_SHAPE_VALUES
from src.domain.ledger import Side, TransferReason
from src.domain.vend import VendStatus


def _sql_in(values) -> str:
    """Render an enum as a SQL IN-list, so a CHECK cannot drift from the code."""
    return ", ".join(f"'{v.value}'" for v in values)


VEND_STATUSES = _sql_in(VendStatus)
LEDGER_SIDES = _sql_in(Side)
TRANSFER_REASONS = _sql_in(TransferReason)
FAILURE_SHAPES = ", ".join(f"'{v}'" for v in ALL_SHAPE_VALUES)


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Vend(Base):
    """Write model. The authoritative state of a single vend."""

    __tablename__ = "vends"
    __table_args__ = (
        UniqueConstraint("agent_id", "client_reference", name="uq_vend_agent_client_ref"),
        CheckConstraint("amount_kobo > 0", name="ck_vend_amount_positive"),
        CheckConstraint("reconcile_attempts >= 0", name="ck_vend_attempts_non_negative"),
        # In flight, succeeded and failed are DISTINCT VALUES in this column -
        # never inferred from which timestamps happen to be null.
        CheckConstraint(f"status IN ({VEND_STATUSES})", name="ck_vend_status_valid"),
        # The operator failure shape is a value, not prose buried in last_error,
        # so "how many vends are stuck on THIS problem" is a GROUP BY.
        CheckConstraint(
            f"last_failure_shape IS NULL OR last_failure_shape IN ({FAILURE_SHAPES})",
            name="ck_vend_failure_shape_valid",
        ),
        Index("ix_vend_status_updated", "status", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(64), ForeignKey("agents.id"), index=True)
    msisdn: Mapped[str] = mapped_column(String(20), index=True)
    amount_kobo: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), index=True)
    client_reference: Mapped[str] = mapped_column(String(128))

    operator_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reconcile_attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Which of the operator's failure shapes last stopped this vend resolving.
    # Cleared on a clean delivery. See application/ports/failures.py.
    last_failure_shape: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the reconciler is next allowed to touch this vend (exponential backoff).
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )


class LedgerTransfer(Base):
    """Header for a balanced set of entries.

    The totals are declared here and constrained to be equal, so the rule that
    makes this a double-entry ledger is visible in the DDL itself:

        CHECK (total_debits_kobo = total_credits_kobo)

    Nothing about that depends on trusting the application layer. A transfer
    whose sides do not match cannot be written at all.
    """

    __tablename__ = "ledger_transfers"
    __table_args__ = (
        # ---------------------------------------------------------------
        # DEBITS EQUAL CREDITS. This is the ledger's defining property and
        # it is enforced by the database, not by the code that writes to it.
        # ---------------------------------------------------------------
        CheckConstraint(
            "total_debits_kobo = total_credits_kobo", name="ck_transfer_debits_equal_credits"
        ),
        CheckConstraint("total_debits_kobo > 0", name="ck_transfer_moves_value"),
        CheckConstraint(f"reason IN ({TRANSFER_REASONS})", name="ck_transfer_reason_valid"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    reason: Mapped[str] = mapped_column(String(40), index=True)
    vend_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    # Declared up front by the writer; the entries are then constrained by a
    # trigger never to exceed them, and asserted to reach them before commit.
    total_debits_kobo: Mapped[int] = mapped_column(Integer)
    total_credits_kobo: Mapped[int] = mapped_column(Integer)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )

    # Declared so the unit of work knows a transfer must be INSERTed before its
    # entries. SQLAlchemy orders inserts by mapper relationships, not by the raw
    # foreign key metadata, so without this the entries hit the FK first.
    # Deliberately NOT delete-orphan: entries are append-only and deleting one
    # is refused by a trigger.
    entries: Mapped[list[LedgerEntry]] = relationship(
        back_populates="transfer", cascade="save-update, merge", lazy="selectin"
    )

    @property
    def amount_kobo(self) -> int:
        """The value moved. One side of the balanced pair, by definition."""
        return self.total_debits_kobo


class LedgerEntry(Base):
    """One leg of a transfer. Append-only: never updated, never deleted.

    ``signed_kobo`` is a STORED generated column derived from ``side`` and
    ``amount_kobo``, so it can never disagree with them. It exists so the
    balance rule can be stated directly in SQL:

        SELECT transfer_id FROM ledger_entries
        GROUP BY transfer_id HAVING SUM(signed_kobo) <> 0;   -- must be empty

    That query is the ledger's health check, and it is run per transfer before
    commit and across the whole book by ``/ops/trial-balance``.
    """

    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint("amount_kobo > 0", name="ck_entry_amount_positive"),
        CheckConstraint(f"side IN ({LEDGER_SIDES})", name="ck_entry_side_valid"),
        CheckConstraint(f"reason IN ({TRANSFER_REASONS})", name="ck_entry_reason_valid"),
        Index("ix_entry_account_created", "account", "created_at"),
        Index("ix_entry_transfer", "transfer_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    transfer_id: Mapped[str] = mapped_column(String(64), ForeignKey("ledger_transfers.id"))
    account: Mapped[str] = mapped_column(String(128), index=True)
    side: Mapped[str] = mapped_column(String(6))
    amount_kobo: Mapped[int] = mapped_column(Integer)

    # Positive for a debit, negative for a credit. Generated by the database
    # from the two columns above, so there is exactly one source of truth for
    # both the magnitude and the direction of every leg.
    signed_kobo: Mapped[int] = mapped_column(
        Integer,
        Computed("CASE WHEN side = 'DEBIT' THEN amount_kobo ELSE -amount_kobo END", persisted=True),
    )

    vend_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    reason: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    transfer: Mapped[LedgerTransfer] = relationship(back_populates="entries")


class AccountBalance(Base):
    """Cached balance, updated in the same transaction as the entries.

    This is an optimisation over replaying every entry. ``/ops/drift`` proves it
    still agrees with the replay; if it ever does not, the entries win.
    """

    __tablename__ = "account_balances"
    __table_args__ = (
        # The invariant that stops an agent overspending, enforced by SQLite/PG.
        CheckConstraint("balance_kobo >= 0", name="ck_balance_non_negative"),
    )

    account: Mapped[str] = mapped_column(String(128), primary_key=True)
    balance_kobo: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class IdempotencyKey(Base):
    """Maps an agent's client reference to the one vend it created."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("agent_id", "client_reference", name="uq_idem_agent_client_ref"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(String(64))
    client_reference: Mapped[str] = mapped_column(String(128))
    # Hash of the meaningful request fields. A replay with a different body is a
    # conflict, not a cache hit.
    request_hash: Mapped[str] = mapped_column(String(64))
    vend_id: Mapped[str] = mapped_column(String(64), ForeignKey("vends.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DomainEventRow(Base):
    """Append-only event log. ``seq`` gives a total order for projection."""

    __tablename__ = "domain_events"
    __table_args__ = (Index("ix_event_aggregate_seq", "aggregate_id", "seq"),)

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(64), unique=True)
    type: Mapped[str] = mapped_column(String(40), index=True)
    aggregate_id: Mapped[str] = mapped_column(String(64))
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )


class UssdSession(Base):
    """One subscriber's walk through the menu, held between callbacks.

    Two columns carry the weight:

    ``last_text`` / ``last_reply``
        The input we last processed and exactly what we answered. A gateway
        retry arrives with *identical* text, and a subscriber double-tapping
        confirm produces the same thing. Replaying the stored reply is what
        makes both harmless: the state machine is never re-run, so the vend on
        the final step happens once.

    ``vend_id``
        Set when the confirm step vends. Its presence means this session has
        already spent money, whatever arrives next.
    """

    __tablename__ = "ussd_sessions"
    __table_args__ = (
        Index("ix_ussd_expires", "expires_at"),
        CheckConstraint("amount_kobo IS NULL OR amount_kobo > 0", name="ck_ussd_amount_positive"),
    )

    session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    msisdn: Mapped[str] = mapped_column(String(20), index=True)
    service_code: Mapped[str] = mapped_column(String(32))

    step: Mapped[str] = mapped_column(String(20))
    recipient: Mapped[str | None] = mapped_column(String(20), nullable=True)
    amount_kobo: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: The vend this session created, if it got that far.
    vend_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    last_text: Mapped[str] = mapped_column(Text, default="")
    last_reply: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    #: When the subscriber is considered to have walked away.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class VendReadModel(Base):
    """Query-side projection. The read API never touches ``vends``."""

    __tablename__ = "vend_read_model"
    __table_args__ = (
        Index("ix_rm_agent_created", "agent_id", "created_at"),
        Index("ix_rm_status", "status"),
        CheckConstraint(f"status IN ({VEND_STATUSES})", name="ck_rm_status_valid"),
        CheckConstraint(
            f"last_failure_shape IS NULL OR last_failure_shape IN ({FAILURE_SHAPES})",
            name="ck_rm_failure_shape_valid",
        ),
    )

    vend_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(64))
    msisdn: Mapped[str] = mapped_column(String(20))
    amount_kobo: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    client_reference: Mapped[str] = mapped_column(String(128))
    operator_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reconcile_attempts: Mapped[int] = mapped_column(Integer, default=0)
    # Denormalised for the caller: is this agent's money still tied up?
    money_in_suspense: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_failure_shape: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
