"""Commercial leases and the day a deposit's deadline counts from (migration 20261116000300; the
founder, 11/15; docs/edge-cases.md D-129; src/pms/api/commercial.py, src/pms/deposit_deadline.py):
a property's use from a day, a commercial lease's own deposit return days counted from its last
day, and a residential lease's strictest rule counted from the day its tenants actually left: the
earliest of its last day, the vacate day staff enter at Move-out's end and its notice's day once
past. Move-outs, the Dashboard and the deposit statement read it. Every name is synthetic."""

import io
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from helpers import add_tenant, add_unit, make_pmc, open_account, open_lease, transfer_batch
from people import join_as_staff, join_as_tenant, tenant_of
from pypdf import PdfReader

from pms.deposit_deadline import Terms, left_on, return_by, rule_of


def today():
    return datetime.now(UTC).date()


def ok(answer, status=200):
    assert answer.status_code == status, answer.text
    return answer.json() if answer.content else None


def refused(answer, status, detail=None):
    assert answer.status_code == status, answer.text
    if detail is not None:
        assert detail in str(answer.json()["detail"]), answer.text


@pytest.fixture
def staff(client, conn, app_conn, pmc):
    return join_as_staff(client, conn, app_conn, pmc, name="Manager 1")


@pytest.fixture
def started():
    return today() - timedelta(days=200)


@pytest.fixture
def lease(conn, pmc, started):
    """Tenant 1's month-to-month lease of Unit 1 at Property 1, with a 1200.00 deposit."""
    unit = add_unit(conn, pmc.pmc_id, pmc.owners[0].property_id)
    lease_id = open_lease(conn, pmc.pmc_id, unit, started, None, "1000.00", [tenant_of(conn, pmc)])
    transfer_batch(
        conn,
        [(pmc.deposit_cash, pmc.tenant_deposit, "1200.00")],
        datetime.combine(started, datetime.min.time(), UTC),
    )
    return lease_id


def end(client, lease, on, vacated_on=None):
    body = {"ends_on": str(on)}
    if vacated_on is not None:
        body["vacated_on"] = str(vacated_on)
    return client.post(f"/api/move-out/{lease}/end", json=body)


def use(client, pmc, kind, starts_on):
    body = {"use": kind, "starts_on": str(starts_on)}
    return client.post(f"/api/properties/{pmc.owners[0].property_id}/use", json=body)


def return_days(client, lease, days):
    return client.post(f"/api/leases/{lease}/deposit-return-days", json={"return_days": days})


def shown(client, lease):
    return {m["lease_id"]: m for m in ok(client.get("/api/move-out"))}[str(lease)]


def due(client, on=None):
    params = {} if on is None else {"on": str(on)}
    return ok(client.get("/api/today", params=params))["deposits_to_return"]


def us(day):
    return f"{day:%m/%d/%Y}"


# --- the rule ------------------------------------------------------------------------------------


def test_the_deadline_counts_from_the_day_they_left_or_a_commercial_leases_own_days():
    last = date(2026, 10, 31)
    on = date(2026, 11, 20)
    nothing = Terms()
    assert left_on(None, nothing, on) is None
    assert return_by(None, 0, nothing, on) is None
    assert rule_of(None, 0, nothing, on) is None
    # Residential: the earliest of the last day, the vacate day and the notice's day once past.
    assert left_on(last, Terms(vacated_on=date(2026, 10, 20)), on) == date(2026, 10, 20)
    assert left_on(last, Terms(vacated_on=date(2026, 11, 5)), on) == last
    assert left_on(last, Terms(notice_on=date(2026, 10, 25)), on) == date(2026, 10, 25)
    assert left_on(last, Terms(notice_on=date(2026, 10, 25)), date(2026, 10, 25)) == last
    assert return_by(last, 1, Terms(vacated_on=date(2026, 10, 20)), on) == date(2026, 11, 3)
    assert rule_of(last, 1, Terms(vacated_on=date(2026, 10, 20)), on) == (
        "14 days after 10/20/2026, the day the tenants left"
    )
    assert rule_of(last, 0, nothing, on) == "10 days after 10/31/2026, the lease's last day"
    # Commercial: its own days from its last day, whatever day they left.
    mine = Terms(use="commercial", return_days=30, vacated_on=date(2026, 10, 1))
    assert left_on(last, mine, on) == last
    assert return_by(last, 1, mine, on) == date(2026, 11, 30)
    assert (
        rule_of(last, 1, mine, on)
        == "30 days after 10/31/2026, the lease's last day, as its terms set"
    )
    one = Terms(use="commercial", return_days=1)
    assert (
        rule_of(last, 0, one, on)
        == "1 day after 10/31/2026, the lease's last day, as its terms set"
    )
    # Commercial with no days on file: the strictest rule, saying so.
    bare = Terms(use="commercial")
    assert return_by(last, 0, bare, on) == date(2026, 11, 10)
    assert rule_of(last, 0, bare, on) == (
        "10 days after 10/31/2026, the lease's last day: its terms set no return days,"
        " so the strictest rule"
    )


# --- residential: from the day the tenants left -------------------------------------------------


def test_a_residential_deposit_counts_from_the_day_staff_say_the_tenants_left(
    client, conn, staff, pmc, lease
):
    ended = today() - timedelta(days=1)
    left = today() - timedelta(days=8)
    ok(end(client, lease, ended, left), 204)

    listed = shown(client, lease)
    assert (listed["use"], listed["vacated_on"], listed["left_on"]) == (
        "residential",
        str(left),
        str(left),
    )
    assert listed["return_by"] == str(left + timedelta(days=10))
    assert listed["return_rule"] == f"10 days after {us(left)}, the day the tenants left"
    assert [(d["lease_id"], d["return_by"], d["standing"]) for d in due(client)] == [
        (str(lease), str(left + timedelta(days=10)), "due in 2 days")
    ]
    # The same day again writes nothing more; the lease page shows it.
    ok(end(client, lease, ended, left), 204)
    assert conn.execute(
        "SELECT count(*), max(recorded_by::text) = %s FROM trust_lease_vacate_days"
        " WHERE lease_id = %s",
        (str(staff.person_id), lease),
    ).fetchone() == (1, True)
    terms = ok(client.get(f"/api/leases/{lease}"))["deposit_terms"]
    assert terms == {"use": "residential", "return_days": None, "vacated_on": str(left)}


def test_tenants_who_left_before_the_last_day_are_due_their_deposit_from_then(
    client, conn, staff, pmc, lease
):
    """New York counts from the day they vacated: the Dashboard lists it once they have left,
    the lease's last day still to come."""
    ends = today() + timedelta(days=10)
    left = today() - timedelta(days=2)
    ok(end(client, lease, ends, left), 204)
    ok(
        client.post(
            f"/api/move-out/{lease}/deductions",
            json={"amount": "75.00", "due_on": str(ends), "memo": "Key not returned"},
        ),
        201,
    )
    assert shown(client, lease)["return_by"] == str(left + timedelta(days=14))
    assert [d["return_by"] for d in due(client)] == [str(left + timedelta(days=14))]
    # Left today: not yet a day past, so not listed until tomorrow.
    other = make_lease(conn, pmc, "Unit 2", "Tenant 2")
    ok(end(client, other, ends, today()), 204)
    assert [d["lease_id"] for d in due(client)] == [str(lease)]
    assert str(other) in [d["lease_id"] for d in due(client, today() + timedelta(days=1))]


def make_lease(conn, pmc, unit_name, tenant_name):
    unit = add_unit(conn, pmc.pmc_id, pmc.owners[0].property_id, unit_name)
    tenant = add_tenant(conn, pmc.pmc_id, pmc.owners[0].property_id, tenant_name)
    lease = open_lease(conn, pmc.pmc_id, unit, today() - timedelta(days=90), None, "900", [tenant])
    deposit = open_account(
        conn, pmc.pmc_id, pmc.deposit_bank_id, "tenant_deposit", tenant_id=tenant
    )
    transfer_batch(conn, [(pmc.deposit_cash, deposit, "500.00")])
    return lease


def test_a_notice_to_move_out_counts_once_its_day_has_passed(
    client, other_client, conn, app_conn, staff, pmc, lease
):
    join_as_tenant(other_client, conn, app_conn, pmc)
    leaving = today() + timedelta(days=5)
    ends = today() + timedelta(days=20)
    ok(
        other_client.post(
            f"/api/tenant/leases/{lease}/move-out-notice", json={"leaving_on": str(leaving)}
        ),
        201,
    )
    ok(end(client, lease, ends), 204)
    # Not past yet: the deadline counts from the last day; once past, from the notice's day.
    assert shown(client, lease)["return_by"] == str(ends + timedelta(days=10))
    assert due(client, leaving) == []
    after = due(client, leaving + timedelta(days=1))
    assert [(d["return_by"], d["standing"]) for d in after] == [
        (str(leaving + timedelta(days=10)), "due in 9 days")
    ]


def test_a_notice_from_a_tenant_who_left_the_lease_counts_for_nobody_else(
    client, other_client, conn, app_conn, staff, pmc, lease
):
    stays = add_tenant(conn, pmc.pmc_id, pmc.owners[0].property_id, "Tenant 2")
    conn.execute(
        "INSERT INTO trust_lease_tenants (pmc_id, lease_id, tenant_id) VALUES (%s, %s, %s)",
        (pmc.pmc_id, lease, stays),
    )
    join_as_tenant(other_client, conn, app_conn, pmc)  # Tenant 1
    leaving = today() + timedelta(days=3)
    ok(
        other_client.post(
            f"/api/tenant/leases/{lease}/move-out-notice", json={"leaving_on": str(leaving)}
        ),
        201,
    )
    body = {"tenant_id": str(tenant_of(conn, pmc)), "left_on": str(leaving)}
    ok(client.post(f"/api/move-out/{lease}/departures", json=body), 201)
    ends = today() + timedelta(days=30)
    ok(end(client, lease, ends), 204)
    assert due(client, leaving + timedelta(days=1)) == []
    assert shown(client, lease)["left_on"] == str(ends)


def test_a_vacate_day_is_a_day_of_the_lease_that_has_come(client, conn, staff, pmc, lease, started):
    ends = today() + timedelta(days=5)
    refused(end(client, lease, ends, today() + timedelta(days=1)), 422, "has come")
    refused(end(client, lease, ends, started - timedelta(days=1)), 422, "first day")
    refused(
        client.post(f"/api/move-out/{lease}/end", json={"ends_on": str(ends), "vacated_on": "x"}),
        422,
    )
    # Refused, nothing changed: the lease has no last day and no vacate day.
    assert shown(client, lease)["ends_on"] is None
    assert conn.execute(
        "SELECT count(*) FROM trust_lease_vacate_days WHERE lease_id = %s", (lease,)
    ).fetchone() == (0,)


# --- commercial: its own days ---------------------------------------------------------------------


def test_a_commercial_lease_is_due_back_by_its_own_days_from_its_last_day(
    client, conn, staff, pmc, lease, started
):
    assert ok(use(client, pmc, "commercial", started), 201) == {"changed": True}
    assert ok(use(client, pmc, "commercial", started), 201) == {"changed": False}
    assert ok(return_days(client, lease, 45), 201) == {"changed": True}
    assert ok(return_days(client, lease, 45), 201) == {"changed": False}
    ended = today() - timedelta(days=3)
    ok(end(client, lease, ended, today() - timedelta(days=20)), 204)

    listed = shown(client, lease)
    assert (listed["use"], listed["return_days"], listed["left_on"]) == (
        "commercial",
        45,
        str(ended),
    )
    assert listed["return_by"] == str(ended + timedelta(days=45))
    assert listed["return_rule"] == (
        f"45 days after {us(ended)}, the lease's last day, as its terms set"
    )
    assert [d["return_by"] for d in due(client)] == [str(ended + timedelta(days=45))]
    page = ok(client.get(f"/api/properties/{pmc.owners[0].property_id}"))
    assert page["use"] == "commercial"
    assert [(u["use"], u["starts_on"], u["recorded_by"]) for u in page["uses"]] == [
        ("commercial", str(started), "Manager 1")
    ]
    assert ok(client.get(f"/api/leases/{lease}"))["deposit_terms"]["return_days"] == 45


def test_a_lease_is_commercial_when_its_property_is_on_its_last_day(
    client, conn, staff, pmc, lease
):
    ended = today() - timedelta(days=3)
    ok(end(client, lease, ended), 204)
    ok(use(client, pmc, "commercial", ended + timedelta(days=1)), 201)
    ok(return_days(client, lease, 60), 201)
    listed = shown(client, lease)
    assert (listed["use"], listed["return_by"]) == ("residential", str(ended + timedelta(days=10)))
    # Back to residential, from a later day: the earlier commercial day still holds before it.
    ok(use(client, pmc, "commercial", ended - timedelta(days=30)), 201)
    ok(use(client, pmc, "residential", today() + timedelta(days=30)), 201)
    assert shown(client, lease)["return_by"] == str(ended + timedelta(days=60))
    page = ok(client.get(f"/api/properties/{pmc.owners[0].property_id}"))
    assert page["use"] == "commercial"
    assert [u["use"] for u in page["uses"]] == ["residential", "commercial", "commercial"]


def test_a_commercial_lease_with_no_return_days_keeps_the_strictest_rule_and_says_so(
    client, conn, staff, pmc, lease, started
):
    ok(use(client, pmc, "commercial", started), 201)
    ended = today() - timedelta(days=2)
    ok(end(client, lease, ended), 204)
    listed = shown(client, lease)
    assert listed["return_by"] == str(ended + timedelta(days=10))
    assert "its terms set no return days" in listed["return_rule"]


def test_a_lease_added_with_its_return_days_carries_them(client, conn, staff, pmc):
    unit = add_unit(conn, pmc.pmc_id, pmc.owners[0].property_id, "Suite 100")
    body = {
        "unit_id": str(unit),
        "starts_on": str(today() - timedelta(days=30)),
        "monthly_rent": "4000.00",
        "tenant_ids": [str(tenant_of(conn, pmc))],
        "deposit_return_days": 30,
    }
    made = ok(client.post("/api/setup/leases", json=body), 201)["id"]
    assert ok(client.get(f"/api/leases/{made}"))["deposit_terms"]["return_days"] == 30
    refused(client.post("/api/setup/leases", json={**body, "deposit_return_days": 366}), 422)


def test_the_statement_says_when_the_deposit_was_due_back_and_how_that_was_counted(
    client, conn, staff, pmc, lease
):
    ended = today() - timedelta(days=4)
    left = today() - timedelta(days=9)
    ok(end(client, lease, ended, left), 204)
    ok(
        client.post(
            f"/api/move-out/{lease}/deductions",
            json={"amount": "200.00", "due_on": str(ended), "memo": "Carpet cleaning"},
        ),
        201,
    )
    ok(
        client.post(
            f"/api/move-out/{lease}/return",
            json={"request_id": str(uuid.uuid4()), "on": str(today())},
        ),
        201,
    )
    assert shown(client, lease)["return_rule"] is None  # returned
    tenant = tenant_of(conn, pmc)
    answer = client.get(f"/api/move-out/{lease}/statement", params={"tenant_id": str(tenant)})
    read = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(answer.content)).pages)
    expected = (
        f"Due back by {us(left + timedelta(days=14))}: 14 days after {us(left)}, the day the"
        " tenants left."
    )
    assert expected in " ".join(read.split()), read


# --- who may, and bad input ---------------------------------------------------------------------


@pytest.mark.parametrize("caller", ["nobody", "tenant"])
def test_only_staff_set_a_propertys_use_and_a_leases_return_days(
    client, conn, app_conn, pmc, lease, caller
):
    if caller == "tenant":
        join_as_tenant(client, conn, app_conn, pmc)
    status = 401 if caller == "nobody" else 403
    assert use(client, pmc, "commercial", today()).status_code == status
    assert return_days(client, lease, 30).status_code == status


def test_staff_without_setup_may_not_set_them(
    client, other_client, conn, app_conn, staff, pmc, lease
):
    clerk = join_as_staff(other_client, conn, app_conn, pmc, name="Clerk 2", roles=[])
    role = ok(client.post("/api/custom-roles", json={"name": "Rent only", "areas": ["rent"]}), 201)
    ok(
        client.post(
            f"/api/custom-roles/{role['id']}/staff",
            json={"staff_id": str(clerk.person_id), "granted": True},
        ),
        204,
    )
    refused(use(other_client, pmc, "commercial", today()), 403)
    refused(return_days(other_client, lease, 30), 403)


@pytest.mark.parametrize(
    "body",
    [
        {"use": "industrial", "starts_on": "2026-01-01"},
        {"use": "commercial"},
        {"use": "commercial", "starts_on": "soon"},
    ],
)
def test_a_propertys_use_refuses_bad_input(client, staff, pmc, body):
    path = f"/api/properties/{pmc.owners[0].property_id}/use"
    refused(client.post(path, json=body), 422)


@pytest.mark.parametrize("days", [-1, 366, "thirty", None])
def test_return_days_refuse_bad_input(client, staff, lease, days):
    refused(return_days(client, lease, days), 422)


def test_another_companys_property_and_lease_read_as_not_found(client, conn, staff, pmc):
    other = make_pmc(conn)
    unit = add_unit(conn, other.pmc_id, other.owners[0].property_id)
    theirs = open_lease(conn, other.pmc_id, unit, today(), None, "900", [tenant_of(conn, other)])
    refused(use(client, other, "commercial", today()), 404, "no such property")
    refused(return_days(client, theirs, 30), 404, "no such lease")
    refused(return_days(client, uuid.uuid4(), 30), 404, "no such lease")
