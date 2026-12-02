"""A tenant who left a lease others stay on reads it only up to their day (the founder, 11/15;
docs/edge-cases.md U-100; src/pms/api/tenant.py): in the portal, the lease's ledger, charges,
payments, files, notices and requests dated on or before their departure day, and nothing of it
after; their own receipts of what was paid by then, and their deposit, stay. The tenant who stays
reads it all, and staff's pages are as they were. Every name here is synthetic."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from helpers import (
    PDF,
    add_tenant,
    add_unit,
    charge,
    offer_lease,
    open_lease,
    send_offer,
    transfer_batch,
)
from people import join_as, join_as_staff, join_as_tenant, tenant_of

TODAY = datetime.now(UTC).date()
START = TODAY - timedelta(days=60)
LEFT = TODAY - timedelta(days=20)
END = TODAY + timedelta(days=300)


def on_this_day():
    global TODAY, START, LEFT, END
    TODAY = datetime.now(UTC).date()
    START = TODAY - timedelta(days=60)
    LEFT = TODAY - timedelta(days=20)
    END = TODAY + timedelta(days=300)


def ok(answer, status=200):
    assert answer.status_code == status, answer.text
    return answer.json() if answer.content else None


def at(day, hour=12):
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def lease_document(conn, pmc, lease, title, created_on):
    with conn.transaction():
        document = conn.execute(
            "INSERT INTO trust_documents (pmc_id, kind, lease_id, title, content_type, size,"
            " sha256, created_at) VALUES (%s, 'lease_document', %s, %s, 'application/pdf', %s,"
            " sha256(%s), %s) RETURNING id",
            (pmc.pmc_id, lease, title, len(PDF), PDF, at(created_on)),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO trust_document_files (document_id, pmc_id, content) VALUES (%s, %s, %s)",
            (document, pmc.pmc_id, PDF),
        )
    return document


def request(conn, pmc, lease, tenant, summary, filed_on):
    return conn.execute(
        "INSERT INTO trust_maintenance_requests"
        " (pmc_id, lease_id, tenant_id, summary, entry_allowed, submitted_at)"
        " VALUES (%s, %s, %s, %s, false, %s) RETURNING id",
        (pmc.pmc_id, lease, tenant, summary, at(filed_on)),
    ).fetchone()[0]


@pytest.fixture
def setting(client, other_client, conn, app_conn, pmc):
    """Tenant 1 and Tenant 2 on a lease from START; Tenant 1 (holding a 1500.00 deposit) left on
    LEFT. Before it: the first month's rent, paid; a file; Tenant 1's notice; a request. After
    it: a parking fee, partly paid, one due ahead, a file, Tenant 2's notice and a request.
    `client` is staff; `other_client` is Tenant 1 in the portal."""
    staff = join_as_staff(client, conn, app_conn, pmc, name="Manager 1")
    first = tenant_of(conn, pmc)
    transfer_batch(conn, [(pmc.deposit_cash, pmc.tenant_deposit, "1500.00")])
    second = add_tenant(conn, pmc.pmc_id, pmc.owners[0].property_id, "Tenant 2")
    unit = add_unit(conn, pmc.pmc_id, pmc.owners[0].property_id)
    lease = open_lease(conn, pmc.pmc_id, unit, START, END, "1200.00", [first, second])
    rent = charge(conn, pmc.pmc_id, lease, START, "1200.00")
    after_fee = charge(conn, pmc.pmc_id, lease, LEFT + timedelta(days=5), "80.00", "fee", "Parking")
    charge(conn, pmc.pmc_id, lease, TODAY + timedelta(days=10), "80.00", "fee", "Parking ahead")

    def pay(amount, on):
        body = {"request_id": str(uuid.uuid4()), "amount": amount, "received_on": str(on)}
        return ok(client.post(f"/api/rent/leases/{lease}/payments", json=body), 201)["transfers"][0]

    before_pay = pay("1200.00", LEFT - timedelta(days=10))
    after_pay = pay("50.00", LEFT + timedelta(days=6))
    before_doc = lease_document(conn, pmc, lease, "Move-in checklist", LEFT - timedelta(days=1))
    after_doc = lease_document(conn, pmc, lease, "New parking rules", LEFT + timedelta(days=1))
    conn.execute(
        "INSERT INTO trust_move_out_notices (pmc_id, lease_id, tenant_id, leaving_on, created_at)"
        " VALUES (%s, %s, %s, %s, %s)",
        (pmc.pmc_id, lease, first, TODAY + timedelta(days=30), at(LEFT - timedelta(days=2))),
    )
    before_request = request(conn, pmc, lease, first, "Dripping tap", LEFT - timedelta(days=3))
    after_request = request(conn, pmc, lease, second, "Broken blind", LEFT + timedelta(days=2))
    body = {"tenant_id": str(first), "left_on": str(LEFT)}
    ok(client.post(f"/api/move-out/{lease}/departures", json=body), 201)
    conn.execute(
        "INSERT INTO trust_move_out_notices (pmc_id, lease_id, tenant_id, leaving_on)"
        " VALUES (%s, %s, %s, %s)",
        (pmc.pmc_id, lease, second, TODAY + timedelta(days=40)),
    )
    renewal = offer_lease(
        conn, pmc.pmc_id, unit, staff.person_id, END + timedelta(days=1), renews_lease_id=lease
    )
    send_offer(conn, pmc.pmc_id, renewal, staff.person_id)
    body = {"property_id": str(pmc.owners[0].property_id), "title": "Water off", "body": "Friday."}
    ok(client.post("/api/announcements", json=body), 201)
    join_as_tenant(other_client, conn, app_conn, pmc)
    return {
        "renewal": renewal,
        "staff": staff,
        "first": first,
        "second": second,
        "lease": lease,
        "rent": rent,
        "after_fee": after_fee,
        "before_pay": before_pay,
        "after_pay": after_pay,
        "before_doc": before_doc,
        "after_doc": after_doc,
        "before_request": before_request,
        "after_request": after_request,
    }


def mine(client, lease):
    return {found["lease_id"]: found for found in ok(client.get("/api/tenant/leases"))}[str(lease)]


def memos(ledger):
    detail = ledger["columns"].index("detail")
    return [row[detail] for row in ledger["rows"]]


def test_a_tenant_who_left_reads_the_lease_only_up_to_their_day(other_client, setting):
    lease = setting["lease"]
    shown = mine(other_client, lease)

    assert shown["left_on"] == str(LEFT)
    assert shown["balance_due"] == "0.00"  # the rent, paid by their day; the parking is after
    assert [p["transfer_id"] for p in shown["payments"]] == [setting["before_pay"]]
    assert shown["coming_due"] == []
    assert shown["next_charge"] is None
    assert shown["each_month"] == []
    assert shown["in_effect"] is False
    assert shown["renters_insurance"] is None
    assert shown["deposit_asked"] is None
    assert shown["deposit_held"] == "1500.00"  # under their own name still
    assert [f["title"] for f in shown["files"]] == ["Move-in checklist"]
    assert shown["move_out_notice"]["given_by"] == "Tenant 1"

    ledger = ok(other_client.get(f"/api/tenant/leases/{lease}/ledger"))
    assert ledger["title"] == f"Tenant ledger through {LEFT.isoformat()}"
    assert not any("Parking" in str(m) for m in memos(ledger))
    later = ok(other_client.get(f"/api/tenant/leases/{lease}/ledger", params={"as_of": str(TODAY)}))
    assert later["title"] == ledger["title"]
    earlier = LEFT - timedelta(days=15)
    sooner = ok(
        other_client.get(f"/api/tenant/leases/{lease}/ledger", params={"as_of": str(earlier)})
    )
    assert sooner["title"] == f"Tenant ledger through {earlier.isoformat()}"
    download = other_client.get(f"/api/tenant/leases/{lease}/ledger/download?format=csv")
    assert download.status_code == 200
    assert "Parking" not in download.text


def test_nothing_of_the_lease_after_their_day_opens_for_them(other_client, setting):
    lease = setting["lease"]
    base = f"/api/tenant/leases/{lease}"

    def source(kind, ident):
        return other_client.get(f"{base}/ledger/sources/{kind}/{ident}")

    assert source("charge", setting["rent"]).status_code == 200
    assert source("charge", setting["after_fee"]).status_code == 404
    assert source("charge", "not-an-id").status_code == 404
    assert source("payment", setting["before_pay"]).status_code == 200
    assert source("payment", setting["after_pay"]).status_code == 404
    assert other_client.get(f"{base}/documents/{setting['before_doc']}").status_code == 200
    assert other_client.get(f"{base}/documents/{setting['after_doc']}").status_code == 404
    receipt = "/api/tenant/payments/{}/receipt"
    assert other_client.get(receipt.format(setting["before_pay"])).status_code == 200
    assert other_client.get(receipt.format(setting["after_pay"])).status_code == 404
    requests = [r["id"] for r in ok(other_client.get("/api/tenant/requests"))]
    assert requests == [str(setting["before_request"])]
    assert ok(other_client.get("/api/tenant/renewals")) == []
    assert ok(other_client.get("/api/tenant/announcements")) == []


def test_the_tenant_who_stays_and_staff_read_it_all(client, conn, app_conn, pmc, setting):
    lease = setting["lease"]
    staff_ledger = ok(client.get(f"/api/leases/{lease}/ledger"))
    assert any("Parking" in str(line["memo"]) for line in staff_ledger["lines"])
    page = ok(client.get(f"/api/leases/{lease}"))
    assert {p["name"]: p["left_on"] for p in page["people"]} == {
        "Tenant 1": str(LEFT),
        "Tenant 2": None,
    }

    client.cookies.clear()
    join_as(client, app_conn, pmc.pmc_id, "tenant", setting["second"])
    shown = mine(client, lease)
    assert shown["left_on"] is None
    assert shown["balance_due"] == "30.00"  # the parking, 80.00 less 50.00 paid
    assert {p["transfer_id"] for p in shown["payments"]} == {
        setting["before_pay"],
        setting["after_pay"],
    }
    assert [c["memo"] for c in shown["coming_due"]] == ["Parking ahead"]
    assert shown["in_effect"] is True
    assert sorted(f["title"] for f in shown["files"]) == ["Move-in checklist", "New parking rules"]
    assert shown["move_out_notice"]["given_by"] == "Tenant 2"
    base = f"/api/tenant/leases/{lease}"
    assert any("Parking" in str(m) for m in memos(ok(client.get(f"{base}/ledger"))))
    assert client.get(f"{base}/ledger/sources/charge/{setting['after_fee']}").status_code == 200
    assert client.get(f"/api/tenant/payments/{setting['after_pay']}/receipt").status_code == 200
    assert len(ok(client.get("/api/tenant/requests"))) == 2
    assert [o["id"] for o in ok(client.get("/api/tenant/renewals"))] == [str(setting["renewal"])]
    assert [n["title"] for n in ok(client.get("/api/tenant/announcements"))] == ["Water off"]
