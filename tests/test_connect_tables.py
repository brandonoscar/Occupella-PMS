"""The database's own rules for Stripe Connect (migrations 20261114000100 and 20261116000600,
docs/adr/0014-stripe-connect.md): a Stripe account is one company's and one operating trust bank
account's; what Stripe says of an account, and a payment started on one, are only of an account
the company connected, only a payment through Connect is started on one, and only on the account
connected now for the trust bank account the payment's money goes to, while Stripe pays out to
that bank account (docs/edge-cases.md P-034, P-169). The app keeps to these on its own; the
triggers hold whatever writes. Every account id and bank number is synthetic."""

import psycopg
import pytest
from helpers import (
    acting_as,
    add_tenant,
    add_unit,
    admin_of,
    connect_bank,
    make_pmc,
    open_account,
    open_lease,
    staff_named,
)

# The PMC's tenant, by their prepaid rent account.
TENANT = "SELECT tenant_id FROM trust_ledger_accounts WHERE ledger_account_id = %s"


def connected(conn, pmc, account, bank=None):
    with acting_as(conn, admin_of(conn, pmc.pmc_id)):
        conn.execute(
            "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode,"
            " bank_account_id) VALUES (%s, %s, 'fake_connect', false, %s)",
            (pmc.pmc_id, account, bank or pmc.operating_bank_id),
        )


def a_lease(conn, pmc, property_id=None):
    unit = add_unit(conn, pmc.pmc_id, property_id or pmc.owners[0].property_id)
    tenant = (
        add_tenant(conn, pmc.pmc_id, property_id, "Tenant LLC two")
        if property_id
        else conn.execute(TENANT, (pmc.prepaid_rent,)).fetchone()[0]
    )
    return open_lease(conn, pmc.pmc_id, unit, "2026-01-01", None, "1200.00", [tenant]), tenant


def an_autopay(conn, pmc, partner, property_id=None):
    lease, tenant = a_lease(conn, pmc, property_id)
    return conn.execute(
        "INSERT INTO trust_autopay (pmc_id, lease_id, tenant_id, rule, amount, partner, method)"
        " VALUES (%s, %s, %s, 'fixed', '100.00', %s, 'ach') RETURNING id",
        (pmc.pmc_id, lease, tenant, partner),
    ).fetchone()[0]


def second_bank(conn, pmc):
    """Another operating trust bank account of the PMC (another property LLC's), with a property
    whose owner's money sits in it."""
    bank = conn.execute(
        "INSERT INTO trust_bank_accounts (pmc_id, kind, display_name)"
        " VALUES (%s, 'operating', 'Synthetic LLC two trust account') RETURNING id",
        (pmc.pmc_id,),
    ).fetchone()[0]
    open_account(conn, pmc.pmc_id, bank, "bank_cash")
    prop = conn.execute(
        "INSERT INTO trust_properties (pmc_id, display_name) VALUES (%s, 'Property LLC two')"
        " RETURNING id",
        (pmc.pmc_id,),
    ).fetchone()[0]
    open_account(conn, pmc.pmc_id, bank, "owner_property", pmc.owners[0].owner_id, prop)
    return bank, prop


STARTED = (
    "INSERT INTO trust_connected_payments (pmc_id, account_id, autopay_id, bank_account_id)"
    " VALUES (%s, %s, %s, %s)"
)


def test_a_stripe_account_one_company_connected_is_never_another_companys(conn):
    one, two = make_pmc(conn), make_pmc(conn)
    connected(conn, one, "fake_acct_SyntheticShared01")
    with pytest.raises(psycopg.errors.CheckViolation, match="another company's"):
        connected(conn, two, "fake_acct_SyntheticShared01")
    # The company that connected it may connect it again (after disconnecting, say).
    connected(conn, one, "fake_acct_SyntheticShared01")
    rows = conn.execute(
        "SELECT pmc_id FROM trust_connected_accounts WHERE account_id = %s",
        ("fake_acct_SyntheticShared01",),
    ).fetchall()
    assert rows == [(one.pmc_id,), (one.pmc_id,)]


def test_a_stripe_account_is_connected_for_one_operating_trust_bank_account_ever(conn):
    pmc, other = make_pmc(conn), make_pmc(conn)
    two, _ = second_bank(conn, pmc)
    connected(conn, pmc, "fake_acct_SyntheticBankOne1")
    # Never for another of the company's bank accounts: it pays out to one.
    with pytest.raises(psycopg.errors.CheckViolation, match="another trust bank account's"):
        connected(conn, pmc, "fake_acct_SyntheticBankOne1", two)
    # Never for a security deposit account, nor without one; another company's bank account
    # isn't one of this company's at all.
    with pytest.raises(psycopg.errors.CheckViolation, match="operating trust bank accounts"):
        connected(conn, pmc, "fake_acct_SyntheticDeposit1", pmc.deposit_bank_id)
    with (
        acting_as(conn, admin_of(conn, pmc.pmc_id)),
        pytest.raises(psycopg.errors.CheckViolation, match="operating trust bank accounts"),
    ):
        conn.execute(
            "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode)"
            " VALUES (%s, 'fake_acct_SyntheticNoBank01', 'fake_connect', false)",
            (pmc.pmc_id,),
        )
    with pytest.raises(psycopg.errors.CheckViolation, match="operating trust bank accounts"):
        connected(conn, pmc, "fake_acct_SyntheticOthers01", other.operating_bank_id)
    # A disconnect names its bank account too, and only an admin makes one.
    clerk = staff_named(conn, pmc.pmc_id, "Clerk")
    with acting_as(conn, clerk), pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(
            "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode,"
            " bank_account_id) VALUES (%s, NULL, 'fake_connect', false, %s)",
            (pmc.pmc_id, pmc.operating_bank_id),
        )
    connected(conn, pmc, None)
    connected(conn, pmc, "fake_acct_SyntheticBankTwo1", two)
    latest = conn.execute(
        "SELECT DISTINCT ON (bank_account_id) bank_account_id, account_id"
        " FROM trust_connected_accounts WHERE pmc_id = %s"
        " ORDER BY bank_account_id, created_at DESC, id DESC",
        (pmc.pmc_id,),
    ).fetchall()
    assert sorted(latest, key=str) == sorted(
        [(pmc.operating_bank_id, None), (two, "fake_acct_SyntheticBankTwo1")], key=str
    )


def test_what_stripe_says_is_kept_only_of_an_account_the_company_connected(conn):
    one, two = make_pmc(conn), make_pmc(conn)
    connected(conn, one, "fake_acct_SyntheticOne0001")
    state = (
        "INSERT INTO trust_connected_account_states (pmc_id, account_id, charges_enabled,"
        " payouts_enabled, details_submitted, reported_at) VALUES (%s, %s, true, true, true, now())"
    )
    payout = (
        "INSERT INTO trust_connected_payout_banks (pmc_id, account_id, source, last4,"
        " reported_at) VALUES (%s, %s, 'stripe', '4321', now())"
    )
    conn.execute(state, (one.pmc_id, "fake_acct_SyntheticOne0001"))
    conn.execute(payout, (one.pmc_id, "fake_acct_SyntheticOne0001"))
    for pmc, account in (
        (one, "fake_acct_SyntheticNever001"),  # never connected by anyone
        (two, "fake_acct_SyntheticOne0001"),  # another company's
    ):
        for said in (state, payout):
            with pytest.raises(
                psycopg.errors.CheckViolation, match="isn't one this company connected"
            ):
                conn.execute(said, (pmc.pmc_id, account))


def test_a_payout_bank_is_typed_only_by_an_admin_and_stripes_word_holds_over_it(conn):
    pmc = make_pmc(conn)
    account = connect_bank(
        conn, pmc.pmc_id, pmc.operating_bank_id, "fake_acct_SyntheticTyped1", payout=None
    )
    ok = "SELECT trust_connected_payout_ok(%s, %s, %s)"
    said = "SELECT last4, source FROM trust_connected_payout_last4(%s, %s)"
    # Nobody has said where it pays out: not the trust account, so no payment online.
    assert conn.execute(said, (pmc.pmc_id, account)).fetchone() is None
    assert conn.execute(ok, (pmc.pmc_id, account, pmc.operating_bank_id)).fetchone() == (False,)
    typed = (
        "INSERT INTO trust_connected_payout_banks (pmc_id, account_id, source, last4,"
        " reported_at) VALUES (%s, %s, 'typed', %s, now())"
    )
    # Typed by nobody (the command line), or by staff who aren't admins: refused.
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="an admin types"):
        conn.execute(typed, (pmc.pmc_id, account, "4321"))
    with (
        acting_as(conn, staff_named(conn, pmc.pmc_id, "Clerk")),
        pytest.raises(
            psycopg.errors.InsufficientPrivilege,
            match="confirm the bank account Stripe pays out to",
        ),
    ):
        conn.execute(typed, (pmc.pmc_id, account, "4321"))
    # An admin types it from the Stripe dashboard: it matches the trust account's own.
    with acting_as(conn, admin_of(conn, pmc.pmc_id)):
        conn.execute(typed, (pmc.pmc_id, account, "4321"))
    assert conn.execute(said, (pmc.pmc_id, account)).fetchone() == ("4321", "typed")
    assert conn.execute(ok, (pmc.pmc_id, account, pmc.operating_bank_id)).fetchone() == (True,)
    # Once Stripe says it pays out elsewhere, or to no bank at all, Stripe's word holds.
    stripe = (
        "INSERT INTO trust_connected_payout_banks (pmc_id, account_id, source, last4,"
        " reported_at) VALUES (%s, %s, 'stripe', %s, now())"
    )
    conn.execute(stripe, (pmc.pmc_id, account, "9876"))
    assert conn.execute(said, (pmc.pmc_id, account)).fetchone() == ("9876", "stripe")
    assert conn.execute(ok, (pmc.pmc_id, account, pmc.operating_bank_id)).fetchone() == (False,)
    with acting_as(conn, admin_of(conn, pmc.pmc_id)):
        conn.execute(typed, (pmc.pmc_id, account, "4321"))
    assert conn.execute(ok, (pmc.pmc_id, account, pmc.operating_bank_id)).fetchone() == (False,)
    conn.execute(stripe, (pmc.pmc_id, account, None))
    assert conn.execute(said, (pmc.pmc_id, account)).fetchone() == (None, "stripe")
    assert conn.execute(ok, (pmc.pmc_id, account, pmc.operating_bank_id)).fetchone() == (False,)
    # Stripe pays out to the trust account again; and the trust account's own number unknown
    # (another bank account with none on file) never matches.
    conn.execute(stripe, (pmc.pmc_id, account, "4321"))
    assert conn.execute(ok, (pmc.pmc_id, account, pmc.operating_bank_id)).fetchone() == (True,)
    assert conn.execute(ok, (pmc.pmc_id, account, pmc.deposit_bank_id)).fetchone() == (False,)
    # A typed one says what it is: four digits, never none.
    with acting_as(conn, admin_of(conn, pmc.pmc_id)), pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(typed, (pmc.pmc_id, account, None))


def test_a_payment_starts_only_on_its_trust_bank_accounts_account_through_connect(conn):
    pmc = make_pmc(conn)
    account = connect_bank(conn, pmc.pmc_id, pmc.operating_bank_id, "fake_acct_SyntheticOwn00001")
    through_connect = an_autopay(conn, pmc, "fake_connect")
    with pytest.raises(psycopg.errors.CheckViolation, match="isn't one this company connected"):
        conn.execute(
            STARTED,
            (pmc.pmc_id, "fake_acct_SyntheticNever001", through_connect, pmc.operating_bank_id),
        )
    # One through the server's own partner (or the company's keys) is never on a connected account.
    own_keys = an_autopay(conn, pmc, "fake")
    with pytest.raises(psycopg.errors.CheckViolation, match="only a payment through Connect"):
        conn.execute(STARTED, (pmc.pmc_id, account, own_keys, pmc.operating_bank_id))
    conn.execute(STARTED, (pmc.pmc_id, account, through_connect, pmc.operating_bank_id))
    rows = conn.execute(
        "SELECT autopay_id, bank_account_id FROM trust_connected_payments WHERE pmc_id = %s",
        (pmc.pmc_id,),
    ).fetchall()
    assert rows == [(through_connect, pmc.operating_bank_id)]


def test_a_payment_never_starts_on_another_trust_bank_accounts_stripe_account(conn):
    pmc = make_pmc(conn)
    two, prop = second_bank(conn, pmc)
    one_account = connect_bank(
        conn, pmc.pmc_id, pmc.operating_bank_id, "fake_acct_SyntheticLLC0001"
    )
    two_account = connect_bank(conn, pmc.pmc_id, two, "fake_acct_SyntheticLLC0002", last4="5678")
    # The first bank account's lease paid through the second's Stripe account: refused, whether
    # named for the second bank account (its money doesn't go there) or the first (that isn't
    # the account connected for it).
    first = an_autopay(conn, pmc, "fake_connect")
    with pytest.raises(psycopg.errors.CheckViolation, match="goes to another trust bank account"):
        conn.execute(STARTED, (pmc.pmc_id, two_account, first, two))
    with pytest.raises(psycopg.errors.CheckViolation, match="connected for its trust bank"):
        conn.execute(STARTED, (pmc.pmc_id, two_account, first, pmc.operating_bank_id))
    with pytest.raises(psycopg.errors.CheckViolation, match="connected for its trust bank"):
        conn.execute(STARTED, (pmc.pmc_id, one_account, first, None))
    # Each through its own.
    conn.execute(STARTED, (pmc.pmc_id, one_account, first, pmc.operating_bank_id))
    second = an_autopay(conn, pmc, "fake_connect", prop)
    conn.execute(STARTED, (pmc.pmc_id, two_account, second, two))
    # An owner's payment through the Stripe account of the bank account their account sits in.
    owner_payment = conn.execute(
        "INSERT INTO trust_owner_online_payments (pmc_id, ledger_account_id, amount, method,"
        " partner, partner_ref, platform_fee)"
        " VALUES (%s, %s, '500.00', 'ach', 'fake_connect', 'fake_connect_py_SyntheticLLC', '0.50')"
        " RETURNING id",
        (pmc.pmc_id, pmc.owners[0].account),
    ).fetchone()[0]
    owner_started = (
        "INSERT INTO trust_connected_payments (pmc_id, account_id, owner_payment_id,"
        " bank_account_id) VALUES (%s, %s, %s, %s)"
    )
    with pytest.raises(psycopg.errors.CheckViolation, match="goes to another trust bank account"):
        conn.execute(owner_started, (pmc.pmc_id, two_account, owner_payment, two))
    conn.execute(owner_started, (pmc.pmc_id, one_account, owner_payment, pmc.operating_bank_id))
    # A bank account whose account was replaced takes no payment on the old one.
    with acting_as(conn, admin_of(conn, pmc.pmc_id)):
        conn.execute(
            "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode,"
            " bank_account_id) VALUES (%s, NULL, 'fake_connect', false, %s)",
            (pmc.pmc_id, two),
        )
    later = an_autopay(conn, pmc, "fake_connect", prop)
    with pytest.raises(psycopg.errors.CheckViolation, match="connected for its trust bank"):
        conn.execute(STARTED, (pmc.pmc_id, two_account, later, two))


def test_a_payment_never_starts_while_stripe_pays_out_to_another_bank(conn):
    pmc = make_pmc(conn)
    for n, (last4, payout) in enumerate(((None, "same"), ("4321", "9999"), ("4321", None))):
        account = connect_bank(
            conn,
            pmc.pmc_id,
            pmc.operating_bank_id,
            f"fake_acct_SyntheticPayout{n:02d}",
            last4=last4,
            payout=payout,
        )
        autopay = an_autopay(conn, pmc, "fake_connect")
        with pytest.raises(psycopg.errors.CheckViolation, match="doesn't pay out to its trust"):
            conn.execute(STARTED, (pmc.pmc_id, account, autopay, pmc.operating_bank_id))
    # Stripe says it pays out to the trust account at last: it starts.
    conn.execute(
        "INSERT INTO trust_connected_payout_banks (pmc_id, account_id, source, last4,"
        " reported_at) VALUES (%s, %s, 'stripe', '4321', now())",
        (pmc.pmc_id, account),
    )
    conn.execute(STARTED, (pmc.pmc_id, account, autopay, pmc.operating_bank_id))


def test_where_a_companys_keys_pay_out_is_an_admins_choice_of_an_operating_account(conn):
    pmc = make_pmc(conn)
    chosen = (
        "INSERT INTO trust_payment_key_banks (pmc_id, bank_account_id, recorded_by)"
        " VALUES (%s, %s, %s)"
    )
    clerk = staff_named(conn, pmc.pmc_id, "Clerk")
    with (
        acting_as(conn, clerk),
        pytest.raises(
            psycopg.errors.InsufficientPrivilege, match="choose where the Stripe keys pay out"
        ),
    ):
        conn.execute(chosen, (pmc.pmc_id, pmc.operating_bank_id, clerk))
    admin = admin_of(conn, pmc.pmc_id)
    with acting_as(conn, admin):
        with pytest.raises(psycopg.errors.CheckViolation, match="operating trust bank account"):
            conn.execute(chosen, (pmc.pmc_id, pmc.deposit_bank_id, admin))
        conn.execute(chosen, (pmc.pmc_id, pmc.operating_bank_id, admin))
    # The trust account's own last four: four digits, nothing more.
    with acting_as(conn, admin), pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO trust_bank_last_fours (pmc_id, bank_account_id, last4)"
            " VALUES (%s, %s, '123456789')",
            (pmc.pmc_id, pmc.operating_bank_id),
        )


def test_a_dispute_opens_only_on_a_payment_that_came_back_and_closes_only_once_open(conn):
    # Whatever reads Stripe's reports, the table refuses a dispute on a payment the bank never
    # took back, and a close (won or lost) of a dispute that never opened.
    pmc = make_pmc(conn)
    payment = conn.execute(
        "INSERT INTO trust_owner_online_payments (pmc_id, ledger_account_id, amount, method,"
        " partner, partner_ref, platform_fee)"
        " VALUES (%s, %s, '500.00', 'ach', 'fake_connect', 'fake_connect_py_Synthetic01', '0.50')"
        " RETURNING id",
        (pmc.pmc_id, pmc.owners[0].account),
    ).fetchone()[0]
    dispute = (
        "INSERT INTO trust_connect_disputes (pmc_id, owner_payment_id, dispute_id, kind, fee,"
        " partner_event, happened_at) VALUES (%s, %s, 'du_Synthetic01', %s, %s, %s, now())"
    )
    with pytest.raises(psycopg.errors.CheckViolation, match="didn't come back, so no dispute"):
        conn.execute(dispute, (pmc.pmc_id, payment, "opened", "15.00", "evt_Synthetic01"))
    with pytest.raises(psycopg.errors.CheckViolation, match="isn't open, so it can't close"):
        conn.execute(dispute, (pmc.pmc_id, payment, "won", "15.00", "evt_Synthetic02"))
    with pytest.raises(psycopg.errors.CheckViolation, match="isn't open, so it can't close"):
        conn.execute(dispute, (pmc.pmc_id, payment, "lost", None, "evt_Synthetic03"))
    assert conn.execute(
        "SELECT count(*) FROM trust_connect_disputes WHERE owner_payment_id = %s", (payment,)
    ).fetchone() == (0,)
