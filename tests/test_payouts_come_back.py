"""Payouts that come back, and checks voided (migration 20261116000400, docs/edge-cases.md P-115,
P-116, P-121; the founder, 2026-11-15).

An owner's draw sent by ACH that the bank returned (account closed) comes back from the trust bank
account's cash into the owner's property account, once, dated the day the bank returned it. A
vendor's ACH bill payment that came back goes to the vendor's account the bill was set aside in,
and the bill is owed again by that part. A printed check voided and reissued takes the account's
next check number and moves no money; voided alone, its money comes back as a return's does."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest
from helpers import (
    acting_as,
    admin_of,
    approve_bill,
    balance,
    bank_sums,
    contribute,
    draw_owner,
    enter_bill,
    give_roles,
    make_pmc,
    sign_for,
    staff_named,
)

DAY = timedelta(days=1)
BAD = psycopg.errors.InvalidParameterValue
TODAY = datetime.now(UTC).date()


def on_this_day() -> None:
    """Today's date (UTC), worked out again before each test (tests/conftest.py)."""
    global TODAY
    TODAY = datetime.now(UTC).date()


def at(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


class Books:
    """Owner 1 holds $1,000.00 and Owner 2 $500.00 in the operating trust account; a manager who
    holds disburse pays them and the vendor."""

    def __init__(self, conn):
        self.conn = conn
        self.pmc = make_pmc(conn)
        self.pmc_id = self.pmc.pmc_id
        self.one = self.pmc.owners[0].account
        self.two = self.pmc.owners[1].account
        contribute(conn, self.pmc_id, self.one, "in-1", "1000.00", at(TODAY - 9 * DAY))
        contribute(conn, self.pmc_id, self.two, "in-2", "500.00", at(TODAY - 9 * DAY))
        self.staff = staff_named(conn, self.pmc_id, "Manager 1", ["disburse"])

    def draw(self, account, key, amount, method="EFT", number=None, day=None):
        with acting_as(self.conn, self.staff):
            draw_owner(self.conn, self.pmc_id, account, key, amount, at(day or TODAY - 5 * DAY))
        transfer = self.conn.execute(
            "SELECT transfer_id FROM trust_owner_draws WHERE pmc_id = %s AND request_key = %s",
            (self.pmc_id, key),
        ).fetchone()[0]
        self.method(transfer, method, number)
        return transfer

    def method(self, transfer, method, number=None):
        self.conn.execute(
            "INSERT INTO trust_payout_methods (pmc_id, transfer_id, method, check_number)"
            " VALUES (%s, %s, %s, %s)",
            (self.pmc_id, transfer, method, number),
        )

    def bill(self, reference, amount, account=None):
        bill = enter_bill(
            self.conn,
            self.pmc_id,
            self.pmc.vendor_id,
            account or self.one,
            reference,
            TODAY - 6 * DAY,
            TODAY,
            amount,
        )
        approve_bill(self.conn, self.pmc_id, bill, TODAY - 6 * DAY, "Owner 1")
        return bill

    def pay(self, bill, key, amount, method="EFT", number=None):
        with acting_as(self.conn, self.staff):
            transfer = self.conn.execute(
                "SELECT trust_pay_bill_part(%s, %s, %s, %s, %s)",
                (self.pmc_id, bill, Decimal(amount), key, at(TODAY - 4 * DAY)),
            ).fetchone()[0]
        self.method(transfer, method, number)
        return transfer

    def returned(self, transfer, key, on=None, reason="Account closed", staff="me"):
        with acting_as(self.conn, self.staff if staff == "me" else staff):
            return self.conn.execute(
                "SELECT trust_return_payout(%s, %s, %s, %s, %s)",
                (self.pmc_id, transfer, on or TODAY - DAY, reason, key),
            ).fetchone()[0]

    def void(self, transfer, key, reissue, on=None, reason="Lost in the mail", staff="me"):
        with acting_as(self.conn, self.staff if staff == "me" else staff):
            return self.conn.execute(
                "SELECT trust_void_check(%s, %s, %s, %s, %s, %s)",
                (self.pmc_id, transfer, reissue, on or TODAY - DAY, reason, key),
            ).fetchone()[0]

    def number(self, transfer):
        return self.conn.execute("SELECT trust_payout_check_number(%s)", (transfer,)).fetchone()[0]

    def next_check(self):
        return self.conn.execute(
            "SELECT trust_next_check_number(%s, %s)", (self.pmc_id, self.pmc.operating_bank_id)
        ).fetchone()[0]

    def paid(self, bill):
        return self.conn.execute("SELECT trust_bill_paid(%s)", (bill,)).fetchone()[0]

    def cash(self):
        return -balance(self.conn, self.pmc.operating_cash)

    def ties_out(self):
        return set(bank_sums(self.conn, self.pmc_id).values()) <= {Decimal(0)}


@pytest.fixture
def books(conn):
    on_this_day()
    return Books(conn)


def test_a_draw_the_bank_returned_comes_back_to_the_owner_once_on_the_day_returned(conn, books):
    draw = books.draw(books.one, "draw-1", "400.00")
    assert balance(conn, books.one) == Decimal("600.00")

    back = books.returned(draw, "back-1", reason="R02 account closed")

    assert balance(conn, books.one) == Decimal("1000.00")
    assert books.cash() == Decimal("1500.00")
    assert books.ties_out()
    moved = conn.execute(
        "SELECT from_account_id, to_account_id, amount, (event_at AT TIME ZONE 'UTC')::date,"
        " metadata ->> 'memo' FROM pgledger_transfers WHERE id = %s",
        (back,),
    ).fetchone()
    assert moved == (
        books.pmc.operating_cash,
        books.one,
        Decimal("400.00"),
        TODAY - DAY,
        "Returned by the bank: R02 account closed",
    )
    assert conn.execute(
        "SELECT cause, returned_on, reason, recorded_by FROM trust_payout_returns"
        " WHERE transfer_id = %s",
        (draw,),
    ).fetchone() == ("bank return", TODAY - DAY, "R02 account closed", books.staff)
    # The same request again is the same return; another request is refused.
    assert books.returned(draw, "back-1") == back
    with pytest.raises(psycopg.errors.UniqueViolation, match="came back already"):
        books.returned(draw, "back-2")
    assert balance(conn, books.one) == Decimal("1000.00")


def test_a_request_key_puts_back_one_payout(conn, books):
    first = books.draw(books.one, "draw-1", "100.00")
    second = books.draw(books.two, "draw-2", "100.00")
    books.returned(first, "back-1")

    with pytest.raises(psycopg.errors.UniqueViolation, match="already put another payout back"):
        books.returned(second, "back-1")


def test_a_vendors_ach_payment_that_came_back_reopens_its_bill_by_that_part(conn, books):
    bill = books.bill("PLB-1", "300.00")
    first = books.pay(bill, "pay-1", "100.00")
    books.pay(bill, "pay-2", "200.00")
    assert books.paid(bill) == Decimal("300.00")
    assert balance(conn, books.pmc.vendor_payable) == 0

    books.returned(first, "back-1", reason="R03 no account")

    # Owed again by $100.00, which waits in the vendor's account, not the owner's.
    assert books.paid(bill) == Decimal("200.00")
    assert balance(conn, books.pmc.vendor_payable) == Decimal("100.00")
    assert balance(conn, books.one) == Decimal("700.00")
    assert books.ties_out()
    # It reads unpaid on the reports by the day it came back, and the vendor was paid $200.00.
    unpaid = conn.execute(
        "SELECT amount, set_aside FROM trust_report_unpaid_bills(%s, %s) WHERE item = 'bill'",
        (books.pmc_id, TODAY),
    ).fetchall()
    assert unpaid == [(Decimal("100.00"), Decimal("100.00"))]
    assert (
        conn.execute(
            "SELECT count(*) FROM trust_report_unpaid_bills(%s, %s) WHERE item = 'bill'",
            (books.pmc_id, TODAY - 2 * DAY),
        ).fetchone()[0]
        == 0
    )
    vendor = conn.execute(
        "SELECT unpaid_bills, unpaid, paid_this_year FROM trust_report_vendor_directory(%s, %s)"
        " WHERE item = 'vendor'",
        (books.pmc_id, TODAY),
    ).fetchone()
    assert vendor == (1, Decimal("100.00"), Decimal("200.00"))
    paid = conn.execute(
        "SELECT payments, paid FROM trust_report_vendor_payments(%s, %s)"
        " WHERE vendor = 'Vendor 1' AND item <> 'carried over'",
        (books.pmc_id, (TODAY - 4 * DAY).year),
    ).fetchone()
    assert paid == (1, Decimal("200.00"))

    # Paid again, from the vendor's account through the cash: paid in full once more.
    again = books.pay(bill, "pay-3", "100.00")
    assert books.paid(bill) == Decimal("300.00")
    assert balance(conn, books.pmc.vendor_payable) == 0
    assert conn.execute(
        "SELECT part FROM trust_bill_payments WHERE transfer_id = %s", (again,)
    ).fetchone() == (3,)
    with acting_as(conn, books.staff):
        assert (
            conn.execute("SELECT trust_pay_bill(%s, %s, now())", (books.pmc_id, bill)).fetchone()[0]
            == again
        )


def test_a_bill_whose_payment_came_back_is_paid_by_paying_what_is_left(conn, books):
    bill = books.bill("PLB-2", "250.00")
    paid = books.pay(bill, "pay-1", "250.00")
    books.returned(paid, "back-1")

    with acting_as(conn, books.staff):
        again = conn.execute(
            "SELECT trust_pay_bill(%s, %s, now())", (books.pmc_id, bill)
        ).fetchone()[0]
    assert conn.execute("SELECT amount FROM pgledger_transfers WHERE id = %s", (again,)).fetchone()[
        0
    ] == Decimal("250.00")
    assert books.paid(bill) == Decimal("250.00")


@pytest.mark.parametrize(
    ("staff", "key", "on", "match", "error"),
    [
        (None, "k", lambda: TODAY, "name the staff member", BAD),
        ("me", "", lambda: TODAY, "needs a request key", BAD),
        ("me", "x" * 151, lambda: TODAY, "needs a request key", BAD),
        ("me", "k", lambda: TODAY - 6 * DAY, "was paid on", BAD),
        ("me", "k", lambda: TODAY + DAY, "was paid on", BAD),
        ("me", "k", lambda: None, "was paid on", BAD),
    ],
)
def test_a_return_is_refused_without_its_staff_key_or_a_day_since_the_payout(
    conn, books, staff, key, on, match, error
):
    draw = books.draw(books.one, "draw-1", "100.00")
    with pytest.raises(error, match=match), acting_as(conn, None if staff is None else books.staff):
        conn.execute(
            "SELECT trust_return_payout(%s, %s, %s, 'Closed', %s)",
            (books.pmc_id, draw, on(), key),
        )
    assert balance(conn, books.one) == Decimal("900.00")


def test_only_an_ach_payout_of_the_company_is_returned(conn, books):
    by_check = books.draw(books.one, "draw-1", "100.00", method="check", number="1001")
    with pytest.raises(psycopg.errors.CheckViolation, match="void its check instead"):
        books.returned(by_check, "back-1")
    contribution = conn.execute(
        "SELECT transfer_id FROM trust_owner_contributions WHERE pmc_id = %s LIMIT 1",
        (books.pmc_id,),
    ).fetchone()[0]
    with pytest.raises(psycopg.errors.InvalidParameterValue, match="is not an owner draw"):
        books.returned(contribution, "back-2")
    other = make_pmc(conn)
    with pytest.raises(BAD, match="is not an owner draw"), acting_as(conn, books.staff):
        conn.execute(
            "SELECT trust_return_payout(%s, %s, %s, 'x', 'k')", (other.pmc_id, by_check, TODAY)
        )


def test_putting_a_payout_back_takes_disburse_and_the_accounts_signers(conn, books):
    draw = books.draw(books.one, "draw-1", "100.00")
    by_check = books.draw(books.two, "draw-2", "50.00", method="check", number="2001")
    clerk = staff_named(conn, books.pmc_id, "Clerk 1")
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="put a payout back in trust"):
        books.returned(draw, "back-1", staff=clerk)
    give_roles(conn, books.pmc_id, clerk, ["disburse"])
    broker = staff_named(conn, books.pmc_id, "Broker 1", ["disburse"])
    sign_for(
        conn,
        books.pmc_id,
        books.pmc.operating_bank_id,
        broker,
        "broker",
        by=admin_of(conn, books.pmc_id),
    )
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="not an authorized signer"):
        books.returned(draw, "back-1", staff=clerk)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="not an authorized signer"):
        books.void(by_check, "void-1", True, staff=clerk)

    books.returned(draw, "back-1", staff=broker)
    assert balance(conn, books.one) == Decimal("1000.00")


def test_a_check_voided_and_reissued_takes_the_next_number_and_moves_no_money(conn, books):
    conn.execute(
        "INSERT INTO trust_bank_payout_settings (pmc_id, bank_account_id, first_check_number)"
        " VALUES (%s, %s, 5001)",
        (books.pmc_id, books.pmc.operating_bank_id),
    )
    # One check, 5001, paid the vendor's two bills; 5002 paid Owner 2.
    first = books.pay(books.bill("PLB-1", "100.00"), "pay-1", "100.00", "check", "5001")
    second = books.pay(books.bill("PLB-2", "50.00"), "pay-2", "50.00", "check", "5001")
    owner = books.draw(books.two, "draw-2", "60.00", method="check", number="5002")
    assert books.next_check() == 5003
    cash = books.cash()

    assert books.void(first, "void-1", True) == "5003"

    assert [books.number(first), books.number(second), books.number(owner)] == [
        "5003",
        "5003",
        "5002",
    ]
    assert books.cash() == cash
    assert books.next_check() == 5004
    assert conn.execute(
        "SELECT transfer_id, check_number, reissued_as, voided_on, reason, recorded_by"
        " FROM trust_check_voids WHERE pmc_id = %s ORDER BY transfer_id",
        (books.pmc_id,),
    ).fetchall() == sorted(
        (t, "5001", "5003", TODAY - DAY, "Lost in the mail", books.staff) for t in (first, second)
    )
    # The same request again voided nothing more; another request on the reissued check is
    # refused for this one, which it never voided.
    assert books.void(second, "void-1", True) == "5003"
    with pytest.raises(psycopg.errors.UniqueViolation, match="already voided another check"):
        books.void(owner, "void-1", True)
    assert books.next_check() == 5004


def test_a_check_voided_alone_puts_its_money_back_and_is_void_after(conn, books):
    bill = books.bill("PLB-1", "100.00")
    paid = books.pay(bill, "pay-1", "100.00", "check", "7001")
    draw = books.draw(books.two, "draw-2", "60.00", method="check", number="7002")
    # Reissued, then voided alone: the reissued number is void and the money comes back.
    assert books.void(paid, "void-1", True) == "7003"
    assert books.void(paid, "void-2", False, reason="Vendor never cashed it") is None

    assert books.number(paid) is None
    assert books.paid(bill) == 0
    assert balance(conn, books.pmc.vendor_payable) == Decimal("100.00")
    assert conn.execute(
        "SELECT check_number, reissued_as FROM trust_check_voids WHERE transfer_id = %s"
        " ORDER BY created_at",
        (paid,),
    ).fetchall() == [("7001", "7003"), ("7003", None)]
    assert conn.execute(
        "SELECT cause, reason FROM trust_payout_returns WHERE transfer_id = %s", (paid,)
    ).fetchone() == ("check void", "Vendor never cashed it")
    assert books.ties_out()
    with pytest.raises(psycopg.errors.UniqueViolation, match="its check is void"):
        books.void(paid, "void-3", True)
    with pytest.raises(psycopg.errors.UniqueViolation, match="came back already"):
        books.returned(paid, "back-1")

    # A draw's check voided alone goes back to the owner.
    books.void(draw, "void-4", False)
    assert balance(conn, books.two) == Decimal("500.00")


def test_a_check_recorded_without_a_number_is_voided_alone(conn, books):
    first = books.draw(books.one, "draw-1", "10.00", method="check")
    second = books.draw(books.two, "draw-2", "20.00", method="check")

    assert books.void(first, "void-1", True) == "1"

    assert [books.number(first), books.number(second)] == ["1", None]
    assert conn.execute(
        "SELECT check_number FROM trust_check_voids WHERE transfer_id = %s", (first,)
    ).fetchone() == (None,)


@pytest.mark.parametrize(
    ("staff", "key", "reissue", "on", "match", "error"),
    [
        (None, "k", True, lambda: TODAY, "name the staff member", BAD),
        ("me", "", True, lambda: TODAY, "needs a request key", BAD),
        ("me", "k", None, lambda: TODAY, "needs a request key", BAD),
        ("me", "k", True, lambda: TODAY - 6 * DAY, "was paid on", BAD),
        ("me", "k", True, lambda: TODAY + DAY, "was paid on", BAD),
        ("me", "k", False, lambda: None, "was paid on", BAD),
    ],
)
def test_a_void_is_refused_without_its_staff_key_choice_or_a_day_since_the_payout(
    conn, books, staff, key, reissue, on, match, error
):
    draw = books.draw(books.one, "draw-1", "100.00", method="check", number="9001")
    with pytest.raises(error, match=match), acting_as(conn, None if staff is None else books.staff):
        conn.execute(
            "SELECT trust_void_check(%s, %s, %s, %s, 'Lost', %s)",
            (books.pmc_id, draw, reissue, on(), key),
        )
    assert books.number(draw) == "9001"


def test_only_a_check_payout_of_the_company_is_voided(conn, books):
    by_ach = books.draw(books.one, "draw-1", "100.00")
    with pytest.raises(psycopg.errors.CheckViolation, match="the bank returns an ACH payout"):
        books.void(by_ach, "void-1", True)
    other = make_pmc(conn)
    with pytest.raises(BAD, match="is not an owner draw"), acting_as(conn, books.staff):
        conn.execute(
            "SELECT trust_void_check(%s, %s, true, %s, 'x', 'k')",
            (other.pmc_id, by_ach, TODAY),
        )


def test_voiding_takes_disburse(conn, books):
    draw = books.draw(books.one, "draw-1", "100.00", method="check", number="3001")
    clerk = staff_named(conn, books.pmc_id, "Clerk 1")
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="void a check"):
        books.void(draw, "void-1", True, staff=clerk)


def test_a_bill_owed_again_holds_its_owner_and_vendor_from_archiving(conn, books):
    bill = books.bill("PLB-1", "100.00", account=books.two)
    paid = books.pay(bill, "pay-1", "100.00")
    books.returned(paid, "back-1")
    owner = books.pmc.owners[1]
    books.draw(books.two, "draw-2", "400.00", day=TODAY)
    assert balance(conn, books.two) == 0

    with pytest.raises(psycopg.errors.CheckViolation, match="has a bill not paid"):
        conn.execute(
            "INSERT INTO trust_archivals (pmc_id, owner_id, archived) VALUES (%s, %s, true)",
            (books.pmc_id, owner.owner_id),
        )
    with pytest.raises(psycopg.errors.CheckViolation, match="has a bill not paid"):
        conn.execute(
            "INSERT INTO trust_archivals (pmc_id, vendor_id, archived) VALUES (%s, %s, true)",
            (books.pmc_id, books.pmc.vendor_id),
        )
