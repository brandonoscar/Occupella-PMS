"""Refunds of payments online in the database (migration 20261116000100; the founder, 2026-11-15):
a refund is of a payment the partner said the bank paid, never more, with its other refunds not
failed and what came back of it, than was paid; asking for one takes disburse and a signer of the
trust bank account, as any payout does; and the company covers what a refund or a part return
leaves an owner short (trust_cover_take_back), exactly that, checked at commit.

How the money comes back (rent.take_back): the payment's prepaid rent first, as far as the tenant's
prepaid account still holds it, then what it paid of the lease's charges, the most recent first,
then its prepaid rent used since, its matches reversed back into the prepaid account first."""

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest
from fastapi import HTTPException
from helpers import (
    acting_as,
    add_staff,
    add_tenant,
    add_unit,
    admin_of,
    balance,
    bank_sums,
    charge,
    draw_owner,
    give_roles,
    make_pmc,
    open_lease,
    sign_for,
)

from pms import connect, payments
from pms.api import refunds, rent

DAY = timedelta(days=1)
TODAY = datetime.now(UTC).date()


class Books:
    """A lease at Owner 1's property charged $1,000.00 of rent ten days ago and a $100.00 fee five
    days ago, and a payment online of `amount` the partner said the bank paid, in the books."""

    def __init__(self, conn, amount="1500.00", paid=True):
        self.conn = conn
        self.pmc = make_pmc(conn)
        pmc_id = self.pmc.pmc_id
        prop = self.pmc.owners[0].property_id
        self.tenant = add_tenant(conn, pmc_id, prop, "Tenant A")
        unit = add_unit(conn, pmc_id, prop, "Unit A")
        self.lease = open_lease(
            conn, pmc_id, unit, TODAY - 40 * DAY, None, "1000.00", [self.tenant]
        )
        self.rent = charge(conn, pmc_id, self.lease, TODAY - 10 * DAY, "1000.00")
        self.fee = charge(conn, pmc_id, self.lease, TODAY - 5 * DAY, "100.00", kind="fee")
        self.owner = self.pmc.owners[0].account
        self.staff = add_staff(conn, pmc_id, "Manager A")
        give_roles(conn, pmc_id, self.staff, ["disburse"])
        self.payment = self.online(amount, paid)

    def online(self, amount, paid=True):
        payment = uuid.uuid4()
        self.conn.execute(
            "INSERT INTO trust_online_payments (id, pmc_id, lease_id, tenant_id, amount,"
            " tenant_fee, fee_payer, method, partner, partner_ref)"
            " VALUES (%s, %s, %s, %s, %s, 0, 'company', 'ach', 'fake', %s)",
            (payment, self.pmc.pmc_id, self.lease, self.tenant, Decimal(amount), f"fake_{payment}"),
        )
        if paid:
            self.conn.execute(
                "INSERT INTO trust_online_payment_events (pmc_id, payment_id, kind,"
                " partner_event, partner_fee, happened_at) VALUES (%s, %s, 'paid', %s, 0, now())",
                (self.pmc.pmc_id, payment, f"evt_{payment}"),
            )
            with self.conn.transaction():
                rent.record_payment(
                    self.conn,
                    self.pmc.pmc_id,
                    self.lease,
                    payment,
                    Decimal(amount),
                    TODAY - DAY,
                    method="online",
                )
        return payment

    @property
    def key(self):
        return f"payment/{self.payment}"

    def first(self):
        return self.conn.execute(
            "SELECT id FROM pgledger_transfers WHERE metadata ->> 'key' = %s"
            " ORDER BY created_at, id LIMIT 1",
            (self.key,),
        ).fetchone()[0]

    def ask(self, conn, amount, payment=None, staff=None, ref=None):
        """A refund's row, as staff's request writes it, naming `staff`."""
        with acting_as(conn, staff):
            return conn.execute(
                "INSERT INTO trust_refunds (pmc_id, online_payment_id, amount, partner_refund,"
                " request_id) VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (
                    self.pmc.pmc_id,
                    payment or self.payment,
                    Decimal(amount),
                    ref or f"re_{uuid.uuid4().hex}",
                    uuid.uuid4() if staff else None,
                ),
            ).fetchone()[0]

    def outcome(self, refund, outcome):
        self.conn.execute(
            "INSERT INTO trust_refund_outcomes (pmc_id, refund_id, outcome, partner_event,"
            " happened_at) VALUES (%s, %s, %s, %s, now())",
            (self.pmc.pmc_id, refund, outcome, f"evt_{refund}"),
        )

    def take_back(self, conn, amount, key=None, cover=None, chosen=None):
        with acting_as(conn, self.staff), conn.transaction():
            return rent.take_back(
                conn,
                self.pmc.pmc_id,
                self.key,
                Decimal(amount),
                TODAY,
                key or f"refund/{uuid.uuid4()}",
                "payment refunded",
                "Refund of a payment online",
                chosen,
                cover,
            )


@pytest.fixture
def books(conn):
    return Books(conn)


def owed(conn, lease):
    return conn.execute("SELECT trust_lease_owed(%s)", (lease,)).fetchone()[0]


# --- a refund's row --------------------------------------------------------------------------


def test_a_refund_is_of_a_paid_payment_never_more_than_was_paid(conn, app_conn, books):
    unpaid = books.online("50.00", paid=False)
    with pytest.raises(psycopg.errors.CheckViolation, match="is not paid"):
        books.ask(app_conn, "10.00", payment=unpaid, staff=books.staff)
    with pytest.raises(psycopg.errors.CheckViolation, match=r"only \$1,500.00 .* is left"):
        books.ask(app_conn, "1500.01", staff=books.staff)
    first = books.ask(app_conn, "700.00", staff=books.staff)
    with pytest.raises(psycopg.errors.CheckViolation, match=r"only \$800.00"):
        books.ask(app_conn, "800.01", staff=books.staff)
    # A refund the partner said failed gives nothing back: all of it can be refunded again.
    books.outcome(first, "failed")
    books.ask(app_conn, "1500.00", staff=books.staff)


def test_what_came_back_of_a_payment_is_not_refunded(conn, app_conn, books):
    conn.execute(
        "INSERT INTO trust_online_payment_events (pmc_id, payment_id, kind, partner_event,"
        " happened_at, returned_amount) VALUES (%s, %s, 'returned', 'evt_part', now(), 200)",
        (books.pmc.pmc_id, books.payment),
    )
    with pytest.raises(psycopg.errors.CheckViolation, match=r"only \$1,300.00"):
        books.ask(app_conn, "1300.01")
    books.ask(app_conn, "1300.00")


def test_a_part_returned_is_a_return_alone(conn, books):
    unpaid = books.online("5.00", paid=False)
    with pytest.raises(psycopg.errors.CheckViolation, match="online_payment_events_part"):
        conn.execute(
            "INSERT INTO trust_online_payment_events (pmc_id, payment_id, kind, partner_event,"
            " happened_at, returned_amount) VALUES (%s, %s, 'failed', 'evt_f', now(), 5)",
            (books.pmc.pmc_id, unpaid),
        )


def test_an_owners_payment_is_refunded_up_to_what_they_paid(conn, app_conn, books):
    payment = uuid.uuid4()
    conn.execute(
        "INSERT INTO trust_owner_online_payments (id, pmc_id, ledger_account_id, amount, method,"
        " partner, partner_ref) VALUES (%s, %s, %s, 300, 'ach', 'fake', %s)",
        (payment, books.pmc.pmc_id, books.owner, f"fake_{payment}"),
    )
    asked = (
        "INSERT INTO trust_refunds (pmc_id, owner_payment_id, amount, partner_refund)"
        " VALUES (%s, %s, %s, %s)"
    )
    with pytest.raises(psycopg.errors.CheckViolation, match="is not paid"):
        app_conn.execute(asked, (books.pmc.pmc_id, payment, 1, "re_owner_0"))
    conn.execute(
        "INSERT INTO trust_owner_online_payment_events (pmc_id, payment_id, kind, partner_event,"
        " partner_fee, happened_at) VALUES (%s, %s, 'paid', 'evt_o', 0, now())",
        (books.pmc.pmc_id, payment),
    )
    app_conn.execute(asked, (books.pmc.pmc_id, payment, 200, "re_owner_1"))
    with pytest.raises(psycopg.errors.CheckViolation, match=r"only \$100.00"):
        app_conn.execute(asked, (books.pmc.pmc_id, payment, Decimal("100.01"), "re_owner_2"))
    # An owner's own money is never covered by the company, and has no charges to choose.
    with pytest.raises(psycopg.errors.CheckViolation):
        app_conn.execute(
            "INSERT INTO trust_refunds (pmc_id, owner_payment_id, amount, partner_refund,"
            " request_id, cover_shortfall) VALUES (%s, %s, 1, 're_owner_3', %s, true)",
            (books.pmc.pmc_id, payment, uuid.uuid4()),
        )


def test_asking_for_a_refund_takes_disburse_and_a_signer_of_the_account(conn, app_conn, books):
    clerk = add_staff(conn, books.pmc.pmc_id, "Clerk A")
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="refund a payment"):
        books.ask(app_conn, "10.00", staff=clerk)
    # The partner's own report of a refund made at it names nobody: no role is asked.
    books.ask(app_conn, "10.00")
    admin = admin_of(conn, books.pmc.pmc_id)
    bank = books.pmc.operating_bank_id
    broker = add_staff(conn, books.pmc.pmc_id, "Broker A")
    give_roles(conn, books.pmc.pmc_id, broker, ["disburse"])
    sign_for(conn, books.pmc.pmc_id, bank, broker, role="broker", by=admin)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="not an authorized signer"):
        books.ask(app_conn, "10.00", staff=books.staff)
    sign_for(conn, books.pmc.pmc_id, bank, books.staff, by=broker)
    books.ask(app_conn, "10.00", staff=books.staff)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE trust_refunds SET amount = 1",
        "DELETE FROM trust_refunds",
        "UPDATE trust_refund_outcomes SET outcome = 'failed'",
        "DELETE FROM trust_refund_outcomes",
    ],
)
def test_refunds_and_their_outcomes_are_append_only_even_for_the_owner(conn, books, statement):
    books.outcome(books.ask(conn, "10.00"), "succeeded")
    with pytest.raises(psycopg.Error):
        conn.execute(statement)


def test_the_ai_reads_refunds_and_writes_none(ai_conn, conn, books):
    books.outcome(books.ask(conn, "10.00"), "succeeded")
    assert ai_conn.execute("SELECT count(*) FROM trust_refunds").fetchone()[0] >= 1
    assert ai_conn.execute("SELECT count(*) FROM trust_refund_outcomes").fetchone()[0] >= 1
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        ai_conn.execute(
            "INSERT INTO trust_refunds (pmc_id, online_payment_id, amount, partner_refund)"
            " VALUES (%s, %s, 1, 're_ai')",
            (books.pmc.pmc_id, books.payment),
        )


# --- the money back --------------------------------------------------------------------------


def test_prepaid_rent_comes_back_first_then_the_latest_charge(conn, books):
    owner = balance(conn, books.owner)
    prepaid = rent.tenant_account(
        conn, books.pmc.pmc_id, books.pmc.operating_bank_id, "prepaid_rent", books.tenant
    )
    assert balance(conn, prepaid) == Decimal("400.00")
    books.take_back(conn, "450.00")
    assert balance(conn, prepaid) == 0
    assert balance(conn, books.owner) == owner - Decimal("50.00")
    # The fee, the latest charge, is owed again in part; the rent stays paid.
    opens = dict(rent.open_charges(conn, books.pmc.pmc_id, books.lease))
    assert opens == {books.fee: Decimal("50.00")}
    assert set(bank_sums(conn, books.pmc.pmc_id).values()) == {0}
    assert rent.given_back(conn, books.pmc.pmc_id, books.key) == Decimal("450.00")


def test_staff_choose_the_charges_that_come_back_first(conn, books):
    books.take_back(conn, "500.00", chosen=[books.rent])
    opens = dict(rent.open_charges(conn, books.pmc.pmc_id, books.lease))
    assert opens == {books.rent: Decimal("100.00")}


def test_prepaid_rent_used_since_comes_back_last_through_the_prepaid_account(conn, books):
    charge(conn, books.pmc.pmc_id, books.lease, TODAY, "300.00")
    with conn.transaction():
        rent.use_prepaid(conn, books.pmc.pmc_id, books.lease, uuid.uuid4(), TODAY)
    owner = balance(conn, books.owner)
    # 100.00 of prepaid rent is still held; 300.00 of it paid today's charge.
    books.take_back(conn, "1500.00")
    assert balance(conn, books.owner) == owner - Decimal("1400.00")
    assert owed(conn, books.lease) == Decimal("1400.00")
    with pytest.raises(rent.CannotTakeBack) as cannot:
        rent.plan_take_back(conn, books.pmc.pmc_id, books.key, Decimal("0.01"))
    assert cannot.value.left == 0
    assert rent.given_back(conn, books.pmc.pmc_id, books.key) == Decimal("1500.00")


def test_a_key_in_the_books_takes_nothing_back_again(conn, books):
    key = f"refund/{uuid.uuid4()}"
    books.take_back(conn, "10.00", key=key)
    assert books.take_back(conn, "10.00", key=key) is None
    assert rent.given_back(conn, books.pmc.pmc_id, books.key) == Decimal("10.00")


# --- the company covers what an owner's account is short -------------------------------------


@pytest.fixture
def drawn(conn):
    """Books whose payment of $1,100.00 paid both charges, then $1,050.00 of the owner's money
    went out."""
    found = Books(conn, amount="1100.00")
    with acting_as(conn, found.staff):
        draw_owner(conn, found.pmc.pmc_id, found.owner, "draw-1", "1050.00", datetime.now(UTC))
    return found


def test_an_owner_short_is_refused_in_words_unless_the_company_covers_it(conn, drawn):
    with pytest.raises(HTTPException, match=r"\$150.00 short"):
        drawn.take_back(conn, "200.00")
    key = f"refund/{drawn.ask(conn, '200.00')}"
    drawn.take_back(conn, "200.00", key=key, cover="refund cover/1")
    assert balance(conn, drawn.owner) == 0
    assert conn.execute(
        "SELECT payment_key, amount FROM trust_company_advances WHERE pmc_id = %s",
        (drawn.pmc.pmc_id,),
    ).fetchall() == [(key, Decimal("150.00"))]


def cover(conn, books, covered, accounts, amounts, key="cover-1", payment=None):
    return conn.execute(
        "SELECT trust_cover_take_back(%s, %s, %s, %s, %s::numeric[], %s, now())",
        (books.pmc.pmc_id, payment or books.first(), covered, accounts, amounts, key),
    ).fetchone()[0]


def test_a_cover_names_a_staff_member_allowed_rent_work_and_a_key(conn, app_conn, drawn):
    bounce = f"bounce/{drawn.key}"
    with pytest.raises(psycopg.errors.InvalidParameterValue, match="name the staff member"):
        cover(app_conn, drawn, bounce, [drawn.owner], [100])
    pmc_id = drawn.pmc.pmc_id
    with acting_as(conn, admin_of(conn, pmc_id)):
        role = conn.execute(
            "INSERT INTO trust_custom_roles (pmc_id, name) VALUES (%s, 'Bills only') RETURNING id",
            (pmc_id,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO trust_custom_role_areas (pmc_id, role_id, area, granted)"
            " VALUES (%s, %s, 'bills', true)",
            (pmc_id, role),
        )
        clerk = add_staff(conn, pmc_id, "Clerk B")
        conn.execute(
            "INSERT INTO trust_staff_custom_roles (pmc_id, staff_id, role_id, granted)"
            " VALUES (%s, %s, %s, true)",
            (pmc_id, clerk, role),
        )
    with (
        acting_as(app_conn, clerk),
        pytest.raises(psycopg.errors.InsufficientPrivilege, match="may not record rent work"),
    ):
        cover(app_conn, drawn, bounce, [drawn.owner], [100])
    with (
        acting_as(app_conn, drawn.staff),
        pytest.raises(psycopg.errors.InvalidParameterValue, match="needs a request key"),
    ):
        cover(app_conn, drawn, bounce, [drawn.owner], [100], key="")


def test_a_cover_is_of_a_tenants_payment_and_its_return_or_refund(conn, app_conn, drawn):
    with acting_as(app_conn, drawn.staff):
        with pytest.raises(psycopg.errors.InvalidParameterValue, match="not a tenant's payment"):
            cover(app_conn, drawn, "bounce/x", [drawn.owner], [100], payment="no such transfer")
        with pytest.raises(psycopg.errors.InvalidParameterValue, match="not the return or a"):
            cover(app_conn, drawn, f"refund/{uuid.uuid4()}", [drawn.owner], [100])
        with pytest.raises(psycopg.errors.InvalidParameterValue, match="not the return or a"):
            cover(app_conn, drawn, f"bounce/{drawn.key}", [drawn.owner], [100, 1])


def test_a_cover_of_nothing_short_moves_nothing(conn, app_conn, drawn):
    with acting_as(app_conn, drawn.staff):
        assert cover(app_conn, drawn, f"bounce/{drawn.key}", [drawn.owner], [50]) == 0
        assert cover(app_conn, drawn, f"bounce/{drawn.key}", [], []) == 0


def test_a_cover_is_once_its_key_again_returns_it_and_never_another(conn, app_conn, drawn):
    refund = drawn.ask(conn, "120.00")
    covered = f"refund/{refund}"
    with acting_as(app_conn, drawn.staff), app_conn.transaction():
        assert cover(app_conn, drawn, covered, [drawn.owner], [120]) == Decimal("70")
        # The same key again returns what it covered; another cover of it is refused.
        assert cover(app_conn, drawn, covered, [drawn.owner], [120]) == Decimal("70")
        with (
            pytest.raises(psycopg.errors.UniqueViolation, match="covered another posting"),
            app_conn.transaction(),
        ):
            cover(app_conn, drawn, f"bounce/{drawn.key}", [drawn.owner], [120])
        with (
            pytest.raises(psycopg.errors.UniqueViolation, match="covered or in the books"),
            app_conn.transaction(),
        ):
            cover(app_conn, drawn, covered, [drawn.owner], [120], key="cover-2")
        with app_conn.transaction():
            rent.take_back(
                app_conn,
                drawn.pmc.pmc_id,
                drawn.key,
                Decimal("120.00"),
                TODAY,
                covered,
                "payment refunded",
                "Refund",
            )
    assert balance(conn, drawn.owner) == 0
    # Its posting in the books: no cover of it after.
    with (
        acting_as(app_conn, drawn.staff),
        pytest.raises(psycopg.errors.UniqueViolation, match="covered or in the books"),
    ):
        cover(app_conn, drawn, covered, [drawn.owner], [1], key="cover-3")


def test_a_cover_without_its_posting_is_refused_at_commit(conn, app_conn, drawn):
    refund = drawn.ask(conn, "120.00")
    with (
        acting_as(app_conn, drawn.staff),
        pytest.raises(psycopg.errors.CheckViolation, match="did not bounce"),
        app_conn.transaction(),
    ):
        cover(app_conn, drawn, f"refund/{refund}", [drawn.owner], [120])


# --- the partner's side ----------------------------------------------------------------------


def stripe_with(monkeypatch, answers):
    monkeypatch.setattr(
        payments.StripePartner,
        "_call",
        lambda self, method, path, form, key="": answers[(method, path)],
    )
    return payments.StripePartner("sk_test_not_real", "whsec_test_not_a_real_secret")


def test_stripe_refunds_a_payments_intent_and_reads_what_it_says(monkeypatch):
    payment, refund = uuid.uuid4(), uuid.uuid4()
    answers = {
        ("GET", "/checkout/sessions/cs_test_a"): {"payment_intent": {"id": "pi_a"}},
        ("GET", "/checkout/sessions/cs_test_b"): {"payment_intent": None},
        ("POST", "/refunds"): {
            "id": "re_a",
            "amount": 1234,
            "status": "requires_action",
            "metadata": {"refund_id": "not an id"},
        },
        ("GET", "/refunds/re_a"): {"id": "re_a", "amount": 1234, "status": "canceled"},
    }
    stripe = stripe_with(monkeypatch, answers)
    assert stripe.intent_of("pi_b") == "pi_b"
    assert stripe.intent_of("cs_test_a") == "pi_a"
    with pytest.raises(payments.PartnerFailed, match="no payment to refund"):
        stripe.intent_of("cs_test_b")
    with pytest.raises(payments.PartnerFailed, match="isn't one of Stripe's"):
        stripe.intent_of("fake_123")
    said = stripe.refund(payment, "cs_test_a", Decimal("12.34"), refund, "refund-1")
    # A status the books don't read yet waits; a refund id that isn't one is none.
    assert (said.ref, said.amount, said.status, said.refund_id) == (
        "re_a",
        Decimal("12.34"),
        "pending",
        None,
    )
    now = datetime.now(UTC)
    assert stripe.refund_status(payment, "re_a", now).status == "failed"
    assert stripe.refund_status(payment, "../re_a", now) is None
    with pytest.raises(payments.PartnerFailed, match="refund can't be read"):
        payments.refund_of({"id": "re_x"}, payment, None, now)
    assert payments.refund_of({"id": "re_x", "amount": 1}, None, None, now) is None
    # The fake partners' refunds succeed at once: there is nothing to look up.
    assert payments.FakePartner().refund_status(payment, "fake_re", now) is None
    assert connect.FakeConnected("fake_acct_1").refund_status(payment, "fake_re", now) is None


def test_a_refund_report_about_another_partners_or_companys_payment_records_nothing(conn, books):
    said = payments.Refund(
        books.payment, "re_other", Decimal("1.00"), "succeeded", "evt_1", datetime.now(UTC)
    )
    with conn.transaction():
        assert refunds.record(conn, said, "stripe") is False  # the fake partner's payment
        assert refunds.record(conn, said, "fake", pmc_id=uuid.uuid4()) is False
    unknown = payments.Refund(
        uuid.uuid4(), "re_none", Decimal("1.00"), "succeeded", "evt_2", datetime.now(UTC)
    )
    with conn.transaction():
        assert refunds.record(conn, unknown, "fake") is False


def test_a_payment_through_connect_is_refunded_only_by_its_platform(conn, books):
    payment = refunds.payment_of(conn, books.payment)
    connected = dataclasses.replace(payment, partner="fake_connect")
    assert refunds.partners_for(payments.Resolver(None), conn, connected) == []
