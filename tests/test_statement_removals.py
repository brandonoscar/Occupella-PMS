"""Removing a wrongly imported bank statement (migration 20261116000410, docs/edge-cases.md P-130;
the founder, 2026-11-15).

Staff remove the latest statement of a trust bank account while none of its lines is matched and
no approved reconciliation covers it: a removal row naming who and why. Everything that reads
statements leaves it out, and the same file may come in again."""

from datetime import UTC, date, datetime
from decimal import Decimal

import psycopg
import pytest
from helpers import (
    acting_as,
    approve_bank,
    bank_reconciliation,
    import_statement,
    make_pmc,
    match_lines,
    staff_named,
    transfer_batch,
    unmatch_lines,
)

OCT_1, OCT_31, NOV_1, NOV_30 = (
    date(2025, 10, 1),
    date(2025, 10, 31),
    date(2025, 11, 1),
    date(2025, 11, 30),
)


def at(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 12, tzinfo=UTC)


class Books:
    """$500.00 came into Owner 1's account on October 2; the bank's statements of October say
    so."""

    def __init__(self, conn):
        self.conn = conn
        self.pmc = make_pmc(conn)
        self.pmc_id = self.pmc.pmc_id
        self.bank = self.pmc.operating_bank_id
        self.staff = staff_named(conn, self.pmc_id, "Manager 1")
        self.deposit = transfer_batch(
            conn,
            [(self.pmc.operating_cash, self.pmc.owners[0].account, "500.00")],
            at(date(2025, 10, 2)),
        )[0]

    def statement(self, first, last, lines, opening="0.00", sha=None):
        return import_statement(
            self.conn,
            self.pmc_id,
            self.bank,
            self.staff,
            first,
            last,
            lines,
            opening,
            file_sha256=sha,
        )

    def remove(self, statement, reason="Another account's file", staff="me"):
        with acting_as(self.conn, self.staff if staff == "me" else staff):
            self.conn.execute(
                "INSERT INTO trust_bank_statement_removals (pmc_id, statement_id, reason)"
                " VALUES (%s, %s, %s)",
                (self.pmc_id, statement, reason),
            )


@pytest.fixture
def books(conn):
    return Books(conn)


OCTOBER = [(date(2025, 10, 2), "500.00", "Deposit", None)]


def test_a_removed_statement_is_left_out_and_its_file_comes_in_again(conn, books):
    wrong, lines = books.statement(
        OCT_1, OCT_31, [(date(2025, 10, 3), "500.00", "Wrong", None)], sha="a" * 64
    )

    books.remove(wrong)

    assert conn.execute(
        "SELECT reason, recorded_by FROM trust_bank_statement_removals WHERE statement_id = %s",
        (wrong,),
    ).fetchone() == ("Another account's file", books.staff)
    with pytest.raises(psycopg.errors.InvalidParameterValue, match="no statement"):
        bank_reconciliation(conn, books.pmc_id, books.bank, OCT_31)
    # Its lines are matched to nothing.
    with pytest.raises(psycopg.errors.InvalidParameterValue, match="was removed"):
        match_lines(conn, books.pmc_id, books.bank, lines, [books.deposit], books.staff)
    # The right statement starts on the same day, at 0, and the wrong file may come again too.
    right, right_lines = books.statement(OCT_1, OCT_31, OCTOBER, sha="b" * 64)
    rows = bank_reconciliation(conn, books.pmc_id, books.bank, OCT_31)
    assert rows[3][1:] == ("bank balance (statements)", None, Decimal("500.00"))
    books.remove(right)
    again, _ = books.statement(
        OCT_1, OCT_31, [(date(2025, 10, 3), "500.00", "Wrong", None)], sha="a" * 64
    )
    assert again != wrong


def test_a_file_kept_comes_in_once(conn, books):
    books.statement(OCT_1, OCT_31, OCTOBER, sha="c" * 64)
    with pytest.raises(psycopg.errors.UniqueViolation, match="imported for trust bank account"):
        books.statement(NOV_1, NOV_30, [], opening="500.00", sha="c" * 64)


def test_only_the_latest_statement_kept_is_removed(conn, books):
    october, _ = books.statement(OCT_1, OCT_31, OCTOBER)
    november, _ = books.statement(NOV_1, NOV_30, [], opening="500.00")

    with pytest.raises(psycopg.errors.CheckViolation, match="remove the one from 2025-11-01 first"):
        books.remove(october)
    books.remove(november)
    books.remove(october)
    with pytest.raises(psycopg.errors.UniqueViolation):
        books.remove(october)


def test_a_statement_with_a_line_matched_stays_until_its_match_is_undone(conn, books):
    statement, lines = books.statement(OCT_1, OCT_31, OCTOBER)
    match = match_lines(conn, books.pmc_id, books.bank, lines, [books.deposit], books.staff)

    with pytest.raises(psycopg.errors.CheckViolation, match="undo its matches first"):
        books.remove(statement)
    unmatch_lines(conn, books.pmc_id, match, books.staff)
    books.remove(statement)


def test_a_statement_an_approved_reconciliation_covers_stays(conn, books):
    september, _ = books.statement(date(2025, 9, 1), date(2025, 9, 30), [])
    approve_bank(conn, books.pmc_id, books.bank, date(2025, 9, 30))

    with pytest.raises(psycopg.errors.CheckViolation, match="approved through 2025-09-30 covers"):
        books.remove(september)
    october, _ = books.statement(OCT_1, OCT_31, OCTOBER)
    books.remove(october)


def test_a_removal_names_who_and_why(conn, books):
    statement, _ = books.statement(OCT_1, OCT_31, OCTOBER)
    with pytest.raises(psycopg.errors.NotNullViolation):
        books.remove(statement, staff=None)
    with pytest.raises(psycopg.errors.CheckViolation):
        books.remove(statement, reason=" ")


def test_the_next_period_starts_at_the_first_statement_kept(conn, books):
    """With no cutover, a trust bank account's first period starts at its first statement: once a
    wrong first statement is removed, at the first one kept."""
    wrong, _ = books.statement(date(2025, 9, 1), date(2025, 9, 30), [])
    books.remove(wrong)
    _, lines = books.statement(OCT_1, OCT_31, OCTOBER)
    match_lines(conn, books.pmc_id, books.bank, lines, [books.deposit], books.staff)

    reconciliation = approve_bank(conn, books.pmc_id, books.bank, OCT_31)

    start = conn.execute(
        "SELECT period_start FROM trust_reconciliations WHERE id = %s", (reconciliation,)
    ).fetchone()[0]
    assert start == datetime(2025, 10, 1, tzinfo=UTC)
