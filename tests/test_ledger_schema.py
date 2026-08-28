"""The ledger's guarantees, asserted against the schema rather than the code.

Every check here bypasses the application entirely and talks to the database.
That is the point: these properties must hold even if the code that writes to
the ledger is wrong.
"""

from __future__ import annotations

import pytest
from sqlalchemy import Integer, text
from sqlalchemy.dialects import sqlite
from sqlalchemy.schema import CreateTable

from src.domain.vend import VendStatus
from src.infrastructure.db.models import (
    AccountBalance,
    Base,
    LedgerEntry,
    LedgerTransfer,
    Vend,
    VendReadModel,
)
from src.infrastructure.db.session import session_scope


# -- 1. debits equal credits, visible in the schema ----------------------
def test_the_schema_states_that_debits_equal_credits():
    """A reader of the DDL must see the rule without reading any Python."""
    ddl = str(CreateTable(LedgerTransfer.__table__).compile(dialect=sqlite.dialect()))

    assert "CHECK (total_debits_kobo = total_credits_kobo)" in ddl, (
        f"the defining property of a double-entry ledger is not in the DDL:\n{ddl}"
    )


@pytest.mark.asyncio
async def test_a_header_declaring_unequal_sides_is_refused(container):
    async with session_scope(container.sessionmaker) as session:
        with pytest.raises(Exception, match="ck_transfer_debits_equal_credits"):
            await session.execute(
                text(
                    "INSERT INTO ledger_transfers "
                    "(id, reason, vend_id, total_debits_kobo, total_credits_kobo, created_at) "
                    "VALUES ('t-bad','AGENT_TOPUP',NULL,100,99,CURRENT_TIMESTAMP)"
                )
            )


@pytest.mark.asyncio
async def test_an_entry_cannot_take_its_transfer_out_of_balance(container):
    """Bypass the application and try to post a third leg. The trigger refuses."""
    async with session_scope(container.sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO ledger_transfers "
                "(id, reason, vend_id, total_debits_kobo, total_credits_kobo, created_at) "
                "VALUES ('t-ok','AGENT_TOPUP',NULL,100,100,CURRENT_TIMESTAMP)"
            )
        )
        for entry_id, account, side in (
            ("e-1", "cash:bank", "DEBIT"),
            ("e-2", "operator_payable", "CREDIT"),
        ):
            await session.execute(
                text(
                    "INSERT INTO ledger_entries "
                    "(id, transfer_id, account, side, amount_kobo, vend_id, reason, created_at) "
                    f"VALUES ('{entry_id}','t-ok','{account}','{side}',100,NULL,"
                    "'AGENT_TOPUP',CURRENT_TIMESTAMP)"
                )
            )

    async with session_scope(container.sessionmaker) as session:
        with pytest.raises(Exception, match="out of balance"):
            await session.execute(
                text(
                    "INSERT INTO ledger_entries "
                    "(id, transfer_id, account, side, amount_kobo, vend_id, reason, created_at) "
                    "VALUES ('e-3','t-ok','cash:bank','DEBIT',1,NULL,"
                    "'AGENT_TOPUP',CURRENT_TIMESTAMP)"
                )
            )


@pytest.mark.asyncio
async def test_the_signed_column_makes_the_balance_rule_a_sql_query(client, funded_agent, operator):
    """Every transfer in the book nets to zero. One query, no application code."""
    agent = await funded_agent(naira=50_000)
    operator.always_delivers()
    await _vend(client, agent, "sc-1")
    operator.always_rejects()
    await _vend(client, agent, "sc-2")
    operator.always_times_out()
    await _vend(client, agent, "sc-3")

    from tests.conftest import container_of

    async with session_scope(container_of(client).sessionmaker) as session:
        unbalanced = (
            await session.execute(
                text(
                    "SELECT transfer_id, SUM(signed_kobo) FROM ledger_entries "
                    "GROUP BY transfer_id HAVING SUM(signed_kobo) <> 0"
                )
            )
        ).all()
        assert unbalanced == [], f"transfers that do not net to zero: {unbalanced}"

        total = (
            await session.execute(text("SELECT SUM(signed_kobo) FROM ledger_entries"))
        ).scalar_one()
        assert total == 0, "the whole book must net to zero"


@pytest.mark.asyncio
async def test_the_signed_column_cannot_disagree_with_side_and_amount(container):
    """It is generated, not written, so there is one source of truth."""
    async with session_scope(container.sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO ledger_transfers "
                "(id, reason, vend_id, total_debits_kobo, total_credits_kobo, created_at) "
                "VALUES ('t-s','AGENT_TOPUP',NULL,700,700,CURRENT_TIMESTAMP)"
            )
        )
        await session.execute(
            text(
                "INSERT INTO ledger_entries "
                "(id, transfer_id, account, side, amount_kobo, vend_id, reason, created_at) "
                "VALUES ('e-d','t-s','cash:bank','DEBIT',700,NULL,'AGENT_TOPUP',CURRENT_TIMESTAMP)"
            )
        )
        await session.execute(
            text(
                "INSERT INTO ledger_entries "
                "(id, transfer_id, account, side, amount_kobo, vend_id, reason, created_at) "
                "VALUES ('e-c','t-s','operator_payable','CREDIT',700,NULL,"
                "'AGENT_TOPUP',CURRENT_TIMESTAMP)"
            )
        )
        rows = dict(
            (
                await session.execute(
                    text("SELECT id, signed_kobo FROM ledger_entries WHERE transfer_id='t-s'")
                )
            ).all()
        )
        assert rows["e-d"] == 700, "a debit is positive"
        assert rows["e-c"] == -700, "a credit is negative"


# -- append-only ---------------------------------------------------------
@pytest.mark.parametrize(
    ("what", "sql"),
    [
        ("edit an entry", "UPDATE ledger_entries SET amount_kobo = 1 WHERE id = 'e-d'"),
        ("delete an entry", "DELETE FROM ledger_entries WHERE id = 'e-d'"),
        ("edit a transfer", "UPDATE ledger_transfers SET total_debits_kobo = 1 WHERE id = 't-s'"),
        ("delete a transfer", "DELETE FROM ledger_transfers WHERE id = 't-s'"),
    ],
)
@pytest.mark.asyncio
async def test_history_cannot_be_rewritten(container, what, sql):
    """A ledger you can edit is not evidence. Corrections are reversing transfers."""
    async with session_scope(container.sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO ledger_transfers "
                "(id, reason, vend_id, total_debits_kobo, total_credits_kobo, created_at) "
                "VALUES ('t-s','AGENT_TOPUP',NULL,700,700,CURRENT_TIMESTAMP)"
            )
        )
        await session.execute(
            text(
                "INSERT INTO ledger_entries "
                "(id, transfer_id, account, side, amount_kobo, vend_id, reason, created_at) "
                "VALUES ('e-d','t-s','cash:bank','DEBIT',700,NULL,'AGENT_TOPUP',CURRENT_TIMESTAMP)"
            )
        )

    async with session_scope(container.sessionmaker) as session:
        with pytest.raises(Exception, match="append-only"):
            await session.execute(text(sql))


# -- 2. integer minor units ---------------------------------------------
def test_every_money_column_in_the_schema_is_an_integer():
    """Structural: no money column may be a Float, Numeric, or anything else."""
    money_columns = []
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if column.name.endswith("_kobo"):
                money_columns.append((table.name, column.name, column.type))

    assert money_columns, "expected to find money columns to check"
    for table_name, column_name, column_type in money_columns:
        assert isinstance(column_type, Integer), (
            f"{table_name}.{column_name} is {column_type!r}; money must be an integer"
        )


def test_the_money_columns_are_the_ones_we_think_they_are():
    """Guards the naming convention the check above relies on."""
    named = {
        (t.name, c.name)
        for t in Base.metadata.tables.values()
        for c in t.columns
        if c.name.endswith("_kobo")
    }
    for expected in (
        (Vend.__tablename__, "amount_kobo"),
        (LedgerTransfer.__tablename__, "total_debits_kobo"),
        (LedgerTransfer.__tablename__, "total_credits_kobo"),
        (LedgerEntry.__tablename__, "amount_kobo"),
        (LedgerEntry.__tablename__, "signed_kobo"),
        (AccountBalance.__tablename__, "balance_kobo"),
        (VendReadModel.__tablename__, "amount_kobo"),
    ):
        assert expected in named, f"{expected} is missing; did a money column get renamed?"


@pytest.mark.parametrize("amount", [500.0, 500.5, "50000", True, None])
@pytest.mark.asyncio
async def test_a_non_integer_amount_is_refused_on_the_wire(client, funded_agent, amount):
    """A JSON float never becomes a balance - it becomes a 422."""
    agent = await funded_agent()
    r = await client.post(
        "/vends",
        json={
            "agent_id": agent,
            "msisdn": "08031234567",
            "amount_kobo": amount,
            "client_reference": "float-1",
        },
    )
    assert r.status_code == 422, f"{amount!r} was accepted as money"


@pytest.mark.parametrize("amount", [500.0, 500.5, True])
@pytest.mark.asyncio
async def test_a_non_integer_topup_is_refused(client, funded_agent, amount):
    agent = await funded_agent()
    r = await client.post(f"/agents/{agent}/topup", json={"amount_kobo": amount})
    assert r.status_code == 422


# -- 3. in-flight / succeeded / failed are distinct values ---------------
def test_the_schema_enumerates_the_vend_states():
    """The states are named in the DDL, not left as free text."""
    check = next(
        c for c in Vend.__table__.constraints if getattr(c, "name", None) == "ck_vend_status_valid"
    )
    for status in VendStatus:
        assert status.value in str(check.sqltext)


@pytest.mark.asyncio
async def test_an_invented_status_is_refused_by_the_database(container):
    async with session_scope(container.sessionmaker) as session:
        with pytest.raises(Exception, match="ck_vend_status_valid"):
            await session.execute(
                text(
                    "INSERT INTO vends (id, agent_id, msisdn, amount_kobo, status, "
                    "client_reference, reconcile_attempts, created_at, updated_at) "
                    "VALUES ('v-x','a','2348031234567',100,'PROBABLY_FINE','r',0,"
                    "CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
                )
            )


@pytest.mark.asyncio
async def test_the_three_outcomes_are_distinguishable_without_timestamps(
    client, funded_agent, operator
):
    """In flight, succeeded and failed are told apart by stored values alone.

    Read with every timestamp column discarded, the three vends are still
    unambiguous - by status, and independently by the reasons of the ledger
    entries they caused.
    """
    agent = await funded_agent(naira=50_000)

    operator.always_delivers()
    succeeded = (await _vend(client, agent, "d-1")).json()["vend_id"]
    operator.always_rejects()
    failed = (await _vend(client, agent, "d-2")).json()["vend_id"]
    operator.always_times_out()
    in_flight = (await _vend(client, agent, "d-3")).json()["vend_id"]

    from tests.conftest import container_of

    async with session_scope(container_of(client).sessionmaker) as session:
        statuses = dict((await session.execute(text("SELECT id, status FROM vends"))).all())
        assert statuses[succeeded] == "DELIVERED"
        assert statuses[failed] == "FAILED"
        assert statuses[in_flight] == "UNKNOWN"

        # And independently, from the ledger alone: what each vend's money did.
        def reasons_for(vend_id: str):
            return text(
                "SELECT DISTINCT reason FROM ledger_entries WHERE vend_id = :v ORDER BY reason"
            ), {"v": vend_id}

        got = {}
        for vend_id in (succeeded, failed, in_flight):
            stmt, params = reasons_for(vend_id)
            got[vend_id] = [r[0] for r in (await session.execute(stmt, params)).all()]

        assert got[succeeded] == ["VEND_DELIVERED", "VEND_RESERVED"]
        assert got[failed] == ["VEND_REFUNDED", "VEND_RESERVED"]
        assert got[in_flight] == ["VEND_RESERVED"], "in flight: reserved, not yet resolved"


async def _vend(client, agent_id: str, ref: str):
    return await client.post(
        "/vends",
        json={
            "agent_id": agent_id,
            "msisdn": "08031234567",
            "amount_kobo": 50_000,
            "client_reference": ref,
        },
    )
