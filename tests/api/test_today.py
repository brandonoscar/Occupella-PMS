"""Staff's day at a glance through the API (src/pms/api/today.py): late rent, bills due within a
week, months not reconciled, applications waiting for a decision, offers waiting for signatures
and journal entries waiting to be posted. Each part is the work page's own answer, picked for
the day."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from helpers import (
    add_tenant,
    add_unit,
    apply_payment,
    approve,
    charge,
    decline_bill,
    decline_entry,
    enter_bill,
    import_statement,
    make_pmc,
    offer_lease,
    open_application_link,
    open_lease,
    post_entry,
    prepare_bank,
    propose_entry,
    record_decision,
    reverse_payment,
    send_offer,
    sign_for,
    sign_offer,
    staff_named,
    submit_application,
    transfer_batch,
)
from people import join_as_owner, join_as_staff, join_as_tenant

from pms.api import today
from pms.api.today import months_ended

DAY = timedelta(days=1)


def on_this_day() -> None:
    """Today's dates (UTC), worked out again before each test (tests/conftest.py,
    pytest_runtest_setup), so a run past midnight compares them with the database's."""
    global TODAY, START
    TODAY = datetime.now(UTC).date()
    START = TODAY - timedelta(days=90)


on_this_day()


def first_of(day, months_back):
    """The first day of the month months_back before day's."""
    month = day.replace(day=1)
    for _ in range(months_back):
        month = (month - DAY).replace(day=1)
    return month


def at(day):
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


@pytest.fixture
def staff(client, conn, app_conn, pmc):
    return join_as_staff(client, conn, app_conn, pmc)


def lease_of(conn, pmc, name):
    prop = pmc.owners[0].property_id
    unit = add_unit(conn, pmc.pmc_id, prop, name)
    tenant = add_tenant(conn, pmc.pmc_id, prop, f"Tenant of {name}")
    return unit, open_lease(conn, pmc.pmc_id, unit, START, None, "1500.00", [tenant])


def test_the_day_shows_what_needs_someone(client, conn, staff, pmc):
    # Month-end: the operating account was reconciled through the month before last.
    approve(conn, pmc.pmc_id, pmc.operating_bank_id, at(first_of(TODAY, 2)), at(first_of(TODAY, 1)))
    # Rent: Unit 1 owes rent from ten days ago (and some due tomorrow, not late yet); Unit 2
    # paid its rent.
    unit, late = lease_of(conn, pmc, "Unit 1")
    charge(conn, pmc.pmc_id, late, TODAY - 10 * DAY, "1500.00")
    charge(conn, pmc.pmc_id, late, TODAY - 9 * DAY, "35.00", "fee")  # a fee, not rent
    charge(conn, pmc.pmc_id, late, TODAY + DAY, "1500.00")
    _, paid = lease_of(conn, pmc, "Unit 2")
    rent = charge(conn, pmc.pmc_id, paid, TODAY - 10 * DAY, "1500.00")
    (payment,) = transfer_batch(conn, [(pmc.operating_cash, pmc.owners[0].account, "1500.00")])
    apply_payment(conn, pmc.pmc_id, rent, payment, Decimal("1500.00"))
    # Bills: due in three days, past due, due in a month, and one the owner declined.
    for reference, due in (("SOON", 3), ("PAST", -5), ("LATER", 30), ("DECLINED", 2)):
        bill = enter_bill(
            conn,
            pmc.pmc_id,
            pmc.vendor_id,
            pmc.owners[0].account,
            reference,
            TODAY - 20 * DAY,
            TODAY + due * DAY,
            "120.00",
        )
    decline_bill(conn, pmc.pmc_id, bill, TODAY, "Owner 1")
    # Leasing: an application waiting and one decided; a renewal sent and not signed, one
    # signed by everyone, and one not sent.
    link = open_application_link(conn, pmc.pmc_id, unit, staff.person_id)
    waiting = submit_application(conn, pmc.pmc_id, link)
    decided = submit_application(conn, pmc.pmc_id, link)
    record_decision(conn, pmc.pmc_id, decided, staff.person_id, "declined")
    offers = [
        offer_lease(conn, pmc.pmc_id, unit, staff.person_id, START + n * DAY, renews_lease_id=late)
        for n in (100, 200, 300)
    ]
    for offer in offers[:2]:
        send_offer(conn, pmc.pmc_id, offer, staff.person_id)
    sign_offer(conn, pmc.pmc_id, offers[1], 1)

    answer = client.get("/api/today")
    day = answer.json()

    assert answer.status_code == 200, answer.text
    assert day["on"] == str(TODAY)
    assert [
        (x["unit"], x["tenants"], x["rent_past_due"], x["oldest_due_on"]) for x in day["late_rent"]
    ] == [("Unit 1", ["Tenant of Unit 1"], "1500.00", str(TODAY - 10 * DAY))]
    assert sorted(b["reference"] for b in day["bills_due"]) == ["PAST", "SOON"]
    (operating,) = day["unreconciled"]
    assert (
        operating["closed_through"],
        operating["months"],
        operating["waiting_for_approval"],
    ) == (
        str(first_of(TODAY, 1) - DAY),
        [first_of(TODAY, 1).strftime("%Y-%m")],
        None,
    )
    assert [a["id"] for a in day["applications"]] == [str(waiting)]
    assert [o["id"] for o in day["unsigned_offers"]] == [str(offers[0])]


def test_a_month_end_prepared_waits_for_approval(client, conn, staff, pmc):
    # Last month's statement is in and its month-end prepared; nobody has approved it yet.
    last_month, last_day = first_of(TODAY, 1), first_of(TODAY, 0) - DAY
    import_statement(
        conn, pmc.pmc_id, pmc.operating_bank_id, staff.person_id, last_month, last_day, []
    )
    prepare_bank(conn, pmc.pmc_id, pmc.operating_bank_id, last_day, staff.person_id)

    (operating,) = client.get("/api/today").json()["unreconciled"]

    assert (
        operating["bank_account_id"],
        operating["closed_through"],
        operating["months"],
        operating["waiting_for_approval"],
    ) == (str(pmc.operating_bank_id), None, [last_month.strftime("%Y-%m")], str(last_day))


def test_journal_entries_wait_until_posted_or_declined(client, conn, staff, pmc):
    bookkeeper = staff_named(conn, pmc.pmc_id, "Bookkeeper 1")
    move = [(pmc.operating_cash, pmc.owners[0].account, "25.00")]
    waiting, posted, declined = (
        propose_entry(conn, pmc.pmc_id, bookkeeper, TODAY, memo, move)
        for memo in ("Waiting", "Posted", "Declined")
    )
    post_entry(conn, pmc.pmc_id, posted, staff.person_id)
    decline_entry(conn, pmc.pmc_id, declined, staff.person_id)

    (entry,) = client.get("/api/today").json()["journal_waiting"]

    assert (entry["id"], entry["memo"], entry["proposed_by"], entry["lines"]) == (
        str(waiting),
        "Waiting",
        "Bookkeeper 1",
        [
            {
                "from_account": pmc.operating_cash,
                "to_account": pmc.owners[0].account,
                "amount": "25.00",
            }
        ],
    )


def test_a_quiet_day_shows_nothing(client, conn, staff, pmc):
    # Each trust bank account has its broker on file.
    for bank in (pmc.operating_bank_id, pmc.deposit_bank_id):
        sign_for(conn, pmc.pmc_id, bank, staff.person_id, "broker", on=date(2026, 1, 1))
    answer = client.get("/api/today", params={"on": "2026-10-13"})

    assert answer.status_code == 200
    assert answer.json() == {
        "on": "2026-10-13",
        "late_rent": [],
        "bills_due": [],
        "unreconciled": [],
        "applications": [],
        "unsigned_offers": [],
        "journal_waiting": [],
        "vendor_insurance": [],
        "company_fees": [],
        "signers": [],
        "renters_insurance": [],
        "deposits_to_receive": [],
        "deposits_to_return": [],
        "owner_draws": None,
        "month_to_month": [],
        "move_out_notices": [],
        "messages_waiting": [],
        "drafts_waiting": [],
        "rent_not_posted": None,
        "autopays_moved": [],
        "part_disputes": [],
        "backup_stale": None,
        "untrusted_proxies": [],
        "staff_invites_waiting": [],
        "payout_banks": [],
    }


def test_rent_not_posted_for_two_days_is_noted_with_the_last_day_it_did(client, conn, staff, pmc):
    """docs/edge-cases.md H-021: when the nightly run's thread died, it failed every night or it
    was off, rent, late fees and draws silently stopped posting and no page said when rent last
    posted. Needs attention says it once two days pass without a run, by itself or Run rent now."""
    prop = pmc.owners[0].property_id
    unit = add_unit(conn, pmc.pmc_id, prop, "Unit 9")
    open_lease(
        conn,
        pmc.pmc_id,
        unit,
        START,
        None,
        "1000.00",
        [add_tenant(conn, pmc.pmc_id, prop, "Tenant 9")],
    )

    def noted(on):
        return client.get("/api/today", params={"on": str(on)}).json()["rent_not_posted"]

    # Never posted, the lease entered today: its first night is still to come.
    assert noted(TODAY) is None
    assert noted(TODAY + DAY) is None
    assert noted(TODAY + 2 * DAY) == {"last_posted_on": None, "waiting_since": str(TODAY)}

    conn.execute("SELECT trust_run_rent(%s, %s, %s)", (pmc.pmc_id, TODAY.replace(day=1), TODAY))
    assert noted(TODAY + DAY) is None
    assert noted(TODAY + 2 * DAY) == {"last_posted_on": str(TODAY), "waiting_since": str(TODAY)}
    # Another company's run is none of this one's.
    other = make_pmc(conn)
    conn.execute(
        "SELECT trust_run_rent(%s, %s, %s)", (other.pmc_id, TODAY.replace(day=1), TODAY + DAY)
    )
    assert noted(TODAY + 3 * DAY) == {"last_posted_on": str(TODAY), "waiting_since": str(TODAY)}


def test_a_company_with_no_lease_needs_no_rent_run(client, conn, staff, pmc):
    assert (
        client.get("/api/today", params={"on": str(TODAY + 30 * DAY)}).json()["rent_not_posted"]
        is None
    )


def test_a_lease_gone_month_to_month_is_noted_for_thirty_days_while_it_is(client, conn, staff, pmc):
    # ADR 0010 phase 1c: the nightly run took its term month to month with no renewal signed.
    prop = pmc.owners[0].property_id
    tenant = add_tenant(conn, pmc.pmc_id, prop, "Tenant 4")
    unit = add_unit(conn, pmc.pmc_id, prop, "Unit 4")
    term_end = TODAY + 2 * DAY
    lease = open_lease(conn, pmc.pmc_id, unit, START, term_end, "1500.00", [tenant])
    conn.execute("SELECT trust_roll_over_leases(%s, %s)", (pmc.pmc_id, term_end + DAY))

    def noted(on):
        return client.get("/api/today", params={"on": str(on)}).json()["month_to_month"]

    assert noted(term_end + DAY) == [
        {
            "lease_id": str(lease),
            "property": "Property 1",
            "unit": "Unit 4",
            "tenants": ["Tenant 4"],
            "term_ended_on": str(term_end),
            "rolled_on": str(term_end + DAY),
        }
    ]
    assert noted(term_end) == []  # not yet
    assert len(noted(term_end + 30 * DAY)) == 1
    assert noted(term_end + 31 * DAY) == []  # a month on, it's a month-to-month lease like any
    # Once it ends after all (a notice), it isn't month to month any more.
    conn.execute("SELECT trust_end_lease(%s, %s, %s)", (pmc.pmc_id, lease, term_end + 40 * DAY))
    assert noted(term_end + DAY) == []


def test_an_autopay_stopped_as_the_payments_account_changed_is_noted_until_set_up_again(
    client, conn, staff, pmc
):
    # docs/edge-cases.md P-065 (src/pms/autopay_homes.py): its tenant was emailed; staff see it.
    prop = pmc.owners[0].property_id
    tenant = add_tenant(conn, pmc.pmc_id, prop, "Tenant 6")
    unit = add_unit(conn, pmc.pmc_id, prop, "Unit 6")
    lease = open_lease(conn, pmc.pmc_id, unit, START, None, "1500.00", [tenant])

    def autopay_of(lease, tenant):
        return conn.execute(
            "INSERT INTO trust_autopay (pmc_id, lease_id, tenant_id, rule, amount, partner)"
            " VALUES (%s, %s, %s, 'balance', '2000.00', 'stripe') RETURNING id",
            (pmc.pmc_id, lease, tenant),
        ).fetchone()[0]

    def stops(autopay_id, why):
        conn.execute(
            "INSERT INTO trust_autopay_stops (pmc_id, autopay_id, why) VALUES (%s, %s, %s)",
            (pmc.pmc_id, autopay_id, why),
        )

    stops(autopay_of(lease, tenant), "account changed")
    # Another tenant turned theirs off: nothing for staff.
    elsewhere = add_tenant(conn, pmc.pmc_id, prop, "Tenant 7")
    unit_7 = add_unit(conn, pmc.pmc_id, prop, "Unit 7")
    stops(
        autopay_of(
            open_lease(conn, pmc.pmc_id, unit_7, START, None, "900.00", [elsewhere]), elsewhere
        ),
        "tenant",
    )

    def noted(on):
        return client.get("/api/today", params={"on": str(on)}).json()["autopays_moved"]

    assert noted(TODAY) == [
        {
            "lease_id": str(lease),
            "property": "Property 1",
            "unit": "Unit 6",
            "tenant": "Tenant 6",
            "stopped_on": str(TODAY),
        }
    ]
    assert noted(TODAY - DAY) == [] and len(noted(TODAY + 29 * DAY)) == 1
    assert noted(TODAY + 30 * DAY) == []
    # The tenant sets autopay up again: nothing more to do.
    autopay_of(lease, tenant)
    assert noted(TODAY) == []


def test_the_day_is_the_sessions_pmc(client, conn, staff, pmc):
    other = make_pmc(conn)
    _, theirs = lease_of(conn, other, "Unit 1")
    charge(conn, other.pmc_id, theirs, TODAY - 10 * DAY, "1500.00")

    assert client.get("/api/today").json()["late_rent"] == []


@pytest.mark.parametrize("caller", ["nobody", "owner", "tenant"])
def test_only_staff_see_the_day(client, conn, app_conn, pmc, caller):
    if caller == "owner":
        join_as_owner(client, app_conn, pmc)
    elif caller == "tenant":
        join_as_tenant(client, conn, app_conn, pmc)

    assert client.get("/api/today").status_code == (401 if caller == "nobody" else 403)


@pytest.mark.parametrize("on", ["not a day", "2026-02-30"])
def test_a_day_that_is_not_one_is_refused(client, staff, on):
    assert client.get("/api/today", params={"on": on}).status_code == 422


def test_months_ended_run_from_the_first_open_month_to_the_last_one_ended():
    assert months_ended(date(2026, 9, 1), date(2026, 10, 13)) == ["2026-09"]
    assert months_ended(date(2026, 9, 15), date(2026, 10, 1)) == ["2026-09"]
    assert months_ended(date(2025, 11, 1), date(2026, 2, 28)) == ["2025-11", "2025-12", "2026-01"]
    assert months_ended(date(2026, 10, 1), date(2026, 10, 31)) == []


@pytest.mark.parametrize("alone", [0, 10**9], ids=["lease by lease", "all at once"])
def test_late_rent_is_the_same_read_lease_by_lease_or_all_at_once(conn, pmc, monkeypatch, alone):
    """Late rent is read for the leases whose own payments haven't covered their rent, lease by
    lease, or for the company all at once when most haven't (today.ALONE): the same rents."""
    monkeypatch.setattr(today, "ALONE", alone)
    _, owing = lease_of(conn, pmc, "Unit 1")
    old = charge(conn, pmc.pmc_id, owing, TODAY - 40 * DAY, "1500.00")
    charge(conn, pmc.pmc_id, owing, TODAY - 10 * DAY, "1500.00")
    charge(conn, pmc.pmc_id, owing, TODAY - 5 * DAY, "200.00", "credit")
    (part,) = transfer_batch(conn, [(pmc.operating_cash, pmc.owners[0].account, "1000.00")])
    apply_payment(conn, pmc.pmc_id, old, part, Decimal("1000.00"))
    # Paid in full, then the payment bounced: owing again.
    _, bounced = lease_of(conn, pmc, "Unit 2")
    rent = charge(conn, pmc.pmc_id, bounced, TODAY - 10 * DAY, "1500.00")
    (paid,) = transfer_batch(conn, [(pmc.operating_cash, pmc.owners[0].account, "1500.00")])
    apply_payment(conn, pmc.pmc_id, rent, paid, Decimal("1500.00"))
    (back,) = transfer_batch(conn, [(pmc.owners[0].account, pmc.operating_cash, "1500.00")])
    reverse_payment(conn, pmc.pmc_id, rent, paid, back, Decimal("1500.00"))
    # Paid in full; and a credit that covers all its rent; and rent not due yet.
    for name, covered in (("Unit 3", "payment"), ("Unit 4", "credit"), ("Unit 5", "later")):
        _, lease = lease_of(conn, pmc, name)
        rent = charge(
            conn, pmc.pmc_id, lease, TODAY + (DAY if covered == "later" else -3 * DAY), "900.00"
        )
        if covered == "payment":
            (paid,) = transfer_batch(conn, [(pmc.operating_cash, pmc.owners[0].account, "900.00")])
            apply_payment(conn, pmc.pmc_id, rent, paid, Decimal("900.00"))
        if covered == "credit":
            charge(conn, pmc.pmc_id, lease, TODAY - 3 * DAY, "900.00", "credit")

    late = sorted(today.rent_past_due(conn, pmc.pmc_id, TODAY))

    # The credit comes off the oldest open rent first.
    assert late == sorted(
        [
            (owing, TODAY - 40 * DAY, Decimal("300.00")),
            (owing, TODAY - 10 * DAY, Decimal("1500.00")),
            (bounced, TODAY - 10 * DAY, Decimal("1500.00")),
        ]
    )
