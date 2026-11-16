"""Payouts that come back, and checks voided, through the API (src/pms/api/payouts.py, migration
20261116000400; docs/edge-cases.md P-115, P-116, P-121): an owner's ACH draw the bank returned,
a vendor's ACH payment that came back and reopens its bill, a printed check voided and reissued
or voided alone, and the list of payouts they read from."""

import base64
import io
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from helpers import add_agreement, admin_of, enter_bill, post, sign_for, staff_named
from people import join_as_owner, join_as_staff
from pypdf import PdfReader

NOW = datetime.now(UTC)
TODAY = NOW.date()
DAY = timedelta(days=1)


def on_this_day() -> None:
    """Today's dates (UTC), worked out again before each test (tests/conftest.py)."""
    global NOW, TODAY
    NOW = datetime.now(UTC)
    TODAY = NOW.date()


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("PMS_DATA_KEY", base64.b64encode(os.urandom(32)).decode())


@pytest.fixture
def staff(client, conn, app_conn, pmc):
    return join_as_staff(client, conn, app_conn, pmc)


def send(client, path, **body):
    return client.post(f"/api/{path}", json=json.loads(json.dumps(body, default=str)))


def ok(answer, status=200):
    assert answer.status_code == status, answer.text
    return answer.json()


def refused(answer, status, detail=None):
    assert answer.status_code == status, answer.text
    if detail is not None:
        assert detail in answer.json()["detail"]


def fund(conn, pmc, amount, n=0):
    add_agreement(conn, pmc.pmc_id, pmc.owners[n].account, TODAY - 60 * DAY, approval_limit="5000")
    post(
        conn,
        pmc.pmc_id,
        f"fund-{uuid.uuid4()}",
        [(pmc.operating_cash, pmc.owners[n].account, Decimal(amount))],
        NOW - 5 * DAY,
    )


def draw(client, pmc, method, amount="100.00", n=0, **more):
    (paid,) = ok(
        send(
            client,
            "payables/draws/batch",
            request_id=uuid.uuid4(),
            on=TODAY,
            method=method,
            payouts=[{"account": pmc.owners[n].account, "amount": amount}],
            **more,
        ),
        201,
    )
    return paid["transfer_id"]


def bill(conn, pmc, reference, amount):
    return enter_bill(
        conn, pmc.pmc_id, pmc.vendor_id, pmc.owners[0].account, reference, TODAY, TODAY, amount
    )


def pay_bill(client, bill_id, method, number=None, amount=None):
    return ok(
        send(
            client,
            f"payables/bills/{bill_id}/pay",
            on=TODAY,
            method=method,
            check_number=number,
            amount=amount,
            request_id=uuid.uuid4(),
        ),
        201,
    )["transfer_id"]


def returned(client, kind, transfer, request_id=None, on=None, reason="Account closed"):
    return send(
        client,
        f"payouts/{kind}/{transfer}/returned",
        request_id=request_id or uuid.uuid4(),
        on=on or TODAY,
        reason=reason,
    )


def void(client, kind, transfer, reissue, request_id=None, on=None, reason="Lost in the mail"):
    return send(
        client,
        f"payouts/{kind}/{transfer}/void-check",
        request_id=request_id or uuid.uuid4(),
        on=on or TODAY,
        reason=reason,
        reissue=reissue,
    )


def balance(conn, account):
    return conn.execute(
        "SELECT balance FROM pgledger_accounts WHERE id = %s", (account,)
    ).fetchone()[0]


# --- an owner's ACH draw the bank returned ----------------------------------------------------


def test_a_returned_ach_draw_comes_back_once_and_flags_how_the_owner_is_paid(
    client, conn, staff, pmc
):
    on_this_day()
    fund(conn, pmc, "500.00")
    ok(send(client, f"payouts/owners/{pmc.owners[0].owner_id}/method", method="EFT"))
    transfer = draw(client, pmc, "EFT", "400.00")
    request = uuid.uuid4()

    back = ok(returned(client, "draws", transfer, request, reason="R02 account closed"), 201)

    assert (back["status"], back["amount"], back["method"], back["payee"]) == (
        "returned",
        "400.00",
        "EFT",
        "Owner 1",
    )
    assert back["came_back"] == {
        "cause": "bank return",
        "on": str(TODAY),
        "reason": "R02 account closed",
        "recorded_by": "Staff 1",
    }
    assert balance(conn, pmc.owners[0].account) == Decimal("500.00")
    # The same request again records nothing new; another is refused.
    assert ok(returned(client, "draws", transfer, request), 201)["status"] == "returned"
    refused(returned(client, "draws", transfer), 409, "this payout came back already")
    # A request names one payout: sent again for another, the database refuses it.
    other = draw(client, pmc, "EFT", "10.00", bank_checked=True)
    refused(returned(client, "draws", other, request), 409, "already put another payout back")
    listed = ok(client.get(f"/api/payouts/sent?owner_id={pmc.owners[0].owner_id}"))
    assert [(s["transfer_id"], s["status"], s["detail"]) for s in listed] == [
        (other, "paid", "Owner draw, Property 1"),
        (transfer, "returned", "Owner draw, Property 1"),
    ]

    # How the owner is paid reads as returned, on their page and Pay owners, and the next draw by
    # ACH asks staff to check their bank account first.
    flag = {"on": str(TODAY), "reason": "R02 account closed"}
    assert ok(client.get(f"/api/payouts/owners/{pmc.owners[0].owner_id}"))["ach_returned"] == flag
    (row,) = [o for o in ok(client.get("/api/payables/owners")) if o["owner"] == "Owner 1"]
    assert row["ach_returned"] == flag
    refused(
        send(
            client,
            "payables/draws/batch",
            request_id=uuid.uuid4(),
            on=TODAY,
            method="EFT",
            payouts=[{"account": pmc.owners[0].account, "amount": "50.00"}],
        ),
        409,
        "Owner 1's last ACH draw came back from the bank: check their bank account",
    )
    # A check needs no bank account; staff who checked it pay by ACH again.
    draw(client, pmc, "check", "10.00")
    draw(client, pmc, "EFT", "10.00", bank_checked=True)
    # A new bank account on file takes the flag away.
    ok(
        send(
            client,
            f"payouts/owners/{pmc.owners[0].owner_id}/bank-account",
            routing_number="001234561",
            account_number="55501234",
            account_type="checking",
            holder_name="Owner 1",
        ),
        201,
    )
    assert ok(client.get(f"/api/payouts/owners/{pmc.owners[0].owner_id}"))["ach_returned"] is None


def test_a_return_takes_a_day_since_the_payout_by_today_and_a_reason(client, conn, staff, pmc):
    on_this_day()
    fund(conn, pmc, "500.00")
    transfer = draw(client, pmc, "EFT")

    refused(returned(client, "draws", transfer, on=TODAY + DAY), 422, "not a later one")
    refused(returned(client, "draws", transfer, on=TODAY - DAY), 422, "pick that day or a later")
    refused(returned(client, "draws", transfer, reason=" "), 422)
    refused(returned(client, "draws", "not-a-transfer"), 404, "no such draw")
    refused(returned(client, "bill-payments", transfer), 404, "no such bill payment")
    by_check = draw(client, pmc, "check")
    refused(returned(client, "draws", by_check), 409, "void its check instead")
    assert balance(conn, pmc.owners[0].account) == Decimal("300.00")


def test_a_return_takes_disburse_and_signing_in(client, other_client, conn, app_conn, staff, pmc):
    on_this_day()
    fund(conn, pmc, "500.00")
    transfer = draw(client, pmc, "EFT")
    join_as_staff(other_client, conn, app_conn, pmc, name="Clerk 1", roles=[])

    refused(returned(other_client, "draws", transfer), 403, "put a payout back in trust")
    refused(void(other_client, "draws", draw(client, pmc, "check", "5.00"), True), 403)
    other_client.cookies.clear()  # signed out
    refused(returned(other_client, "draws", transfer), 401)
    refused(other_client.get("/api/payouts/sent"), 401)


def test_an_owner_reads_no_payout_of_staff(client, other_client, conn, app_conn, staff, pmc):
    join_as_owner(other_client, app_conn, pmc)
    refused(other_client.get("/api/payouts/sent"), 403)


def test_a_payout_comes_back_only_while_the_trust_bank_accounts_signers_allow(
    client, conn, staff, pmc
):
    on_this_day()
    fund(conn, pmc, "500.00")
    transfer = draw(client, pmc, "EFT")
    broker = staff_named(conn, pmc.pmc_id, "Broker 1", ["disburse"])
    sign_for(
        conn, pmc.pmc_id, pmc.operating_bank_id, broker, "broker", by=admin_of(conn, pmc.pmc_id)
    )

    refused(returned(client, "draws", transfer), 403, "Staff 1 is not an authorized signer")


# --- a vendor's ACH payment that came back ----------------------------------------------------


def test_a_vendors_payment_that_came_back_reopens_its_bill(client, conn, staff, pmc):
    on_this_day()
    fund(conn, pmc, "500.00")
    bill_id = bill(conn, pmc, "PLB-1", "300.00")
    first = pay_bill(client, bill_id, "EFT", amount="100.00")
    pay_bill(client, bill_id, "EFT", amount="200.00")

    back = ok(returned(client, "bill-payments", first, reason="R03 no account"), 201)

    assert (back["status"], back["detail"], back["bill_id"]) == (
        "returned",
        "Bill PLB-1",
        str(bill_id),
    )
    page = ok(client.get(f"/api/payables/bills/{bill_id}"))
    assert (page["bill"]["status"], page["bill"]["paid"], page["bill"]["left"]) == (
        "partly paid",
        "200.00",
        "100.00",
    )
    (came_back,) = [p for p in page["payments"] if p["came_back"]]
    assert came_back["came_back"]["reason"] == "R03 no account"
    said = (
        "$100.00 came back into trust (returned by the bank): R03 no account."
        " Recorded by Staff 1; $100.00 left to pay"
    )
    assert said in [event["what"] for event in page["history"]]
    # Owed again: paid from the vendor's account, not the owner's.
    pay_bill(client, bill_id, "check", "1001")
    assert ok(client.get(f"/api/payables/bills/{bill_id}"))["bill"]["status"] == "paid"
    assert balance(conn, pmc.owners[0].account) == Decimal("200.00")
    assert [s["status"] for s in ok(client.get(f"/api/payouts/sent?bill_id={bill_id}"))] == [
        "paid",
        "paid",
        "returned",
    ]


# --- a printed check voided -------------------------------------------------------------------


def test_a_check_voided_and_reissued_prints_again_under_its_new_number(client, conn, staff, pmc):
    on_this_day()
    fund(conn, pmc, "500.00")
    ok(
        send(
            client,
            f"payouts/bank-accounts/{pmc.operating_bank_id}",
            first_check_number=5001,
        )
    )
    one, two = bill(conn, pmc, "PLB-1", "100.00"), bill(conn, pmc, "PLB-2", "50.00")
    paid = ok(
        send(
            client,
            "payables/bills/pay",
            on=TODAY,
            method="check",
            bill_ids=[one, two],
            output="file",
            request_id=uuid.uuid4(),
        ),
        201,
    )
    run = paid[0]["run_id"]
    first = paid[0]["transfer_id"]
    request = uuid.uuid4()

    voided = ok(void(client, "bill-payments", first, True, request), 201)

    assert (voided["status"], voided["check_number"]) == ("paid", "5002")
    assert voided["voided_checks"] == [
        {
            "number": "5001",
            "reissued_as": "5002",
            "on": str(TODAY),
            "reason": "Lost in the mail",
            "recorded_by": "Staff 1",
        }
    ]
    # Both bills were on check 5001, so both are on 5002 now; no money moved.
    assert {s["check_number"] for s in ok(client.get(f"/api/payouts/sent?run_id={run}"))} == {
        "5002"
    }
    assert balance(conn, pmc.vendor_payable) == 0
    assert (
        ok(client.get(f"/api/payouts/bank-accounts/{pmc.operating_bank_id}"))["next_check_number"]
        == 5003
    )
    assert ok(void(client, "bill-payments", first, True, request), 201)["check_number"] == "5002"
    printed = client.get(f"/api/payouts/runs/{run}/checks?number=5002")
    assert printed.status_code == 200
    text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(printed.content)).pages)
    assert "5002" in text and "5001" not in text
    refused(client.get(f"/api/payouts/runs/{run}/checks?number=5001"), 404)
    refused(client.get(f"/api/payouts/runs/{run}/checks?number=50x"), 422)

    # Voided alone, its money comes back and the bills are owed again; it prints no more.
    alone = ok(void(client, "bill-payments", first, False, reason="Vendor lost it"), 201)
    assert (alone["status"], alone["check_number"]) == ("void", None)
    assert balance(conn, pmc.vendor_payable) == Decimal("150.00")
    assert ok(client.get(f"/api/payables/bills/{one}"))["bill"]["status"] == "ready to pay"
    refused(client.get(f"/api/payouts/runs/{run}/checks"), 404)
    refused(void(client, "bill-payments", first, True), 409, "came back already")
    history = [e["what"] for e in ok(client.get(f"/api/payables/bills/{one}"))["history"]]
    assert "Check 5001 voided by Staff 1: Lost in the mail; reissued as check 5002" in history
    assert "Check 5002 voided by Staff 1: Vendor lost it" in history
    assert (
        "$100.00 came back into trust: Vendor lost it. Recorded by Staff 1; $100.00 left to pay"
        in history
    )


def test_only_a_check_is_voided_and_on_a_day_since(client, conn, staff, pmc):
    on_this_day()
    fund(conn, pmc, "500.00")
    by_ach = draw(client, pmc, "EFT")
    by_check = draw(client, pmc, "check")

    refused(void(client, "draws", by_ach, True), 409, "record it returned by the bank")
    refused(void(client, "draws", by_check, True, on=TODAY + DAY), 422)
    refused(void(client, "draws", by_check, True, on=TODAY - DAY), 422)
    refused(void(client, "bill-payments", by_check, True), 404)
    refused(send(client, f"payouts/draws/{by_check}/void-check", request_id=str(uuid.uuid4())), 422)

    request = uuid.uuid4()
    voided = ok(
        void(client, "draws", by_check, False, request, reason="Owner never cashed it"), 201
    )
    # The same request for another payout is refused by the database.
    another = draw(client, pmc, "check", "5.00")
    refused(void(client, "draws", another, True, request), 409, "already voided another check")
    assert voided["status"] == "void"
    assert balance(conn, pmc.owners[0].account) == Decimal("395.00")
    (came_back,) = [s for s in ok(client.get("/api/payouts/sent?kind=owners")) if s["came_back"]]
    assert came_back["came_back"]["cause"] == "check void"
