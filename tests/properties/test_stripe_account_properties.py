"""Property-based tests for one Stripe account per trust bank account (migration
20261116000600, src/pms/connect.py, src/pms/payments.py, src/pms/api/connect.py; the founder,
2026-11-15; docs/edge-cases.md P-034, P-169).

Hypothesis runs a company of three property LLCs, each its own operating trust bank account with
a property, its owner's account and a lease, and in any order: connects a Stripe account for a
bank account or disconnects it, records a trust account's own last four, has Stripe say where an
account pays out (or say nothing), gives the company Stripe keys of its own or takes them away
and says which trust account they pay out to, starts a tenant's or an owner's payment the way
the API does, has Stripe report one paid through the account the webhook names, and asks who
would refund one. After every step:
  - no payment is ever started on a Stripe account other than the one connected for the trust
    bank account its money goes to, nor while that account pays out elsewhere or nobody knows
    where;
  - no payment goes through the company's keys but one whose money goes to the trust account
    they pay out to;
  - no payment is booked into another trust bank account than the one its Stripe account is
    for, nor refunded through any account but the one it started on;
  - every trust bank account ties out.

Run more examples locally with HYPOTHESIS_PROFILE=nightly.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
from helpers import (
    acting_as,
    add_tenant,
    add_unit,
    bank_sums,
    charge,
    make_pmc,
    open_account,
    open_lease,
    staff_named,
)
from hypothesis import event
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from pms import connect, payments
from pms.api import connect as connect_api
from pms.api import online_payments as op
from pms.api import refunds


def on_this_day() -> None:
    """Today (UTC), worked out again before each test (tests/conftest.py, pytest_runtest_setup),
    so a run past midnight compares it with the database's."""
    global TODAY
    TODAY = datetime.now(UTC).date()


on_this_day()
LAST_FOURS = st.sampled_from(["1111", "2222", "3333"])
WHICH = st.integers(min_value=0, max_value=2)


# The trust bank accounts a payment's postings went into: a tenant's payment's transfers carry
# their key, an owner's contribution names its request key on its own row.
PAID_INTO = """
SELECT a.bank_account_id FROM pgledger_transfers AS t
LEFT JOIN trust_owner_contributions AS c ON c.transfer_id = t.id
JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id
WHERE a.pmc_id = %s AND coalesce(t.metadata ->> 'key', c.request_key) = %s
"""


def bank_of(conn, account):
    """The trust bank account a Stripe account was connected for: one, ever."""
    found = conn.execute(
        "SELECT DISTINCT bank_account_id FROM trust_connected_accounts WHERE account_id = %s",
        (account,),
    ).fetchall()
    assert len(found) == 1, found
    return found[0][0]


@dataclass
class Llc:
    bank: uuid.UUID
    owner_account: str
    lease: uuid.UUID
    tenant: uuid.UUID


@dataclass
class Started:
    id: uuid.UUID
    bank: uuid.UUID
    # The Stripe account it started on (through Connect), or None through the company's keys.
    account: str | None
    owner: bool
    paid: bool = False


class Keys:
    """The company's own Stripe keys, as the resolver finds them: a partner named "stripe" that
    the machine never calls (it records what the API would), or none."""

    name = "stripe"


class Resolver(connect.ConnectResolver):
    """The server's resolver with the fake platform, and the company's keys when it has them."""

    def __init__(self) -> None:
        super().__init__(None, connect.FakePlatform(), {})
        self.keys = False

    def keys_partner(self, conn, pmc_id):
        return Keys() if self.keys else None


class StripeAccountsMachine(RuleBasedStateMachine):
    def __init__(self, conn):
        super().__init__()
        self.conn = conn
        pmc = make_pmc(conn, owners=1)
        self.pmc = pmc
        self.admin = staff_named(conn, pmc.pmc_id, "Admin 1", roles=("admin",))
        self.resolver = Resolver()
        self.llcs = [self.llc(pmc.operating_bank_id, pmc.owners[0].property_id, None)]
        for n in (2, 3):
            bank = conn.execute(
                "INSERT INTO trust_bank_accounts (pmc_id, kind, display_name)"
                " VALUES (%s, 'operating', %s) RETURNING id",
                (pmc.pmc_id, f"Synthetic LLC {n} trust account"),
            ).fetchone()[0]
            open_account(conn, pmc.pmc_id, bank, "bank_cash")
            prop = conn.execute(
                "INSERT INTO trust_properties (pmc_id, display_name) VALUES (%s, %s) RETURNING id",
                (pmc.pmc_id, f"Property LLC {n}"),
            ).fetchone()[0]
            self.llcs.append(self.llc(bank, prop, n))
        self.started: list[Started] = []

    def llc(self, bank, prop, n):
        pmc = self.pmc
        if n is None:
            account = pmc.owners[0].account
            tenant = self.conn.execute(
                "SELECT tenant_id FROM trust_ledger_accounts WHERE ledger_account_id = %s",
                (pmc.prepaid_rent,),
            ).fetchone()[0]
        else:
            account = open_account(
                self.conn, pmc.pmc_id, bank, "owner_property", pmc.owners[0].owner_id, prop
            )
            tenant = add_tenant(self.conn, pmc.pmc_id, prop, f"Tenant LLC {n}")
            open_account(self.conn, pmc.pmc_id, bank, "prepaid_rent", tenant_id=tenant)
        unit = add_unit(self.conn, pmc.pmc_id, prop)
        lease = open_lease(
            self.conn, pmc.pmc_id, unit, TODAY - timedelta(days=30), None, "1000.00", [tenant]
        )
        # Enough owed that every payment pays the owner, none of it held as prepaid rent.
        charge(self.conn, pmc.pmc_id, lease, TODAY - timedelta(days=30), Decimal("1000000.00"))
        return Llc(bank, account, lease, tenant)

    # --- what staff and Stripe do -------------------------------------------------------------

    @rule(which=WHICH, charges=st.booleans())
    def connect_an_account(self, which, charges):
        bank = self.llcs[which].bank
        account = f"fake_acct_{uuid.uuid4().hex[:16]}"
        with acting_as(self.conn, self.admin):
            self.conn.execute(
                "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode,"
                " bank_account_id) VALUES (%s, %s, 'fake_connect', false, %s)",
                (self.pmc.pmc_id, account, bank),
            )
        self.conn.execute(
            "INSERT INTO trust_connected_account_states (pmc_id, account_id, charges_enabled,"
            " payouts_enabled, details_submitted, reported_at)"
            " VALUES (%s, %s, %s, %s, true, now())",
            (self.pmc.pmc_id, account, charges, charges),
        )

    @rule(which=WHICH, last4=LAST_FOURS)
    def connect_one_paying_out_to_its_trust_account(self, which, last4):
        """An admin connects an account, Stripe says it takes charges and pays out to the trust
        account, whose own last four is on file: the way most bank accounts end up."""
        self.connect_an_account(which, True)
        self.record_the_trust_accounts_last_four(which, last4)
        self.say_where_it_pays_out(which, last4, False)

    @rule(which=WHICH)
    def disconnect(self, which):
        bank = self.llcs[which].bank
        found = connect.connection_of(self.conn, self.pmc.pmc_id, bank)
        if found is None:
            return
        with acting_as(self.conn, self.admin):
            self.conn.execute(
                "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode,"
                " bank_account_id) VALUES (%s, NULL, 'fake_connect', false, %s)",
                (self.pmc.pmc_id, bank),
            )

    @rule(which=WHICH, last4=LAST_FOURS)
    def record_the_trust_accounts_last_four(self, which, last4):
        with acting_as(self.conn, self.admin):
            self.conn.execute(
                "INSERT INTO trust_bank_last_fours (pmc_id, bank_account_id, last4)"
                " VALUES (%s, %s, %s)",
                (self.pmc.pmc_id, self.llcs[which].bank, last4),
            )

    @rule(which=WHICH, last4=st.one_of(st.none(), LAST_FOURS), typed=st.booleans())
    def say_where_it_pays_out(self, which, last4, typed):
        found = connect.connection_of(self.conn, self.pmc.pmc_id, self.llcs[which].bank)
        if found is None:
            return
        if typed and last4 is not None:
            with acting_as(self.conn, self.admin):
                self.conn.execute(
                    "INSERT INTO trust_connected_payout_banks (pmc_id, account_id, source, last4,"
                    " reported_at) VALUES (%s, %s, 'typed', %s, now())",
                    (self.pmc.pmc_id, found.account, last4),
                )
        else:
            connect_api.record_payout(
                self.conn, self.pmc.pmc_id, found.account, last4, datetime.now(UTC)
            )

    @rule(has=st.booleans(), which=st.one_of(st.none(), WHICH))
    def the_companys_own_keys(self, has, which):
        self.resolver.keys = has
        if which is not None:
            with acting_as(self.conn, self.admin):
                self.conn.execute(
                    "INSERT INTO trust_payment_key_banks (pmc_id, bank_account_id) VALUES (%s, %s)",
                    (self.pmc.pmc_id, self.llcs[which].bank),
                )

    @rule(owner=st.booleans(), amount=st.integers(1, 100_000))
    def every_llc_starts_a_payment(self, owner, amount):
        """A payment of each LLC's at once: the same moment through each bank account's own."""
        for which in range(len(self.llcs)):
            self.start_a_payment(which, owner, amount)

    @rule(which=WHICH, owner=st.booleans(), amount=st.integers(1, 100_000))
    def start_a_payment(self, which, owner, amount):
        """What Pay online, Connect's checkout and Add money do: the partner of the trust bank
        account the money goes to, or none."""
        llc = self.llcs[which]
        conn, pmc_id = self.conn, self.pmc.pmc_id
        bank = llc.bank if owner else op.lease_bank(conn, pmc_id, llc.lease, TODAY)
        assert bank == llc.bank
        partner = self.resolver.for_bank(conn, pmc_id, bank)
        found = connect.connection_of(conn, pmc_id, bank)
        if partner is None:
            event("refused: no Stripe account, or it pays out elsewhere")
            return
        payment = uuid.uuid4()
        value = Decimal(amount) / 100
        through_connect = connect.is_connected(partner)
        name = partner.name
        with conn.transaction():
            if owner:
                conn.execute(
                    "INSERT INTO trust_owner_online_payments (id, pmc_id, ledger_account_id,"
                    " amount, method, partner, partner_ref, platform_fee)"
                    " VALUES (%s, %s, %s, %s, 'ach', %s, %s, %s)",
                    (
                        payment,
                        pmc_id,
                        llc.owner_account,
                        value,
                        name,
                        f"{name}_{payment.hex}",
                        Decimal("0.50") if through_connect else 0,
                    ),
                )
                if through_connect:
                    connect_api.started_on_account(conn, pmc_id, owner_payment=payment)
            else:
                conn.execute(
                    "INSERT INTO trust_online_payments (id, pmc_id, lease_id, tenant_id, amount,"
                    " tenant_fee, fee_payer, method, partner, partner_ref, platform_fee)"
                    " VALUES (%s, %s, %s, %s, %s, 0, 'company', 'ach', %s, %s, %s)",
                    (
                        payment,
                        pmc_id,
                        llc.lease,
                        llc.tenant,
                        value,
                        name,
                        f"{name}_{payment.hex}",
                        Decimal("0.50") if through_connect else 0,
                    ),
                )
                if through_connect:
                    connect_api.started_on_account(conn, pmc_id, payment=payment)
        if through_connect:
            # The account it went through is the one connected for its bank account now, and
            # Stripe pays out to that bank account.
            assert found is not None and found.payout_ok and partner.account == found.account
            event("through its trust account's Stripe account")
        else:
            assert payments.keys_bank(conn, pmc_id) == bank
            event("through the company's keys")
        self.started.append(
            Started(payment, bank, partner.account if through_connect else None, owner)
        )

    @precondition(lambda self: any(s.account for s in self.started))
    @rule(which=st.integers(min_value=0))
    def stripe_reports_one_paid(self, which):
        """The platform's webhook: the report's account names the company and the partner bound
        to it records only what was started on it."""
        through = [s for s in self.started if s.account]
        paid = through[which % len(through)]
        account = paid.account
        assert connect_api.company_of_account(self.conn, account) == self.pmc.pmc_id
        assert bank_of(self.conn, account) == paid.bank
        partner = connect.FakeConnected(account, self.conn)
        items = [
            payments.Event(
                paid.id, "paid", f"evt_{uuid.uuid4().hex}", datetime.now(UTC), Decimal(0)
            )
        ]
        with self.conn.transaction():
            connect_api.record_items(self.conn, partner, self.pmc.pmc_id, items)
        paid.paid = True
        # A report naming another bank account's Stripe account never books it.
        for other in {s.account for s in through if s.account != account}:
            with self.conn.transaction():
                assert not connect_api.started_on(self.conn, self.pmc.pmc_id, other, paid.id)

    # --- invariants ---------------------------------------------------------------------------

    @invariant()
    def a_payment_starts_only_on_its_trust_accounts_stripe_account(self):
        for s in self.started:
            row = self.conn.execute(
                "SELECT account_id, bank_account_id FROM trust_connected_payments"
                " WHERE %s IN (online_payment_id, owner_payment_id)",
                (s.id,),
            ).fetchone()
            if s.account is None:
                assert row is None
            else:
                assert row == (s.account, s.bank)
                assert bank_of(self.conn, s.account) == s.bank

    @invariant()
    def a_payment_books_into_its_own_trust_account_and_refunds_through_its_own_account(self):
        for s in self.started:
            if s.paid:
                into = {
                    row[0]
                    for row in self.conn.execute(
                        PAID_INTO,
                        (
                            self.pmc.pmc_id,
                            f"owner-payment/{s.id}" if s.owner else op.payment_key(s.id),
                        ),
                    ).fetchall()
                }
                assert into == {s.bank}
            if s.account is not None:
                payment = refunds.payment_of(self.conn, s.id)
                assert payment is not None
                partners = refunds.partners_for(self.resolver, self.conn, payment)
                assert [p.account for p in partners] == [s.account]

    @invariant()
    def every_trust_bank_account_ties_out(self):
        assert all(total == 0 for total in bank_sums(self.conn, self.pmc.pmc_id).values())


def test_no_payment_is_started_booked_or_refunded_through_another_banks_stripe_account(
    database_url,
):
    with psycopg.connect(database_url, autocommit=True) as conn:
        run_state_machine_as_test(lambda: StripeAccountsMachine(conn))
