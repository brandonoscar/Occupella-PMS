"""Unapplied cash recorded as an owner's contribution in the database (migration 20261116000210,
GitHub issue #21; the founder, 2026-11-15): from the trust bank account's unapplied cash account
into one of the owner's property accounts in the same trust bank account, an owner contribution of
its own kind (trust_owner_contributions), once per request key, never past what is left of the
receipt, waiting on the receipt's lock with applying and refunding."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import psycopg
import pytest
from helpers import (
    acting_as,
    add_staff,
    add_unit,
    bank_sums,
    charge,
    make_pmc,
    open_account,
    open_lease,
    post,
)

JAN_10 = date(2026, 1, 10)


def one(conn, query, params=()):
    return conn.execute(query, params).fetchone()[0]


def unapplied_account(conn, pmc):
    return one(
        conn,
        "SELECT trust_open_ledger_account(%s, %s, 'unapplied_cash')",
        (pmc.pmc_id, pmc.operating_bank_id),
    )


def receive(conn, pmc, amount, on=JAN_10, payer="Unknown payer"):
    """Money received into the unapplied cash account, as the app records it."""
    account = unapplied_account(conn, pmc)
    (transfer,) = post(
        conn,
        pmc.pmc_id,
        f"unapplied/{uuid.uuid4()}",
        [(pmc.operating_cash, account, Decimal(amount))],
        datetime.combine(on, datetime.min.time(), UTC),
        {"kind": "unapplied cash"},
    )
    receipt = one(
        conn,
        "INSERT INTO trust_unapplied_receipts (pmc_id, bank_account_id, ledger_account_id,"
        " transfer_id, amount, received_on, payer, method) VALUES"
        " (%s, %s, %s, %s, %s, %s, %s, 'check') RETURNING id",
        (pmc.pmc_id, pmc.operating_bank_id, account, transfer, Decimal(amount), on, payer),
    )
    return receipt, account


def contribute(conn, pmc, receipt, amount, key=None, account=None, pmc_id=None):
    return one(
        conn,
        "SELECT trust_contribute_unapplied_cash(%s, %s, %s, %s, %s, %s)",
        (
            pmc_id or pmc.pmc_id,
            receipt,
            account or pmc.owners[0].account,
            None if amount is None else Decimal(amount),
            key if key is not None else str(uuid.uuid4()),
            datetime.combine(JAN_10, datetime.min.time(), UTC),
        ),
    )


def balance(conn, account):
    return one(conn, "SELECT balance FROM pgledger_accounts WHERE id = %s", (account,))


def test_unapplied_cash_becomes_the_owners_contribution_never_past_what_is_left(conn):
    pmc = make_pmc(conn)
    receipt, account = receive(conn, pmc, "500.00", payer="Owner 1")
    staff = add_staff(conn, pmc.pmc_id, "Clerk 1")  # no role: money stays in trust

    with acting_as(conn, staff):
        transfer = contribute(conn, pmc, receipt, "300.00", key="c-1")

    assert balance(conn, account) == Decimal("200.00")
    assert balance(conn, pmc.owners[0].account) == Decimal("300.00")
    assert one(conn, "SELECT trust_unapplied_left(%s)", (receipt,)) == Decimal("200.00")
    assert conn.execute(
        "SELECT from_account_id, to_account_id, amount, metadata ->> 'kind',"
        " metadata ->> 'memo' FROM pgledger_transfers WHERE id = %s",
        (transfer,),
    ).fetchone() == (
        account,
        pmc.owners[0].account,
        Decimal("300.00"),
        "owner contribution",
        "Owner contribution: unapplied cash from Owner 1",
    )
    # An owner's contribution of its own kind, and the receipt's record of it, naming who.
    assert conn.execute(
        "SELECT request_key, ledger_account_id, amount FROM trust_owner_contributions"
        " WHERE transfer_id = %s",
        (transfer,),
    ).fetchone() == ("unapplied-contribution/c-1", pmc.owners[0].account, Decimal("300.00"))
    assert conn.execute(
        "SELECT receipt_id, ledger_account_id, amount, recorded_by"
        " FROM trust_unapplied_contributions WHERE transfer_id = %s",
        (transfer,),
    ).fetchone() == (receipt, pmc.owners[0].account, Decimal("300.00"), staff)
    # The same key again records nothing new; another amount under it is refused.
    assert contribute(conn, pmc, receipt, "300.00", key="c-1") == transfer
    with pytest.raises(psycopg.errors.UniqueViolation, match="other unapplied cash"):
        contribute(conn, pmc, receipt, "100.00", key="c-1")
    with pytest.raises(psycopg.errors.CheckViolation, match=r"only \$200.00 of this"):
        contribute(conn, pmc, receipt, "200.01")
    contribute(conn, pmc, receipt, "200.00")
    assert one(conn, "SELECT trust_unapplied_left(%s)", (receipt,)) == Decimal("0.00")
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


@pytest.mark.parametrize(
    ("key", "amount"),
    [
        ("", "1.00"),
        (None, "1.00"),
        ("k" * 171, "1.00"),
        ("k", "0"),
        ("k", "-1.00"),
        ("k", "1.005"),
        ("k", None),
    ],
)
def test_a_contribution_takes_a_request_key_and_a_positive_amount_in_cents(conn, key, amount):
    pmc = make_pmc(conn)
    receipt, _ = receive(conn, pmc, "50.00")

    with pytest.raises(psycopg.errors.InvalidParameterValue, match="request key"):
        conn.execute(
            "SELECT trust_contribute_unapplied_cash(%s, %s, %s, %s, %s, now())",
            (pmc.pmc_id, receipt, pmc.owners[0].account, amount and Decimal(amount), key),
        )


def test_a_key_of_170_characters_is_taken(conn):
    pmc = make_pmc(conn)
    receipt, _ = receive(conn, pmc, "50.00")

    contribute(conn, pmc, receipt, "50.00", key="k" * 170)

    assert balance(conn, pmc.owners[0].account) == Decimal("50.00")


def test_a_contribution_goes_to_an_owners_account_of_the_receipts_company_and_bank(conn):
    pmc = make_pmc(conn)
    other = make_pmc(conn)
    receipt, _ = receive(conn, pmc, "50.00")
    # The owner's account in a second operating trust bank account of the company.
    bank = one(
        conn,
        "INSERT INTO trust_bank_accounts (pmc_id, kind, display_name)"
        " VALUES (%s, 'operating', 'Second operating') RETURNING id",
        (pmc.pmc_id,),
    )
    open_account(conn, pmc.pmc_id, bank, "bank_cash")
    elsewhere = open_account(
        conn, pmc.pmc_id, bank, "owner_property", pmc.owners[1].owner_id, pmc.owners[1].property_id
    )

    with pytest.raises(psycopg.errors.InvalidParameterValue, match="no unapplied cash"):
        contribute(
            conn, pmc, receipt, "10.00", pmc_id=other.pmc_id, account=other.owners[0].account
        )
    with pytest.raises(psycopg.errors.InvalidParameterValue, match="not an owner's property"):
        contribute(conn, pmc, receipt, "10.00", account=pmc.prepaid_rent)
    with pytest.raises(psycopg.errors.InvalidParameterValue, match="not an owner's property"):
        contribute(conn, pmc, receipt, "10.00", account=other.owners[0].account)
    with pytest.raises(psycopg.errors.CheckViolation, match="another trust bank account"):
        contribute(conn, pmc, receipt, "10.00", account=elsewhere)
    assert one(conn, "SELECT trust_unapplied_left(%s)", (receipt,)) == Decimal("50.00")


def test_a_contribution_is_made_at_read_committed(conn):
    pmc = make_pmc(conn)
    receipt, _ = receive(conn, pmc, "50.00")

    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(psycopg.errors.InvalidTransactionState, match="at READ COMMITTED"):
            contribute(conn, pmc, receipt, "10.00")
        raise psycopg.Rollback()

    assert one(conn, "SELECT trust_unapplied_left(%s)", (receipt,)) == Decimal("50.00")


def test_what_is_left_counts_applications_refunds_and_contributions_together(conn):
    pmc = make_pmc(conn)
    receipt, account = receive(conn, pmc, "300.00")
    contribute(conn, pmc, receipt, "100.00")
    one(
        conn,
        "SELECT trust_refund_unapplied_cash(%s, %s, 50.00, 'Unknown payer', 'check', 'r-1', now())",
        (pmc.pmc_id, receipt),
    )

    assert one(conn, "SELECT trust_unapplied_left(%s)", (receipt,)) == Decimal("150.00")
    # A refund past what is left is refused, as a contribution past it is.
    with pytest.raises(psycopg.errors.CheckViolation, match=r"only \$150.00"):
        one(
            conn,
            "SELECT trust_refund_unapplied_cash(%s, %s, 150.01, 'X', 'check', 'r-2', now())",
            (pmc.pmc_id, receipt),
        )
    # Written straight past the function, the receipt's own check still holds.
    with pytest.raises(psycopg.errors.CheckViolation, match=r"only \$150.00"):
        conn.execute(
            "INSERT INTO trust_unapplied_contributions (pmc_id, receipt_id, request_key,"
            " ledger_account_id, transfer_id, amount) SELECT %s, %s, 'x', %s, id, 150.01"
            " FROM pgledger_transfers WHERE to_account_id = %s LIMIT 1",
            (pmc.pmc_id, receipt, pmc.owners[0].account, pmc.owners[0].account),
        )
    assert balance(conn, account) == Decimal("150.00")


def test_a_contribution_is_never_matched_to_a_tenants_charge(conn):
    pmc = make_pmc(conn)
    receipt, _ = receive(conn, pmc, "100.00")
    transfer = contribute(conn, pmc, receipt, "100.00")
    tenant = one(
        conn,
        "SELECT tenant_id FROM trust_ledger_accounts WHERE ledger_account_id = %s",
        (pmc.prepaid_rent,),
    )
    unit = add_unit(conn, pmc.pmc_id, pmc.owners[0].property_id)
    lease = open_lease(conn, pmc.pmc_id, unit, JAN_10, None, "1000.00", [tenant])
    rent_charge = charge(conn, pmc.pmc_id, lease, JAN_10, "1000.00")

    with pytest.raises(psycopg.errors.InvalidParameterValue, match="owner's contribution"):
        conn.execute(
            "SELECT trust_apply_payment(%s, %s, %s, 100.00)", (pmc.pmc_id, rent_charge, transfer)
        )


def test_the_owner_year_end_counts_it_with_the_contributions(conn):
    pmc = make_pmc(conn)
    receipt, _ = receive(conn, pmc, "250.00")
    contribute(conn, pmc, receipt, "250.00")

    lines = dict(
        conn.execute(
            "SELECT item, amount FROM trust_report_owner_year_end(%s, %s, 2026)"
            " WHERE property = 'Property 1'",
            (pmc.pmc_id, pmc.owners[0].owner_id),
        ).fetchall()
    )

    assert lines["owner contributions"] == Decimal("250.00")
    assert lines["other"] == Decimal("0.00")
    assert lines["closing balance"] == Decimal("250.00")


def test_contributions_from_unapplied_cash_are_never_rewritten(conn):
    pmc = make_pmc(conn)
    receipt, _ = receive(conn, pmc, "10.00")
    contribute(conn, pmc, receipt, "10.00")

    for statement in (
        "DELETE FROM trust_unapplied_contributions",
        "UPDATE trust_unapplied_contributions SET amount = 1",
    ):
        with pytest.raises(psycopg.errors.RestrictViolation, match="append-only"):
            conn.execute(statement)
