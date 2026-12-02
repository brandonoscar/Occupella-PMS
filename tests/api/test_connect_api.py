"""Stripe Connect through the API (src/pms/api/connect.py, docs/adr/0014-stripe-connect.md): an
admin connects the company's own Stripe account through the platform's onboarding; its tenants pay
by bank or card and its owners add money by either, each a direct charge carrying Occupella's fee,
which leaves trust from the company's fee account with Stripe's, never from an owner's; a card
dispute is recorded as a return, and one the company wins puts the payment back; the platform's
one webhook maps each report's account to its company. Every key here is made up, and spelled in
pieces so no secret scanner mistakes it for one."""

import dataclasses
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import (
    acting_as,
    add_unit,
    balance,
    bank_sums,
    charge,
    contribute,
    hold_payments,
    in_background,
    make_pmc,
    open_account,
    open_lease,
    post,
    release_hold,
    wait_until_blocked,
)
from people import join_as_owner, join_as_staff, join_as_tenant, tenant_of

from pms import autopay, autopay_homes, connect, deployment, nightly, payments
from pms.api import Settings, create_app, disputes
from pms.api import connect as connect_api
from pms.api import online_payments as op

TODAY = datetime.now(UTC).date()
DAY = timedelta(days=1)
PLATFORM_TEST_KEY = "sk_" + "test_" + "SyntheticPlatform0000A1b2"
PLATFORM_LIVE_KEY = "sk_" + "live_" + "SyntheticPlatform0000Z9y8"
CONNECT_WEBHOOK = "whsec_" + "SyntheticConnect000000001"


@pytest.fixture
def settings(database_url):
    return Settings(
        database_url=database_url,
        public_url="http://testserver",
        cookie_secure=False,
        payments="fake",
        connect="fake",
    )


@pytest.fixture
def staff(client, conn, app_conn, pmc):
    return join_as_staff(client, conn, app_conn, pmc)


@pytest.fixture
def tenant_client(settings):
    with TestClient(create_app(settings)) as browser:
        yield browser


@pytest.fixture
def owner_client(settings):
    with TestClient(create_app(settings)) as browser:
        yield browser


@pytest.fixture
def lease(conn, pmc):
    """A lease of the PMC's first owner's property, 1,200.00 owed."""
    unit = add_unit(conn, pmc.pmc_id, pmc.owners[0].property_id)
    made = open_lease(
        conn, pmc.pmc_id, unit, TODAY - 60 * DAY, None, "1200.00", [tenant_of(conn, pmc)]
    )
    charge(conn, pmc.pmc_id, made, TODAY - 10 * DAY, "1200.00")
    return made


@pytest.fixture
def tenant(tenant_client, conn, app_conn, pmc, lease):
    return join_as_tenant(tenant_client, conn, app_conn, pmc)


def ok(answer, status=200):
    assert answer.status_code == status, answer.text
    return answer.json() if answer.content else None


def refused(answer, status, detail=None):
    assert answer.status_code == status, answer.text
    if detail is not None:
        assert answer.json()["detail"] == detail


def turn_on(client, payer="company"):
    ok(client.post("/api/payments/settings", json={"online": True, "ach_fee_payer": payer}), 204)


# The last four of the company's operating trust account's own number, and of the bank its
# Stripe account pays out to: alike, so payments go through it (docs/edge-cases.md P-169).
LAST4 = "4321"
BANKS = "/api/payments/connect/banks"


def first(client):
    """The company's operating trust bank account's Stripe account, as Company setup lists it."""
    return ok(client.get("/api/payments/connect"))["banks"][0]


def at_bank(pmc, path):
    return f"{BANKS}/{pmc.operating_bank_id}{path}"


def connect_company(client, outcome="finished", payout=LAST4):
    """An admin records the operating trust account's last four, presses Connect Stripe on its
    page and finishes onboarding on the fake platform's page, which says Stripe pays out to
    `payout` (None: Stripe doesn't show where)."""
    bank = first(client)["bank_account_id"]
    ok(client.post(f"{BANKS}/{bank}/last-four", json={"last4": LAST4}))
    url = ok(client.post(f"{BANKS}/{bank}/start", json={}))["url"]
    assert url.startswith("http://testserver/pay/fake-connect#fake_acct_")
    account = url.split("#", 1)[1]
    body = {"outcome": outcome} if payout is None else {"outcome": outcome, "payout_last4": payout}
    ok(client.post(f"/api/payments/connect/fake/accounts/{account}", json=body), 204)
    return account


def fund_company(conn, pmc, amount="50.00"):
    """The company's fee account holds some earned fees, so the costs it pays don't wait."""
    post(
        conn, pmc.pmc_id, f"fees/{uuid4()}", [(pmc.operating_cash, pmc.pmc_income, Decimal(amount))]
    )


def pay(tenant_client, lease, amount, method):
    return ok(
        tenant_client.post(
            f"/api/payments/connect/leases/{lease}/checkout",
            json={"amount": amount, "method": method},
        ),
        201,
    )


def says(client, payment, outcome, status=200):
    return ok(
        client.post(f"/api/payments/connect/fake/payments/{payment}", json={"outcome": outcome}),
        status,
    )


# --- Company setup ------------------------------------------------------------------------------


def test_an_admin_connects_the_companys_stripe_account_and_its_payments_go_through_it(
    client, conn, staff, pmc
):
    shown = ok(client.get("/api/payments/connect"))
    bank = shown["banks"][0]
    assert (shown["offered"], shown["platform"], bank["connected"], bank["using"]) == (
        True,
        "fake_connect",
        False,
        False,  # nothing goes through Connect until it connects; the fake partner takes them
    )
    assert [b["bank_account_id"] for b in shown["banks"]] == [str(pmc.operating_bank_id)]
    assert shown["fees"] == [
        {"method": "ach", "words": "$0.50"},
        {"method": "card", "words": "$0.50"},
    ]
    # Onboarding left wanting: connected, but no charge goes through it yet.
    account = connect_company(client, "wanting")
    shown = first(client)
    assert (shown["connected"], shown["charges_enabled"]) == (True, False)
    assert shown["requirements_due"] == ["external_account"]
    assert shown["account_ends"] == account[-4:]
    assert (shown["bank_last4"], shown["payout_last4"], shown["payout_ok"]) == (LAST4, LAST4, True)
    # Back to Stripe's onboarding: the same account, a new link; finished, it takes charges.
    again = ok(client.post(at_bank(pmc, "/start"), json={}))["url"]
    assert again.endswith(account)
    ok(
        client.post(f"/api/payments/connect/fake/accounts/{account}", json={"outcome": "finished"}),
        204,
    )
    shown = first(client)
    assert (shown["charges_enabled"], shown["payouts_enabled"], shown["using"]) == (
        True,
        True,
        True,
    )
    assert shown["why_not"] is None
    assert shown["connected_by"] == "Staff 1"
    assert ok(client.get("/api/payments/settings"))["partner"] == "fake_connect"
    # Nothing on the company's rows names a key; one account, one row.
    rows = conn.execute(
        "SELECT account_id, partner, livemode, recorded_by, bank_account_id"
        " FROM trust_connected_accounts WHERE pmc_id = %s",
        (pmc.pmc_id,),
    ).fetchall()
    assert rows == [(account, "fake_connect", False, staff.person_id, pmc.operating_bank_id)]
    # Its own page shows the same; refresh asks the fake platform nothing; disconnected, the
    # server's partner holds again.
    assert ok(client.get(at_bank(pmc, ""))) == first(client)
    assert ok(client.post(at_bank(pmc, "/refresh"), json={}))["using"] is True
    ok(client.post(at_bank(pmc, "/disconnect"), json={}), 204)
    shown = first(client)
    assert (shown["connected"], shown["using"], shown["payout_ok"]) == (False, False, False)
    assert ok(client.get("/api/payments/settings"))["partner"] == "fake"


def test_only_an_admin_connects_and_only_staff_see_it(
    client, other_client, conn, app_conn, pmc, staff
):
    clerk = TestClient(other_client.app)
    join_as_staff(clerk, conn, app_conn, pmc, name="Clerk", roles=())
    assert ok(clerk.get("/api/payments/connect"))["may_change"] is False
    refused(
        clerk.post(at_bank(pmc, "/start"), json={}),
        403,
        "Only an admin can connect or disconnect the company's Stripe account.",
    )
    connect_company(client)
    refused(clerk.post(at_bank(pmc, "/disconnect"), json={}), 403)
    # The clerk still chooses who pays the card fee (Company setup's area, setup).
    ok(clerk.post("/api/payments/connect/card-fees", json={"card_fee_payer": "tenant"}), 204)
    # No session, or a tenant's, sees nothing.
    with TestClient(client.app) as nobody:
        refused(nobody.get("/api/payments/connect"), 401)
        refused(nobody.post(at_bank(pmc, "/start"), json={}), 401)
    owner_browser = TestClient(other_client.app)
    join_as_owner(owner_browser, app_conn, pmc)
    refused(owner_browser.get("/api/payments/connect"), 403)
    refused(
        owner_browser.post("/api/payments/connect/card-fees", json={"card_fee_payer": "tenant"}),
        403,
    )


def test_card_fees_are_the_companys_until_it_chooses_and_each_state_rule_shows(
    client, conn, staff, pmc
):
    assert ok(client.get("/api/payments/connect"))["card_fee_payer"] == "company"
    refused(client.post("/api/payments/connect/card-fees", json={"card_fee_payer": "owner"}), 422)
    refused(client.post("/api/payments/connect/card-fees", json={}), 422)
    ok(client.post("/api/payments/connect/card-fees", json={"card_fee_payer": "tenant"}), 204)
    ok(client.post("/api/payments/connect/card-fees", json={"card_fee_payer": "tenant"}), 204)
    count = conn.execute(
        "SELECT count(*) FROM trust_card_fee_settings WHERE pmc_id = %s", (pmc.pmc_id,)
    ).fetchone()
    assert count == (1,)  # the same again writes nothing
    for owner, state in zip(pmc.owners, ("CT", "CO"), strict=True):
        conn.execute(
            "INSERT INTO trust_property_addresses (pmc_id, property_id, line_1, city, state, zip)"
            " VALUES (%s, %s, '1 Synthetic Way', 'Demo City', %s, '00001')",
            (pmc.pmc_id, owner.property_id, state),
        )
    # A property in a state with no surcharge rule found says nothing of one.
    texas = conn.execute(
        "INSERT INTO trust_properties (pmc_id, display_name) VALUES (%s, 'Property TX')"
        " RETURNING id",
        (pmc.pmc_id,),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO trust_property_addresses (pmc_id, property_id, line_1, city, state, zip)"
        " VALUES (%s, %s, '2 Synthetic Way', 'Demo City', 'TX', '00002')",
        (pmc.pmc_id, texas),
    )
    rules = ok(client.get("/api/payments/connect"))["rules"]
    assert [(r["state"], r["card"]) for r in rules] == [("CO", "capped"), ("CT", "banned")]
    assert "2%" in rules[0]["says"] and "HB25-1090" in rules[0]["says"]


def test_a_server_without_a_platform_offers_no_connect(database_url, conn, app_conn, pmc):
    plain = Settings(database_url=database_url, public_url="http://testserver", cookie_secure=False)
    with TestClient(create_app(plain)) as browser:
        join_as_staff(browser, conn, app_conn, pmc)
        shown = ok(browser.get("/api/payments/connect"))
        assert (shown["offered"], shown["platform"]) == (False, None)
        refused(
            browser.post(at_bank(pmc, "/start"), json={}),
            404,
            "This server doesn't offer Stripe Connect.",
        )
        refused(
            browser.post(
                "/api/payments/connect/webhook",
                content=b"{}",
                headers={"content-type": "application/json"},
            ),
            404,
        )
        refused(browser.get("/api/payments/connect/fake/payments/" + str(uuid4())), 404)


# --- a tenant pays --------------------------------------------------------------------------------


def test_a_tenant_pays_by_bank_and_the_fees_leave_trust_from_the_companys_account(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    # Before the company connects, the lease's payments don't go through Connect.
    assert ok(tenant_client.get(f"/api/payments/connect/leases/{lease}"))["connect"] is False
    refused(
        tenant_client.post(
            f"/api/payments/connect/leases/{lease}/checkout",
            json={"amount": "100.00", "method": "ach"},
        ),
        409,
        "This company takes payments through its own Stripe keys: pay by bank on Pay online.",
    )
    connect_company(client)
    fund_company(conn, pmc)
    methods = ok(tenant_client.get(f"/api/payments/connect/leases/{lease}?amount=1200.00"))
    assert methods["connect"] is True
    assert [(m["method"], m["fee_payer"], m["tenant_fee"]) for m in methods["methods"]] == [
        ("ach", "company", "0.00"),
        ("card", "company", "0.00"),
    ]
    started = pay(tenant_client, lease, "1200.00", "ach")
    assert started["url"] == f"http://testserver/pay/fake-connect-pay#{started['id']}"
    page = ok(tenant_client.get(f"/api/payments/connect/fake/payments/{started['id']}"))
    assert (page["method"], page["total"], page["platform_fee"], page["status"]) == (
        "ach",
        "1200.00",
        "0.50",
        "started",
    )
    owner_before = balance(conn, pmc.owners[0].account)
    company_before = balance(conn, pmc.pmc_income)
    assert says(tenant_client, started["id"], "paid") == {"recorded": True}
    assert says(tenant_client, started["id"], "paid") == {"recorded": True}  # once
    # The owner gets the whole payment; Stripe's 5.00 and Occupella's 0.50 leave from the
    # company's account.
    assert balance(conn, pmc.owners[0].account) - owner_before == Decimal("1200.00")
    assert company_before - balance(conn, pmc.pmc_income) == Decimal("5.50")
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}
    recorded = conn.execute(
        "SELECT method, platform_fee, partner FROM trust_online_payments WHERE id = %s",
        (started["id"],),
    ).fetchone()
    assert recorded == ("ach", Decimal("0.50"), "fake_connect")


def test_a_tenant_pays_by_card_the_fee_on_top_where_allowed_and_never_more_than_3_percent(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    fund_company(conn, pmc)
    ok(client.post("/api/payments/connect/card-fees", json={"card_fee_payer": "tenant"}), 204)
    methods = ok(tenant_client.get(f"/api/payments/connect/leases/{lease}?amount=1000.00"))
    card = methods["methods"][1]
    # Stripe's 29.30 and Occupella's 0.50, grossed up, top 3% of 1,000.00: the tenant pays 30.00.
    assert (card["fee_payer"], card["tenant_fee"], card["total"]) == ("tenant", "30.00", "1030.00")
    # Autopay by card: the company's, whatever it chose.
    assert methods["autopay"][1]["fee_payer"] == "company"
    assert methods["autopay"][1]["why_company"] == "a card fee on autopay is the company's"
    started = pay(tenant_client, lease, "1000.00", "card")
    row = conn.execute(
        "SELECT tenant_fee, fee_payer, platform_fee FROM trust_online_payments WHERE id = %s",
        (started["id"],),
    ).fetchone()
    assert row == (Decimal("30.00"), "tenant", Decimal("0.50"))
    company_before = balance(conn, pmc.pmc_income)
    says(tenant_client, started["id"], "paid")
    # In: the tenant's 30.00. Out: Stripe's 2.9% + 0.30 on 1,030.00 (30.17) and Occupella's
    # 0.50; the company pays the 0.67 the cap left.
    assert balance(conn, pmc.pmc_income) - company_before == Decimal("-0.67")
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def test_a_state_that_bans_a_card_surcharge_makes_the_card_fee_the_companys(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    ok(client.post("/api/payments/connect/card-fees", json={"card_fee_payer": "tenant"}), 204)
    conn.execute(
        "INSERT INTO trust_property_addresses (pmc_id, property_id, line_1, city, state, zip)"
        " VALUES (%s, %s, '1 Synthetic Way', 'Demo City', 'MA', '00001')",
        (pmc.pmc_id, pmc.owners[0].property_id),
    )
    card = ok(tenant_client.get(f"/api/payments/connect/leases/{lease}?amount=500.00"))["methods"][
        1
    ]
    assert (card["fee_payer"], card["tenant_fee"]) == ("company", "0.00")
    assert card["why_company"].startswith("Massachusetts General Laws")


def test_what_isnt_a_payment_is_refused(client, tenant_client, staff, tenant, lease):
    turn_on(client)
    connect_company(client)
    url = f"/api/payments/connect/leases/{lease}/checkout"
    refused(tenant_client.post(url, json={"amount": "100.00", "method": "cash"}), 422)
    refused(tenant_client.post(url, json={"amount": "0", "method": "ach"}), 422)
    refused(tenant_client.post(url, json={"amount": "1.001", "method": "ach"}), 422)
    refused(tenant_client.post(url, json={"method": "ach"}), 422)
    refused(
        tenant_client.post(url, json={"amount": "10000.01", "method": "card"}),
        422,
        "A card payment is $10,000.00 at most: pay more by bank.",
    )
    refused(tenant_client.get(f"/api/payments/connect/leases/{lease}?amount=-1"), 422)
    # Another lease reads as not found; staff and nobody can't pay as a tenant.
    refused(
        tenant_client.post(
            f"/api/payments/connect/leases/{uuid4()}/checkout",
            json={"amount": "1.00", "method": "ach"},
        ),
        404,
    )
    refused(client.post(url, json={"amount": "1.00", "method": "ach"}), 403)
    with TestClient(client.app) as nobody:
        refused(nobody.post(url, json={"amount": "1.00", "method": "ach"}), 401)
        refused(nobody.get(f"/api/payments/connect/leases/{lease}"), 401)


def test_a_card_dispute_is_a_return_with_its_fee_and_one_won_puts_the_payment_back(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    fund_company(conn, pmc, "100.00")
    started = pay(tenant_client, lease, "1000.00", "card")
    # A dispute before the payment is paid: nothing to return yet, Stripe sends it again.
    refused(
        tenant_client.post(
            f"/api/payments/connect/fake/payments/{started['id']}", json={"outcome": "disputed"}
        ),
        409,
    )
    says(tenant_client, started["id"], "paid")
    owner_after_paid = balance(conn, pmc.owners[0].account)
    company_after_paid = balance(conn, pmc.pmc_income)
    says(tenant_client, started["id"], "disputed")
    # Recorded the way a bank return is: the owner's money back out, the lease owing again, and
    # the 15.00 dispute fee out of trust from the company's account.
    assert balance(conn, pmc.owners[0].account) == owner_after_paid - Decimal("1000.00")
    assert company_after_paid - balance(conn, pmc.pmc_income) == Decimal("15.00")
    assert ok(tenant_client.get(f"/api/payments/leases/{lease}"))["owed"] == "1200.00"
    assert (
        ok(tenant_client.get(f"/api/payments/connect/fake/payments/{started['id']}"))["dispute"]
        == "opened"
    )
    # A dispute can't be won twice or lost after it was won.
    says(tenant_client, started["id"], "won")
    says(tenant_client, started["id"], "lost")
    assert (
        ok(tenant_client.get(f"/api/payments/connect/fake/payments/{started['id']}"))["dispute"]
        == "won"
    )
    # Won: the payment is back with the owner, the dispute fee back in the company's account.
    assert balance(conn, pmc.owners[0].account) == owner_after_paid
    assert balance(conn, pmc.pmc_income) == company_after_paid
    assert ok(tenant_client.get(f"/api/payments/leases/{lease}"))["owed"] != "1200.00"
    assert ok(client.get("/api/payments/waiting")) == []
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def test_a_dispute_fee_the_company_cant_cover_waits_and_a_lost_dispute_moves_nothing_more(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client, "tenant")
    connect_company(client)
    started = pay(tenant_client, lease, "200.00", "ach")
    says(tenant_client, started["id"], "paid")
    says(tenant_client, started["id"], "disputed")
    waiting = ok(client.get("/api/payments/waiting"))
    assert ("dispute fee", "15.00") in [(w["what"], w["company_owes"]) for w in waiting]
    needed = waiting[0]["cover_needed"]
    ok(
        client.post(
            "/api/payments/partner-fees/cover",
            json={
                "bank_account_id": waiting[0]["bank_account_id"],
                "amount": needed,
                "request_id": str(uuid4()),
            },
        )
    )
    assert ok(client.get("/api/payments/waiting")) == []
    before = balance(conn, pmc.pmc_income)
    says(tenant_client, started["id"], "lost")
    assert balance(conn, pmc.pmc_income) == before
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def test_a_dispute_fee_still_waiting_when_the_dispute_is_won_is_owed_no_more(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    started = pay(tenant_client, lease, "1000.00", "card")
    fund_company(conn, pmc, "29.80")  # Stripe's 29.30 on 1,000.00 and Occupella's 0.50
    says(tenant_client, started["id"], "paid")
    assert balance(conn, pmc.pmc_income) == Decimal(0)
    says(tenant_client, started["id"], "disputed")
    waiting = ok(client.get("/api/payments/waiting"))
    assert [(w["what"], w["company_owes"]) for w in waiting] == [("dispute fee", "15.00")]
    # Won with the fee given back: the company owes none of it, so nothing is paid or given back.
    says(tenant_client, started["id"], "won")
    assert ok(client.get("/api/payments/waiting")) == []
    assert balance(conn, pmc.pmc_income) == Decimal(0)
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def test_a_tenant_sets_up_autopay_by_card_and_its_payment_carries_occupellas_fee(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    url = f"/api/payments/connect/leases/{lease}/autopay"
    refused(
        tenant_client.post(url, json={"rule": "fixed", "amount": "100.00", "method": "check"}), 422
    )
    refused(
        tenant_client.post(url, json={"rule": "fixed", "amount": "20000.00", "method": "card"}), 422
    )
    refused(client.post(url, json={"rule": "fixed", "amount": "100.00", "method": "card"}), 403)
    made = ok(
        tenant_client.post(url, json={"rule": "fixed", "amount": "100.00", "method": "card"}), 201
    )
    assert made["url"] == f"http://testserver/pay/fake-connect-save#{made['id']}"
    page = ok(tenant_client.get(f"/api/payments/connect/fake/autopay/{made['id']}"))
    assert (page["method"], page["saved"]) == ("card", False)
    ok(tenant_client.post(f"/api/payments/connect/fake/autopay/{made['id']}", json={}), 204)
    shown = ok(tenant_client.get(f"/api/payments/leases/{lease}/autopay"))["autopays"][0]
    assert shown["account"] == "Test card ••••4242"
    first = made["id"]
    # Another, its card saved before this month's due day (as the fake page would have then).
    made = ok(
        tenant_client.post(url, json={"rule": "fixed", "amount": "100.00", "method": "card"}), 201
    )
    conn.execute(
        "INSERT INTO trust_autopay_accounts (pmc_id, autopay_id, partner_customer, partner_method,"
        " label, partner_event, saved_at) VALUES (%s, %s, 'fake_cus', 'fake_pm',"
        " 'Test card ••••4242', %s, %s)",
        (pmc.pmc_id, made["id"], f"evt_{made['id']}", datetime.now(UTC) - timedelta(days=90)),
    )
    # Run rent now starts the month's payment by card, the fee the company's.
    month = TODAY.replace(day=1)
    done = ok(
        client.post("/api/rent/run", json={"due_on": str(month), "late_fees_as_of": str(TODAY)})
    )
    assert done["autopay"] == 1
    row = conn.execute(
        "SELECT p.method, p.tenant_fee, p.platform_fee, p.partner, c.account_id IS NOT NULL"
        " FROM trust_autopay_runs AS r JOIN trust_online_payments AS p ON p.id = r.payment_id"
        " LEFT JOIN trust_connected_payments AS c ON c.online_payment_id = p.id"
        " WHERE r.autopay_id = %s",
        (made["id"],),
    ).fetchone()
    assert row == ("card", Decimal("0.00"), Decimal("0.50"), "fake_connect", True)
    # After the request, the payment went to the company's connected account, once.
    taken = conn.execute(
        "SELECT s.partner_ref FROM trust_autopay_submissions AS s"
        " JOIN trust_autopay_runs AS r ON r.payment_id = s.payment_id WHERE r.autopay_id = %s",
        (made["id"],),
    ).fetchall()
    assert len(taken) == 1 and taken[0][0].startswith("fake_connect_pi_")
    # A third replaces the second; the first, replaced already, keeps the stop it had.
    third = ok(
        tenant_client.post(url, json={"rule": "fixed", "amount": "50.00", "method": "ach"}), 201
    )
    stops = dict(
        conn.execute(
            "SELECT s.autopay_id, s.why FROM trust_autopay_stops AS s"
            " JOIN trust_autopay AS a ON a.id = s.autopay_id WHERE a.lease_id = %s",
            (lease,),
        ).fetchall()
    )
    assert stops == {UUID(first): "replaced", UUID(made["id"]): "replaced"}
    assert UUID(third["id"]) not in stops


# --- an owner adds money --------------------------------------------------------------------------


def test_an_owner_adds_money_by_card_and_the_fees_are_the_companys(
    client, owner_client, conn, app_conn, staff, pmc
):
    turn_on(client)
    join_as_owner(owner_client, app_conn, pmc)
    assert ok(owner_client.get("/api/payments/connect/owner"))["connect"] is False
    connect_company(client)
    fund_company(conn, pmc)
    assert ok(owner_client.get("/api/payments/connect/owner")) == {
        "connect": True,
        "accounts": [pmc.owners[0].account],
        "card_max": "10000.00",
    }
    account = pmc.owners[0].account
    url = "/api/payments/connect/owner/checkout"
    refused(
        owner_client.post(url, json={"account_id": account, "amount": "50.00", "method": "wire"}),
        422,
    )
    refused(
        owner_client.post(
            url, json={"account_id": pmc.owners[1].account, "amount": "50.00", "method": "card"}
        ),
        404,
    )
    refused(
        client.post(url, json={"account_id": account, "amount": "50.00", "method": "card"}), 403
    )
    started = ok(
        owner_client.post(url, json={"account_id": account, "amount": "500.00", "method": "card"}),
        201,
    )
    page = ok(owner_client.get(f"/api/payments/connect/fake/payments/{started['id']}"))
    assert (page["total"], page["tenant_fee"], page["done"]) == (
        "500.00",
        "0.00",
        "/pay/owner-done",
    )
    owner_before = balance(conn, account)
    company_before = balance(conn, pmc.pmc_income)
    says(owner_client, started["id"], "paid")
    assert balance(conn, account) - owner_before == Decimal("500.00")
    # Stripe's 14.80 and Occupella's 0.50: the company's.
    assert company_before - balance(conn, pmc.pmc_income) == Decimal("15.30")
    says(owner_client, started["id"], "disputed")
    assert balance(conn, account) == owner_before
    says(owner_client, started["id"], "won")
    assert balance(conn, account) - owner_before == Decimal("500.00")
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


# --- the platform's webhook -------------------------------------------------------------------


@pytest.fixture
def stripe(monkeypatch):
    """Stripe's answers by method and path (an exception is raised, as Stripe failing would be),
    and each call made: its form, idempotency key, account and version."""
    answers, calls = {}, []

    def call(secret, method, path, form, key="", account=None, version="", timeout=20.0):
        calls.append(
            {
                "method": method,
                "path": path,
                "form": dict(form),
                "key": key,
                "account": account,
                "version": version,
            }
        )
        answer = answers[(method, path)]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(connect, "stripe_call", call)
    return answers, calls


# The bank account Stripe says a connected account pays out to: the trust account's own.
PAYOUT_BANK = {"object": "bank_account", "currency": "usd", "last4": LAST4}


def stripe_settings(
    database_url, monkeypatch, key=PLATFORM_TEST_KEY, public_url="http://testserver"
):
    monkeypatch.setenv("PMS_STRIPE_CONNECT_SECRET_KEY", key)
    monkeypatch.setenv("PMS_STRIPE_CONNECT_WEBHOOK_SECRET", CONNECT_WEBHOOK)
    return Settings(
        database_url=database_url,
        public_url=public_url,
        cookie_secure=False,
        connect="stripe",
    )


def signed(client, account, kind, subject, livemode=False, created=None):
    """Stripe's signed report, sent now, of what happened at `created` (now unless given)."""
    now = int(time.time())
    body = json.dumps(
        {
            "id": f"evt_{uuid4().hex}",
            "type": kind,
            "created": now if created is None else int(created.timestamp()),
            "livemode": livemode,
            "account": account,
            "data": {"object": subject},
        }
    ).encode()
    mac = hmac.new(CONNECT_WEBHOOK.encode(), f"{now}.".encode() + body, hashlib.sha256).hexdigest()
    return client.post(
        "/api/payments/connect/webhook",
        content=body,
        headers={"stripe-signature": f"t={now},v1={mac}", "content-type": "application/json"},
    )


def test_the_platforms_webhook_maps_each_report_to_the_company_that_connected_its_account(
    database_url, monkeypatch, stripe, conn, app_conn, pmc, lease
):
    answers, calls = stripe
    answers[("POST", "/accounts")] = {"id": "acct_Synthetic0001"}
    answers[("POST", "/account_links")] = {"url": "https://connect.test/onboarding"}
    with TestClient(create_app(stripe_settings(database_url, monkeypatch))) as browser:
        join_as_staff(browser, conn, app_conn, pmc)
        ok(
            browser.post(
                "/api/payments/settings", json={"online": True, "ach_fee_payer": "company"}
            ),
            204,
        )
        ok(browser.post(at_bank(pmc, "/last-four"), json={"last4": LAST4}))
        assert ok(browser.post(at_bank(pmc, "/start"), json={})) == {
            "url": "https://connect.test/onboarding"
        }
        created = calls[0]["form"]
        assert created["controller[fees][payer]"] == "account"
        assert created["controller[losses][payments]"] == "stripe"
        assert created["controller[stripe_dashboard][type]"] == "full"
        # An account no company connected is refused, so Stripe sends it again; a bad signature too.
        refused(
            signed(
                browser, "acct_SomeoneElse0001", "account.updated", {"id": "acct_SomeoneElse0001"}
            ),
            404,
        )
        bad = browser.post(
            "/api/payments/connect/webhook",
            content=b"{}",
            headers={"stripe-signature": "t=1,v1=00", "content-type": "application/json"},
        )
        refused(bad, 400)
        # Stripe says the account takes charges: from then on the company's payments go through it.
        subject = {
            "id": "acct_Synthetic0001",
            "charges_enabled": True,
            "payouts_enabled": True,
            "details_submitted": True,
            "requirements": {"currently_due": [], "past_due": []},
            "external_accounts": {"data": [PAYOUT_BANK]},
        }
        assert ok(signed(browser, "acct_Synthetic0001", "account.updated", subject)) == {
            "recorded": True
        }
        assert first(browser)["using"] is True
        # A tenant pays by bank: a direct charge on the company's account with Occupella's fee.
        tenant_browser = TestClient(browser.app)
        join_as_tenant(tenant_browser, conn, app_conn, pmc)
        answers[("POST", "/checkout/sessions")] = {
            "id": "cs_Synthetic1",
            "url": "https://checkout.test/1",
        }
        started = pay(tenant_browser, lease, "1200.00", "ach")
        session = calls[-1]
        assert session["account"] == "acct_Synthetic0001"
        assert session["form"]["payment_intent_data[application_fee_amount]"] == "50"
        assert session["form"]["payment_method_types[0]"] == "us_bank_account"
        paid = {
            "id": "cs_Synthetic1",
            "object": "checkout.session",
            "payment_status": "paid",
            "client_reference_id": started["id"],
            "payment_intent": "pi_Synthetic1",
        }
        answers[("GET", "/payment_intents/pi_Synthetic1")] = {
            "latest_charge": {"balance_transaction": {"fee": 550}}
        }
        owner_before = balance(conn, pmc.owners[0].account)
        assert ok(signed(browser, "acct_Synthetic0001", "checkout.session.completed", paid)) == {
            "recorded": True
        }
        assert balance(conn, pmc.owners[0].account) - owner_before == Decimal("1200.00")
        # A dispute: returned, with its fee from the balance transaction.
        answers[("GET", "/payment_intents/pi_Synthetic1")] = {
            "metadata": {"payment_id": started["id"]}
        }
        dispute = {
            "id": "du_Synthetic1",
            "payment_intent": "pi_Synthetic1",
            "status": "needs_response",
            "balance_transactions": [{"amount": -120000, "fee": 1500}],
        }
        ok(signed(browser, "acct_Synthetic0001", "charge.dispute.created", dispute))
        kinds = conn.execute(
            "SELECT kind, fee FROM trust_connect_disputes WHERE online_payment_id = %s",
            (started["id"],),
        ).fetchall()
        assert kinds == [("opened", Decimal("15.00"))]
        assert balance(conn, pmc.owners[0].account) == owner_before


def test_a_test_mode_report_or_account_never_books_money_on_a_live_server(
    database_url, monkeypatch, stripe, conn, app_conn, pmc
):
    # A live server refuses the platform's test key at start (P-048).
    with pytest.raises(deployment.KeysNotLive, match="PMS_STRIPE_CONNECT_SECRET_KEY"):
        create_app(
            stripe_settings(database_url, monkeypatch, public_url="https://rentals.example.org")
        )
    answers, _ = stripe
    live = stripe_settings(
        database_url, monkeypatch, key=PLATFORM_LIVE_KEY, public_url="https://rentals.example.org"
    )
    answers[("POST", "/accounts")] = {"id": "acct_SyntheticLive1"}
    answers[("POST", "/account_links")] = {"url": "https://connect.test/onboarding"}
    with TestClient(create_app(live)) as browser:
        join_as_staff(browser, conn, app_conn, pmc)
        # An account connected in test mode before the server went live takes no payment here.
        staff_id = conn.execute(
            "SELECT id FROM trust_staff WHERE pmc_id = %s ORDER BY created_at LIMIT 1",
            (pmc.pmc_id,),
        ).fetchone()[0]
        conn.execute("SELECT set_config('trust.staff_id', %s, false)", (str(staff_id),))
        conn.execute(
            "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode,"
            " bank_account_id) VALUES (%s, 'acct_SyntheticTest1', 'stripe_connect', false, %s)",
            (pmc.pmc_id, pmc.operating_bank_id),
        )
        conn.execute(
            "INSERT INTO trust_connected_account_states (pmc_id, account_id, charges_enabled,"
            " payouts_enabled, details_submitted, reported_at)"
            " VALUES (%s, 'acct_SyntheticTest1', true, true, true, now())",
            (pmc.pmc_id,),
        )
        conn.execute("SELECT set_config('trust.staff_id', '', false)")
        assert first(browser)["using"] is False
        # Its test-mode report is acknowledged and never recorded.
        subject = {"id": "acct_SyntheticTest1", "charges_enabled": False}
        assert ok(signed(browser, "acct_SyntheticTest1", "account.updated", subject, False)) == {
            "recorded": False
        }
        # Connect Stripe on the live server makes a live account in place of the test one.
        ok(browser.post(at_bank(pmc, "/start"), json={}))
        latest = connect.connection_of(conn, pmc.pmc_id)
        assert (latest.account, latest.livemode) == ("acct_SyntheticLive1", True)


def test_disconnecting_stops_autopays_saved_at_the_account_and_another_accounts_report_never_lands(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    account = connect_company(client)
    made = ok(
        tenant_client.post(
            f"/api/payments/connect/leases/{lease}/autopay",
            json={"rule": "fixed", "amount": "100.00", "method": "ach"},
        ),
        201,
    )
    ok(tenant_client.post(f"/api/payments/connect/fake/autopay/{made['id']}", json={}), 204)
    started = pay(tenant_client, lease, "100.00", "ach")
    # A report from another connected account about this payment is acknowledged, never booked.
    other = connect.FakeConnected("fake_acct_SomeoneElse01", conn)
    event = payments.Event(
        UUID(started["id"]), "paid", f"evt_{uuid4().hex}", datetime.now(UTC), Decimal("0.50")
    )
    assert connect_api.record_items(conn, other, pmc.pmc_id, [event]) is False
    # Nor is a save or a dispute it reports of the company's, or the company's account reporting
    # another account's state.
    now = datetime.now(UTC)
    elsewhere = [
        connect.fake_saved(UUID(made["id"]), "card", now),
        connect.Dispute(
            UUID(started["id"]), "du_SomeoneElse1", "opened", Decimal("15.00"), "evt_else_1", now
        ),
    ]
    assert connect_api.record_items(conn, other, pmc.pmc_id, elsewhere) is False
    state = connect.AccountState(
        "fake_acct_SomeoneElse01", True, True, True, (), f"evt_{uuid4().hex}", now
    )
    own = connect.FakeConnected(account, conn)
    assert connect_api.record_items(conn, own, pmc.pmc_id, [state]) is False
    assert conn.execute(
        "SELECT count(*) FROM trust_connect_disputes WHERE online_payment_id = %s",
        (started["id"],),
    ).fetchone() == (0,)
    shown = ok(tenant_client.get(f"/api/payments/leases/{lease}/autopay"))["autopays"][0]
    assert shown["account"] == "Test bank ••••0000"  # as the company's own account saved it
    assert (
        ok(tenant_client.get(f"/api/payments/connect/fake/payments/{started['id']}"))["status"]
        == "started"
    )
    # Disconnected: the autopay saved at the account stops, saying why.
    ok(client.post(at_bank(pmc, "/disconnect"), json={}), 204)
    shown = ok(tenant_client.get(f"/api/payments/leases/{lease}/autopay"))["autopays"][0]
    assert shown["stopped"] == "account changed"
    # A payment started through it still reports in, though the account is disconnected.
    says(tenant_client, started["id"], "paid")
    assert (
        ok(tenant_client.get(f"/api/payments/connect/fake/payments/{started['id']}"))["status"]
        == "paid"
    )
    refused(client.post(at_bank(pmc, "/disconnect"), json={}), 404)
    assert account.startswith("fake_acct_")


def test_an_autopay_saved_at_an_account_the_company_replaced_stops_at_its_due_day(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    made = ok(
        tenant_client.post(
            f"/api/payments/connect/leases/{lease}/autopay",
            json={"rule": "fixed", "amount": "100.00", "method": "card"},
        ),
        201,
    )
    conn.execute(
        "INSERT INTO trust_autopay_accounts (pmc_id, autopay_id, partner_customer, partner_method,"
        " label, partner_event, saved_at) VALUES (%s, %s, 'fake_cus', 'fake_pm',"
        " 'Test card ••••4242', %s, %s)",
        (pmc.pmc_id, made["id"], f"evt_{made['id']}", datetime.now(UTC) - timedelta(days=90)),
    )
    # The company now takes payments through another account (connected anew, in another mode
    # before, say): the card saved at the first can't be charged there.
    with acting_as(conn, staff.person_id):
        conn.execute(
            "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode,"
            " bank_account_id) VALUES (%s, 'fake_acct_Replacement01', 'fake_connect', false, %s)",
            (pmc.pmc_id, pmc.operating_bank_id),
        )
    conn.execute(
        "INSERT INTO trust_connected_account_states (pmc_id, account_id, charges_enabled,"
        " payouts_enabled, details_submitted, reported_at)"
        " VALUES (%s, 'fake_acct_Replacement01', true, true, true, now())",
        (pmc.pmc_id,),
    )
    # It pays out to the trust account too: only the account changed.
    conn.execute(
        "INSERT INTO trust_connected_payout_banks (pmc_id, account_id, source, last4,"
        " reported_at) VALUES (%s, 'fake_acct_Replacement01', 'stripe', %s, now())",
        (pmc.pmc_id, LAST4),
    )
    month = TODAY.replace(day=1)
    done = ok(
        client.post("/api/rent/run", json={"due_on": str(month), "late_fees_as_of": str(TODAY)})
    )
    assert done["autopay"] == 0
    shown = ok(tenant_client.get(f"/api/payments/leases/{lease}/autopay"))["autopays"][0]
    assert shown["stopped"] == "account changed"
    # Run rent now names the admin who ran it; the nightly run would name nobody.
    assert conn.execute(
        "SELECT why, recorded_by FROM trust_autopay_stops WHERE autopay_id = %s", (made["id"],)
    ).fetchone() == ("account changed", staff.person_id)


def test_a_connect_autopay_notes_its_account_so_a_replacement_stops_it_at_once(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    account = connect_company(client)
    made = ok(
        tenant_client.post(
            f"/api/payments/connect/leases/{lease}/autopay",
            json={"rule": "fixed", "amount": "100.00", "method": "ach"},
        ),
        201,
    )
    ok(tenant_client.post(f"/api/payments/connect/fake/autopay/{made['id']}", json={}), 204)
    # The report that saved it notes the account it was saved at, as a save through the
    # company's own keys is (P-065), not the company's account at the first nightly look.
    home = "SELECT partner_account, noted FROM trust_autopay_account_homes WHERE autopay_id = %s"
    assert conn.execute(home, (made["id"],)).fetchone() == (account, "saved")
    # The company connects another account: the next look stops it on any day of the month,
    # rather than noting the new account as its home and leaving the stop to its due day.
    replacement = connect.FakeConnected("fake_acct_Replacement02")
    moved = autopay_homes.stop_moved(conn, pmc.pmc_id, replacement, replacement.account_id(), TODAY)
    assert moved.stopped == 1
    shown = ok(tenant_client.get(f"/api/payments/leases/{lease}/autopay"))["autopays"][0]
    assert shown["stopped"] == "account changed"
    assert conn.execute(home, (made["id"],)).fetchone() == (account, "saved")


# --- Stripe failing, or answering what can't be acted on --------------------------------------


def test_stripe_failing_to_connect_or_naming_another_companys_account_connects_nothing(
    database_url, monkeypatch, stripe, conn, app_conn, pmc
):
    answers, calls = stripe
    acct = f"acct_Synthetic{uuid4().hex[:12]}"
    with TestClient(create_app(stripe_settings(database_url, monkeypatch))) as browser:
        join_as_staff(browser, conn, app_conn, pmc)
        # Nothing connected yet: nothing to ask Stripe about.
        refused(
            browser.post(at_bank(pmc, "/refresh"), json={}),
            404,
            "This trust bank account has no Stripe account connected.",
        )
        # Stripe down as the account is made, or as its onboarding link is: try again, and
        # nothing is kept (the request's transaction rolls back).
        answers[("POST", "/accounts")] = payments.PartnerFailed("Stripe answered HTTP 500")
        refused(browser.post(at_bank(pmc, "/start"), json={}), 502, op.PARTNER_DOWN)
        answers[("POST", "/accounts")] = {"id": acct}
        answers[("POST", "/account_links")] = payments.PartnerFailed("Stripe didn't answer")
        refused(browser.post(at_bank(pmc, "/start"), json={}), 502, op.PARTNER_DOWN)
        assert connect.connection_of(conn, pmc.pmc_id) is None
        # Tried again: the same idempotency key each time, so Stripe makes one account.
        answers[("POST", "/account_links")] = {"url": "https://connect.stripe.test/setup/1"}
        ok(browser.post(at_bank(pmc, "/start"), json={}))
        keys = [call["key"] for call in calls if call["path"] == "/accounts"]
        assert keys == [f"account-{pmc.pmc_id}-0"] * 3
        assert connect.connection_of(conn, pmc.pmc_id).account == acct
        # Refresh asks Stripe what the account is now, and where it pays out, and keeps what it
        # says: with the trust account's own last four not on file, nothing goes through it.
        answers[("GET", f"/accounts/{acct}")] = {
            "id": acct,
            "charges_enabled": True,
            "payouts_enabled": False,
            "details_submitted": True,
            "requirements": {"currently_due": ["external_account"], "past_due": []},
            "external_accounts": {"data": [PAYOUT_BANK]},
        }
        shown = ok(browser.post(at_bank(pmc, "/refresh"), json={}))
        assert (shown["charges_enabled"], shown["payouts_enabled"], shown["using"]) == (
            True,
            False,
            False,
        )
        assert (shown["payout_last4"], shown["payout_source"], shown["bank_last4"]) == (
            LAST4,
            "stripe",
            None,
        )
        assert shown["why_not"] == "payout bank doesn't match"
        assert shown["requirements_due"] == ["external_account"]
        shown = ok(browser.post(at_bank(pmc, "/last-four"), json={"last4": LAST4}))
        assert (shown["payout_ok"], shown["using"], shown["why_not"]) == (True, True, None)
        answers[("GET", f"/accounts/{acct}")] = payments.PartnerFailed("timed out")
        refused(browser.post(at_bank(pmc, "/refresh"), json={}), 502, op.PARTNER_DOWN)
        # Another company that Stripe answers with this company's account is refused: an account
        # is one company's (the database checks it too).
        other = make_pmc(conn)
        theirs = TestClient(browser.app)
        join_as_staff(theirs, conn, app_conn, other, name="Staff 2")
        refused(
            theirs.post(at_bank(other, "/start"), json={}),
            409,
            "That Stripe account is another company's.",
        )
        assert connect.connection_of(conn, other.pmc_id) is None
        assert connect.connection_of(conn, pmc.pmc_id).account == acct


def connected_through_stripe(browser, answers, conn, app_conn, pmc):
    """An admin connects the company's account through the Stripe platform, Stripe reports it
    takes charges, and the company takes payments online, its fees the company's; the account
    (one of each test's own: the tests share a database, and an account is one company's)."""
    acct = f"acct_Synthetic{uuid4().hex[:12]}"
    join_as_staff(browser, conn, app_conn, pmc)
    ok(
        browser.post("/api/payments/settings", json={"online": True, "ach_fee_payer": "company"}),
        204,
    )
    answers[("POST", "/accounts")] = {"id": acct}
    answers[("POST", "/account_links")] = {"url": "https://connect.stripe.test/setup/1"}
    ok(browser.post(at_bank(pmc, "/last-four"), json={"last4": LAST4}))
    ok(browser.post(at_bank(pmc, "/start"), json={}))
    subject = {
        "id": acct,
        "charges_enabled": True,
        "payouts_enabled": True,
        "details_submitted": True,
        "requirements": {"currently_due": [], "past_due": []},
        "external_accounts": {"data": [PAYOUT_BANK]},
    }
    ok(signed(browser, acct, "account.updated", subject))
    return acct


def test_stripe_failing_as_a_payment_starts_or_as_its_report_is_read_keeps_nothing(
    database_url, monkeypatch, stripe, conn, app_conn, pmc, lease
):
    answers, _ = stripe
    tag = uuid4().hex[:10]
    with TestClient(create_app(stripe_settings(database_url, monkeypatch))) as browser:
        acct = connected_through_stripe(browser, answers, conn, app_conn, pmc)
        renter = TestClient(browser.app)
        join_as_tenant(renter, conn, app_conn, pmc)
        owner = TestClient(browser.app)
        join_as_owner(owner, app_conn, pmc)
        down = payments.PartnerFailed("Stripe answered HTTP 503")
        answers[("POST", "/checkout/sessions")] = down
        answers[("POST", "/customers")] = down
        refused(
            renter.post(
                f"/api/payments/connect/leases/{lease}/checkout",
                json={"amount": "100.00", "method": "card"},
            ),
            502,
            op.PARTNER_DOWN,
        )
        refused(
            renter.post(
                f"/api/payments/connect/leases/{lease}/autopay",
                json={"rule": "fixed", "amount": "100.00", "method": "ach"},
            ),
            502,
            op.PARTNER_DOWN,
        )
        refused(
            owner.post(
                "/api/payments/connect/owner/checkout",
                json={"account_id": pmc.owners[0].account, "amount": "100.00", "method": "ach"},
            ),
            502,
            op.PARTNER_DOWN,
        )
        # Nothing started is kept: no payment, autopay or owner's payment waits for a report.
        for table in (
            "trust_online_payments",
            "trust_autopay",
            "trust_owner_online_payments",
            "trust_connected_payments",
        ):
            assert conn.execute(
                f"SELECT count(*) FROM {table} WHERE pmc_id = %s",  # noqa: S608
                (pmc.pmc_id,),
            ).fetchone() == (0,)
        # A paid report whose fee Stripe won't give yet is refused (502), so Stripe sends it
        # again, and it lands once Stripe answers.
        answers[("POST", "/checkout/sessions")] = {
            "id": f"cs_Synthetic1{tag}",
            "url": f"https://checkout.stripe.test/c/cs_Synthetic1{tag}",
        }
        started = pay(renter, lease, "100.00", "ach")
        paid = {
            "id": f"cs_Synthetic1{tag}",
            "object": "checkout.session",
            "payment_status": "paid",
            "client_reference_id": started["id"],
            "payment_intent": f"pi_Synthetic1{tag}",
        }
        answers[("GET", f"/payment_intents/pi_Synthetic1{tag}")] = down
        owner_before = balance(conn, pmc.owners[0].account)
        refused(
            signed(browser, acct, "checkout.session.completed", paid),
            502,
            "the payments partner didn't answer: send it again",
        )
        assert balance(conn, pmc.owners[0].account) == owner_before
        answers[("GET", f"/payment_intents/pi_Synthetic1{tag}")] = {
            "latest_charge": {"balance_transaction": {"fee": 130}}
        }
        assert ok(signed(browser, acct, "checkout.session.completed", paid)) == {"recorded": True}
        assert balance(conn, pmc.owners[0].account) - owner_before == Decimal("100.00")


def test_an_autopay_through_stripe_connect_saves_on_its_account_and_is_charged_there_once(
    database_url, monkeypatch, stripe, conn, app_conn, pmc, lease
):
    answers, calls = stripe
    tag = uuid4().hex[:10]
    with TestClient(create_app(stripe_settings(database_url, monkeypatch))) as browser:
        acct = connected_through_stripe(browser, answers, conn, app_conn, pmc)
        renter = TestClient(browser.app)
        join_as_tenant(renter, conn, app_conn, pmc)
        answers[("POST", "/customers")] = {"id": f"cus_Synthetic1{tag}", "object": "customer"}
        answers[("POST", "/checkout/sessions")] = {
            "id": f"cs_SyntheticSetup1{tag}",
            "url": f"https://checkout.stripe.test/c/cs_SyntheticSetup1{tag}",
        }
        made = ok(
            renter.post(
                f"/api/payments/connect/leases/{lease}/autopay",
                json={"rule": "fixed", "amount": "100.00", "method": "ach"},
            ),
            201,
        )
        assert made["url"] == f"https://checkout.stripe.test/c/cs_SyntheticSetup1{tag}"
        customer, session = calls[-2:]
        assert (customer["path"], customer["account"], customer["form"]) == (
            "/customers",
            acct,
            {"metadata[autopay_id]": made["id"]},
        )
        assert (session["account"], session["key"]) == (
            acct,
            f"setup-{made['id']}",
        )
        assert (
            session["form"]["mode"],
            session["form"]["customer"],
            session["form"]["payment_method_types[0]"],
        ) == ("setup", f"cus_Synthetic1{tag}", "us_bank_account")
        # Stripe reports the bank account saved, before this month's due day.
        answers[("GET", f"/setup_intents/seti_Synthetic1{tag}")] = {
            "id": f"seti_Synthetic1{tag}",
            "status": "succeeded",
            "metadata": {"autopay_id": made["id"]},
            "customer": f"cus_Synthetic1{tag}",
            "mandate": f"mandate_Synthetic1{tag}",
            "payment_method": {
                "id": f"pm_Synthetic1{tag}",
                "us_bank_account": {"bank_name": "Synthetic Test Bank", "last4": "6789"},
            },
        }
        setup = {
            "id": f"cs_SyntheticSetup1{tag}",
            "object": "checkout.session",
            "mode": "setup",
            "setup_intent": f"seti_Synthetic1{tag}",
        }
        long_ago = datetime.now(UTC) - timedelta(days=90)
        assert ok(
            signed(
                browser,
                acct,
                "checkout.session.completed",
                setup,
                created=long_ago,
            )
        ) == {"recorded": True}
        shown = ok(renter.get(f"/api/payments/leases/{lease}/autopay"))["autopays"][0]
        assert shown["account"] == "Synthetic Test Bank ••••6789"
        # Run rent now starts the month's payment; Stripe takes it, but its answer is lost.
        answers[("GET", "/payment_intents")] = {"object": "list", "data": []}
        answers[("POST", "/payment_intents")] = {"object": "payment_intent"}
        month = TODAY.replace(day=1)
        done = ok(
            browser.post(
                "/api/rent/run", json={"due_on": str(month), "late_fees_as_of": str(TODAY)}
            )
        )
        assert done["autopay"] == 1
        payment = str(
            conn.execute(
                "SELECT payment_id FROM trust_autopay_runs WHERE autopay_id = %s", (made["id"],)
            ).fetchone()[0]
        )

        def charged():
            return [c for c in calls if (c["method"], c["path"]) == ("POST", "/payment_intents")]

        [sent] = charged()
        assert (sent["account"], sent["key"]) == (acct, f"autopay-{payment}")
        form = sent["form"]
        assert (form["amount"], form["customer"], form["payment_method"]) == (
            "10000",
            f"cus_Synthetic1{tag}",
            f"pm_Synthetic1{tag}",
        )
        assert (form["mandate"], form["off_session"], form["application_fee_amount"]) == (
            f"mandate_Synthetic1{tag}",
            "true",
            "50",
        )
        submitted = "SELECT partner_ref FROM trust_autopay_submissions WHERE payment_id = %s"
        assert conn.execute(submitted, (payment,)).fetchone() is None  # tried again later
        # The next submission (after any change staff make) finds the payment Stripe took by its
        # id, and never makes another.
        answers[("GET", "/payment_intents")] = {
            "object": "list",
            "data": [{"id": f"pi_Synthetic9{tag}", "metadata": {"payment_id": payment}}],
        }
        ok(browser.post("/api/payments/connect/card-fees", json={"card_fee_payer": "company"}), 204)
        assert conn.execute(submitted, (payment,)).fetchone() == (f"pi_Synthetic9{tag}",)
        assert len(charged()) == 1


def test_a_tenant_or_owner_payment_through_connect_is_refused_while_it_cant_go(
    client, tenant_client, owner_client, conn, app_conn, staff, tenant, lease, pmc
):
    join_as_owner(owner_client, app_conn, pmc)
    owner_pays = "/api/payments/connect/owner/checkout"
    tenant_pays = f"/api/payments/connect/leases/{lease}/checkout"
    account = pmc.owners[0].account
    turn_on(client)
    # On, but not through Connect: the server's partner (or the company's keys) takes them.
    refused(
        owner_client.post(
            owner_pays, json={"account_id": account, "amount": "50.00", "method": "ach"}
        ),
        409,
        connect_api.OWN_KEYS,
    )
    refused(
        tenant_client.post(tenant_pays, json={"amount": "50.00", "method": "ach"}),
        409,
        connect_api.OWN_KEYS,
    )
    connect_company(client)
    # A card payment is 10,000.00 at most, an owner's too.
    refused(
        owner_client.post(
            owner_pays, json={"account_id": account, "amount": "10000.01", "method": "card"}
        ),
        422,
        connect_api.CARD_TOO_MUCH,
    )
    # Online payments off: nobody pays online, connected or not.
    ok(
        client.post("/api/payments/settings", json={"online": False, "ach_fee_payer": "company"}),
        204,
    )
    refused(
        tenant_client.post(tenant_pays, json={"amount": "50.00", "method": "card"}), 409, op.OFF
    )
    refused(
        owner_client.post(
            owner_pays, json={"account_id": account, "amount": "50.00", "method": "ach"}
        ),
        409,
        op.OFF,
    )
    for table in ("trust_online_payments", "trust_owner_online_payments"):
        assert conn.execute(
            f"SELECT count(*) FROM {table} WHERE pmc_id = %s",  # noqa: S608
            (pmc.pmc_id,),
        ).fetchone() == (0,)


def test_the_fake_platforms_pages_answer_only_for_their_own_accounts_payments_and_autopays(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    # A payment through the server's own fake partner is no payment of the fake platform's.
    own = ok(
        tenant_client.post(f"/api/payments/leases/{lease}/checkout", json={"amount": "100.00"}),
        201,
    )
    refused(tenant_client.get(f"/api/payments/connect/fake/payments/{own['id']}"), 404)
    refused(
        tenant_client.post(
            f"/api/payments/connect/fake/payments/{own['id']}", json={"outcome": "paid"}
        ),
        404,
    )
    # Its onboarding page says whose account it is and whether it takes charges yet.
    url = ok(client.post(at_bank(pmc, "/start"), json={}))["url"]
    account = url.split("#", 1)[1]
    page = f"/api/payments/connect/fake/accounts/{account}"
    company = conn.execute(
        "SELECT display_name FROM trust_pmcs WHERE pmc_id = %s", (pmc.pmc_id,)
    ).fetchone()[0]
    assert ok(client.get(page)) == {
        "company": company,
        "charges_enabled": False,
        "bank_account_id": str(pmc.operating_bank_id),
        "bank_account": "Synthetic operating trust account",
        "bank_last4": None,
    }
    ok(client.post(page, json={"outcome": "finished"}), 204)
    assert ok(client.get(page)) == {
        "company": company,
        "charges_enabled": True,
        "bank_account_id": str(pmc.operating_bank_id),
        "bank_account": "Synthetic operating trust account",
        "bank_last4": None,
    }
    refused(client.post(page, json={"outcome": "finished", "payout_last4": "12345"}), 422)
    unknown = "/api/payments/connect/fake/accounts/fake_acct_Unknown000001"
    refused(client.get(unknown), 404, "no such account at the fake platform")
    refused(client.post(unknown, json={"outcome": "finished"}), 404)
    refused(tenant_client.get(f"/api/payments/connect/fake/autopay/{uuid4()}"), 404)
    # Stripe didn't show where the account pays out: nothing goes through it until an admin
    # records the trust account's last four and types the payout bank's from Stripe's dashboard.
    viewed = ok(tenant_client.get(f"/api/payments/leases/{lease}"))
    assert (viewed["available"], viewed["why_not"]) == (False, "payout bank doesn't match")
    ok(client.post(at_bank(pmc, "/last-four"), json={"last4": LAST4}))
    shown = ok(client.post(at_bank(pmc, "/payout-bank"), json={"last4": LAST4}))
    assert (shown["payout_source"], shown["payout_ok"], shown["using"]) == ("typed", True, True)
    # A payment the bank refused, or one the tenant left Stripe's page without paying, moves
    # nothing: the lease still owes it.
    owner_before = balance(conn, pmc.owners[0].account)
    for outcome in ("failed", "expired"):
        started = pay(tenant_client, lease, "100.00", "ach")
        assert says(tenant_client, started["id"], outcome) == {"recorded": True}
        shown = ok(tenant_client.get(f"/api/payments/connect/fake/payments/{started['id']}"))
        assert (shown["status"], shown["dispute"]) == (outcome, None)
    assert balance(conn, pmc.owners[0].account) == owner_before
    assert ok(tenant_client.get(f"/api/payments/leases/{lease}"))["owed"] == "1200.00"


# --- disputes, as the books take them --------------------------------------------------------


def test_a_won_dispute_puts_the_tenants_fee_back_and_nothing_moves_twice(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client, "tenant")
    connect_company(client)
    fund_company(conn, pmc, "100.00")
    started = pay(tenant_client, lease, "200.00", "ach")
    fee = Decimal(
        ok(tenant_client.get(f"/api/payments/connect/fake/payments/{started['id']}"))["tenant_fee"]
    )
    assert fee == Decimal("2.12")  # Stripe's 1.62 on 202.12 and Occupella's 0.50
    says(tenant_client, started["id"], "paid")
    owner_paid = balance(conn, pmc.owners[0].account)
    company_paid = balance(conn, pmc.pmc_income)
    says(tenant_client, started["id"], "disputed")
    # Returned: the tenant's fee goes back out of the company's account, and the dispute fee.
    assert company_paid - balance(conn, pmc.pmc_income) == fee + Decimal("15.00")
    says(tenant_client, started["id"], "won")
    # Won: the payment, the tenant's fee and the dispute fee all come back.
    assert balance(conn, pmc.owners[0].account) == owner_paid
    assert balance(conn, pmc.pmc_income) == company_paid
    # Stripe saying it was won again, or staff recording what waits again, moves nothing twice.
    assert says(tenant_client, started["id"], "won") == {"recorded": True}
    ok(client.post(f"/api/payments/{started['id']}/record", json={}), 204)
    assert balance(conn, pmc.owners[0].account) == owner_paid
    assert balance(conn, pmc.pmc_income) == company_paid
    assert ok(client.get("/api/payments/waiting")) == []
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def test_a_won_dispute_goes_back_to_the_owners_account_it_first_went_to(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    fund_company(conn, pmc, "100.00")
    started = pay(tenant_client, lease, "1000.00", "card")
    says(tenant_client, started["id"], "paid")
    first = pmc.owners[0].account
    owner_paid = balance(conn, first)
    says(tenant_client, started["id"], "disputed")
    # Another owner joins the property before the dispute is won, with no ownership shares: the
    # payment can't go by shares, so it goes back where it went.
    second = open_account(
        conn,
        pmc.pmc_id,
        pmc.operating_bank_id,
        "owner_property",
        pmc.owners[1].owner_id,
        pmc.owners[0].property_id,
    )
    says(tenant_client, started["id"], "won")
    assert balance(conn, first) == owner_paid
    assert balance(conn, second) == Decimal(0)
    assert ok(client.get("/api/payments/waiting")) == []
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def test_a_won_dispute_that_cant_say_whose_it_is_waits_until_the_property_has_shares(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    fund_company(conn, pmc, "100.00")
    # Its rent paid, the lease owes nothing: a second payment is all the tenant's prepaid rent,
    # in no owner's account.
    for amount in ("1200.00", "300.00"):
        started = pay(tenant_client, lease, amount, "ach")
        says(tenant_client, started["id"], "paid")
    assert balance(conn, pmc.prepaid_rent) == Decimal("300.00")
    says(tenant_client, started["id"], "disputed")
    assert balance(conn, pmc.prepaid_rent) == Decimal(0)
    # Another owner joins the property, with no shares: the payment, which went to no owner's
    # account, can't be put back by whose it was, so it waits for staff.
    place = pmc.owners[0].property_id
    second = ok(
        client.post(
            f"/api/setup/properties/{place}/owners",
            json={
                "owner_id": str(pmc.owners[1].owner_id),
                "bank_account_id": str(pmc.operating_bank_id),
            },
        ),
        201,
    )["id"]
    says(tenant_client, started["id"], "won")
    waiting = ok(client.get("/api/payments/waiting"))
    assert [(w["what"], w["payment_id"]) for w in waiting] == [("dispute won", started["id"])]
    assert balance(conn, pmc.prepaid_rent) == Decimal(0)
    # The property's shares set, Try again records it.
    ok(
        client.post(
            f"/api/setup/properties/{place}/ownership",
            json={
                "starts_on": str(TODAY),
                "shares": [
                    {"account": pmc.owners[0].account, "percent": "60"},
                    {"account": second, "percent": "40"},
                ],
            },
        ),
        201,
    )
    ok(client.post(f"/api/payments/{started['id']}/record", json={}), 204)
    assert balance(conn, pmc.prepaid_rent) == Decimal("300.00")
    assert ok(client.get("/api/payments/waiting")) == []
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def test_a_won_dispute_on_a_lease_under_a_payment_hold_waits_until_the_hold_is_released(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    fund_company(conn, pmc, "100.00")
    started = pay(tenant_client, lease, "1000.00", "card")
    says(tenant_client, started["id"], "paid")
    owner_paid = balance(conn, pmc.owners[0].account)
    says(tenant_client, started["id"], "disputed")
    company_disputed = balance(conn, pmc.pmc_income)
    hold = hold_payments(conn, pmc.pmc_id, lease, TODAY - DAY)
    says(tenant_client, started["id"], "won")
    # The books refuse the payment back while the hold stands: Banking lists it, and trying
    # again changes nothing until the hold is released.
    waiting = ok(client.get("/api/payments/waiting"))
    assert [(w["what"], w["payment_id"], w["lease_id"]) for w in waiting] == [
        ("dispute won", started["id"], str(lease))
    ]
    ok(client.post(f"/api/payments/{started['id']}/record", json={}), 204)
    assert balance(conn, pmc.owners[0].account) == owner_paid - Decimal("1000.00")
    assert balance(conn, pmc.pmc_income) == company_disputed
    release_hold(conn, pmc.pmc_id, hold, TODAY)
    ok(client.post(f"/api/payments/{started['id']}/record", json={}), 204)
    assert balance(conn, pmc.owners[0].account) == owner_paid
    assert balance(conn, pmc.pmc_income) == company_disputed + Decimal("15.00")
    assert ok(client.get("/api/payments/waiting")) == []
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def drawn_down(conn, pmc, account):
    """The owner's account paid out to nothing left (a draw, say)."""
    post(
        conn,
        pmc.pmc_id,
        f"draw/{uuid4()}",
        [(account, pmc.operating_cash, balance(conn, account))],
    )


def test_a_dispute_on_a_return_the_owner_cant_cover_waits_behind_the_return(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    fund_company(conn, pmc, "100.00")
    started = pay(tenant_client, lease, "1000.00", "card")
    says(tenant_client, started["id"], "paid")
    account = pmc.owners[0].account
    drawn_down(conn, pmc, account)
    company_paid = balance(conn, pmc.pmc_income)
    says(tenant_client, started["id"], "disputed")
    # The return waits for the owner's money; the dispute's fee waits behind it.
    waiting = ok(client.get("/api/payments/waiting"))
    assert [w["what"] for w in waiting] == ["return"]
    assert balance(conn, pmc.pmc_income) == company_paid
    contribute(conn, pmc.pmc_id, account, f"contribution/{uuid4()}", "1000.00")
    ok(client.post(f"/api/payments/{started['id']}/record", json={}), 204)
    assert balance(conn, account) == Decimal(0)
    assert company_paid - balance(conn, pmc.pmc_income) == Decimal("15.00")
    assert ok(client.get("/api/payments/waiting")) == []
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def test_an_owners_card_dispute_waits_behind_its_return_then_for_the_companys_fee(
    client, owner_client, conn, app_conn, staff, pmc
):
    turn_on(client)
    owner = join_as_owner(owner_client, app_conn, pmc)
    connect_company(client)
    fund_company(conn, pmc, "15.30")  # Stripe's 14.80 on 500.00 and Occupella's 0.50
    account = pmc.owners[0].account
    started = ok(
        owner_client.post(
            "/api/payments/connect/owner/checkout",
            json={"account_id": account, "amount": "500.00", "method": "card"},
        ),
        201,
    )
    says(owner_client, started["id"], "paid")
    assert balance(conn, pmc.pmc_income) == Decimal(0)
    drawn_down(conn, pmc, account)
    says(owner_client, started["id"], "disputed")
    waiting = ok(client.get("/api/payments/waiting"))
    assert [(w["what"], w["owner_id"]) for w in waiting] == [("return", str(owner.person_id))]
    # The owner's money comes back in: the return goes, and the dispute fee waits for the
    # company's fee account, never taken from the owner's.
    contribute(conn, pmc.pmc_id, account, f"contribution/{uuid4()}", "500.00")
    ok(client.post(f"/api/payments/{started['id']}/record", json={}), 204)
    assert balance(conn, account) == Decimal(0)
    waiting = ok(client.get("/api/payments/waiting"))
    assert [(w["what"], w["owner_id"], w["lease_id"], w["company_owes"]) for w in waiting] == [
        ("dispute fee", str(owner.person_id), None, "15.00")
    ]
    ok(
        client.post(
            "/api/payments/partner-fees/cover",
            json={
                "bank_account_id": waiting[0]["bank_account_id"],
                "amount": waiting[0]["cover_needed"],
                "request_id": str(uuid4()),
            },
        )
    )
    assert ok(client.get("/api/payments/waiting")) == []
    assert balance(conn, account) == Decimal(0)
    # Won: the owner's money is back, and the dispute fee back in the company's account.
    says(owner_client, started["id"], "won")
    assert balance(conn, account) == Decimal("500.00")
    assert balance(conn, pmc.pmc_income) == Decimal("15.00")
    assert set(bank_sums(conn, pmc.pmc_id).values()) == {Decimal(0)}


def test_a_dispute_about_a_payment_not_through_connect_is_never_recorded_here(
    client, tenant_client, conn, staff, tenant, lease, pmc
):
    turn_on(client)
    own = ok(
        tenant_client.post(f"/api/payments/leases/{lease}/checkout", json={"amount": "100.00"}),
        201,
    )
    now = datetime.now(UTC)
    for payment in (UUID(own["id"]), uuid4()):
        report = connect.Dispute(
            payment, "du_Synthetic1", "opened", Decimal("15.00"), f"evt_{uuid4().hex}", now
        )
        assert disputes.record(conn, report) is False
    assert conn.execute(
        "SELECT count(*) FROM trust_connect_disputes WHERE pmc_id = %s", (pmc.pmc_id,)
    ).fetchone() == (0,)


# --- with email on: the tenant is told their autopay stopped ----------------------------------


@pytest.fixture
def mailing(settings):
    """A server that sends email (the fake sender keeps each in the outbox)."""
    with TestClient(create_app(dataclasses.replace(settings, email_sender="fake"))) as browser:
        yield browser


def stopped_emails(conn, autopay_id):
    return conn.execute(
        "SELECT body FROM trust_emails WHERE kind = 'autopay_stopped' AND autopay_id = %s",
        (autopay_id,),
    ).fetchall()


def test_with_email_on_disconnecting_tells_each_tenant_whose_autopay_stopped(
    mailing, conn, app_conn, pmc, lease
):
    join_as_staff(mailing, conn, app_conn, pmc)
    turn_on(mailing)
    connect_company(mailing)
    renter = TestClient(mailing.app)
    join_as_tenant(renter, conn, app_conn, pmc)
    made = ok(
        renter.post(
            f"/api/payments/connect/leases/{lease}/autopay",
            json={"rule": "fixed", "amount": "100.00", "method": "ach"},
        ),
        201,
    )
    ok(renter.post(f"/api/payments/connect/fake/autopay/{made['id']}", json={}), 204)
    ok(mailing.post(at_bank(pmc, "/disconnect"), json={}), 204)
    [(body,)] = stopped_emails(conn, made["id"])
    assert autopay.STOPPED_BY_ITSELF["account changed"] in body
    assert "Test bank ••••0000" in body


def test_with_email_on_an_autopay_at_a_replaced_account_stops_at_its_due_day_telling_its_tenant(
    mailing, conn, app_conn, pmc, lease
):
    staff = join_as_staff(mailing, conn, app_conn, pmc)
    turn_on(mailing)
    connect_company(mailing)
    renter = TestClient(mailing.app)
    join_as_tenant(renter, conn, app_conn, pmc)
    made = ok(
        renter.post(
            f"/api/payments/connect/leases/{lease}/autopay",
            json={"rule": "fixed", "amount": "100.00", "method": "card"},
        ),
        201,
    )
    conn.execute(
        "INSERT INTO trust_autopay_accounts (pmc_id, autopay_id, partner_customer, partner_method,"
        " label, partner_event, saved_at) VALUES (%s, %s, 'fake_cus', 'fake_pm',"
        " 'Test card ••••4242', %s, %s)",
        (pmc.pmc_id, made["id"], f"evt_{made['id']}", datetime.now(UTC) - timedelta(days=90)),
    )
    replacement = f"fake_acct_{uuid4().hex[:16]}"
    with acting_as(conn, staff.person_id):
        conn.execute(
            "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode,"
            " bank_account_id) VALUES (%s, %s, 'fake_connect', false, %s)",
            (pmc.pmc_id, replacement, pmc.operating_bank_id),
        )
    conn.execute(
        "INSERT INTO trust_connected_account_states (pmc_id, account_id, charges_enabled,"
        " payouts_enabled, details_submitted, reported_at)"
        " VALUES (%s, %s, true, true, true, now())",
        (pmc.pmc_id, replacement),
    )
    conn.execute(
        "INSERT INTO trust_connected_payout_banks (pmc_id, account_id, source, last4,"
        " reported_at) VALUES (%s, %s, 'stripe', %s, now())",
        (pmc.pmc_id, replacement, LAST4),
    )
    month = TODAY.replace(day=1)
    done = ok(
        mailing.post("/api/rent/run", json={"due_on": str(month), "late_fees_as_of": str(TODAY)})
    )
    assert done["autopay"] == 0
    [(body,)] = stopped_emails(conn, made["id"])
    assert autopay.STOPPED_BY_ITSELF["account changed"] in body
    assert "Test card ••••4242" in body


@pytest.mark.timing
def test_a_tenant_turning_autopay_off_as_the_company_disconnects_is_stopped_once(
    client, tenant_client, conn, staff, tenant, lease, pmc, database_url
):
    # The disconnect lists the autopay before the tenant's stop commits, then waits for it
    # (the autopay's lock): it finds it stopped, and neither counts nor emails it again.
    turn_on(client)
    account = connect_company(client)
    made = ok(
        tenant_client.post(
            f"/api/payments/connect/leases/{lease}/autopay",
            json={"rule": "fixed", "amount": "100.00", "method": "ach"},
        ),
        201,
    )
    ok(tenant_client.post(f"/api/payments/connect/fake/autopay/{made['id']}", json={}), 204)
    mine = UUID(made["id"])
    with psycopg.connect(database_url) as turning_off:
        assert autopay.stop(turning_off, pmc.pmc_id, mine, "tenant")  # not committed yet

        def disconnecting(worker):
            with worker.transaction():
                return connect_api.stop_autopays_at(worker, pmc.pmc_id, account)

        thread, pid, outcome = in_background(database_url, disconnecting)
        wait_until_blocked(conn, pid)
        turning_off.commit()
        thread.join(timeout=30)

    assert outcome == {"result": 0}
    assert conn.execute(
        "SELECT why FROM trust_autopay_stops WHERE autopay_id = %s", (mine,)
    ).fetchall() == [("tenant",)]


# --- refunds through Connect (migration 20261116000100) -----------------------------------------


def refund(client, payment, amount):
    return client.post(
        "/api/payments/refunds",
        json={"payment_id": str(payment), "amount": amount, "request_id": str(uuid4())},
    )


def test_a_payment_through_the_fake_platform_is_refunded_at_once(
    client, tenant_client, owner_client, conn, app_conn, staff, tenant, lease, pmc
):
    turn_on(client)
    connect_company(client)
    fund_company(conn, pmc)
    payment = pay(tenant_client, lease, "300.00", "card")["id"]
    says(client, payment, "paid")
    owner = balance(conn, pmc.owners[0].account)
    done = ok(refund(client, payment, "300.00"), 201)
    assert (done["status"], done["booked"]) == ("succeeded", True)
    assert balance(conn, pmc.owners[0].account) == owner - Decimal("300.00")
    # An owner's payment through it, back out of their account.
    join_as_owner(owner_client, app_conn, pmc)
    account = pmc.owners[0].account
    theirs = ok(
        owner_client.post(
            "/api/payments/connect/owner/checkout",
            json={"account_id": account, "amount": "80.00", "method": "ach"},
        ),
        201,
    )["id"]
    says(client, theirs, "paid")
    held = balance(conn, account)
    assert ok(refund(client, theirs, "80.00"), 201)["booked"]
    assert balance(conn, account) == held - Decimal("80.00")


def test_a_refund_through_stripe_connect_is_on_the_payments_account_keeping_occupellas_fee(
    database_url, monkeypatch, stripe, conn, app_conn, pmc, lease
):
    answers, calls = stripe
    tag = uuid4().hex[:10]
    with TestClient(create_app(stripe_settings(database_url, monkeypatch))) as browser:
        acct = connected_through_stripe(browser, answers, conn, app_conn, pmc)
        renter = TestClient(browser.app)
        join_as_tenant(renter, conn, app_conn, pmc)
        fund_company(conn, pmc)
        answers[("POST", "/checkout/sessions")] = {
            "id": f"cs_Synthetic2{tag}",
            "url": f"https://checkout.stripe.test/c/cs_Synthetic2{tag}",
        }
        started = pay(renter, lease, "500.00", "card")
        intent = f"pi_Synthetic2{tag}"
        answers[("GET", f"/payment_intents/{intent}")] = {
            "amount": 50000,
            "latest_charge": {"balance_transaction": {"fee": 1500}},
            "metadata": {"payment_id": started["id"]},
        }
        answers[("GET", f"/checkout/sessions/cs_Synthetic2{tag}")] = {"payment_intent": intent}
        paid = {
            "id": f"cs_Synthetic2{tag}",
            "object": "checkout.session",
            "payment_status": "paid",
            "client_reference_id": started["id"],
            "payment_intent": intent,
        }
        ok(signed(browser, acct, "checkout.session.completed", paid))
        owner = balance(conn, pmc.owners[0].account)
        answers[("POST", "/refunds")] = {
            "id": f"re_Synthetic2{tag}",
            "amount": 10000,
            "status": "pending",
            "metadata": {},
        }
        asked = ok(refund(browser, started["id"], "100.00"), 201)
        assert asked["status"] == "pending"
        [sent] = [c for c in calls if (c["method"], c["path"]) == ("POST", "/refunds")]
        assert (sent["account"], sent["form"]["refund_application_fee"]) == (acct, "false")
        assert sent["form"]["payment_intent"] == intent
        said = {
            "id": f"re_Synthetic2{tag}",
            "object": "refund",
            "amount": 10000,
            "status": "succeeded",
            "payment_intent": intent,
            "metadata": {"payment_id": started["id"], "refund_id": asked["id"]},
        }
        # Its report books it once, however often it comes.
        assert ok(signed(browser, acct, "refund.updated", said)) == {"recorded": True}
        assert ok(signed(browser, acct, "refund.updated", said)) == {"recorded": True}
        assert balance(conn, pmc.owners[0].account) == owner - Decimal("100.00")
        # A dispute for part of the rest: only that part comes back (P-167).
        dispute = {
            "id": f"du_Synthetic2{tag}",
            "payment_intent": intent,
            "amount": 15000,
            "status": "needs_response",
            "balance_transactions": [{"amount": -15000, "fee": 1500}],
        }
        ok(signed(browser, acct, "charge.dispute.created", dispute))
        assert balance(conn, pmc.owners[0].account) == owner - Decimal("250.00")
        flagged = ok(browser.get("/api/today"))["part_disputes"]
        assert [(f["disputed"], f["paid"]) for f in flagged] == [("150.00", "500.00")]


def test_a_refund_through_connect_the_books_no_longer_hold_is_kept_and_waits_saying_why(
    database_url, monkeypatch, stripe, conn, app_conn, pmc, lease
):
    """docs/edge-cases.md P-181: Stripe says a refund of a whole $1,500.00 succeeded after the
    move-out gave its $300.00 of prepaid rent back to the tenant. The report is acknowledged and
    kept; nothing moves; the refund waits on Banking saying what the books still hold."""
    answers, _ = stripe
    tag = uuid4().hex[:10]
    with TestClient(create_app(stripe_settings(database_url, monkeypatch))) as browser:
        acct = connected_through_stripe(browser, answers, conn, app_conn, pmc)
        renter = TestClient(browser.app)
        join_as_tenant(renter, conn, app_conn, pmc)
        fund_company(conn, pmc)
        answers[("POST", "/checkout/sessions")] = {
            "id": f"cs_Synthetic3{tag}",
            "url": f"https://checkout.stripe.test/c/cs_Synthetic3{tag}",
        }
        started = pay(renter, lease, "1500.00", "card")
        intent = f"pi_Synthetic3{tag}"
        answers[("GET", f"/payment_intents/{intent}")] = {
            "amount": 150000,
            "latest_charge": {"balance_transaction": {"fee": 1500}},
            "metadata": {"payment_id": started["id"]},
        }
        answers[("GET", f"/checkout/sessions/cs_Synthetic3{tag}")] = {"payment_intent": intent}
        paid = {
            "id": f"cs_Synthetic3{tag}",
            "object": "checkout.session",
            "payment_status": "paid",
            "client_reference_id": started["id"],
            "payment_intent": intent,
        }
        ok(signed(browser, acct, "checkout.session.completed", paid))
        answers[("POST", "/refunds")] = {
            "id": f"re_Synthetic3{tag}",
            "amount": 150000,
            "status": "pending",
            "metadata": {},
        }
        asked = ok(refund(browser, started["id"], "1500.00"), 201)
        # Move-out: the lease ended yesterday, and the tenant's prepaid rent went back today.
        ok(browser.post(f"/api/move-out/{lease}/end", json={"ends_on": str(TODAY - DAY)}), 204)
        back = {"request_id": str(uuid4()), "on": str(TODAY)}
        assert (
            ok(browser.post(f"/api/move-out/{lease}/return", json=back), 201)["prepaid_returned"]
            == "300.00"
        )
        owner = balance(conn, pmc.owners[0].account)
        said = {
            "id": f"re_Synthetic3{tag}",
            "object": "refund",
            "amount": 150000,
            "status": "succeeded",
            "payment_intent": intent,
            "metadata": {"payment_id": started["id"], "refund_id": asked["id"]},
        }
        assert ok(signed(browser, acct, "refund.updated", said)) == {"recorded": True}
        assert ok(signed(browser, acct, "refund.updated", said)) == {"recorded": True}
        assert conn.execute(
            "SELECT outcome FROM trust_refund_outcomes WHERE refund_id = %s", (asked["id"],)
        ).fetchall() == [("succeeded",)]
        assert balance(conn, pmc.owners[0].account) == owner
        assert not conn.execute(
            "SELECT 1 FROM pgledger_transfers WHERE metadata ->> 'key' = %s",
            (f"refund/{asked['id']}",),
        ).fetchone()
        waiting = ok(browser.get("/api/payments/waiting"))
        assert [(w["what"], w["owner_short"], w["books_hold"]) for w in waiting] == [
            ("refund", None, "1200.00")
        ]


def test_each_night_stripe_is_asked_where_each_account_pays_out_and_a_move_stops_payments(
    database_url, monkeypatch, stripe, conn, app_conn, pmc, lease
):
    """docs/edge-cases.md P-169: re-checked each night, as when the account's state is refreshed
    or reported."""
    answers, calls = stripe
    # A second LLC's trust account, with no Stripe account: nothing is asked of it.
    conn.execute(
        "INSERT INTO trust_bank_accounts (pmc_id, kind, display_name)"
        " VALUES (%s, 'operating', 'Synthetic LLC two trust account')",
        (pmc.pmc_id,),
    )
    with TestClient(create_app(stripe_settings(database_url, monkeypatch))) as browser:
        acct = connected_through_stripe(browser, answers, conn, app_conn, pmc)
        assert first(browser)["using"] is True
        resolver = browser.app.state.payments
        moved = {
            "id": acct,
            "charges_enabled": True,
            "payouts_enabled": True,
            "details_submitted": True,
            "external_accounts": {"data": [{**PAYOUT_BANK, "last4": "9999"}]},
        }
        answers[("GET", f"/accounts/{acct}")] = moved
        nightly.run_pmc(conn, pmc.pmc_id, TODAY, "http://testserver", partner=resolver)
        asked = [c["path"] for c in calls if c["method"] == "GET" and "/accounts/" in c["path"]]
        assert asked == [f"/accounts/{acct}"]
        shown = first(browser)
        assert (shown["payout_last4"], shown["using"], shown["why_not"]) == (
            "9999",
            False,
            "payout bank doesn't match",
        )
        renter = TestClient(browser.app)
        join_as_tenant(renter, conn, app_conn, pmc)
        refused(
            renter.post(
                f"/api/payments/connect/leases/{lease}/checkout",
                json={"amount": "100.00", "method": "ach"},
            ),
            409,
            "Online payments aren't available.",
        )
        # The same again writes nothing new; Stripe down, the run goes on and what was known holds.
        nightly.run_pmc(conn, pmc.pmc_id, TODAY, "http://testserver", partner=resolver)
        answers[("GET", f"/accounts/{acct}")] = payments.PartnerFailed("timed out")
        nightly.run_pmc(conn, pmc.pmc_id, TODAY, "http://testserver", partner=resolver)
        assert conn.execute(
            "SELECT count(*) FROM trust_connected_payout_banks WHERE account_id = %s", (acct,)
        ).fetchone() == (2,)
        assert first(browser)["payout_last4"] == "9999"
        # Stripe's report says it pays out to the trust account again: payments go through it.
        back = {**moved, "external_accounts": {"data": [PAYOUT_BANK]}}
        # (Stripe said it after the night asked: the latest said holds.)
        later = datetime.now(UTC) + timedelta(seconds=2)
        ok(signed(browser, acct, "account.updated", back, created=later))
        assert first(browser)["using"] is True
