"""Property-based tests for refunds of payments online (migration 20261116000100; the founder,
2026-11-15: refunds happen in Occupella).

Hypothesis charges a lease rent, takes tenants' payments online into the books, pays the owner
out (draws), uses prepaid rent, and gives back random parts of random payments (rent.take_back,
as a refund the partner said succeeded books it), with or without the company covering an owner's
shortfall, sometimes choosing the charges that come back first. After every step:
  - a refund never gives back more of a payment than came in, and one asking more of the books
    than they hold of it is refused, moving nothing; one an owner's account can't take is refused
    without a cover, moving nothing, and with one is covered by exactly what was short;
  - the tenant's money adds up: everything paid, less everything given back, is what pays the
    lease's charges (matched, less reversed) plus the prepaid rent held;
  - what the lease owes is what was charged less what pays it;
  - the same refund booked again moves nothing;
  - no account but cash is ever below zero, and every trust bank account ties out.

Run more examples locally with HYPOTHESIS_PROFILE=nightly.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
from fastapi import HTTPException
from helpers import (
    acting_as,
    add_staff,
    add_unit,
    balance,
    bank_sums,
    charge,
    draw_owner,
    give_roles,
    make_pmc,
    open_lease,
)
from hypothesis import event, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from pms.api import rent

DAY = timedelta(days=1)
ZERO = Decimal("0.00")
MONEY = st.integers(min_value=1, max_value=200_000).map(lambda c: Decimal(c) / 100)
PART = st.integers(min_value=1, max_value=100)  # a percent of what there is


def cents(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"))


class RefundMachine(RuleBasedStateMachine):
    def __init__(self, conn):
        super().__init__()
        self.conn = conn

    @initialize()
    def a_lease_and_a_manager(self):
        self.today = datetime.now(UTC).date()
        self.pmc = make_pmc(self.conn)
        pmc_id = self.pmc.pmc_id
        prop = self.pmc.owners[0].property_id
        self.tenant = self.conn.execute(
            "SELECT tenant_id FROM trust_ledger_accounts WHERE ledger_account_id = %s",
            (self.pmc.prepaid_rent,),
        ).fetchone()[0]
        unit = add_unit(self.conn, pmc_id, prop, "Unit R")
        self.lease = open_lease(
            self.conn, pmc_id, unit, self.today - 400 * DAY, None, "1500.00", [self.tenant]
        )
        self.owner = self.pmc.owners[0].account
        self.staff = add_staff(self.conn, pmc_id, "Manager R")
        give_roles(self.conn, pmc_id, self.staff, ["disburse"])
        self.payments: list[tuple[uuid.UUID, Decimal]] = []
        self.charged = ZERO
        self.paid_in = ZERO
        self.given = ZERO
        self.booked: list[str] = []
        self.charges: list[uuid.UUID] = []
        self.days = 0

    @rule(amount=MONEY)
    def rent_is_charged(self, amount):
        self.days += 1
        self.charges.append(
            charge(
                self.conn, self.pmc.pmc_id, self.lease, self.today - (300 - self.days) * DAY, amount
            )
        )
        self.charged += amount

    @rule(amount=MONEY)
    def a_payment_comes_in_online(self, amount):
        payment = uuid.uuid4()
        self.conn.execute(
            "INSERT INTO trust_online_payments (id, pmc_id, lease_id, tenant_id, amount,"
            " tenant_fee, fee_payer, method, partner, partner_ref)"
            " VALUES (%s, %s, %s, %s, %s, 0, 'company', 'ach', 'fake', %s)",
            (payment, self.pmc.pmc_id, self.lease, self.tenant, amount, f"fake_{payment}"),
        )
        self.conn.execute(
            "INSERT INTO trust_online_payment_events (pmc_id, payment_id, kind, partner_event,"
            " partner_fee, happened_at) VALUES (%s, %s, 'paid', %s, 0, now())",
            (self.pmc.pmc_id, payment, f"evt_{payment}"),
        )
        with self.conn.transaction():
            rent.record_payment(
                self.conn,
                self.pmc.pmc_id,
                self.lease,
                payment,
                amount,
                self.today - 200 * DAY,
                method="online",
            )
        self.payments.append((payment, amount))
        self.paid_in += amount

    @rule(part=PART)
    def the_owners_money_goes_out(self, part):
        # A draw keeps back what the owner owes the company for a cover (migration
        # 20261116000200), so a part of what is left after it goes out.
        owed = self.conn.execute("SELECT trust_company_advance_owed(%s)", (self.owner,)).fetchone()[
            0
        ]
        held = balance(self.conn, self.owner) - owed
        amount = cents(held * part / 100)
        if amount <= 0:
            return
        with acting_as(self.conn, self.staff):
            draw_owner(
                self.conn,
                self.pmc.pmc_id,
                self.owner,
                f"draw/{uuid.uuid4()}",
                amount,
                datetime.now(UTC),
            )

    @rule()
    def prepaid_rent_is_used(self):
        try:
            with self.conn.transaction():
                rent.use_prepaid(self.conn, self.pmc.pmc_id, self.lease, uuid.uuid4(), self.today)
            event("prepaid used")
        except HTTPException:
            pass  # none held, or nothing owed

    @precondition(lambda self: self.payments)
    @rule(
        which=st.integers(min_value=0, max_value=50),
        part=PART,
        more=st.booleans(),
        cover=st.booleans(),
        choose=st.booleans(),
    )
    def a_payment_is_refunded(self, which, part, more, cover, choose):
        payment, amount = self.payments[which % len(self.payments)]
        key = f"payment/{payment}"
        left = amount - rent.given_back(self.conn, self.pmc.pmc_id, key)
        asked = left + Decimal("0.01") if more else cents(left * part / 100)
        if asked <= 0:
            return
        refund = uuid.uuid4()
        chosen = self.charges[-1:] if choose else None
        before = self.state()
        try:
            with acting_as(self.conn, self.staff), self.conn.transaction():
                self.conn.execute(
                    "INSERT INTO trust_refunds (id, pmc_id, online_payment_id, amount,"
                    " partner_refund, request_id, cover_shortfall)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (refund, self.pmc.pmc_id, payment, asked, f"re_{refund.hex}", refund, cover),
                )
                rent.take_back(
                    self.conn,
                    self.pmc.pmc_id,
                    key,
                    asked,
                    self.today,
                    f"refund/{refund}",
                    "payment refunded",
                    "Refund",
                    chosen,
                    f"refund cover/{refund}" if cover else None,
                )
        except psycopg.errors.CheckViolation:
            event("more than was paid: refused")
            assert more and self.state() == before
            return
        except rent.CannotTakeBack as cannot:
            event("more than the books hold of it: refused")
            assert cannot.left < asked and self.state() == before
            return
        except HTTPException as refused:
            event("an owner short, no cover: refused")
            assert not cover and "short" in refused.detail and self.state() == before
            return
        assert not more or asked <= left
        event("refunded, covered" if cover else "refunded")
        self.given += asked
        self.booked.append(f"refund/{refund}")
        # Booked again under its key, it moves nothing.
        with self.conn.transaction():
            again = rent.take_back(
                self.conn,
                self.pmc.pmc_id,
                key,
                asked,
                self.today,
                f"refund/{refund}",
                "payment refunded",
                "Refund",
            )
        assert again is None

    def state(self):
        return (
            balance(self.conn, self.owner),
            rent.balances(self.conn, [self.pmc.prepaid_rent]),
            self.conn.execute("SELECT trust_lease_owed(%s)", (self.lease,)).fetchone()[0],
            self.conn.execute(
                "SELECT count(*) FROM trust_company_advances WHERE pmc_id = %s",
                (self.pmc.pmc_id,),
            ).fetchone()[0],
        )

    def net_paid(self) -> Decimal:
        found = self.conn.execute(
            "SELECT coalesce((SELECT sum(p.amount) FROM trust_charge_payments AS p"
            "  JOIN trust_charges AS c ON c.id = p.charge_id WHERE c.lease_id = %(l)s), 0)"
            " - coalesce((SELECT sum(r.amount) FROM trust_payment_reversals AS r"
            "  JOIN trust_charges AS c ON c.id = r.charge_id WHERE c.lease_id = %(l)s), 0)",
            {"l": self.lease},
        ).fetchone()[0]
        return Decimal(found)

    @invariant()
    def the_tenants_money_adds_up(self):
        prepaid = rent.balances(
            self.conn,
            [
                rent.tenant_account(
                    self.conn,
                    self.pmc.pmc_id,
                    self.pmc.operating_bank_id,
                    "prepaid_rent",
                    self.tenant,
                )
            ],
        )
        held = sum(prepaid.values(), ZERO)
        assert self.paid_in - self.given == self.net_paid() + held
        owed = self.conn.execute("SELECT trust_lease_owed(%s)", (self.lease,)).fetchone()[0]
        assert owed == self.charged - self.net_paid()

    @invariant()
    def no_refund_gives_back_more_than_came_in(self):
        # What postings gave back of each payment to the cash, as rent.given_back reads it.
        rows = self.conn.execute(
            "SELECT p.amount, coalesce((SELECT sum(t.amount) FROM pgledger_transfers AS t"
            "  JOIN trust_ledger_accounts AS c"
            "    ON c.ledger_account_id = t.to_account_id AND c.kind = 'bank_cash'"
            "  WHERE t.metadata ->> 'payment_key' = 'payment/' || p.id::text), 0)"
            " FROM trust_online_payments AS p WHERE p.pmc_id = %s",
            (self.pmc.pmc_id,),
        ).fetchall()
        assert all(ZERO <= given <= amount for amount, given in rows)
        assert sum((given for _, given in rows), ZERO) == self.given

    @invariant()
    def each_cover_was_exactly_its_refunds_shortfall(self):
        lows = self.conn.execute(
            "SELECT v.amount, (SELECT min(e.account_current_balance) FROM pgledger_transfers AS t"
            "  JOIN pgledger_entries AS e ON e.transfer_id = t.id"
            "  WHERE t.metadata ->> 'key' = v.payment_key AND e.account_id = v.ledger_account_id)"
            " FROM trust_company_advances AS v WHERE v.pmc_id = %s",
            (self.pmc.pmc_id,),
        ).fetchall()
        assert all(amount > 0 and low == 0 for amount, low in lows)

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


def test_a_refund_gives_back_what_the_books_hold_of_its_payment_and_never_more(conn):
    # Twenty steps an example, the profile's examples: a refund needs a payment or two before it,
    # and more steps add little but time (ci/property-times.toml).
    run_state_machine_as_test(
        lambda: RefundMachine(conn), settings=settings(stateful_step_count=20)
    )
