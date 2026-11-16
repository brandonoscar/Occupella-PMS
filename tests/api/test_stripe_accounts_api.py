"""One Stripe account per trust bank account, and none taking payments while Stripe pays out to
another bank (migration 20261116000600, src/pms/api/connect.py, src/pms/payments.py; the
founder, 2026-11-15, for commercial-real-estate customers whose every property LLC banks on its
own; docs/edge-cases.md P-034, P-169).

An admin connects a Stripe account from each operating trust bank account's page; a tenant's
payment, an owner's and an autopay's go through the Stripe account of the trust bank account their
money goes to, and a bank account with none takes none online. A Stripe account pays out to one
bank account: while what Stripe says (or, where Stripe never shows it, what an admin typed from
the Stripe dashboard) differs from the trust account's own last four, or either is unknown, its
payments take none online, Company setup and the bank account's page say so, and so does an
admin's Dashboard. A company's own Stripe keys, with several operating accounts, take only the
payments of the one an admin says they pay out to. Every account id, key and bank number here is
synthetic."""

import base64
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from helpers import add_tenant, add_unit, balance, charge, make_pmc, open_account, open_lease
from people import join_as, join_as_owner, join_as_staff, join_as_tenant, tenant_of

from pms import payments
from pms.api import Settings, create_app


def on_this_day() -> None:
    """Today (UTC), worked out again before each test (tests/conftest.py, pytest_runtest_setup),
    so a run past midnight compares it with the database's."""
    global TODAY
    TODAY = datetime.now(UTC).date()


on_this_day()
DAY = timedelta(days=1)
BANKS = "/api/payments/connect/banks"
SECRET_KEY = "sk_" + "test_" + "SyntheticKeys0000000A1b2"
WEBHOOK = "whsec_" + "SyntheticKeys0000000001"


@pytest.fixture
def settings(database_url):
    """A hosted server: Stripe Connect (the fake platform), and no payments partner of its own,
    so a trust bank account with no Stripe account takes no payment online."""
    return Settings(
        database_url=database_url,
        public_url="http://testserver",
        cookie_secure=False,
        connect="fake",
    )


@pytest.fixture
def staff(client, conn, app_conn, pmc):
    return join_as_staff(client, conn, app_conn, pmc)


def ok(answer, status=200):
    assert answer.status_code == status, answer.text
    return answer.json() if answer.content else None


def refused(answer, status, detail=None):
    assert answer.status_code == status, answer.text
    if detail is not None:
        assert answer.json()["detail"] == detail


@dataclass
class Llc:
    """A property LLC: its own operating trust bank account, the property whose owner's money
    sits in it, a lease there owing 1,200.00 and its tenant."""

    bank: UUID
    property_id: UUID
    owner_account: str
    lease: UUID
    tenant: UUID


def first_llc(conn, pmc) -> Llc:
    unit = add_unit(conn, pmc.pmc_id, pmc.owners[0].property_id)
    tenant = tenant_of(conn, pmc)
    lease = open_lease(conn, pmc.pmc_id, unit, TODAY - 60 * DAY, None, "1200.00", [tenant])
    charge(conn, pmc.pmc_id, lease, TODAY - 10 * DAY, "1200.00")
    return Llc(
        pmc.operating_bank_id, pmc.owners[0].property_id, pmc.owners[0].account, lease, tenant
    )


def another_llc(conn, pmc, name="LLC two") -> Llc:
    bank = conn.execute(
        "INSERT INTO trust_bank_accounts (pmc_id, kind, display_name)"
        " VALUES (%s, 'operating', %s) RETURNING id",
        (pmc.pmc_id, f"Synthetic {name} trust account"),
    ).fetchone()[0]
    open_account(conn, pmc.pmc_id, bank, "bank_cash")
    open_account(conn, pmc.pmc_id, bank, "pmc_income")
    prop = conn.execute(
        "INSERT INTO trust_properties (pmc_id, display_name) VALUES (%s, %s) RETURNING id",
        (pmc.pmc_id, f"Property {name}"),
    ).fetchone()[0]
    account = open_account(conn, pmc.pmc_id, bank, "owner_property", pmc.owners[1].owner_id, prop)
    tenant = add_tenant(conn, pmc.pmc_id, prop, f"Tenant {name}")
    open_account(conn, pmc.pmc_id, bank, "prepaid_rent", tenant_id=tenant)
    unit = add_unit(conn, pmc.pmc_id, prop)
    lease = open_lease(conn, pmc.pmc_id, unit, TODAY - 60 * DAY, None, "1200.00", [tenant])
    charge(conn, pmc.pmc_id, lease, TODAY - 10 * DAY, "1200.00")
    return Llc(bank, prop, account, lease, tenant)


def turn_on(client):
    ok(
        client.post("/api/payments/settings", json={"online": True, "ach_fee_payer": "company"}),
        204,
    )


def connect_bank(client, bank, last4, payout=None):
    """An admin records the trust account's own last four, connects a Stripe account from its
    page and finishes onboarding, Stripe saying it pays out to `payout` (its own last four
    unless given; "" for Stripe showing nothing)."""
    ok(client.post(f"{BANKS}/{bank}/last-four", json={"last4": last4}))
    url = ok(client.post(f"{BANKS}/{bank}/start", json={}))["url"]
    assert url.startswith("http://testserver/pay/fake-connect#fake_acct_")
    account = url.split("#", 1)[1]
    said = last4 if payout is None else payout
    body = {"outcome": "finished", **({"payout_last4": said} if said else {})}
    ok(client.post(f"/api/payments/connect/fake/accounts/{account}", json=body), 204)
    return account


def bank_shown(client, bank):
    shown = ok(client.get("/api/payments/connect"))["banks"]
    found = [b for b in shown if b["bank_account_id"] == str(bank)]
    assert len(found) == 1
    assert ok(client.get(f"{BANKS}/{bank}")) == found[0]
    return found[0]


def pay(browser, lease, amount="100.00", method="ach", status=201):
    return ok(
        browser.post(
            f"/api/payments/connect/leases/{lease}/checkout",
            json={"amount": amount, "method": method},
        ),
        status,
    )


def started_on(conn, payment):
    return conn.execute(
        "SELECT account_id, bank_account_id FROM trust_connected_payments"
        " WHERE %s IN (online_payment_id, owner_payment_id, autopay_id)",
        (payment,),
    ).fetchone()


def renter(app, conn, app_conn, pmc, llc):
    browser = TestClient(app)
    if llc.tenant == tenant_of(conn, pmc):
        join_as_tenant(browser, conn, app_conn, pmc)
    else:
        join_as(browser, app_conn, pmc.pmc_id, "tenant", llc.tenant)
    return browser


# --- one Stripe account per trust bank account (P-034) ------------------------------------------


def test_each_trust_bank_account_takes_its_own_payments_through_its_own_stripe_account(
    client, conn, app_conn, staff, pmc
):
    one, two = first_llc(conn, pmc), another_llc(conn, pmc)
    turn_on(client)
    a = renter(client.app, conn, app_conn, pmc, one)
    b = renter(client.app, conn, app_conn, pmc, two)
    # Company setup lists each operating trust bank account, oldest first, none connected.
    shown = ok(client.get("/api/payments/connect"))["banks"]
    assert [s["bank_account_id"] for s in shown] == [str(one.bank), str(two.bank)]
    assert [(s["connected"], s["why_not"]) for s in shown] == [(False, "off"), (False, "off")]
    # The first LLC's bank account connects its Stripe account: its lease pays through it, and
    # the second's, with none, takes none (no fallback to another LLC's account).
    first_account = connect_bank(client, one.bank, "1111")
    assert bank_shown(client, one.bank)["using"] is True
    assert bank_shown(client, two.bank)["why_not"] == "no stripe account"
    viewed = ok(b.get(f"/api/payments/leases/{two.lease}"))
    assert (viewed["available"], viewed["why_not"]) == (False, "no stripe account")
    assert ok(b.get(f"/api/payments/connect/leases/{two.lease}"))["connect"] is False
    refused(
        b.post(
            f"/api/payments/connect/leases/{two.lease}/checkout",
            json={"amount": "100.00", "method": "ach"},
        ),
        409,
        "Online payments aren't available.",
    )
    refused(
        b.post(
            f"/api/payments/connect/leases/{two.lease}/autopay",
            json={"rule": "fixed", "amount": "100.00", "method": "ach"},
        ),
        409,
    )
    started = pay(a, one.lease)
    assert started_on(conn, started["id"]) == (first_account, one.bank)
    # The second LLC connects its own: each lease through its own bank account's.
    second_account = connect_bank(client, two.bank, "2222")
    assert first_account != second_account
    other = pay(b, two.lease, "200.00", "card")
    assert started_on(conn, other["id"]) == (second_account, two.bank)
    made = ok(
        b.post(
            f"/api/payments/connect/leases/{two.lease}/autopay",
            json={"rule": "fixed", "amount": "100.00", "method": "ach"},
        ),
        201,
    )
    assert started_on(conn, made["id"]) == (second_account, two.bank)
    # Paid: each lands in its own trust bank account, through its own owner's account.
    before = (balance(conn, one.owner_account), balance(conn, two.owner_account))
    for payment in (started["id"], other["id"]):
        ok(b.post(f"/api/payments/connect/fake/payments/{payment}", json={"outcome": "paid"}))
    assert balance(conn, one.owner_account) - before[0] == Decimal("100.00")
    assert balance(conn, two.owner_account) - before[1] == Decimal("200.00")
    # An owner adds money to each account through that account's bank's Stripe account.
    owner = TestClient(client.app)
    join_as_owner(owner, app_conn, pmc, 1)
    methods = ok(owner.get("/api/payments/connect/owner"))
    assert methods["connect"] is True
    assert set(methods["accounts"]) == {pmc.owners[1].account, two.owner_account}
    added = ok(
        owner.post(
            "/api/payments/connect/owner/checkout",
            json={"account_id": two.owner_account, "amount": "50.00", "method": "ach"},
        ),
        201,
    )
    assert started_on(conn, added["id"]) == (second_account, two.bank)
    shares = ok(owner.get("/api/payments/owner"))["accounts"]
    assert {s["account_id"]: s["why_not"] for s in shares} == {
        pmc.owners[1].account: None,
        two.owner_account: None,
    }
    # Disconnected, the second LLC's lease takes none again; the first's still does.
    ok(client.post(f"{BANKS}/{two.bank}/disconnect", json={}), 204)
    assert ok(b.get(f"/api/payments/leases/{two.lease}"))["why_not"] == "no stripe account"
    assert ok(a.get(f"/api/payments/leases/{one.lease}"))["why_not"] is None
    shares = ok(owner.get("/api/payments/owner"))["accounts"]
    assert {s["account_id"]: s["why_not"] for s in shares}[two.owner_account] == (
        "no stripe account"
    )
    refused(
        owner.post(
            "/api/payments/connect/owner/checkout",
            json={"account_id": two.owner_account, "amount": "50.00", "method": "ach"},
        ),
        409,
    )
    autopays = ok(b.get(f"/api/payments/leases/{two.lease}/autopay"))["autopays"]
    assert autopays[0]["stopped"] == "account changed"


def test_a_stripe_account_one_trust_bank_account_connected_is_never_anothers(
    client, conn, app_conn, staff, pmc
):
    one, two = first_llc(conn, pmc), another_llc(conn, pmc)
    connect_bank(client, one.bank, "1111")
    connect_bank(client, two.bank, "2222")
    rows = conn.execute(
        "SELECT bank_account_id, count(DISTINCT account_id) FROM trust_connected_accounts"
        " WHERE pmc_id = %s GROUP BY bank_account_id",
        (pmc.pmc_id,),
    ).fetchall()
    assert sorted(rows, key=str) == sorted([(one.bank, 1), (two.bank, 1)], key=str)


# --- Stripe paying out to another bank (P-169) --------------------------------------------------


def test_a_stripe_account_paying_out_to_another_bank_takes_no_payment_until_it_matches(
    client, other_client, conn, app_conn, staff, pmc
):
    one = first_llc(conn, pmc)
    turn_on(client)
    a = renter(client.app, conn, app_conn, pmc, one)
    owner = TestClient(client.app)
    join_as_owner(owner, app_conn, pmc, 0)
    clerk = TestClient(other_client.app)
    join_as_staff(clerk, conn, app_conn, pmc, name="Clerk", roles=())
    account = connect_bank(client, one.bank, "1111", payout="9999")
    shown = bank_shown(client, one.bank)
    assert (shown["charges_enabled"], shown["payout_last4"], shown["bank_last4"]) == (
        True,
        "9999",
        "1111",
    )
    assert (shown["payout_ok"], shown["using"], shown["why_not"]) == (
        False,
        False,
        "payout bank doesn't match",
    )
    # The tenant can't pay online (it reads as off to them), set up autopay, nor the owner add
    # money; nothing is started on the account.
    viewed = ok(a.get(f"/api/payments/leases/{one.lease}"))
    assert (viewed["available"], viewed["why_not"]) == (False, "payout bank doesn't match")
    for path, body in (
        (f"/api/payments/connect/leases/{one.lease}/checkout", {"amount": "1.00", "method": "ach"}),
        (
            f"/api/payments/connect/leases/{one.lease}/autopay",
            {"rule": "fixed", "amount": "1.00", "method": "ach"},
        ),
        (f"/api/payments/leases/{one.lease}/checkout", {"amount": "1.00"}),
    ):
        refused(a.post(path, json=body), 409, "Online payments aren't available.")
    refused(
        owner.post(
            "/api/payments/connect/owner/checkout",
            json={"account_id": one.owner_account, "amount": "50.00", "method": "ach"},
        ),
        409,
    )
    assert ok(owner.get("/api/payments/connect/owner"))["accounts"] == []
    assert conn.execute(
        "SELECT count(*) FROM trust_connected_payments WHERE account_id = %s", (account,)
    ).fetchone() == (0,)
    # An admin's Dashboard says so; a clerk's doesn't.
    flagged = ok(client.get("/api/today"))["payout_banks"]
    assert flagged == [
        {
            "bank_account_id": str(one.bank),
            "bank_account": "Synthetic operating trust account",
            "standing": "doesn't match",
            "payout_last4": "9999",
            "bank_last4": "1111",
        }
    ]
    assert ok(clerk.get("/api/today"))["payout_banks"] == []
    # Stripe already said where it pays out: typing another payout bank doesn't override it.
    refused(
        client.post(f"{BANKS}/{one.bank}/payout-bank", json={"last4": "1111"}),
        409,
        "Stripe says where this account pays out: it holds.",
    )
    # Stripe now says it pays out to the trust account: payments go through it again.
    ok(
        client.post(
            f"/api/payments/connect/fake/accounts/{account}",
            json={"outcome": "finished", "payout_last4": "1111"},
        ),
        204,
    )
    assert bank_shown(client, one.bank)["using"] is True
    assert ok(a.get(f"/api/payments/leases/{one.lease}"))["available"] is True
    assert ok(client.get("/api/today"))["payout_banks"] == []
    started = pay(a, one.lease)
    assert started_on(conn, started["id"]) == (account, one.bank)
    # The trust account's own number changed (a new account at the bank): until Stripe pays
    # out to it, none again.
    ok(client.post(f"{BANKS}/{one.bank}/last-four", json={"last4": "3333"}))
    assert bank_shown(client, one.bank)["why_not"] == "payout bank doesn't match"


def test_where_stripe_doesnt_show_the_payout_bank_an_admin_types_it_once(
    client, other_client, conn, app_conn, staff, pmc
):
    one = first_llc(conn, pmc)
    turn_on(client)
    a = renter(client.app, conn, app_conn, pmc, one)
    clerk = TestClient(other_client.app)
    join_as_staff(clerk, conn, app_conn, pmc, name="Clerk", roles=())
    # Stripe finished onboarding but showed the platform nowhere it pays out.
    account = connect_bank(client, one.bank, "1111", payout="")
    shown = bank_shown(client, one.bank)
    assert (shown["payout_last4"], shown["payout_source"], shown["why_not"]) == (
        None,
        None,
        "payout bank doesn't match",
    )
    assert ok(client.get("/api/today"))["payout_banks"][0]["standing"] == "unknown"
    # Only an admin types it, four digits.
    refused(
        clerk.post(f"{BANKS}/{one.bank}/payout-bank", json={"last4": "1111"}),
        403,
        "Only an admin can connect or disconnect the company's Stripe account.",
    )
    for bad in ("111", "11112", "11a1", None):
        refused(client.post(f"{BANKS}/{one.bank}/payout-bank", json={"last4": bad}), 422)
    shown = ok(client.post(f"{BANKS}/{one.bank}/payout-bank", json={"last4": "1111"}))
    assert (shown["payout_last4"], shown["payout_source"], shown["using"]) == (
        "1111",
        "typed",
        True,
    )
    typed = conn.execute(
        "SELECT source, recorded_by FROM trust_connected_payout_banks WHERE account_id = %s",
        (account,),
    ).fetchall()
    assert typed == [("typed", staff.person_id)]
    started = pay(a, one.lease)
    assert started_on(conn, started["id"]) == (account, one.bank)


def test_the_bank_accounts_stripe_pages_take_only_their_company_and_good_input(
    client, other_client, conn, app_conn, staff, pmc
):
    one = first_llc(conn, pmc)
    other = make_pmc(conn)
    clerk = TestClient(other_client.app)
    join_as_staff(clerk, conn, app_conn, pmc, name="Clerk", roles=())
    # A security deposit account, or another company's, has no Stripe account here.
    for bank in (pmc.deposit_bank_id, other.operating_bank_id, uuid4()):
        refused(client.get(f"{BANKS}/{bank}"), 404, "no such operating trust bank account")
        refused(client.post(f"{BANKS}/{bank}/start", json={}), 404)
        refused(client.post(f"{BANKS}/{bank}/last-four", json={"last4": "1111"}), 404)
        refused(client.post(f"{BANKS}/{bank}/payout-bank", json={"last4": "1111"}), 404)
        refused(client.post(f"{BANKS}/{bank}/refresh", json={}), 404)
        refused(client.post(f"{BANKS}/{bank}/disconnect", json={}), 404)
    refused(client.get(f"{BANKS}/not-a-bank"), 422)
    # Nothing connected yet: nothing to type, refresh or disconnect.
    for path in ("/payout-bank", "/refresh", "/disconnect"):
        body = {"last4": "1111"} if path == "/payout-bank" else {}
        refused(
            client.post(f"{BANKS}/{one.bank}{path}", json=body),
            404,
            "This trust bank account has no Stripe account connected.",
        )
    # The trust account's own last four: staff keep it (Company setup's area), four digits only,
    # the same again writing nothing.
    for bad in ("123", "12345", "12a4", ""):
        refused(client.post(f"{BANKS}/{one.bank}/last-four", json={"last4": bad}), 422)
    assert ok(clerk.post(f"{BANKS}/{one.bank}/last-four", json={"last4": "1111"}))[
        "bank_last4"
    ] == ("1111")
    ok(client.post(f"{BANKS}/{one.bank}/last-four", json={"last4": "1111"}))
    assert conn.execute(
        "SELECT count(*) FROM trust_bank_last_fours WHERE bank_account_id = %s", (one.bank,)
    ).fetchone() == (1,)
    # Only an admin connects one; nobody signed in, a tenant or an owner, nothing.
    refused(clerk.post(f"{BANKS}/{one.bank}/start", json={}), 403)
    nobody = TestClient(other_client.app)  # no session of its own
    refused(nobody.get(f"{BANKS}/{one.bank}"), 401)
    refused(nobody.post(f"{BANKS}/{one.bank}/last-four", json={"last4": "1111"}), 401)
    a = renter(client.app, conn, app_conn, pmc, one)
    refused(a.get(f"{BANKS}/{one.bank}"), 403)
    refused(a.post(f"{BANKS}/{one.bank}/last-four", json={"last4": "1111"}), 403)


# --- a company's own keys, with several trust accounts ------------------------------------------


@pytest.fixture
def keys_server(database_url, monkeypatch, conn):
    """A self-hosted server with no partner of its own, where a company enters its own Stripe
    keys; Stripe takes them (answered here), and nothing else is asked of it."""
    monkeypatch.setenv("PMS_DATA_KEY", base64.b64encode(os.urandom(32)).decode())

    def call(self, method, path, form, key=""):
        if (method, path) == ("GET", "/account"):
            return {"id": "acct_SyntheticKeys01", "charges_enabled": True}
        if (method, path) == ("GET", "/webhook_endpoints"):
            return {
                "data": [
                    {
                        "url": f"http://testserver/api/payments/webhook/stripe/{pmc_id}",
                        "status": "enabled",
                        "enabled_events": list(payments.STRIPE_EVENTS),
                    }
                    for (pmc_id,) in conn.execute("SELECT pmc_id FROM trust_pmcs").fetchall()
                ]
            }
        raise payments.PartnerFailed(f"nothing answers {method} {path} here")

    monkeypatch.setattr(payments.StripePartner, "_call", call)
    plain = Settings(database_url=database_url, public_url="http://testserver", cookie_secure=False)
    with TestClient(create_app(plain)) as browser:
        yield browser


def test_a_companys_own_keys_take_only_the_payments_of_the_trust_account_they_pay_out_to(
    keys_server, other_client, conn, app_conn, pmc
):
    client = keys_server
    join_as_staff(client, conn, app_conn, pmc)
    one, two = first_llc(conn, pmc), another_llc(conn, pmc)
    turn_on(client)
    ok(
        client.post(
            "/api/payments/keys", json={"secret_key": SECRET_KEY, "webhook_secret": WEBHOOK}
        )
    )
    a = renter(client.app, conn, app_conn, pmc, one)
    b = renter(client.app, conn, app_conn, pmc, two)
    # Two operating trust accounts and no choice yet: the keys take neither's payments.
    shown = ok(client.get("/api/payments/keys"))
    assert ([x["id"] for x in shown["banks"]], shown["pays_out_to"]) == (
        [str(one.bank), str(two.bank)],
        None,
    )
    for browser, llc in ((a, one), (b, two)):
        assert ok(browser.get(f"/api/payments/leases/{llc.lease}"))["why_not"] == (
            "no stripe account"
        )
    # Only an admin says which, of the company's operating accounts.
    clerk = TestClient(client.app)
    join_as_staff(clerk, conn, app_conn, pmc, name="Clerk", roles=())
    refused(clerk.post("/api/payments/keys/bank", json={"bank_account_id": str(two.bank)}), 403)
    refused(
        client.post("/api/payments/keys/bank", json={"bank_account_id": str(pmc.deposit_bank_id)}),
        404,
    )
    refused(client.post("/api/payments/keys/bank", json={"bank_account_id": "two"}), 422)
    shown = ok(client.post("/api/payments/keys/bank", json={"bank_account_id": str(two.bank)}))
    assert shown["pays_out_to"] == str(two.bank)
    ok(client.post("/api/payments/keys/bank", json={"bank_account_id": str(two.bank)}))
    assert conn.execute(
        "SELECT count(*) FROM trust_payment_key_banks WHERE pmc_id = %s", (pmc.pmc_id,)
    ).fetchone() == (1,)
    assert ok(b.get(f"/api/payments/leases/{two.lease}"))["available"] is True
    assert ok(a.get(f"/api/payments/leases/{one.lease}"))["why_not"] == "no stripe account"
    # The first LLC's owner adds no money through keys that pay out to the second's account.
    owner = TestClient(client.app)
    join_as_owner(owner, app_conn, pmc, 0)
    shares = ok(owner.get("/api/payments/owner"))["accounts"]
    assert {s["account_id"]: s["why_not"] for s in shares} == {
        one.owner_account: "no stripe account"
    }
    refused(
        owner.post(
            "/api/payments/owner/checkout",
            json={"account_id": one.owner_account, "amount": "50.00"},
        ),
        409,
        "Online payments aren't available.",
    )
    refused(
        a.post(f"/api/payments/leases/{one.lease}/checkout", json={"amount": "1.00"}),
        409,
        "Online payments aren't available.",
    )


# --- autopay through each trust account's Stripe account ----------------------------------------


def test_an_autopay_waits_while_its_trust_accounts_stripe_account_pays_out_elsewhere(
    client, conn, app_conn, staff, pmc
):
    one, two = first_llc(conn, pmc), another_llc(conn, pmc)
    turn_on(client)
    first_account = connect_bank(client, one.bank, "1111")
    second_account = connect_bank(client, two.bank, "2222")
    b = renter(client.app, conn, app_conn, pmc, two)
    made = ok(
        b.post(
            f"/api/payments/connect/leases/{two.lease}/autopay",
            json={"rule": "fixed", "amount": "100.00", "method": "ach"},
        ),
        201,
    )
    # Saved before this month's due day, at the second LLC's account.
    conn.execute(
        "INSERT INTO trust_autopay_accounts (pmc_id, autopay_id, partner_customer, partner_method,"
        " label, partner_event, saved_at) VALUES (%s, %s, 'fake_cus', 'fake_pm',"
        " 'Test bank ••••0000', %s, %s)",
        (pmc.pmc_id, made["id"], f"evt_{made['id']}", datetime.now(UTC) - timedelta(days=90)),
    )
    # Stripe says the second LLC's account now pays out elsewhere: Run rent now starts nothing
    # from it and stops nothing; the first LLC's account is untouched.
    ok(
        client.post(
            f"/api/payments/connect/fake/accounts/{second_account}",
            json={"outcome": "finished", "payout_last4": "9999"},
        ),
        204,
    )
    run = {"due_on": str(TODAY.replace(day=1)), "late_fees_as_of": str(TODAY)}
    assert ok(client.post("/api/rent/run", json=run))["autopay"] == 0
    shown = ok(b.get(f"/api/payments/leases/{two.lease}/autopay"))["autopays"][0]
    assert shown["stopped"] is None
    assert bank_shown(client, one.bank)["using"] is True
    # It pays out to the trust account again: the month's payment starts, on that account.
    ok(
        client.post(
            f"/api/payments/connect/fake/accounts/{second_account}",
            json={"outcome": "finished", "payout_last4": "2222"},
        ),
        204,
    )
    assert ok(client.post("/api/rent/run", json=run))["autopay"] == 1
    payment = conn.execute(
        "SELECT payment_id FROM trust_autopay_runs WHERE autopay_id = %s", (made["id"],)
    ).fetchone()[0]
    assert started_on(conn, payment) == (second_account, two.bank)
    assert first_account != second_account
    sent = conn.execute(
        "SELECT partner_ref FROM trust_autopay_submissions WHERE payment_id = %s", (payment,)
    ).fetchone()
    assert sent is not None and sent[0].startswith("fake_connect_pi_")
