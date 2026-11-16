"""Property-based test of the company giving back an unearned fee it keeps (migration
20261116000220, GitHub issue #1; docs/edge-cases.md M-153).

Hypothesis charges a lease a month's rent and a monthly fee the company keeps, pays random parts
of each (maybe the company takes its fees out of trust), and ends the lease on a random day of
that month. For every example:
  - the company keeps of the fee what it took of it, but never more than the fee comes to for the
    days the lease was in effect: the rest goes back to the tenant's prepaid rent, from its fee
    account, when the account holds it, and waits (owed back, given none) when it doesn't;
  - once given back, the owner's rent is whole: what is open of it is its days' rent less what
    paid it, never less for the company's fee; while it waits, the company's credit comes off
    the rent as before, and the company's own deposit then gives it back;
  - what the lease owes is what is open of its charges, and the tenant ledger ends at it;
  - no account but cash is below zero, and every trust bank account ties out.

Run more examples locally with HYPOTHESIS_PROFILE=nightly.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
from helpers import (
    acting_as,
    add_staff,
    add_tenant,
    add_unit,
    bank_sums,
    give_roles,
    make_pmc,
    open_lease,
    post,
    withdraw_pmc_fees,
)
from hypothesis import event, given
from hypothesis import strategies as st

from pms.api import rent

DAY = timedelta(days=1)
ZERO = Decimal("0.00")
CENTS = st.integers(min_value=1, max_value=200_000).map(lambda c: Decimal(c) / 100)


def on_this_day() -> None:
    """Today (UTC), worked out again before each test (tests/conftest.py)."""
    global TODAY
    TODAY = datetime.now(UTC).date()


on_this_day()


def cents(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"))


def one(conn, query, params=()):
    return conn.execute(query, params).fetchone()[0]


@given(
    last_day=st.integers(min_value=0, max_value=27),  # days after the first of the month
    monthly_rent=CENTS,
    fee=CENTS,
    fee_paid=st.integers(min_value=0, max_value=100),  # percent of the fee paid before the end
    rent_paid=st.integers(min_value=0, max_value=100),  # percent of the rent paid before it
    taken_out=st.booleans(),  # the company took its fees out of trust before the end
)
def check_a_lease_ended_after_its_fee_was_paid(
    conn, last_day, monthly_rent, fee, fee_paid, rent_paid, taken_out
):
    pmc = make_pmc(conn)
    pmc_id = pmc.pmc_id
    prop = pmc.owners[0].property_id
    tenant = add_tenant(conn, pmc_id, prop, "Tenant P")
    unit = add_unit(conn, pmc_id, prop, "Unit P")
    first = (TODAY.replace(day=1) - DAY).replace(day=1)  # last month's first: charged, then ended
    lease = open_lease(conn, pmc_id, unit, first, None, monthly_rent, [tenant])
    kind = one(
        conn,
        "INSERT INTO trust_charge_types (pmc_id, name) VALUES (%s, 'Benefits') RETURNING id",
        (pmc_id,),
    )
    conn.execute(
        "INSERT INTO trust_charge_type_payees (pmc_id, charge_type_id, payee)"
        " VALUES (%s, %s, 'company')",
        (pmc_id, kind),
    )
    conn.execute(
        "INSERT INTO trust_recurring_charges (pmc_id, lease_id, kind, amount, memo, starts_on,"
        " charge_type_id) VALUES (%s, %s, 'fee', %s, 'Benefits', %s, %s)",
        (pmc_id, lease, fee, first, kind),
    )
    conn.execute("SELECT trust_charge_rent_due(%s, %s)", (pmc_id, first))
    conn.execute("SELECT trust_charge_recurring_due(%s, %s)", (pmc_id, first))
    rent_charge, fee_charge = (
        one(conn, "SELECT id FROM trust_charges WHERE lease_id = %s AND kind = %s", (lease, k))
        for k in ("rent", "fee")
    )
    paid_fee = cents(fee * fee_paid / 100)
    paid_rent = cents(monthly_rent * rent_paid / 100)
    chosen = [(c, a) for c, a in ((fee_charge, paid_fee), (rent_charge, paid_rent)) if a > 0]
    if chosen:
        with conn.transaction():
            rent.record_payment(
                conn, pmc_id, lease, uuid.uuid4(), paid_fee + paid_rent, first, chosen=chosen
            )
    if taken_out and paid_fee > 0:
        payer = add_staff(conn, pmc_id, "Payer P")
        give_roles(conn, pmc_id, payer, ["disburse"])
        with acting_as(conn, payer):
            withdraw_pmc_fees(conn, pmc_id, pmc.operating_bank_id, "fees", None, datetime.now(UTC))

    conn.execute("SELECT trust_end_lease(%s, %s, %s)", (pmc_id, lease, first + last_day * DAY))

    # What each charge comes to for the days the lease was in effect: it and its credit.
    def net(charge):
        return one(
            conn,
            "SELECT c.amount - coalesce((SELECT sum(a.amount) FROM trust_lease_end_adjustments"
            " AS x JOIN trust_charges AS a ON a.id = x.adjustment_charge_id"
            " WHERE x.charge_id = c.id AND a.kind = 'credit'), 0)"
            " FROM trust_charges AS c WHERE c.id = %s",
            (charge,),
        )

    fee_net, rent_net = net(fee_charge), net(rent_charge)
    unearned = max(paid_fee - fee_net, ZERO)
    given_back = one(
        conn,
        "SELECT coalesce(sum(amount), 0) FROM trust_company_fee_givebacks WHERE lease_id = %s",
        (lease,),
    )
    owed_back = one(
        conn,
        "SELECT coalesce(sum(amount), 0) FROM trust_company_fees_owed_back(%s, %s)",
        (pmc_id, lease),
    )
    held = rent.balances(conn, [pmc.pmc_income])[pmc.pmc_income]
    prepaid = one(
        conn,
        "SELECT coalesce(sum(b.balance), 0) FROM trust_ledger_accounts AS a"
        " JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id"
        " WHERE a.tenant_id = %s AND a.kind = 'prepaid_rent'",
        (tenant,),
    )

    def open_of():
        return dict(
            conn.execute(
                "SELECT charge_id, open FROM trust_open_charges(%s, %s, 'infinity')",
                (pmc_id, lease),
            ).fetchall()
        )

    rent_whole = max(rent_net - paid_rent, ZERO)
    if taken_out and unearned > 0:
        event("waits: the company's fees were taken out")
        assert (given_back, owed_back, held, prepaid) == (ZERO, unearned, ZERO, ZERO)
        # Meanwhile the credit comes off the rent, as it did; the company's deposit gives it back.
        assert open_of()[rent_charge] == max(rent_whole - unearned, ZERO)
        post(conn, pmc_id, "company deposit", [(pmc.operating_cash, pmc.pmc_income, unearned)])
        assert (
            one(conn, "SELECT trust_give_back_company_fees(%s, %s, now())", (pmc_id, lease))
            == unearned
        )
        given_back = unearned
    else:
        event("given back" if unearned > 0 else "nothing to give back")
        assert given_back == unearned == prepaid
        assert owed_back == ZERO
        # The company keeps what it took of the fee, at most the fee's days.
        assert held == (ZERO if taken_out else paid_fee - unearned)
        assert held <= fee_net or taken_out

    # The owner's rent is whole: the company's fee takes nothing off it.
    opened = open_of()
    assert opened[rent_charge] == rent_whole
    # What the rent's own credit can't take off rent paid already comes off the fee (rent first).
    spare = max(paid_rent - rent_net, ZERO)
    assert opened[fee_charge] == max(max(fee_net - paid_fee, ZERO) - spare, ZERO)
    owed = sum(opened.values(), ZERO)
    assert one(conn, "SELECT trust_lease_owed(%s)", (lease,)) == owed
    assert max(rent.owed(conn, lease), ZERO) == owed
    ledger = conn.execute(
        "SELECT charged, paid FROM trust_report_tenant_ledger(%s, %s, %s) WHERE item = 'balance'",
        (pmc_id, lease, TODAY),
    ).fetchone()
    assert max(ledger[0] - ledger[1], ZERO) == owed
    below = one(
        conn,
        "SELECT count(*) FROM trust_ledger_accounts AS t"
        " JOIN pgledger_accounts AS a ON a.id = t.ledger_account_id"
        " WHERE t.pmc_id = %s AND t.kind <> 'bank_cash' AND a.balance < 0",
        (pmc_id,),
    )
    assert below == 0
    assert set(bank_sums(conn, pmc_id).values()) == {Decimal(0)}


def test_the_company_gives_back_what_it_kept_of_a_fee_past_the_end_and_the_rent_stays_whole(
    database_url,
):
    with psycopg.connect(database_url, autocommit=True) as conn:
        check_a_lease_ended_after_its_fee_was_paid(conn)
