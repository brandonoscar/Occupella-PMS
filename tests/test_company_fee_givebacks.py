"""The company gives back an unearned fee it keeps (migration 20261116000220, GitHub issue #1;
docs/edge-cases.md M-153; the founder, 2026-11-15).

A lease of $1,000.00 rent and a $30.00 resident benefit package the company keeps: the tenant
paid the package in full on January 5, then the lease ended on January 15. Its end credits each of
January's charges the days after it (16 of 31): $516.13 of the rent and $15.48 of the package.
The package's credit can't come off a fee paid in full; it used to come off the rent, so the
owner got $15.48 less rent while the company kept the whole package. Now the company gives the
$15.48 back from its fee account as the tenant's prepaid rent: the owner's rent for the 15 days,
$483.87, stays whole, the company keeps the package's 15 days, $14.52, and move-out uses the
prepaid rent for what is owed or pays it back."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import psycopg
import pytest
from helpers import (
    acting_as,
    add_staff,
    add_tenant,
    add_unit,
    bank_sums,
    end_lease,
    give_roles,
    make_pmc,
    open_lease,
    post,
    return_deposit,
    withdraw_pmc_fees,
)

from pms.api import rent

JAN_1 = date(2026, 1, 1)
JAN_5 = date(2026, 1, 5)
JAN_15 = date(2026, 1, 15)


def one(conn, query, params=()):
    return conn.execute(query, params).fetchone()[0]


class Books:
    """The lease above, its January charged, maybe its package paid (all or part)."""

    def __init__(self, conn, fee="30.00", paid="30.00", payee="company"):
        self.conn = conn
        self.pmc = make_pmc(conn)
        pmc_id = self.pmc.pmc_id
        prop = self.pmc.owners[0].property_id
        self.tenant = add_tenant(conn, pmc_id, prop, "Tenant A")
        unit = add_unit(conn, pmc_id, prop, "Unit A")
        self.lease = open_lease(
            conn, pmc_id, unit, date(2025, 12, 1), None, "1000.00", [self.tenant]
        )
        kind = one(
            conn,
            "INSERT INTO trust_charge_types (pmc_id, name) VALUES (%s, 'Resident benefit package')"
            " RETURNING id",
            (pmc_id,),
        )
        if payee == "company":
            conn.execute(
                "INSERT INTO trust_charge_type_payees (pmc_id, charge_type_id, payee)"
                " VALUES (%s, %s, 'company')",
                (pmc_id, kind),
            )
        conn.execute(
            "INSERT INTO trust_recurring_charges (pmc_id, lease_id, kind, amount, memo, starts_on,"
            " charge_type_id) VALUES (%s, %s, 'fee', %s, 'Resident benefit package', %s, %s)",
            (pmc_id, self.lease, Decimal(fee), JAN_1, kind),
        )
        conn.execute("SELECT trust_charge_rent_due(%s, %s)", (pmc_id, JAN_1))
        conn.execute("SELECT trust_charge_recurring_due(%s, %s)", (pmc_id, JAN_1))
        self.rent_charge, self.fee = (
            one(
                conn,
                "SELECT id FROM trust_charges WHERE lease_id = %s AND kind = %s",
                (self.lease, k),
            )
            for k in ("rent", "fee")
        )
        self.owner = self.pmc.owners[0].account
        if paid:
            self.pay(paid, [(self.fee, Decimal(paid))], JAN_5)

    def pay(self, amount, chosen=None, on=JAN_5):
        with self.conn.transaction():
            return rent.record_payment(
                self.conn,
                self.pmc.pmc_id,
                self.lease,
                uuid.uuid4(),
                Decimal(amount),
                on,
                chosen=chosen,
            )

    def end(self, on=JAN_15):
        end_lease(self.conn, self.pmc.pmc_id, self.lease, on)

    def open(self):
        return dict(
            self.conn.execute(
                "SELECT charge_id, open FROM trust_open_charges(%s, %s, 'infinity')",
                (self.pmc.pmc_id, self.lease),
            ).fetchall()
        )

    def givebacks(self):
        return self.conn.execute(
            "SELECT charge_id, tenant_id, fee_account, prepaid_account, amount, recorded_by"
            " FROM trust_company_fee_givebacks WHERE lease_id = %s ORDER BY created_at",
            (self.lease,),
        ).fetchall()

    def owed_back(self):
        return self.conn.execute(
            "SELECT lease_id, charge_id, fee_account, amount"
            " FROM trust_company_fees_owed_back(%s, %s)",
            (self.pmc.pmc_id, self.lease),
        ).fetchall()

    def prepaid(self):
        return one(
            self.conn,
            "SELECT coalesce(sum(b.balance), 0) FROM trust_ledger_accounts AS a"
            " JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id"
            " WHERE a.tenant_id = %s AND a.kind = 'prepaid_rent'",
            (self.tenant,),
        )

    def balance(self, account):
        return rent.balances(self.conn, [account])[account]


def test_a_fee_paid_in_full_is_given_back_for_the_days_after_the_end_and_the_rent_stays_whole(
    conn,
):
    books = Books(conn)
    staff = add_staff(conn, books.pmc.pmc_id, "Manager A")

    with acting_as(conn, staff):
        books.end()

    [(charge, tenant, fee_account, prepaid, amount, by)] = books.givebacks()
    assert (charge, tenant, fee_account, amount, by) == (
        books.fee,
        books.tenant,
        books.pmc.pmc_income,
        Decimal("15.48"),
        staff,
    )
    assert books.balance(books.pmc.pmc_income) == Decimal("14.52")  # the package's 15 days
    assert books.balance(prepaid) == Decimal("15.48") == books.prepaid()
    # The rent is the owner's for its 15 days, whole: nothing of the package's credit comes off it.
    assert books.open() == {books.rent_charge: Decimal("483.87"), books.fee: Decimal("0.00")}
    assert one(conn, "SELECT trust_lease_owed(%s)", (books.lease,)) == Decimal("483.87")
    assert rent.owed(conn, books.lease) == Decimal("483.87")
    assert books.owed_back() == []
    moved = conn.execute(
        "SELECT from_account_id, to_account_id, amount, metadata ->> 'kind', metadata ->> 'memo'"
        " FROM pgledger_transfers WHERE id = (SELECT transfer_id FROM trust_company_fee_givebacks"
        " WHERE lease_id = %s)",
        (books.lease,),
    ).fetchone()
    assert moved == (
        books.pmc.pmc_income,
        prepaid,
        Decimal("15.48"),
        "company fee given back",
        "Resident benefit package due 2026-01-01: the days after the lease ended, given back as"
        " prepaid rent",
    )
    # The tenant pays the rest of the rent; the owner gets all of the 15 days.
    books.pay("483.87")
    assert books.balance(books.owner) == Decimal("483.87")
    assert set(bank_sums(conn, books.pmc.pmc_id).values()) == {Decimal(0)}


def test_the_tenant_ledger_shows_the_fee_given_back_and_ends_at_what_is_owed(conn):
    books = Books(conn)
    books.end()

    lines = conn.execute(
        "SELECT item, detail, charged, paid, balance FROM trust_report_tenant_ledger(%s, %s, %s)"
        " ORDER BY line",
        (books.pmc.pmc_id, books.lease, date.today()),
    ).fetchall()

    given = [line for line in lines if line[0] == "fee given back"]
    assert given == [
        (
            "fee given back",
            "Resident benefit package due 2026-01-01: the days after the lease ended, given back as"
            " prepaid rent",
            Decimal("0.00"),
            Decimal("-15.48"),
            Decimal("483.87"),
        )
    ]
    assert lines[-1][0] == "balance" and lines[-1][2] - lines[-1][3] == Decimal("483.87")


def test_the_reports_count_the_rent_whole(conn):
    books = Books(conn)
    books.end()
    day = date.today()

    late = conn.execute(
        "SELECT total FROM trust_report_delinquency(%s, %s) WHERE item = 'lease'",
        (books.pmc.pmc_id, day),
    ).fetchall()
    roll = conn.execute(
        "SELECT paid, balance_due FROM trust_report_rent_roll(%s, %s)"
        " WHERE item = 'not on a current lease'",
        (books.pmc.pmc_id, day),
    ).fetchall()
    owed = dict(
        conn.execute(
            "SELECT item, amount FROM trust_report_owner_balance_sheet(%s, %s, %s)"
            " WHERE property = 'Property 1'",
            (books.pmc.pmc_id, books.pmc.owners[0].owner_id, day),
        ).fetchall()
    )

    assert late == [(Decimal("483.87"),)]
    # Paid of the lease: the package, less what was given back of it.
    assert roll == [(Decimal("14.52"), Decimal("483.87"))]
    assert owed["owed by tenants"] == Decimal("483.87")


def test_move_out_uses_the_prepaid_rent_it_became_for_what_is_owed(conn):
    books = Books(conn)
    books.end()

    return_deposit(conn, books.pmc.pmc_id, books.lease, "back-1", datetime.now(UTC))

    # The $15.48 pays the owner's rent first; the lease still owes the rest.
    assert books.prepaid() == Decimal("0.00")
    assert books.balance(books.owner) == Decimal("15.48")
    assert books.open()[books.rent_charge] == Decimal("468.39")
    assert set(bank_sums(conn, books.pmc.pmc_id).values()) == {Decimal(0)}


def test_a_fee_account_the_company_took_its_fees_out_of_waits_and_the_rent_waits_with_it(conn):
    books = Books(conn)
    payer = add_staff(conn, books.pmc.pmc_id, "Payer A")
    give_roles(conn, books.pmc.pmc_id, payer, ["disburse"])
    with acting_as(conn, payer):
        withdraw_pmc_fees(
            conn, books.pmc.pmc_id, books.pmc.operating_bank_id, "fees-1", None, datetime.now(UTC)
        )

    books.end()

    # Nothing given back: the company's fee account holds nothing. Until it does, the credit still
    # comes off the rent, as before.
    assert books.givebacks() == []
    assert books.owed_back() == [(books.lease, books.fee, books.pmc.pmc_income, Decimal("15.48"))]
    assert books.open()[books.rent_charge] == Decimal("468.39")
    assert one(
        conn, "SELECT trust_give_back_company_fees(%s, %s, now())", (books.pmc.pmc_id, books.lease)
    ) == Decimal("0")
    # The company deposits its own money; then the fee goes back and the rent is whole.
    post(
        conn,
        books.pmc.pmc_id,
        "deposit-1",
        [(books.pmc.operating_cash, books.pmc.pmc_income, Decimal("15.48"))],
    )
    assert one(
        conn, "SELECT trust_give_back_company_fees(%s, %s, now())", (books.pmc.pmc_id, books.lease)
    ) == Decimal("15.48")
    assert books.open()[books.rent_charge] == Decimal("483.87")
    assert books.prepaid() == Decimal("15.48")
    # Again, nothing more.
    assert one(
        conn, "SELECT trust_give_back_company_fees(%s, %s, now())", (books.pmc.pmc_id, books.lease)
    ) == Decimal("0")
    assert set(bank_sums(conn, books.pmc.pmc_id).values()) == {Decimal(0)}


@pytest.mark.parametrize(
    ("paid", "waive", "back"),
    [
        ("30.00", None, "15.48"),
        ("20.00", None, "5.48"),  # 10.00 left of the package takes 10.00 of its credit
        ("14.52", None, "0.00"),  # paid just what its days come to: nothing to give back
        ("20.00", "10.00", "15.48"),  # waived 10.00 first, then paid in full
        (None, None, "0.00"),  # never paid: the credit comes off the package itself
    ],
)
def test_what_is_given_back_is_what_of_the_credit_the_fee_could_not_take(conn, paid, waive, back):
    books = Books(conn, paid=None)
    if waive:
        credit = one(
            conn,
            "INSERT INTO trust_charges (pmc_id, lease_id, due_on, kind, amount, memo)"
            " VALUES (%s, %s, %s, 'credit', %s, 'Waived') RETURNING id",
            (books.pmc.pmc_id, books.lease, JAN_1, Decimal(waive)),
        )
        conn.execute(
            "INSERT INTO trust_charge_waivers (credit_charge_id, pmc_id, waived_charge_id, reason)"
            " VALUES (%s, %s, %s, 'Goodwill')",
            (credit, books.pmc.pmc_id, books.fee),
        )
    if paid:
        books.pay(paid, [(books.fee, Decimal(paid))])

    books.end()

    given = sum((row[4] for row in books.givebacks()), Decimal(0))
    assert given == Decimal(back) == books.prepaid()
    # The company keeps the package's 15 days of what it took, never more.
    assert books.balance(books.pmc.pmc_income) == Decimal(paid or 0) - Decimal(back)
    assert books.open()[books.rent_charge] == Decimal("483.87")
    assert set(bank_sums(conn, books.pmc.pmc_id).values()) == {Decimal(0)}


def test_an_end_moved_earlier_gives_back_the_further_days(conn):
    books = Books(conn)
    books.end()
    books.end(date(2026, 1, 10))  # 10 days in effect: 9.68 of the package, 20.32 back in all

    assert [row[4] for row in books.givebacks()] == [Decimal("15.48"), Decimal("4.84")]
    assert books.balance(books.pmc.pmc_income) == Decimal("9.68")
    assert books.open()[books.rent_charge] == Decimal("322.58")
    # The end cleared: the days back are owed again, of rent and of the package, which the
    # prepaid rent given back can pay.
    books.end(None)
    assert books.prepaid() == Decimal("20.32")
    assert sum(books.open().values()) == Decimal("1020.32")
    assert rent.owed(conn, books.lease) == Decimal("1020.32")
    assert set(bank_sums(conn, books.pmc.pmc_id).values()) == {Decimal(0)}


def test_a_fee_the_owner_keeps_comes_off_the_rent_and_nothing_is_given_back(conn):
    books = Books(conn, payee="owner")
    books.end()

    assert books.givebacks() == []
    assert books.owed_back() == []


def test_giving_back_needs_a_lease_of_the_company(conn):
    books = Books(conn)
    other = make_pmc(conn)

    with pytest.raises(psycopg.errors.InvalidParameterValue, match="no lease"):
        conn.execute(
            "SELECT trust_give_back_company_fees(%s, %s, now())", (other.pmc_id, books.lease)
        )


def test_what_is_owed_back_of_every_lease_of_the_company(conn):
    books = Books(conn)
    payer = add_staff(conn, books.pmc.pmc_id, "Payer A")
    give_roles(conn, books.pmc.pmc_id, payer, ["disburse"])
    with acting_as(conn, payer):
        withdraw_pmc_fees(
            conn, books.pmc.pmc_id, books.pmc.operating_bank_id, "fees-1", None, datetime.now(UTC)
        )
    books.end()

    assert conn.execute(
        "SELECT lease_id, amount FROM trust_company_fees_owed_back(%s, NULL)", (books.pmc.pmc_id,)
    ).fetchall() == [(books.lease, Decimal("15.48"))]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE trust_company_fee_givebacks SET amount = 1",
        "DELETE FROM trust_company_fee_givebacks",
    ],
)
def test_what_was_given_back_is_never_rewritten(conn, statement):
    books = Books(conn)
    books.end()

    with pytest.raises(psycopg.errors.RestrictViolation, match="append-only"):
        conn.execute(statement)


def test_the_ai_reads_what_was_given_back_and_calls_none_of_it(conn, ai_conn):
    books = Books(conn)
    books.end()

    assert ai_conn.execute(
        "SELECT amount FROM trust_company_fee_givebacks WHERE lease_id = %s", (books.lease,)
    ).fetchall() == [(Decimal("15.48"),)]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        ai_conn.execute(
            "SELECT trust_give_back_company_fees(%s, %s, now())", (books.pmc.pmc_id, books.lease)
        )
