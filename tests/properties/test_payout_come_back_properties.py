"""Property-based tests for payouts that come back and checks voided (migration 20261116000400,
docs/edge-cases.md P-115, P-116, P-121).

Hypothesis pays an owner by ACH or check, pays a vendor's bill in parts by ACH or check (some on
one check), has the bank return ACH payouts, voids checks reissued or alone, and pays bills owed
again. A model keeps the owner's balance, what each bill was paid and the money held for the
vendor. After every step:
  - each payout's money comes back at most once: a second return or void of it is refused and
    moves nothing, and the same request again moves nothing;
  - the owner's balance, the vendor's account and each bill's paid amount are the model's, and a
    bill is never paid past its amount;
  - a reissued check takes a number no check of the trust bank account carried before, and every
    payout on one check today is one payee's;
  - nothing but cash is below zero, and every trust bank account ties out.

Run more examples locally with HYPOTHESIS_PROFILE=nightly.
"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
from helpers import (
    acting_as,
    approve_bill,
    balance,
    bank_sums,
    contribute,
    enter_bill,
    make_pmc,
    staff_named,
)
from hypothesis import event
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
    run_state_machine_as_test,
)

DAY = timedelta(days=1)
ZERO = Decimal("0.00")
MONEY = st.integers(min_value=1, max_value=50_000).map(lambda c: Decimal(c) / 100)
REFUSED = (
    psycopg.errors.CheckViolation,
    psycopg.errors.UniqueViolation,
    psycopg.errors.InvalidParameterValue,
)


class PayoutsComeBackMachine(RuleBasedStateMachine):
    def __init__(self, conn):
        super().__init__()
        self.conn = conn

    @initialize()
    def an_owner_a_vendor_and_a_manager(self):
        self.today = datetime.now(UTC).date()
        self.pmc = make_pmc(self.conn)
        self.pmc_id = self.pmc.pmc_id
        self.owner = self.pmc.owners[0].account
        self.staff = staff_named(self.conn, self.pmc_id, "Manager P", ["disburse"])
        contribute(self.conn, self.pmc_id, self.owner, "in", "100000.00", self.at(-10))
        self.balance = Decimal("100000.00")
        self.vendor = ZERO  # held in the vendor's account
        self.bills: dict[str, tuple[Decimal, Decimal]] = {}  # bill: (amount, paid)
        self.payouts: dict[str, dict] = {}  # transfer: what it is
        self.numbers_issued: set[str] = set()
        self.next_number = 1
        self.n = 0

    def at(self, days):
        day = self.today + days * DAY
        return datetime(day.year, day.month, day.day, tzinfo=UTC)

    def key(self) -> str:
        self.n += 1
        return f"k-{self.n}"

    def method(self, transfer, by_check, number):
        if by_check and number is not None:
            self.numbers_issued.add(number)
        self.conn.execute(
            "INSERT INTO trust_payout_methods (pmc_id, transfer_id, method, check_number)"
            " VALUES (%s, %s, %s, %s)",
            (self.pmc_id, transfer, "check" if by_check else "EFT", number),
        )

    def a_number(self, same_as_last):
        if same_as_last and self.next_number > 1:
            return str(self.next_number - 1)
        number = str(self.next_number)
        self.next_number += 1
        return number

    @rule(amount=MONEY, by_check=st.booleans())
    def the_owner_is_paid(self, amount, by_check):
        # A draw holds back the bills not paid yet (each is set aside at its first payment).
        unpaid = sum(
            (
                a
                for b, (a, _) in self.bills.items()
                if not any(p["bill"] == b for p in self.payouts.values())
            ),
            ZERO,
        )
        if amount > self.balance - unpaid:
            return
        key = self.key()
        with acting_as(self.conn, self.staff):
            self.conn.execute(
                "SELECT trust_draw_owner(%s, %s, %s, %s, %s)",
                (self.pmc_id, self.owner, key, amount, self.at(-3)),
            )
        transfer = self.conn.execute(
            "SELECT transfer_id FROM trust_owner_draws WHERE pmc_id = %s AND request_key = %s",
            (self.pmc_id, key),
        ).fetchone()[0]
        # An owner's check is a check of its own.
        number = self.a_number(False) if by_check else None
        self.method(transfer, by_check, number)
        self.payouts[transfer] = {
            "bill": None,
            "amount": amount,
            "back": False,
            "payee": "owner",
            "number": number,
        }
        self.balance -= amount

    @rule(amount=MONEY)
    def a_bill_comes_in(self, amount):
        if amount > self.balance:
            return
        bill = enter_bill(
            self.conn,
            self.pmc_id,
            self.pmc.vendor_id,
            self.owner,
            self.key(),
            self.today - 6 * DAY,
            self.today,
            amount,
        )
        approve_bill(self.conn, self.pmc_id, bill, self.today - 6 * DAY, "Owner 1")
        self.bills[str(bill)] = (amount, ZERO)

    @rule(
        which=st.integers(0, 50),
        part=st.integers(1, 100),
        by_check=st.booleans(),
        same_check=st.booleans(),
    )
    def a_bill_is_paid(self, which, part, by_check, same_check):
        open_ = sorted(b for b, (amount, paid) in self.bills.items() if paid < amount)
        if not open_:
            return
        bill = open_[which % len(open_)]
        amount, paid = self.bills[bill]
        pay = max((amount - paid) * part / 100, Decimal("0.01")).quantize(Decimal("0.01"))
        pay = min(pay, amount - paid)
        first = not any(p["bill"] == bill for p in self.payouts.values())
        if first and amount > self.balance:
            return
        with acting_as(self.conn, self.staff):
            transfer = self.conn.execute(
                "SELECT trust_pay_bill_part(%s, %s, %s, %s, %s)",
                (self.pmc_id, bill, pay, self.key(), self.at(-4)),
            ).fetchone()[0]
        # A vendor's check may pay several of its bills' payments; never one of the owner's.
        last_vendor = (
            same_check
            and self.next_number > 1
            and any(
                p["payee"] == "vendor"
                and not p["back"]
                and p.get("number") == str(self.next_number - 1)
                for p in self.payouts.values()
            )
        )
        number = self.a_number(last_vendor) if by_check else None
        self.method(transfer, by_check, number)
        self.payouts[transfer] = {
            "bill": bill,
            "amount": pay,
            "back": False,
            "payee": "vendor",
            "number": number,
        }
        if first:  # the whole bill leaves the owner's account at its first payment
            self.balance -= amount
            self.vendor += amount
        self.vendor -= pay
        self.bills[bill] = (amount, paid + pay)

    def came_back(self, transfer):
        payout = self.payouts[transfer]
        payout["back"] = True
        if payout["bill"] is None:
            self.balance += payout["amount"]
        else:
            amount, paid = self.bills[payout["bill"]]
            self.bills[payout["bill"]] = (amount, paid - payout["amount"])
            self.vendor += payout["amount"]

    @rule(which=st.integers(0, 50), again=st.booleans())
    def the_bank_returns_a_payout(self, which, again):
        if not self.payouts:
            return
        transfer = sorted(self.payouts)[which % len(self.payouts)]
        payout = self.payouts[transfer]
        number = self.conn.execute(
            "SELECT method FROM trust_payout_methods WHERE transfer_id = %s", (transfer,)
        ).fetchone()[0]
        key = self.key()
        try:
            with acting_as(self.conn, self.staff), self.conn.transaction():
                self.conn.execute(
                    "SELECT trust_return_payout(%s, %s, %s, 'Closed', %s)",
                    (self.pmc_id, transfer, self.today, key),
                )
        except REFUSED:
            event("return refused")
            assert payout["back"] or number == "check"
            return
        event("returned")
        assert not payout["back"] and number == "EFT"
        self.came_back(transfer)
        if again:  # the same request again moves nothing
            with acting_as(self.conn, self.staff):
                self.conn.execute(
                    "SELECT trust_return_payout(%s, %s, %s, 'Closed', %s)",
                    (self.pmc_id, transfer, self.today, key),
                )

    @rule(which=st.integers(0, 50), reissue=st.booleans())
    def a_check_is_voided(self, which, reissue):
        if not self.payouts:
            return
        transfer = sorted(self.payouts)[which % len(self.payouts)]
        method, number = self.conn.execute(
            "SELECT method, trust_payout_check_number(transfer_id) FROM trust_payout_methods"
            " WHERE transfer_id = %s",
            (transfer,),
        ).fetchone()
        today = self.numbers()
        on_it = (
            [transfer]
            if number is None
            else [t for t, p in self.payouts.items() if not p["back"] and today[t] == number]
        )
        try:
            with acting_as(self.conn, self.staff), self.conn.transaction():
                new = self.conn.execute(
                    "SELECT trust_void_check(%s, %s, %s, %s, 'Lost', %s)",
                    (self.pmc_id, transfer, reissue, self.today, self.key()),
                ).fetchone()[0]
        except REFUSED:
            event("void refused")
            assert self.payouts[transfer]["back"] or method == "EFT"
            return
        event("reissued" if reissue else "voided alone")
        assert method == "check" and not self.payouts[transfer]["back"]
        if reissue:
            assert new not in self.numbers_issued
            self.numbers_issued.add(new)
            self.next_number = max(self.next_number, int(new) + 1)
            for t in on_it:
                self.payouts[t]["number"] = new
        else:
            assert new is None
            for t in on_it:
                self.came_back(t)

    @invariant()
    def the_books_are_the_models(self):
        assert balance(self.conn, self.owner) == self.balance
        assert balance(self.conn, self.pmc.vendor_payable) == self.vendor
        found = dict(
            self.conn.execute(
                "SELECT id::text, trust_bill_paid(id) FROM trust_bills WHERE pmc_id = %s",
                (self.pmc_id,),
            ).fetchall()
        )
        for bill, (amount, paid) in self.bills.items():
            assert found[bill] == paid <= amount
        backs = self.conn.execute(
            "SELECT transfer_id FROM trust_payout_returns WHERE pmc_id = %s", (self.pmc_id,)
        ).fetchall()
        assert sorted(t for (t,) in backs) == sorted(
            t for t, p in self.payouts.items() if p["back"]
        )

    def numbers(self) -> dict[str, str | None]:
        """The number each payout's check carries today."""
        return dict(
            self.conn.execute(
                "SELECT transfer_id, trust_payout_check_number(transfer_id)"
                " FROM trust_payout_methods WHERE pmc_id = %s",
                (self.pmc_id,),
            ).fetchall()
        )

    @invariant()
    def each_check_today_is_one_payees(self):
        payees = defaultdict(set)
        today = self.numbers()
        for t, p in self.payouts.items():
            number = today[t]
            if number is not None and not p["back"]:
                payees[number].add(p["payee"])
        assert all(len(who) == 1 for who in payees.values())

    @invariant()
    def nothing_but_cash_is_below_zero_and_every_bank_ties_out(self):
        below = self.conn.execute(
            "SELECT count(*) FROM trust_ledger_accounts AS t"
            " JOIN pgledger_accounts AS a ON a.id = t.ledger_account_id"
            " WHERE t.pmc_id = %s AND t.kind <> 'bank_cash' AND a.balance < 0",
            (self.pmc_id,),
        ).fetchone()[0]
        assert below == 0
        assert set(bank_sums(self.conn, self.pmc_id).values()) <= {Decimal(0)}


def test_a_payout_comes_back_once_and_a_reissued_check_takes_a_new_number(conn):
    run_state_machine_as_test(lambda: PayoutsComeBackMachine(conn))
