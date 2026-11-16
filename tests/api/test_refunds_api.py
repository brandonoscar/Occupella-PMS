"""Refunds through the API (src/pms/api/refunds.py, migration 20261116000100; the founder, 2026-11-15):
staff refund a payment that came in online, all or part, the partner refunds it through the keys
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
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from helpers import (
    add_nsf_fee_policy,
    add_unit,
    balance,
    charge,
    contribute,
    draw_owner,
    open_lease,
    post,
    staff_named,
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
