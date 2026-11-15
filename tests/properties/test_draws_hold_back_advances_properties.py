"""Property-based tests for draws holding back what an owner owes the company (migration
20261116000200, GitHub issue #20; the founder, 2026-11-15; docs/edge-cases.md M-060).

Hypothesis gives an owner's property account a reserve, charges its lease rent, records tenants'
payments and owner contributions, enters unpaid bills, bounces random payments with the
company's cover, takes random repayments, and pays the owner out random amounts (or everything).
A model keeps the owner's balance, the unpaid bills and what is owed back. After every step:
  - a draw is paid only when it is at most the balance less the reserve, the unpaid bills and
    what is owed back to the company: so a draw never pays out money owed to the company back,
    and one asking more is refused, moving nothing;
  - what the owners page shows as available (payables.owner_money) and what the draw day would
    prepare (trust_prepare_owner_draws, in a savepoint undone) are that, never below zero;
  - no account but cash is ever below zero, and every trust bank account ties out.

Run more examples locally with HYPOTHESIS_PROFILE=nightly.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
from helpers import (
    acting_as,
    add_agreement,
    add_staff,
    add_unit,
    balance,
    bank_sums,
    charge,
    enter_bill,
    give_roles,
    make_pmc,
    open_lease,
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

from pms.api import payables, rent

DAY = timedelta(days=1)
ZERO = Decimal("0.00")
MONEY = st.integers(min_value=1, max_value=300_000).map(lambda c: Decimal(c) / 100)
PART = st.integers(min_value=1, max_value=150)  # a percent of what there is


def cents(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"))


class DrawsHoldBackMachine(RuleBasedStateMachine):
    def __init__(self, conn):
        super().__init__()
        self.conn = conn

    @initialize(reserve=st.integers(0, 50_000).map(lambda c: Decimal(c) / 100))
    def an_owner_with_a_reserve(self, reserve):
        self.today = datetime.now(UTC).date()
        self.pmc = make_pmc(self.conn)
        pmc_id = self.pmc.pmc_id
        prop = self.pmc.owners[0].property_id
        tenant = self.conn.execute(
            "SELECT tenant_id FROM trust_ledger_accounts WHERE ledger_account_id = %s",
            (self.pmc.prepaid_rent,),
        ).fetchone()[0]
        unit = add_unit(self.conn, pmc_id, prop, "Unit D")
        self.lease = open_lease(
            self.conn, pmc_id, unit, self.today - 400 * DAY, None, "1500.00", [tenant]
        )
        self.owner = self.pmc.owners[0].account
        add_agreement(
            self.conn,
            pmc_id,
            self.owner,
            self.today - 400 * DAY,
            reserve=str(reserve),
            approval_limit="1000000",
        )
        self.staff = add_staff(self.conn, pmc_id, "Manager D")
        give_roles(self.conn, pmc_id, self.staff, ["disburse"])
        self.conn.execute(
            "INSERT INTO trust_owner_draw_settings (pmc_id, draw_day) VALUES (%s, 1)", (pmc_id,)
        )
        self.rent_days: set = set()
        # Model
        self.reserve = reserve
        self.balance = ZERO
        self.bills = ZERO
        self.owed = ZERO
        self.payments: dict[str, Decimal] = {}  # not bounced: what each brought the owner
        self.n = 0

    def key(self) -> str:
        self.n += 1
        return f"d-{self.n}"

    def available(self) -> Decimal:
        return self.balance - self.reserve - self.bills - self.owed

    @rule(amount=MONEY, back=st.integers(0, 300))
    def charge_rent(self, amount, back):
        due = self.today - back * DAY
        if due in self.rent_days:
            return
        self.rent_days.add(due)
        charge(self.conn, self.pmc.pmc_id, self.lease, due, amount)

    @rule(amount=MONEY)
    def the_tenant_pays(self, amount):
        with acting_as(self.conn, self.staff), self.conn.transaction():
            paid = rent.record_payment(
                self.conn, self.pmc.pmc_id, self.lease, uuid.uuid4(), amount, self.today
            )
        brought = sum(
            (
                Decimal(a)
                for (a,) in self.conn.execute(
                    "SELECT amount FROM pgledger_transfers WHERE id = ANY(%s)"
                    " AND to_account_id = %s",
                    (paid.transfers, self.owner),
                ).fetchall()
            ),
            ZERO,
        )
        self.payments[paid.transfers[0]] = brought
        self.balance += brought

    @rule(amount=MONEY)
    def the_owner_sends_money_in(self, amount):
        self.conn.execute(
            "SELECT trust_record_owner_contribution(%s, %s, %s, %s, now(), NULL)",
            (self.pmc.pmc_id, self.owner, self.key(), amount),
        )
        self.balance += amount

    @rule(amount=st.integers(min_value=1, max_value=50_000).map(lambda c: Decimal(c) / 100))
    def a_bill_comes_in(self, amount):
        enter_bill(
            self.conn,
            self.pmc.pmc_id,
            self.pmc.vendor_id,
            self.owner,
            self.key(),
            self.today,
            self.today + 30 * DAY,
            amount,
        )
        self.bills += amount

    @rule(which=st.integers(0, 50))
    def a_payment_bounces_and_the_company_covers_it(self, which):
        if not self.payments:
            return
        payment = sorted(self.payments)[which % len(self.payments)]
        brought = self.payments[payment]
        short = max(brought - self.balance, ZERO)
        with acting_as(self.conn, self.staff), self.conn.transaction():
            returned = rent.bounce(self.conn, self.pmc.pmc_id, payment, self.today, uuid.uuid4())
        event("covered" if short > 0 else "nothing short")
        assert returned.covered == short
        del self.payments[payment]
        self.balance += short - brought
        self.owed += short

    @rule(part=st.integers(1, 100))
    def the_owner_repays(self, part):
        amount = min(cents(self.owed * part / 100), self.balance)
        if amount <= 0:
            return
        with acting_as(self.conn, self.staff), self.conn.transaction():
            self.conn.execute(
                "SELECT trust_repay_company_advance(%s, %s, %s, %s, now())",
                (self.pmc.pmc_id, self.owner, amount, self.key()),
            )
        event("repaid")
        self.owed -= amount
        self.balance -= amount

    @rule(part=st.none() | PART)
    def the_owner_is_paid(self, part):
        # Everything available (None), or a part of the balance, maybe more than may be drawn.
        amount = None if part is None else cents(self.balance * part / 100)
        if amount is not None and amount <= 0:
            return
        try:
            with acting_as(self.conn, self.staff), self.conn.transaction():
                paid = self.conn.execute(
                    "SELECT trust_draw_owner(%s, %s, %s, %s, now())",
                    (self.pmc.pmc_id, self.owner, self.key(), amount),
                ).fetchone()[0]
        except psycopg.errors.CheckViolation as refused:
            event("draw refused" + (" with money owed" if self.owed > 0 else ""))
            assert self.available() <= 0 or (amount is not None and amount > self.available())
            assert (self.owed > 0) == ("owed back to the company" in str(refused))
            return
        event("drawn" + (" with money owed" if self.owed > 0 else ""))
        assert paid <= self.available()
        self.balance -= paid
        # What was paid out never reached what is held back, the company's money among it.
        assert self.balance - self.reserve - self.bills >= self.owed

    @invariant()
    def the_books_are_the_models(self):
        assert balance(self.conn, self.owner) == self.balance
        owed = self.conn.execute("SELECT trust_company_advance_owed(%s)", (self.owner,)).fetchone()[
            0
        ]
        assert owed == self.owed >= 0

    @invariant()
    def available_is_what_a_draw_may_take_never_below_zero(self):
        expected = max(self.available(), ZERO)
        [shown] = payables.owner_money(
            self.conn, self.pmc.pmc_id, owner=self.pmc.owners[0].owner_id
        )
        assert Decimal(shown.available) == expected >= 0
        assert Decimal(shown.owed_to_company) == self.owed
        # What the draw day would prepare now, undone after.
        with self.conn.transaction():
            run = self.conn.execute(
                "SELECT trust_prepare_owner_draws(%s, %s)", (self.pmc.pmc_id, self.today)
            ).fetchone()[0]
            prepared = self.conn.execute(
                "SELECT amount FROM trust_draw_run_lines WHERE run_id = %s"
                " AND ledger_account_id = %s",
                (run, self.owner),
            ).fetchall()
            raise psycopg.Rollback()
        assert prepared == ([(expected,)] if expected > 0 else [])

    @invariant()
    def nothing_but_cash_is_below_zero_and_every_bank_ties_out(self):
        below = self.conn.execute(
            "SELECT count(*) FROM trust_ledger_accounts AS t"
            " JOIN pgledger_accounts AS a ON a.id = t.ledger_account_id"
            " WHERE t.pmc_id = %s AND t.kind <> 'bank_cash' AND a.balance < 0",
            (self.pmc.pmc_id,),
        ).fetchone()[0]
        assert below == 0
        assert set(bank_sums(self.conn, self.pmc.pmc_id).values()) <= {Decimal(0)}


def test_a_draw_never_pays_out_what_is_owed_back_to_the_company_and_available_never_goes_below_zero(
    conn,
):
    run_state_machine_as_test(lambda: DrawsHoldBackMachine(conn))
