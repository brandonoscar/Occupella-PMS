"""Fees the company gives back, through the API (migration 20261116000220, GitHub issue #1;
docs/edge-cases.md M-153): a lease's end gives back by itself what it credited of a fee the
company keeps that the tenant had paid in full, as their prepaid rent; once the company took its
fees out of trust, it waits, the lease's page says so (GET /api/rent/leases/<id>/company-fees-back)
and staff give it back there (POST), the company's own deposit of what its fee account is short
going in first."""

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from helpers import (
    add_tenant,
    add_unit,
    approve,
    bank_sums,
    make_pmc,
    open_lease,
    withdraw_pmc_fees,
)
from people import join_as_owner, join_as_staff, join_as_tenant

from pms.api import rent

JAN_1 = date(2026, 1, 1)


def ok(answer, status=200):
    assert answer.status_code == status, answer.text
    return None if status == 204 else answer.json()


def send(client, path, **body):
    return client.post(path, json=json.loads(json.dumps(body, default=str)))


def lease_with_its_package_paid(conn, pmc):
    """A $1,000.00 lease with a $30.00 package the company keeps, both charged for January, the
    package paid in full on January 5."""
    prop = pmc.owners[0].property_id
    tenant = add_tenant(conn, pmc.pmc_id, prop, "Tenant A")
    unit = add_unit(conn, pmc.pmc_id, prop, "Unit A")
    lease = open_lease(conn, pmc.pmc_id, unit, date(2025, 12, 1), None, "1000.00", [tenant])
    kind = conn.execute(
        "INSERT INTO trust_charge_types (pmc_id, name) VALUES (%s, 'Package') RETURNING id",
        (pmc.pmc_id,),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO trust_charge_type_payees (pmc_id, charge_type_id, payee)"
        " VALUES (%s, %s, 'company')",
        (pmc.pmc_id, kind),
    )
    conn.execute(
        "INSERT INTO trust_recurring_charges (pmc_id, lease_id, kind, amount, memo, starts_on,"
        " charge_type_id) VALUES (%s, %s, 'fee', 30.00, 'Package', %s, %s)",
        (pmc.pmc_id, lease, JAN_1, kind),
    )
    conn.execute("SELECT trust_charge_rent_due(%s, %s)", (pmc.pmc_id, JAN_1))
    conn.execute("SELECT trust_charge_recurring_due(%s, %s)", (pmc.pmc_id, JAN_1))
    fee = conn.execute(
        "SELECT id FROM trust_charges WHERE lease_id = %s AND kind = 'fee'", (lease,)
    ).fetchone()[0]
    with conn.transaction():
        rent.record_payment(
            conn,
            pmc.pmc_id,
            lease,
            uuid.uuid4(),
            Decimal("30.00"),
            date(2026, 1, 5),
            chosen=[(fee, Decimal("30.00"))],
        )
    return lease, tenant


@pytest.fixture
def staff(client, conn, app_conn, pmc):
    return join_as_staff(client, conn, app_conn, pmc)


def prepaid_of(conn, tenant):
    return conn.execute(
        "SELECT coalesce(sum(b.balance), 0) FROM trust_ledger_accounts AS a"
        " JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id"
        " WHERE a.tenant_id = %s AND a.kind = 'prepaid_rent'",
        (tenant,),
    ).fetchone()[0]


def test_ending_the_lease_gives_the_fee_back_by_itself(client, conn, staff, pmc):
    lease, tenant = lease_with_its_package_paid(conn, pmc)

    ok(send(client, f"/api/move-out/{lease}/end", ends_on="2026-01-15"), 204)

    assert prepaid_of(conn, tenant) == Decimal("15.48")
    assert ok(client.get(f"/api/rent/leases/{lease}/company-fees-back")) == {
        "owed": "0.00",
        "held": "0.00",
        "short": "0.00",
        "deposited": "0.00",
    }
    ledger = ok(client.get(f"/api/leases/{lease}/ledger"))
    assert [(line["kind"], line["paid"]) for line in ledger["lines"]][-1] == (
        "fee given back",
        "-15.48",
    )
    assert ledger["balance"] == "483.87"


def test_what_waits_is_given_back_with_the_companys_deposit_first_once(client, conn, staff, pmc):
    lease, tenant = lease_with_its_package_paid(conn, pmc)
    withdraw_pmc_fees(conn, pmc.pmc_id, pmc.operating_bank_id, "fees-1", "25.00", datetime.now(UTC))
    ok(send(client, f"/api/move-out/{lease}/end", ends_on="2026-01-15"), 204)
    path = f"/api/rent/leases/{lease}/company-fees-back"

    assert ok(client.get(path)) == {
        "owed": "15.48",
        "held": "5.00",
        "short": "10.48",
        "deposited": "0.00",
    }
    request_id = uuid.uuid4()
    done = ok(send(client, path, request_id=request_id), 201)
    again = ok(send(client, path, request_id=request_id), 201)

    assert done == again == {"owed": "0.00", "held": "0.00", "short": "0.00", "deposited": "10.48"}
    assert prepaid_of(conn, tenant) == Decimal("15.48")
    assert rent.balances(conn, [pmc.pmc_income])[pmc.pmc_income] == Decimal("0.00")
    assert conn.execute(
        "SELECT count(*) FROM trust_company_fee_givebacks WHERE lease_id = %s AND recorded_by = %s",
        (lease, staff.person_id),
    ).fetchone() == (1,)
    # Nothing owed back, another request deposits nothing.
    assert ok(send(client, path, request_id=uuid.uuid4()), 201)["deposited"] == "0.00"
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def test_what_is_held_is_given_back_with_no_deposit(client, conn, staff, pmc):
    lease, tenant = lease_with_its_package_paid(conn, pmc)
    withdraw_pmc_fees(conn, pmc.pmc_id, pmc.operating_bank_id, "fees-1", None, datetime.now(UTC))
    ok(send(client, f"/api/move-out/{lease}/end", ends_on="2026-01-15"), 204)
    # More of the company's fees come in: the account holds what is owed back again.
    conn.execute(
        "SELECT trust_post_transfers(%s, 'more fees', ARRAY[(%s, %s, 20.00)::transfer_request])",
        (pmc.pmc_id, pmc.operating_cash, pmc.pmc_income),
    )

    done = ok(
        send(client, f"/api/rent/leases/{lease}/company-fees-back", request_id=uuid.uuid4()), 201
    )

    assert done["deposited"] == "0.00" and done["owed"] == "0.00"
    assert prepaid_of(conn, tenant) == Decimal("15.48")


def test_a_lease_of_another_company_is_not_found(client, conn, staff, pmc):
    theirs = make_pmc(conn)
    lease, _ = lease_with_its_package_paid(conn, theirs)

    assert client.get(f"/api/rent/leases/{lease}/company-fees-back").status_code == 404
    answer = send(client, f"/api/rent/leases/{lease}/company-fees-back", request_id=uuid.uuid4())
    assert answer.status_code == 404


@pytest.mark.parametrize("body", [{}, {"request_id": "soon"}, {"request_id": None}])
def test_a_give_back_asked_badly_is_refused(client, conn, staff, pmc, body):
    lease, _ = lease_with_its_package_paid(conn, pmc)

    answer = client.post(f"/api/rent/leases/{lease}/company-fees-back", json=body)

    assert answer.status_code == 422, answer.text


@pytest.mark.parametrize("caller", ["nobody", "owner", "tenant"])
def test_only_staff_see_or_give_back_the_companys_fees(client, conn, app_conn, pmc, caller):
    lease, _ = lease_with_its_package_paid(conn, pmc)
    if caller == "owner":
        join_as_owner(client, app_conn, pmc)
    elif caller == "tenant":
        join_as_tenant(client, conn, app_conn, pmc)
    path = f"/api/rent/leases/{lease}/company-fees-back"

    answers = [client.get(path), send(client, path, request_id=uuid.uuid4())]

    assert [a.status_code for a in answers] == [401 if caller == "nobody" else 403] * 2


def test_a_custom_role_without_rent_gives_nothing_back(
    client, other_client, conn, app_conn, staff, pmc
):
    lease, _ = lease_with_its_package_paid(conn, pmc)
    clerk = join_as_staff(other_client, conn, app_conn, pmc, name="Clerk 2", roles=[])
    role = ok(client.post("/api/custom-roles", json={"name": "Bills", "areas": ["bills"]}), 201)
    given = client.post(
        f"/api/custom-roles/{role['id']}/staff",
        json={"staff_id": str(clerk.person_id), "granted": True},
    )
    assert given.status_code == 204, given.text

    answer = send(
        other_client, f"/api/rent/leases/{lease}/company-fees-back", request_id=uuid.uuid4()
    )

    assert answer.status_code == 403, answer.text
    assert ok(other_client.get(f"/api/rent/leases/{lease}/company-fees-back"))["owed"] == "0.00"


def test_a_give_back_into_a_period_already_closed_is_refused_in_words(
    client, conn, staff, pmc, monkeypatch
):
    lease, tenant = lease_with_its_package_paid(conn, pmc)
    withdraw_pmc_fees(conn, pmc.pmc_id, pmc.operating_bank_id, "fees-1", None, datetime.now(UTC))
    ok(send(client, f"/api/move-out/{lease}/end", ends_on="2026-01-15"), 204)
    cash = -rent.balances(conn, [pmc.operating_cash])[pmc.operating_cash]
    approve(
        conn,
        pmc.pmc_id,
        pmc.operating_bank_id,
        date(2025, 12, 1),
        date.today() - timedelta(days=2),
        str(cash),
    )
    # The company's day behind the month-end approved since (a company far behind UTC, late in
    # its evening): what it would give back is dated in the closed period.
    monkeypatch.setattr(rent, "today", lambda conn, pmc_id: date.today() - timedelta(days=5))

    answer = send(client, f"/api/rent/leases/{lease}/company-fees-back", request_id=uuid.uuid4())

    assert answer.status_code == 409, answer.text
    assert answer.json()["detail"] == (
        "that day is in a period already reconciled and closed: date it in the next open one"
    )
    assert prepaid_of(conn, tenant) == Decimal("0.00")
