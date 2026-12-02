"""Property-based tests for removing a wrongly imported bank statement (migration 20261116000410,
docs/edge-cases.md P-130).

Hypothesis imports a trust bank account's statements month after month (each with random lines,
some files again), removes the latest or another one, and imports the right file after a removal.
After every step:
  - only the latest statement kept is ever removed: removing another is refused and changes
    nothing;
  - the statements kept follow one another day after day and balance after balance from 0, as if
    the removed ones never came in;
  - the reconciliation's bank balance at the last statement kept's end is that statement's closing
    balance, and a file kept comes in once while a removed one's comes in again.

Run more examples locally with HYPOTHESIS_PROFILE=nightly.
"""

from datetime import date, timedelta
from decimal import Decimal

import psycopg
from helpers import acting_as, bank_reconciliation, import_statement, make_pmc, staff_named
from hypothesis import event
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
    run_state_machine_as_test,
)

LINE = st.integers(min_value=-50_000, max_value=50_000).filter(bool).map(lambda c: Decimal(c) / 100)
START = date(2024, 1, 1)


class StatementRemovalMachine(RuleBasedStateMachine):
    def __init__(self, conn):
        super().__init__()
        self.conn = conn

    @initialize()
    def a_trust_bank_account(self):
        self.pmc = make_pmc(self.conn)
        self.bank = self.pmc.operating_bank_id
        self.staff = staff_named(self.conn, self.pmc.pmc_id, "Reconciler P")
        self.kept: list[tuple] = []  # (id, first, last, opening, closing, sha)
        self.files: dict[str, bool] = {}  # sha: kept

    def next_days(self):
        first = self.kept[-1][2] + timedelta(days=1) if self.kept else START
        return first, first + timedelta(days=27)

    @rule(amounts=st.lists(LINE, max_size=4), file=st.integers(0, 6))
    def a_statement_comes_in(self, amounts, file):
        first, last = self.next_days()
        opening = self.kept[-1][4] if self.kept else Decimal("0.00")
        sha = f"{file:064x}"
        lines = [(first, a, f"Line {n}", None) for n, a in enumerate(amounts, start=1)]
        try:
            statement, _ = import_statement(
                self.conn,
                self.pmc.pmc_id,
                self.bank,
                self.staff,
                first,
                last,
                lines,
                str(opening),
                file_sha256=sha,
            )
        except psycopg.errors.UniqueViolation:
            event("a file kept, again")
            assert self.files.get(sha)
            return
        event("came in again" if sha in self.files else "came in")
        assert not self.files.get(sha)
        self.files[sha] = True
        self.kept.append((statement, first, last, opening, opening + sum(amounts, Decimal(0)), sha))

    @rule(back=st.integers(0, 3))
    def one_is_removed(self, back):
        if not self.kept:
            return
        which = self.kept[-1 - back % len(self.kept)]
        try:
            with acting_as(self.conn, self.staff), self.conn.transaction():
                self.conn.execute(
                    "INSERT INTO trust_bank_statement_removals (pmc_id, statement_id, reason)"
                    " VALUES (%s, %s, 'Wrong file')",
                    (self.pmc.pmc_id, which[0]),
                )
        except psycopg.errors.CheckViolation:
            event("not the latest")
            assert which is not self.kept[-1]
            return
        event("removed")
        assert which is self.kept[-1]
        self.kept.pop()
        self.files[which[5]] = False

    @invariant()
    def the_statements_kept_follow_one_another(self):
        found = self.conn.execute(
            "SELECT s.id, s.first_day, s.last_day, s.opening_balance, s.closing_balance"
            " FROM trust_bank_statements AS s WHERE s.bank_account_id = %s AND NOT EXISTS ("
            "  SELECT 1 FROM trust_bank_statement_removals AS r WHERE r.statement_id = s.id)"
            " ORDER BY s.first_day",
            (self.bank,),
        ).fetchall()
        assert found == [k[:5] for k in self.kept]
        for before, after in zip(found, found[1:], strict=False):
            assert (after[1], after[3]) == (before[2] + timedelta(days=1), before[4])
        assert not found or found[0][3] == 0

    @invariant()
    def the_bank_balance_is_the_last_statement_kepts(self):
        if not self.kept:
            return
        rows = bank_reconciliation(self.conn, self.pmc.pmc_id, self.bank, self.kept[-1][2])
        (balance,) = [r[3] for r in rows if r[1] == "bank balance (statements)"]
        assert balance == self.kept[-1][4]


def test_only_the_latest_statement_is_removed_and_the_rest_read_as_if_it_never_came(conn):
    run_state_machine_as_test(lambda: StatementRemovalMachine(conn))
