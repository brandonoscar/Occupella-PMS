"""Refunds through the API (src/pms/api/refunds.py, migration 20261116000100; the founder,
2026-11-15): staff refund a payment that came in online, all or part, the partner refunds it
through the keys
or account it went through, and the books move only once it says the refund succeeded, once:
first the prepaid rent the payment held, then what it paid of the lease's charges (owed again),
the most recent first or those staff chose, each from the account it went to; never an owner's
account below zero unless the company covers it; an owner's own payment back out of their
account. A refund made in Stripe's dashboard (P-028) is booked the same way; one that failed
moves nothing; a dispute for part of a payment takes back only that part (P-167)."""

import hashlib
import hmac
import io
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import (
    add_nsf_fee_policy,
    add_tenant,
    add_unit,
    balance,
    charge,
    contribute,
    draw_owner,
    open_lease,
    post,
)
from people import join_as_owner, join_as_staff, join_as_tenant, tenant_of
from pypdf import PdfReader

from pms import payments
from pms.api import Settings, create_app

TODAY = datetime.now(UTC).date()
DAY = timedelta(days=1)
SECRET = "whsec_test_not_a_real_secret"


@pytest.fixture
def settings(database_url):
    return Settings(
        database_url=database_url,
        public_url="http://testserver",
        cookie_secure=False,
        payments="fake",
    )


@pytest.fixture
def tenant_client(settings):
    with TestClient(create_app(settings)) as browser:
        yield browser


@pytest.fixture
def lease(conn, pmc):
    """A lease of the PMC's first owner's property: its rent of 1,200.00 charged ten days ago,
    and a 50.00 fee five days ago."""
    unit = add_unit(conn, pmc.pmc_id, pmc.owners[0].property_id)
    lease = open_lease(
        conn, pmc.pmc_id, unit, TODAY - 60 * DAY, None, "1200.00", [tenant_of(conn, pmc)]
    )
    charge(conn, pmc.pmc_id, lease, TODAY - 10 * DAY, "1200.00")
    charge(conn, pmc.pmc_id, lease, TODAY - 5 * DAY, "50.00", kind="fee", memo="Parking")
    return lease


def ok(answer, status=200):
    assert answer.status_code == status, answer.text
    return answer.json() if answer.content else None


def refused(answer, status, says=None):
    assert answer.status_code == status, answer.text
    if says is not None:
        assert says in answer.json()["detail"], answer.json()["detail"]


def turn_on(client):
    ok(
        client.post("/api/payments/settings", json={"online": True, "ach_fee_payer": "company"}),
        204,
    )


def paid_online(client, tenant_client, lease, amount):
    """A tenant's payment online the fake partner says the bank paid."""
    payment = ok(
        tenant_client.post(f"/api/payments/leases/{lease}/checkout", json={"amount": amount}), 201
    )["id"]
    ok(client.post(f"/api/payments/fake/{payment}", json={"outcome": "paid"}))
    return payment


def refund(client, payment, amount, request_id=None, **more):
    return client.post(
        "/api/payments/refunds",
        json={
            "payment_id": str(payment),
            "amount": amount,
            "request_id": str(request_id or uuid4()),
            **more,
        },
    )


def owed(conn, lease):
    return conn.execute("SELECT trust_lease_owed(%s)", (lease,)).fetchone()[0]


def moved_out(client, lease):
    """The lease ended yesterday and its tenants' deposits went back today, with the prepaid rent
    they held (M-072): what the return says."""
    ok(client.post(f"/api/move-out/{lease}/end", json={"ends_on": str(TODAY - DAY)}), 204)
    return ok(
        client.post(
            f"/api/move-out/{lease}/return", json={"request_id": str(uuid4()), "on": str(TODAY)}
        ),
        201,
    )


def refunds_of(conn, pmc):
    return conn.execute(
        "SELECT count(*) FROM trust_refunds WHERE pmc_id = %s", (pmc.pmc_id,)
    ).fetchone()[0]


@pytest.fixture
def online(client, tenant_client, conn, app_conn, pmc, lease):
    """Staff with every role, payments online on, and the tenant signed in."""
    staff = join_as_staff(client, conn, app_conn, pmc)
    turn_on(client)
    join_as_tenant(tenant_client, conn, app_conn, pmc)
    return staff


def test_a_refund_gives_back_prepaid_rent_first_then_the_latest_charge_and_moves_once(
    client, tenant_client, conn, pmc, lease, online
):
    payment = paid_online(client, tenant_client, lease, "1500.00")
    # 1,250.00 paid the rent and the fee; 250.00 is held as prepaid rent.
    owner = balance(conn, pmc.owners[0].account)
    assert owed(conn, lease) == 0
    first = ok(refund(client, payment, "300.00"), 201)
    assert (first["status"], first["booked"], first["amount"]) == ("succeeded", True, "300.00")
    # The prepaid rent first (250.00), then 50.00 of the most recent charge: the fee.
    assert balance(conn, pmc.prepaid_rent) == 0
    assert balance(conn, pmc.owners[0].account) == owner - Decimal("50.00")
    assert owed(conn, lease) == Decimal("50.00")
    # No NSF fee for a refund.
    assert conn.execute(
        "SELECT count(*) FROM trust_nsf_fees WHERE pmc_id = %s", (pmc.pmc_id,)
    ).fetchone() == (0,)
    shown = ok(client.get(f"/api/leases/{lease}"))["payments"][0]
    assert shown["refund"]["left"] == "1200.00"
    assert [r["amount"] for r in shown["refund"]["refunds"]] == ["300.00"]


def test_the_same_request_again_refunds_nothing_twice(
    client, tenant_client, conn, pmc, lease, online
):
    payment = paid_online(client, tenant_client, lease, "1200.00")
    asked = uuid4()
    first = ok(refund(client, payment, "100.00", request_id=asked), 201)
    owner = balance(conn, pmc.owners[0].account)
    assert ok(refund(client, payment, "100.00", request_id=asked), 201) == first
    assert balance(conn, pmc.owners[0].account) == owner
    refused(refund(client, payment, "90.00", request_id=asked), 409, "another refund")


def test_staff_choose_which_charges_come_back_first(
    client, tenant_client, conn, pmc, lease, online
):
    payment = paid_online(client, tenant_client, lease, "1250.00")
    rent_charge = conn.execute(
        "SELECT id FROM trust_charges WHERE lease_id = %s AND kind = 'rent'", (lease,)
    ).fetchone()[0]
    ok(refund(client, payment, "100.00", charges=[str(rent_charge)]), 201)
    opens = dict(
        conn.execute(
            "SELECT c.kind, o.open FROM trust_open_charges(%s, %s, 'infinity') AS o"
            " JOIN trust_charges AS c ON c.id = o.charge_id WHERE o.open > 0",
            (pmc.pmc_id, lease),
        ).fetchall()
    )
    assert opens == {"rent": Decimal("100.00")}
    refused(refund(client, payment, "10.00", charges=[str(uuid4())]), 422, "choose each charge")


def test_never_more_than_is_left_and_only_a_payment_in_the_books(
    client, tenant_client, conn, pmc, lease, online
):
    payment = paid_online(client, tenant_client, lease, "500.00")
    refused(refund(client, payment, "500.01"), 409, "only $500.00 of this payment is left")
    ok(refund(client, payment, "500.00"), 201)
    refused(refund(client, payment, "0.01"), 409, "only $0.00 of this payment is left")
    # Started, never paid: nothing to refund.
    waiting = ok(
        tenant_client.post(f"/api/payments/leases/{lease}/checkout", json={"amount": "5.00"}), 201
    )["id"]
    refused(refund(client, waiting, "5.00"), 409, "isn't in the books yet")
    refused(refund(client, uuid4(), "5.00"), 404)


def test_a_refund_of_prepaid_rent_given_back_at_move_out_says_what_the_books_still_hold(
    client, tenant_client, conn, pmc, lease, online
):
    payment = paid_online(client, tenant_client, lease, "1500.00")
    # 1,250.00 paid the rent and the fee; the 250.00 held as prepaid rent went back to the
    # tenant with their deposit at move-out, so the books hold only 1,250.00 of the payment.
    assert moved_out(client, lease)["prepaid_returned"] == "250.00"
    owner = balance(conn, pmc.owners[0].account)
    refused(
        refund(client, payment, "1500.00"),
        409,
        "the books hold $1,250.00 of this payment to give back: the rest of its prepaid rent was"
        " used elsewhere since",
    )
    # Refused before the partner was asked: nothing recorded, nothing moved.
    assert refunds_of(conn, pmc) == 0
    assert balance(conn, pmc.owners[0].account) == owner
    # What the books hold of it still comes back.
    assert ok(refund(client, payment, "1250.00"), 201)["booked"]
    assert balance(conn, pmc.owners[0].account) == owner - Decimal("1250.00")


def test_past_the_apps_own_count_the_database_refuses_more_than_was_paid_before_the_partner(
    client, tenant_client, conn, pmc, lease, online, monkeypatch
):
    from pms.api import refunds as refund_api

    payment = paid_online(client, tenant_client, lease, "500.00")
    # The app's own count missed it (as a report landing in between could make it): the row the
    # route tries first, then undoes, is the database's check, before any partner is asked.
    monkeypatch.setattr(refund_api, "refuse", lambda *_: None)
    asked: list = []
    monkeypatch.setattr(refund_api, "ask", lambda *call: asked.append(call))
    refused(refund(client, payment, "500.01"), 409, "is left to refund; $500.01 is more")
    assert asked == []
    assert refunds_of(conn, pmc) == 0


def test_bad_input_and_who_may_refund(
    client, tenant_client, conn, app_conn, pmc, lease, online, other_client
):
    payment = paid_online(client, tenant_client, lease, "500.00")
    refused(refund(client, payment, "0"), 422)
    refused(refund(client, payment, "1.001"), 422)
    refused(client.post("/api/payments/refunds", json={"payment_id": str(payment)}), 422)
    # A tenant may not; nor staff without the disburse role, before the partner moves anything.
    refused(refund(tenant_client, payment, "10.00"), 403)
    join_as_staff(other_client, conn, app_conn, pmc, name="Clerk", roles=())
    refused(refund(other_client, payment, "10.00"), 403)
    assert conn.execute(
        "SELECT count(*) FROM trust_refunds WHERE pmc_id = %s", (pmc.pmc_id,)
    ).fetchone() == (0,)


def test_an_owner_short_is_refused_in_words_unless_the_company_covers_it(
    client, tenant_client, conn, pmc, lease, online
):
    payment = paid_online(client, tenant_client, lease, "1250.00")
    # The owner's money went out since: a draw of all of it.
    held = balance(conn, pmc.owners[0].account)
    draw_owner(conn, pmc.pmc_id, pmc.owners[0].account, f"draw/{uuid4()}", held, datetime.now(UTC))
    refused(refund(client, payment, "100.00"), 409, "would be $100.00 short")
    done = ok(refund(client, payment, "100.00", cover_shortfall=True), 201)
    assert done["booked"]
    assert balance(conn, pmc.owners[0].account) == 0
    assert conn.execute(
        "SELECT amount, payment_key FROM trust_company_advances WHERE pmc_id = %s",
        (pmc.pmc_id,),
    ).fetchall() == [(Decimal("100.00"), f"refund/{done['id']}")]
    assert conn.execute(
        "SELECT trust_company_advance_owed(%s)", (pmc.owners[0].account,)
    ).fetchone() == (Decimal("100.00"),)


def test_an_owners_payment_comes_back_out_of_their_account_never_covered(
    client, conn, app_conn, pmc, online, other_client
):
    join_as_owner(other_client, app_conn, pmc)
    account = pmc.owners[0].account
    payment = ok(
        other_client.post(
            "/api/payments/owner/checkout", json={"account_id": account, "amount": "400.00"}
        ),
        201,
    )["id"]
    ok(client.post(f"/api/payments/fake/{payment}", json={"outcome": "paid"}))
    listed = ok(client.get(f"/api/payments/refunds/owners/{pmc.owners[0].owner_id}"))
    assert [(p["amount"], p["left"]) for p in listed] == [("400.00", "400.00")]
    refused(refund(client, payment, "10.00", cover_shortfall=True), 422)
    done = ok(refund(client, payment, "150.00"), 201)
    assert done["booked"]
    assert balance(conn, account) == Decimal("250.00")
    # The rest went out since: the account can't give back more than it holds.
    draw_owner(conn, pmc.pmc_id, account, f"draw/{uuid4()}", "200.00", datetime.now(UTC))
    refused(refund(client, payment, "100.00"), 409, "the company doesn't cover")
    listed = ok(client.get(f"/api/payments/refunds/owners/{pmc.owners[0].owner_id}"))
    assert listed[0]["left"] == "250.00"
    refused(other_client.get(f"/api/payments/refunds/owners/{pmc.owners[0].owner_id}"), 403)


def test_the_receipt_and_the_ledger_show_a_refund(client, tenant_client, conn, pmc, lease, online):
    payment = paid_online(client, tenant_client, lease, "1250.00")
    ok(refund(client, payment, "60.00"), 201)
    ledger = ok(client.get(f"/api/leases/{lease}/ledger"))
    refunds = [line for line in ledger["lines"] if line["kind"] == "refund"]
    # One line: the owner's 60.00 back to the cash, the fee's 50.00 and 10.00 of the rent.
    assert [(r["paid"], r["transfer_id"] is not None) for r in refunds] == [("-60.00", True)]
    first = conn.execute(
        "SELECT id FROM pgledger_transfers WHERE metadata ->> 'key' = %s ORDER BY created_at, id",
        (f"payment/{payment}",),
    ).fetchone()[0]
    receipt = client.get(f"/api/rent/payments/{first}/receipt")
    assert receipt.status_code == 200, receipt.text
    read = " ".join(p.extract_text() for p in PdfReader(io.BytesIO(receipt.content)).pages)
    assert "Refunded" in read and "$60.00" in read


# --- through Stripe keys ---------------------------------------------------------------------


# A Checkout Session's and its PaymentIntent's ids, new for each test: a partner's reference is
# once in the database the whole run shares.
CS = PI = ""


@pytest.fixture(autouse=True)
def stripes_ids():
    global CS, PI
    tag = uuid4().hex[:12]
    CS, PI = f"cs_test_{tag}", f"pi_{tag}"


@pytest.fixture
def stripe_app(database_url, monkeypatch):
    """The server's own Stripe keys (a server holding one company, as payments.Resolver asks),
    each call Stripe is sent kept in `calls` and answered from `answers`."""
    monkeypatch.setattr(payments, "many_companies", lambda conn: False)
    monkeypatch.setenv("PMS_STRIPE_SECRET_KEY", "sk_test_not_real")
    monkeypatch.setenv("PMS_STRIPE_WEBHOOK_SECRET", SECRET)
    answers: dict = {}
    calls: list = []

    def call(self, method, path, form, key=""):
        calls.append((method, path, dict(form), key))
        if (method, path) not in answers:
            raise payments.PartnerFailed(f"Stripe refused {method} {path}: HTTP 404", status=404)
        return answers[(method, path)]

    monkeypatch.setattr(payments.StripePartner, "_call", call)
    settings = Settings(
        database_url=database_url,
        public_url="http://testserver",
        cookie_secure=False,
        payments="stripe",
        email_sender="fake",
    )
    with TestClient(create_app(settings)) as browser, TestClient(create_app(settings)) as tenant:
        yield browser, tenant, answers, calls


def stripe_report(browser, kind, subject):
    now = int(time.time())
    body = json.dumps(
        {
            "id": f"evt_{uuid4().hex}",
            "type": kind,
            "created": now,
            "livemode": False,
            "data": {"object": subject},
        }
    ).encode()
    mac = hmac.new(SECRET.encode(), f"{now}.".encode() + body, hashlib.sha256).hexdigest()
    return browser.post(
        "/api/payments/webhook/stripe",
        content=body,
        headers={"stripe-signature": f"t={now},v1={mac}", "content-type": "application/json"},
    )


@pytest.fixture
def paid_by_stripe(stripe_app, conn, app_conn, pmc, lease):
    """A tenant's $1,250.00 paid through Stripe Checkout (its PaymentIntent PI),
    which paid the lease's rent and fee."""
    return pay_by_stripe(stripe_app, conn, app_conn, pmc, lease, "1250.00")


def pay_by_stripe(stripe_app, conn, app_conn, pmc, lease, amount):
    """A tenant's payment of `amount` through Stripe Checkout (its PaymentIntent PI), paid, with
    staff and the tenant signed in and the company's fee account holding enough for Stripe's."""
    browser, tenant_browser, answers, calls = stripe_app
    join_as_staff(browser, conn, app_conn, pmc)
    turn_on(browser)
    answers[("POST", "/checkout/sessions")] = {"id": CS, "url": "https://checkout.test/1"}
    join_as_tenant(tenant_browser, conn, app_conn, pmc)
    payment = ok(
        tenant_browser.post(f"/api/payments/leases/{lease}/checkout", json={"amount": amount}),
        201,
    )["id"]
    answers[("GET", f"/payment_intents/{PI}")] = {
        "amount": int(Decimal(amount) * 100),
        "latest_charge": {"balance_transaction": {"fee": 500}},
        "metadata": {"payment_id": payment},
    }
    answers[("GET", f"/checkout/sessions/{CS}")] = {"id": CS, "payment_intent": PI}
    subject = {"id": CS, "client_reference_id": payment, "payment_intent": PI}
    ok(stripe_report(browser, "checkout.session.async_payment_succeeded", subject))
    # The company's fees, enough for Stripe's.
    contribute(conn, pmc.pmc_id, pmc.owners[1].account, f"fund/{uuid4()}", "100.00")
    post(conn, pmc.pmc_id, f"fee/{uuid4()}", [(pmc.owners[1].account, pmc.pmc_income, "100.00")])
    return payment


def stripe_refund(payment, cents, status, refund_id=None, ref="re_test_1"):
    return {
        "id": ref,
        "object": "refund",
        "amount": cents,
        "status": status,
        "payment_intent": PI,
        "metadata": {"payment_id": payment, **({"refund_id": refund_id} if refund_id else {})},
    }


def test_a_refund_through_stripe_waits_for_stripe_then_books_once(
    stripe_app, paid_by_stripe, conn, pmc, lease
):
    browser, _, answers, calls = stripe_app
    payment = paid_by_stripe
    answers[("POST", "/refunds")] = stripe_refund(payment, 30000, "pending")
    asked = uuid4()
    pending = ok(refund(browser, payment, "300.00", request_id=asked), 201)
    assert (pending["status"], pending["booked"]) == ("pending", False)
    sent = [c for c in calls if c[:2] == ("POST", "/refunds")]
    assert sent == [
        (
            "POST",
            "/refunds",
            {
                "payment_intent": PI,
                "amount": "30000",
                "metadata[payment_id]": payment,
                "metadata[refund_id]": pending["id"],
            },
            f"refund-{asked}",
        )
    ]
    owner = balance(conn, pmc.owners[0].account)
    assert owed(conn, lease) == 0
    # Stripe's report that it succeeded books it, once however often it comes.
    said = stripe_refund(payment, 30000, "succeeded", pending["id"])
    assert ok(stripe_report(browser, "refund.updated", said)) == {"recorded": True}
    assert ok(stripe_report(browser, "refund.updated", said)) == {"recorded": True}
    assert balance(conn, pmc.owners[0].account) == owner - Decimal("300.00")
    assert owed(conn, lease) == Decimal("300.00")
    shown = ok(client_lease(browser, lease))["payments"][0]["refund"]
    assert shown["left"] == "950.00"
    assert [(r["status"], r["booked"]) for r in shown["refunds"]] == [("succeeded", True)]
    assert ok(browser.get("/api/payments/waiting")) == []
    # The tenant was told it is on its way.
    assert conn.execute(
        "SELECT subject FROM trust_emails WHERE kind = 'payment_refund' AND pmc_id = %s",
        (pmc.pmc_id,),
    ).fetchall() == [("A refund of $300.00 is on its way",)]


def client_lease(browser, lease):
    return browser.get(f"/api/leases/{lease}")


def test_a_refund_on_its_way_is_told_only_to_the_tenants_the_pms_can_reach(
    stripe_app, conn, app_conn, pmc
):
    """A tenant with no contact email and no login is skipped; the other on the lease is told."""
    browser, _, answers, _ = stripe_app
    prop = pmc.owners[0].property_id
    unreachable = add_tenant(conn, pmc.pmc_id, prop, "Tenant 2")
    reached = tenant_of(conn, pmc)
    shared = open_lease(
        conn,
        pmc.pmc_id,
        add_unit(conn, pmc.pmc_id, prop),
        TODAY - 60 * DAY,
        None,
        "1200.00",
        [reached, unreachable],
    )
    charge(conn, pmc.pmc_id, shared, TODAY - 10 * DAY, "1200.00")
    payment = pay_by_stripe(stripe_app, conn, app_conn, pmc, shared, "1200.00")
    answers[("POST", "/refunds")] = stripe_refund(payment, 10000, "pending")
    ok(refund(browser, payment, "100.00"), 201)
    assert conn.execute(
        "SELECT tenant_id, subject FROM trust_emails WHERE kind = 'payment_refund' AND pmc_id = %s",
        (pmc.pmc_id,),
    ).fetchall() == [(reached, "A refund of $100.00 is on its way")]


def test_a_refund_stripe_says_failed_moves_nothing_and_can_be_asked_again(
    stripe_app, paid_by_stripe, conn, pmc
):
    browser, _, answers, _ = stripe_app
    payment = paid_by_stripe
    answers[("POST", "/refunds")] = stripe_refund(payment, 125000, "pending")
    pending = ok(refund(browser, payment, "1250.00"), 201)
    owner = balance(conn, pmc.owners[0].account)
    failed = stripe_refund(payment, 125000, "failed", pending["id"])
    assert ok(stripe_report(browser, "refund.failed", failed)) == {"recorded": True}
    assert balance(conn, pmc.owners[0].account) == owner
    assert conn.execute(
        "SELECT outcome FROM trust_refund_outcomes WHERE refund_id = %s", (pending["id"],)
    ).fetchall() == [("failed",)]
    # Stripe refuses one at once: nothing is recorded.
    answers[("POST", "/refunds")] = stripe_refund(payment, 1000, "failed", ref="re_test_2")
    refused(refund(browser, payment, "10.00"), 502, "refused the refund")
    # Stripe doesn't answer: nothing is recorded either.
    del answers[("POST", "/refunds")]
    answers[("POST", "/refunds")] = None
    refused(refund(browser, payment, "10.00"), 502)
    answers[("POST", "/refunds")] = stripe_refund(payment, 125000, "succeeded", ref="re_test_3")
    assert ok(refund(browser, payment, "1250.00"), 201)["booked"]
    assert balance(conn, pmc.owners[0].account) == owner - Decimal("1250.00")


def test_a_refund_made_in_stripes_dashboard_is_booked_once_naming_nobody(
    stripe_app, paid_by_stripe, conn, pmc, lease
):
    """docs/edge-cases.md P-028: staff refund in Stripe's dashboard all the same."""
    browser, _, answers, _ = stripe_app
    assert paid_by_stripe
    owner = balance(conn, pmc.owners[0].account)
    dashboard = {
        "id": "re_dash_1",
        "amount": 20000,
        "status": "succeeded",
        "payment_intent": PI,
        "metadata": {},
    }
    answers[("GET", "/refunds")] = {"data": [dashboard]}
    charge_subject = {"id": "ch_1", "object": "charge", "payment_intent": PI}
    assert ok(stripe_report(browser, "charge.refunded", charge_subject)) == {"recorded": True}
    # The same refund reported again, as refund.updated: nothing twice.
    assert ok(stripe_report(browser, "refund.updated", dashboard)) == {"recorded": True}
    assert balance(conn, pmc.owners[0].account) == owner - Decimal("200.00")
    assert conn.execute(
        "SELECT amount, request_id, recorded_by FROM trust_refunds WHERE pmc_id = %s",
        (pmc.pmc_id,),
    ).fetchall() == [(Decimal("200.00"), None, None)]
    # A charge with no payment, a refund of a payment the PMS didn't start: nothing recorded.
    assert ok(stripe_report(browser, "charge.refunded", {"id": "ch_2"})) == {"recorded": False}
    answers[("GET", "/payment_intents/pi_9")] = {"metadata": {}}
    other = dashboard | {"id": "re_other", "payment_intent": "pi_9"}
    assert ok(stripe_report(browser, "refund.created", other)) == {"recorded": False}
    # More than is left, as Stripe never would: acknowledged, nothing booked.
    too_much = dashboard | {"id": "re_dash_2", "amount": 200000}
    assert ok(stripe_report(browser, "refund.updated", too_much)) == {"recorded": True}
    assert balance(conn, pmc.owners[0].account) == owner - Decimal("200.00")


def test_a_refund_reported_before_its_payment_is_paid_is_sent_again(
    stripe_app, conn, app_conn, pmc, lease
):
    browser, tenant_browser, answers, _ = stripe_app
    join_as_staff(browser, conn, app_conn, pmc)
    turn_on(browser)
    answers[("POST", "/checkout/sessions")] = {"id": CS, "url": "https://checkout.test/5"}
    join_as_tenant(tenant_browser, conn, app_conn, pmc)
    payment = ok(
        tenant_browser.post(f"/api/payments/leases/{lease}/checkout", json={"amount": "50.00"}),
        201,
    )["id"]
    early = stripe_refund(payment, 5000, "succeeded", ref="re_early")
    refused(stripe_report(browser, "refund.created", early), 409, "send this again later")


def test_a_dispute_for_part_of_a_payment_takes_back_only_that_part(
    stripe_app, paid_by_stripe, conn, pmc, lease
):
    """docs/edge-cases.md P-167, through a company's own keys or the server's as through Connect:
    the disputed $300.00 comes off the lease, the rest stays in the books; won, it is back."""
    browser, _, answers, _ = stripe_app
    payment = paid_by_stripe
    owner = balance(conn, pmc.owners[0].account)
    add_nsf_fee_policy(conn, pmc.pmc_id, pmc.owners[0].property_id, TODAY - 90 * DAY, "25.00")
    dispute = {
        "id": "du_part",
        "payment_intent": PI,
        "amount": 30000,
        "status": "needs_response",
        "balance_transactions": [{"amount": -30000, "fee": 1500}],
    }
    assert ok(stripe_report(browser, "charge.dispute.created", dispute)) == {"recorded": True}
    assert balance(conn, pmc.owners[0].account) == owner - Decimal("300.00")
    # 300.00 of the payment is owed again, and the property's NSF fee.
    assert owed(conn, lease) == Decimal("325.00")
    assert conn.execute(
        "SELECT returned_amount FROM trust_online_payment_events"
        " WHERE payment_id = %s AND kind = 'returned'",
        (payment,),
    ).fetchone() == (Decimal("300.00"),)
    # Only what wasn't disputed is left to refund.
    lease_page = ok(client_lease(browser, lease))
    assert lease_page["payments"][0]["refund"]["left"] == "950.00"
    # The Dashboard says a dispute is for part of a payment.
    flagged = ok(browser.get("/api/today"))["part_disputes"]
    assert [(f["disputed"], f["paid"], f["lease_id"]) for f in flagged] == [
        ("300.00", "1250.00", str(lease))
    ]
    won = dispute | {
        "status": "won",
        "balance_transactions": [
            {"amount": -30000, "fee": 1500},
            {"amount": 30000, "fee": -1500},
        ],
    }
    ok(stripe_report(browser, "charge.dispute.funds_reinstated", won))
    # The $300.00 is in the books again, paying what it paid; the NSF fee stays for staff.
    assert balance(conn, pmc.owners[0].account) == owner
    assert owed(conn, lease) == Decimal("25.00")
    assert ok(browser.get("/api/today"))["part_disputes"] == []


def test_the_nightly_look_up_books_a_refund_stripe_sent_no_word_of(
    stripe_app, paid_by_stripe, conn, pmc
):
    from pms import look_ups

    browser, _, answers, _ = stripe_app
    payment = paid_by_stripe
    answers[("POST", "/refunds")] = stripe_refund(payment, 10000, "pending")
    pending = ok(refund(browser, payment, "100.00"), 201)
    owner = balance(conn, pmc.owners[0].account)
    later = datetime.now(UTC) + 8 * DAY
    resolver = payments.Resolver(payments.StripePartner("sk_test_not_real", SECRET))
    answers[("GET", "/refunds/re_test_1")] = stripe_refund(payment, 10000, "pending")
    looked = look_ups.look_up_waiting(conn, resolver, [pmc.pmc_id], now=later)
    assert (looked.asked, looked.recorded) == (1, 0)
    answers[("GET", "/refunds/re_test_1")] = stripe_refund(
        payment, 10000, "succeeded", pending["id"]
    )
    looked = look_ups.look_up_waiting(conn, resolver, [pmc.pmc_id], now=later)
    assert (looked.asked, looked.recorded) == (1, 1)
    assert balance(conn, pmc.owners[0].account) == owner - Decimal("100.00")
    # Stripe no longer answering about one: unanswered, asked again tomorrow.
    answers[("POST", "/refunds")] = stripe_refund(payment, 1000, "pending", ref="re_test_9")
    ok(refund(browser, payment, "10.00"), 201)
    looked = look_ups.look_up_waiting(conn, resolver, [pmc.pmc_id], now=later)
    assert (looked.asked, looked.unanswered) == (1, 1)


def test_the_nightly_look_up_carries_on_past_a_refund_it_cant_record(
    stripe_app, paid_by_stripe, conn, pmc, monkeypatch, caplog
):
    from pms import look_ups
    from pms.api import refunds as refund_api

    browser, _, answers, _ = stripe_app
    payment = paid_by_stripe
    answers[("POST", "/refunds")] = stripe_refund(payment, 10000, "pending", ref="re_test_1")
    first = ok(refund(browser, payment, "100.00"), 201)
    answers[("POST", "/refunds")] = stripe_refund(payment, 2000, "pending", ref="re_test_2")
    second = ok(refund(browser, payment, "20.00"), 201)
    owner = balance(conn, pmc.owners[0].account)
    for asked, cents, ref in ((first, 10000, "re_test_1"), (second, 2000, "re_test_2")):
        answers[("GET", f"/refunds/{ref}")] = stripe_refund(
            payment, cents, "succeeded", asked["id"], ref=ref
        )
    recording = refund_api.record

    def fails_on_the_first(conn, said, partner, pmc_id=None):
        if said.ref == "re_test_1":
            raise RuntimeError("a synthetic failure recording it")
        return recording(conn, said, partner, pmc_id)

    monkeypatch.setattr(refund_api, "record", fails_on_the_first)
    resolver = payments.Resolver(payments.StripePartner("sk_test_not_real", SECRET))
    with caplog.at_level(logging.ERROR, logger="pms.look_ups"):
        looked = look_ups.look_up_waiting(
            conn, resolver, [pmc.pmc_id], now=datetime.now(UTC) + 8 * DAY
        )
    # The one it couldn't record is logged and left for tomorrow; the run went on to the next.
    assert (looked.asked, looked.recorded) == (2, 1)
    assert f"recording what the partner said of refund {first['id']} failed" in caplog.text
    assert conn.execute(
        "SELECT refund_id::text, outcome FROM trust_refund_outcomes WHERE pmc_id = %s",
        (pmc.pmc_id,),
    ).fetchall() == [(second["id"], "succeeded")]
    assert balance(conn, pmc.owners[0].account) == owner - Decimal("20.00")


def test_a_refund_an_owner_cant_cover_when_it_succeeds_waits_for_staff(
    stripe_app, paid_by_stripe, conn, pmc
):
    browser, _, answers, _ = stripe_app
    payment = paid_by_stripe
    answers[("POST", "/refunds")] = stripe_refund(payment, 20000, "pending")
    pending = ok(refund(browser, payment, "200.00"), 201)
    # The owner's money goes out before Stripe says the refund succeeded.
    held = balance(conn, pmc.owners[0].account)
    draw_owner(conn, pmc.pmc_id, pmc.owners[0].account, f"draw/{uuid4()}", held, datetime.now(UTC))
    said = stripe_refund(payment, 20000, "succeeded", pending["id"])
    ok(stripe_report(browser, "refund.updated", said))
    waiting = ok(browser.get("/api/payments/waiting"))
    assert [(w["what"], w["amount"], w["owner_short"], w["refund_id"]) for w in waiting] == [
        ("refund", "200.00", "200.00", pending["id"])
    ]
    cover = {"cover_shortfall": True, "request_id": str(uuid4())}
    ok(browser.post(f"/api/payments/{payment}/record", json=cover), 204)
    ok(browser.post(f"/api/payments/{payment}/record", json=cover), 204)  # again: nothing new
    assert balance(conn, pmc.owners[0].account) == 0
    assert ok(browser.get("/api/payments/waiting")) == []
    assert conn.execute(
        "SELECT count(*), sum(amount) FROM trust_company_advances WHERE pmc_id = %s",
        (pmc.pmc_id,),
    ).fetchone() == (1, Decimal("200.00"))
    # No refund waits now: a cover of nothing is refused.
    refused(
        browser.post(
            f"/api/payments/{payment}/record",
            json={"cover_shortfall": True, "request_id": str(uuid4())},
        ),
        409,
        "hasn't said this payment came back",
    )


def refund_owner_short(stripe_app, conn, app_conn, pmc, lease):
    """A $1,500.00 payment through Stripe, refunded whole: the refund pending at Stripe while the
    owner draws their money out, then Stripe says it succeeded, so it waits for the owner's money.
    Its payment and the refund's id."""
    browser, _, answers, _ = stripe_app
    payment = pay_by_stripe(stripe_app, conn, app_conn, pmc, lease, "1500.00")
    answers[("POST", "/refunds")] = stripe_refund(payment, 150000, "pending")
    pending = ok(refund(browser, payment, "1500.00"), 201)
    held = balance(conn, pmc.owners[0].account)
    draw_owner(conn, pmc.pmc_id, pmc.owners[0].account, f"draw/{uuid4()}", held, datetime.now(UTC))
    said = stripe_refund(payment, 150000, "succeeded", pending["id"])
    ok(stripe_report(browser, "refund.updated", said))
    return payment, pending["id"]


def refunds_waiting(browser):
    waiting = ok(browser.get("/api/payments/waiting"))
    return [
        (w["amount"], w["owner_short"], w["books_hold"]) for w in waiting if w["what"] == "refund"
    ]


def test_a_waiting_refund_the_books_no_longer_hold_shows_no_owner_short(
    stripe_app, conn, app_conn, pmc, lease
):
    browser = stripe_app[0]
    refund_owner_short(stripe_app, conn, app_conn, pmc, lease)
    # Its 250.00 of prepaid rent comes back first, the owner's 1,250.00 after: all short.
    assert refunds_waiting(browser) == [("1500.00", "1250.00", None)]
    # The prepaid rent went back to the tenant at move-out: the books no longer hold all the
    # refund gives back, so no shortfall is shown for the company to cover, and it says so
    # (docs/edge-cases.md P-181).
    assert moved_out(browser, lease)["prepaid_returned"] == "250.00"
    assert refunds_waiting(browser) == [("1500.00", None, "1250.00")]


def test_a_cover_the_books_refuse_for_a_waiting_refund_is_refused_in_words(
    stripe_app, paid_by_stripe, conn, pmc, monkeypatch
):
    from pms.api import refunds as refund_api

    browser, _, answers, _ = stripe_app
    payment = paid_by_stripe
    answers[("POST", "/refunds")] = stripe_refund(payment, 20000, "pending")
    pending = ok(refund(browser, payment, "200.00"), 201)
    held = balance(conn, pmc.owners[0].account)
    draw_owner(conn, pmc.pmc_id, pmc.owners[0].account, f"draw/{uuid4()}", held, datetime.now(UTC))
    ok(stripe_report(browser, "refund.updated", stripe_refund(payment, 20000, "succeeded")))

    def refused_by_the_books(*_, **__):
        raise psycopg.errors.CheckViolation("trust: the books refuse this refund")

    monkeypatch.setattr(refund_api, "book_tenant", refused_by_the_books)
    cover = {"cover_shortfall": True, "request_id": str(uuid4())}
    refused(
        browser.post(f"/api/payments/{payment}/record", json=cover),
        409,
        "the books refuse this refund",
    )
    # Nothing covered or booked: the refund still waits for staff.
    assert balance(conn, pmc.owners[0].account) == 0
    assert conn.execute(
        "SELECT count(*) FROM trust_company_advances WHERE pmc_id = %s", (pmc.pmc_id,)
    ).fetchone() == (0,)
    waiting = ok(browser.get("/api/payments/waiting"))
    assert [(w["what"], w["refund_id"]) for w in waiting] == [("refund", pending["id"])]


def test_a_tenants_processing_fee_comes_back_last_from_the_company(
    stripe_app, conn, app_conn, pmc, lease
):
    browser, tenant_browser, answers, _ = stripe_app
    join_as_staff(browser, conn, app_conn, pmc)
    ok(
        browser.post("/api/payments/settings", json={"online": True, "ach_fee_payer": "tenant"}),
        204,
    )
    answers[("POST", "/checkout/sessions")] = {"id": CS, "url": "https://checkout.test/7"}
    join_as_tenant(tenant_browser, conn, app_conn, pmc)
    started = ok(
        tenant_browser.post(f"/api/payments/leases/{lease}/checkout", json={"amount": "100.00"}),
        201,
    )
    payment = started["id"]
    fee = conn.execute(
        "SELECT tenant_fee FROM trust_online_payments WHERE id = %s", (payment,)
    ).fetchone()[0]
    answers[("GET", f"/payment_intents/{PI}")] = {
        "latest_charge": {"balance_transaction": {"fee": 0}},
        "metadata": {"payment_id": payment},
    }
    answers[("GET", f"/checkout/sessions/{CS}")] = {"payment_intent": {"id": PI}}
    subject = {"id": CS, "client_reference_id": payment, "payment_intent": PI}
    ok(stripe_report(browser, "checkout.session.async_payment_succeeded", subject))
    # The company took its fees out of trust since: its fee account holds nothing.
    company = balance(conn, pmc.pmc_income)
    post(conn, pmc.pmc_id, f"out/{uuid4()}", [(pmc.pmc_income, pmc.operating_cash, company)])
    whole = Decimal("100.00") + fee
    refused(refund(browser, payment, str(whole)), 409, "record the company's deposit first")
    # Stripe refunds it all from its dashboard: the fee waits for the company's deposit.
    dashboard = {
        "id": "re_dash_7",
        "amount": int(whole * 100),
        "status": "succeeded",
        "payment_intent": PI,
        "metadata": {"payment_id": payment},
    }
    ok(stripe_report(browser, "refund.updated", dashboard))
    waiting = ok(browser.get("/api/payments/waiting"))
    assert [(w["what"], w["company_owes"]) for w in waiting] == [("refund fee", f"{fee}")]
    bank = waiting[0]["bank_account_id"]
    deposit = {"bank_account_id": bank, "amount": f"{fee}", "request_id": str(uuid4())}
    ok(browser.post("/api/payments/partner-fees/cover", json=deposit))
    assert ok(browser.get("/api/payments/waiting")) == []


def test_the_cover_staff_asked_for_is_made_when_stripe_says_the_refund_went_through(
    stripe_app, paid_by_stripe, conn, pmc
):
    browser, _, answers, _ = stripe_app
    payment = paid_by_stripe
    answers[("POST", "/refunds")] = stripe_refund(payment, 30000, "pending")
    pending = ok(refund(browser, payment, "300.00", cover_shortfall=True), 201)
    held = balance(conn, pmc.owners[0].account)
    draw_owner(conn, pmc.pmc_id, pmc.owners[0].account, f"draw/{uuid4()}", held, datetime.now(UTC))
    # Stripe's report names nobody: the cover is the staff member's who asked for it.
    ok(stripe_report(browser, "refund.updated", stripe_refund(payment, 30000, "succeeded")))
    assert balance(conn, pmc.owners[0].account) == 0
    staff = conn.execute(
        "SELECT recorded_by FROM trust_refunds WHERE id = %s", (pending["id"],)
    ).fetchone()[0]
    assert conn.execute(
        "SELECT amount, recorded_by, payment_key FROM trust_company_advances WHERE pmc_id = %s",
        (pmc.pmc_id,),
    ).fetchall() == [(Decimal("300.00"), staff, f"refund/{pending['id']}")]
    assert conn.execute("SELECT current_setting('trust.staff_id', true)").fetchone()[0] in (
        "",
        None,
    )


def owner_paid_by_stripe(browser, owner_browser, answers, app_conn, pmc, amount):
    """An owner's payment into their first property account through Stripe Checkout, paid."""
    join_as_owner(owner_browser, app_conn, pmc)
    answers[("POST", "/checkout/sessions")] = {"id": CS, "url": "https://checkout.test/o"}
    payment = ok(
        owner_browser.post(
            "/api/payments/owner/checkout",
            json={"account_id": pmc.owners[0].account, "amount": amount},
        ),
        201,
    )["id"]
    answers[("GET", f"/payment_intents/{PI}")] = {
        "amount": int(Decimal(amount) * 100),
        "latest_charge": {"balance_transaction": {"fee": 100}},
        "metadata": {"payment_id": payment},
    }
    answers[("GET", f"/checkout/sessions/{CS}")] = {"payment_intent": PI}
    subject = {"id": CS, "client_reference_id": payment, "payment_intent": PI}
    ok(stripe_report(browser, "checkout.session.async_payment_succeeded", subject))
    return payment


def test_an_owners_refund_waits_while_their_account_holds_too_little_and_a_part_dispute_on_it(
    stripe_app, conn, app_conn, pmc
):
    """docs/edge-cases.md P-061 and P-167, an owner's payment through Stripe keys."""
    browser, tenant_browser, answers, _ = stripe_app
    join_as_staff(browser, conn, app_conn, pmc)
    turn_on(browser)
    contribute(conn, pmc.pmc_id, pmc.owners[1].account, f"fund/{uuid4()}", "50.00")
    post(conn, pmc.pmc_id, f"fee/{uuid4()}", [(pmc.owners[1].account, pmc.pmc_income, "50.00")])
    account = pmc.owners[0].account
    payment = owner_paid_by_stripe(browser, tenant_browser, answers, app_conn, pmc, "400.00")
    answers[("POST", "/refunds")] = stripe_refund(payment, 30000, "pending")
    pending = ok(refund(browser, payment, "300.00"), 201)
    draw_owner(conn, pmc.pmc_id, account, f"draw/{uuid4()}", "300.00", datetime.now(UTC))
    said = stripe_refund(payment, 30000, "succeeded", pending["id"])
    ok(stripe_report(browser, "refund.updated", said))
    waiting = ok(browser.get("/api/payments/waiting"))
    assert [(w["what"], w["owner_id"], w["amount"]) for w in waiting] == [
        ("refund", str(pmc.owners[0].owner_id), "300.00")
    ]
    contribute(conn, pmc.pmc_id, account, f"back/{uuid4()}", "250.00")
    ok(browser.post(f"/api/payments/{payment}/record", json={}), 204)
    assert ok(browser.get("/api/payments/waiting")) == []
    assert balance(conn, account) == Decimal("50.00")
    # A dispute for $50.00 of it: only that comes back out of the owner's account.
    dispute = {
        "id": "du_owner",
        "payment_intent": PI,
        "amount": 5000,
        "status": "needs_response",
        "balance_transactions": [{"amount": -5000, "fee": 1500}],
    }
    ok(stripe_report(browser, "charge.dispute.created", dispute))
    assert balance(conn, account) == 0
    flagged = ok(browser.get("/api/today"))["part_disputes"]
    assert [(f["owner_id"], f["disputed"], f["paid"]) for f in flagged] == [
        (str(pmc.owners[0].owner_id), "50.00", "400.00")
    ]
    # A payment started and never paid isn't listed to refund.
    answers[("POST", "/checkout/sessions")] = {"id": f"{CS}x", "url": "https://checkout.test/x"}
    ok(
        tenant_browser.post(
            "/api/payments/owner/checkout", json={"account_id": account, "amount": "5.00"}
        ),
        201,
    )
    listed = ok(browser.get(f"/api/payments/refunds/owners/{pmc.owners[0].owner_id}"))
    assert [p["payment_id"] for p in listed] == [payment]


def test_a_refund_of_a_payment_waiting_on_a_hold_waits_behind_it(
    stripe_app, conn, app_conn, pmc, lease
):
    browser, tenant_browser, answers, _ = stripe_app
    join_as_staff(browser, conn, app_conn, pmc)
    turn_on(browser)
    answers[("POST", "/checkout/sessions")] = {"id": CS, "url": "https://checkout.test/h"}
    join_as_tenant(tenant_browser, conn, app_conn, pmc)
    payment = ok(
        tenant_browser.post(f"/api/payments/leases/{lease}/checkout", json={"amount": "400.00"}),
        201,
    )["id"]
    conn.execute(
        "INSERT INTO trust_payment_holds (pmc_id, lease_id, starts_on, reason)"
        " VALUES (%s, %s, %s, 'filed')",
        (pmc.pmc_id, lease, TODAY - DAY),
    )
    answers[("GET", f"/payment_intents/{PI}")] = {
        "latest_charge": {"balance_transaction": {"fee": 0}},
        "metadata": {"payment_id": payment},
    }
    subject = {"id": CS, "client_reference_id": payment, "payment_intent": PI}
    ok(stripe_report(browser, "checkout.session.async_payment_succeeded", subject))
    # Refunded in Stripe's dashboard while the payment waits on the hold: it waits behind it.
    ok(stripe_report(browser, "refund.updated", stripe_refund(payment, 10000, "succeeded")))
    assert [w["what"] for w in ok(browser.get("/api/payments/waiting"))] == ["payment"]
    owner = balance(conn, pmc.owners[0].account)
    ok(browser.post(f"/api/payments/{payment}/record", json={"past_hold": True}), 204)
    assert balance(conn, pmc.owners[0].account) == owner + Decimal("300.00")
    assert ok(browser.get("/api/payments/waiting")) == []


def test_a_part_return_an_owner_cant_cover_waits_until_the_company_covers_exactly_it(
    stripe_app, paid_by_stripe, conn, pmc, lease
):
    browser, _, _, _ = stripe_app
    payment = paid_by_stripe
    held = balance(conn, pmc.owners[0].account)
    draw_owner(conn, pmc.pmc_id, pmc.owners[0].account, f"draw/{uuid4()}", held, datetime.now(UTC))
    dispute = {
        "id": "du_short",
        "payment_intent": PI,
        "amount": 20000,
        "status": "needs_response",
        "balance_transactions": [{"amount": -20000, "fee": 1500}],
    }
    ok(stripe_report(browser, "charge.dispute.created", dispute))
    waiting = [w for w in ok(browser.get("/api/payments/waiting")) if w["what"] == "return"]
    assert [w["owner_short"] for w in waiting] == ["200.00"]
    cover = {"cover_shortfall": True, "request_id": str(uuid4())}
    ok(browser.post(f"/api/payments/{payment}/record", json=cover), 204)
    assert balance(conn, pmc.owners[0].account) == 0
    assert owed(conn, lease) == Decimal("200.00")
    assert conn.execute(
        "SELECT amount FROM trust_company_advances WHERE pmc_id = %s", (pmc.pmc_id,)
    ).fetchall() == [(Decimal("200.00"),)]


def part_return_owner_short(stripe_app, conn, app_conn, pmc, lease):
    """A $1,500.00 payment through Stripe, its owner's money drawn out, then a dispute for
    $1,400.00 of it, which waits for the owner's money. The payment."""
    browser = stripe_app[0]
    payment = pay_by_stripe(stripe_app, conn, app_conn, pmc, lease, "1500.00")
    held = balance(conn, pmc.owners[0].account)
    draw_owner(conn, pmc.pmc_id, pmc.owners[0].account, f"draw/{uuid4()}", held, datetime.now(UTC))
    ok(stripe_report(browser, "charge.dispute.created", part_dispute()))
    return payment


def part_dispute():
    """A dispute for $1,400.00 of the $1,500.00 payment PI paid."""
    return {
        "id": "du_gone",
        "payment_intent": PI,
        "amount": 140000,
        "status": "needs_response",
        "balance_transactions": [{"amount": -140000, "fee": 1500}],
    }


def returns_waiting(browser):
    waiting = ok(browser.get("/api/payments/waiting"))
    return [(w["owner_short"], w["books_hold"]) for w in waiting if w["what"] == "return"]


def test_a_part_return_the_books_no_longer_hold_shows_no_owner_short(
    stripe_app, conn, app_conn, pmc, lease
):
    browser = stripe_app[0]
    part_return_owner_short(stripe_app, conn, app_conn, pmc, lease)
    # The disputed 1,400.00: the payment's 250.00 of prepaid rent, then 1,150.00 of the owner's.
    assert returns_waiting(browser) == [("1150.00", None)]
    # The prepaid rent went back to the tenant at move-out: the books no longer hold all that
    # came back, so no shortfall is shown for the company to cover, and it says so (P-181).
    assert moved_out(browser, lease)["prepaid_returned"] == "250.00"
    assert returns_waiting(browser) == [(None, "1250.00")]


# --- a refund or a part return of more than the books still hold of a payment (P-181) ----------

# The books hold $1,250.00 of the $1,500.00 payment once its prepaid rent went back at move-out.
BOOKS_HOLD = (
    "the books hold $1,250.00 of this payment to give back: the rest of its prepaid rent was used"
    " elsewhere since"
)


def books_unchanged(conn, pmc):
    """What a refusal must leave as it was: every posting of the company, and its advances."""
    return conn.execute(
        "SELECT (SELECT count(*) FROM pgledger_transfers AS t JOIN trust_ledger_accounts AS a"
        "        ON a.ledger_account_id = t.to_account_id WHERE a.pmc_id = %(pmc)s),"
        "       (SELECT count(*) FROM trust_company_advances WHERE pmc_id = %(pmc)s),"
        "       (SELECT count(*) FROM trust_charges WHERE pmc_id = %(pmc)s)",
        {"pmc": pmc.pmc_id},
    ).fetchone()


@pytest.mark.parametrize("cover", [False, True], ids=["try again", "cover the shortfall"])
def test_staff_booking_a_refund_the_books_no_longer_hold_are_told_why_and_nothing_moves(
    stripe_app, conn, app_conn, pmc, lease, cover
):
    browser = stripe_app[0]
    payment, _ = refund_owner_short(stripe_app, conn, app_conn, pmc, lease)
    moved_out(browser, lease)
    before = books_unchanged(conn, pmc)
    body = {"cover_shortfall": True, "request_id": str(uuid4())} if cover else {}
    refused(browser.post(f"/api/payments/{payment}/record", json=body), 409, BOOKS_HOLD)
    assert books_unchanged(conn, pmc) == before
    assert refunds_waiting(browser) == [("1500.00", None, "1250.00")]


@pytest.mark.parametrize("cover", [False, True], ids=["try again", "cover the shortfall"])
def test_staff_recording_a_part_return_the_books_no_longer_hold_are_told_why_and_nothing_moves(
    stripe_app, conn, app_conn, pmc, lease, cover
):
    browser = stripe_app[0]
    payment = part_return_owner_short(stripe_app, conn, app_conn, pmc, lease)
    moved_out(browser, lease)
    before = books_unchanged(conn, pmc)
    body = {"cover_shortfall": True, "request_id": str(uuid4())} if cover else {}
    refused(browser.post(f"/api/payments/{payment}/record", json=body), 409, BOOKS_HOLD)
    assert books_unchanged(conn, pmc) == before
    assert returns_waiting(browser) == [(None, "1250.00")]


def stripe_refunds_list(payment, cents, refund_id):
    return {"object": "list", "data": [stripe_refund(payment, cents, "succeeded", refund_id)]}


@pytest.mark.parametrize("kind", ["refund.updated", "charge.refunded"])
def test_stripe_saying_a_refund_succeeded_after_the_books_gave_its_prepaid_rent_back_is_kept(
    stripe_app, conn, app_conn, pmc, lease, kind
):
    """Stripe's report is acknowledged and kept, so it isn't sent again for days; nothing moves,
    and the refund waits on Banking saying why."""
    browser, _, answers, _ = stripe_app
    payment = pay_by_stripe(stripe_app, conn, app_conn, pmc, lease, "1500.00")
    answers[("POST", "/refunds")] = stripe_refund(payment, 150000, "pending")
    pending = ok(refund(browser, payment, "1500.00"), 201)
    moved_out(browser, lease)
    before = books_unchanged(conn, pmc)
    if kind == "charge.refunded":
        answers[("GET", "/refunds")] = stripe_refunds_list(payment, 150000, pending["id"])
        subject = {"id": "ch_test_1", "object": "charge", "payment_intent": PI}
    else:
        subject = stripe_refund(payment, 150000, "succeeded", pending["id"])
    for _ in range(2):  # again: nothing more
        assert ok(stripe_report(browser, kind, subject)) == {"recorded": True}
    assert conn.execute(
        "SELECT outcome FROM trust_refund_outcomes WHERE refund_id = %s", (pending["id"],)
    ).fetchall() == [("succeeded",)]
    assert books_unchanged(conn, pmc) == before
    assert refunds_waiting(browser) == [("1500.00", None, "1250.00")]


def test_stripe_saying_part_of_a_payment_came_back_after_its_prepaid_rent_went_back_is_kept(
    stripe_app, conn, app_conn, pmc, lease
):
    browser = stripe_app[0]
    payment = pay_by_stripe(stripe_app, conn, app_conn, pmc, lease, "1500.00")
    moved_out(browser, lease)
    owner = balance(conn, pmc.owners[0].account)
    for _ in range(2):  # again: nothing more
        report = stripe_report(browser, "charge.dispute.created", part_dispute())
        assert ok(report) == {"recorded": True}
    assert conn.execute(
        "SELECT returned_amount FROM trust_online_payment_events"
        " WHERE payment_id = %s AND kind = 'returned'",
        (payment,),
    ).fetchall() == [(Decimal("1400.00"),)]
    # Nothing came off the lease or the owner's account: the return waits, saying why.
    assert balance(conn, pmc.owners[0].account) == owner
    assert f"bounce/payment/{payment}" not in posted_keys(conn, pmc)
    assert returns_waiting(browser) == [(None, "1250.00")]


def posted_keys(conn, pmc):
    return {
        key
        for (key,) in conn.execute(
            "SELECT idempotency_key FROM trust_idempotency_keys WHERE pmc_id = %s", (pmc.pmc_id,)
        ).fetchall()
    }


def test_the_nightly_look_up_keeps_a_refund_the_books_no_longer_hold(
    stripe_app, conn, app_conn, pmc, lease
):
    from pms import look_ups

    browser, _, answers, _ = stripe_app
    payment = pay_by_stripe(stripe_app, conn, app_conn, pmc, lease, "1500.00")
    answers[("POST", "/refunds")] = stripe_refund(payment, 150000, "pending")
    pending = ok(refund(browser, payment, "1500.00"), 201)
    moved_out(browser, lease)
    before = books_unchanged(conn, pmc)
    answers[("GET", "/refunds/re_test_1")] = stripe_refund(
        payment, 150000, "succeeded", pending["id"]
    )
    resolver = payments.Resolver(payments.StripePartner("sk_test_not_real", SECRET))
    looked = look_ups.look_up_waiting(conn, resolver, [pmc.pmc_id], now=datetime.now(UTC) + 8 * DAY)
    # Recorded, so it isn't asked again every night; nothing moved, and it waits saying why.
    assert (looked.asked, looked.recorded) == (1, 1)
    assert conn.execute(
        "SELECT outcome FROM trust_refund_outcomes WHERE refund_id = %s", (pending["id"],)
    ).fetchall() == [("succeeded",)]
    assert books_unchanged(conn, pmc) == before
    assert refunds_waiting(browser) == [("1500.00", None, "1250.00")]
