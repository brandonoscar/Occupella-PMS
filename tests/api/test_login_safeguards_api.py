"""Logins the founder's decisions of 11/15 change, through the API (migration 20261116000500;
docs/edge-cases.md U-010, U-014, U-015): an admin brings a disabled login back; an invite to a
login that signs in already is only emailed, and its person told their password changed; a
tenant that is a company signs in with several logins; and inviting again a staff member who
signs in takes a second admin. Every name and address here is synthetic."""

import uuid
from datetime import date

import pytest
from fastapi.testclient import TestClient
from helpers import add_staff, add_unit, open_lease
from people import PASSWORD, accept, join_as_staff, join_as_tenant, tenant_of

from pms import email
from pms.api.app import TAKEN_NO_EMAIL, create_app

NEW_PASSWORD = "another long synthetic passphrase"


class Kept:
    name = "fake"

    def __init__(self):
        self.sent: list[email.Message] = []

    def send(self, message):
        self.sent.append(message)


def link_in(message) -> str:
    return next(line for line in message.body.splitlines() if "/invite#" in line).strip()


def token_in(message) -> str:
    return link_in(message).split("#", 1)[1]


def ok(answer, status=200):
    assert answer.status_code == status, answer.text
    return answer.json() if answer.content else None


@pytest.fixture
def kept(client):
    sender = Kept()
    client.app.state.email = sender
    return sender


@pytest.fixture
def admin(client, conn, app_conn, pmc):
    return join_as_staff(client, conn, app_conn, pmc, name="Admin 1")


def people_row(client, login_id):
    return next(p for p in ok(client.get("/api/people")) if p["login_id"] == str(login_id))


def emails_of(conn, pmc, kind):
    return conn.execute(
        "SELECT to_address, owner_id, tenant_id, staff_id FROM trust_emails"
        " WHERE pmc_id = %s AND kind = %s ORDER BY created_at",
        (pmc.pmc_id, kind),
    ).fetchall()


# --- bringing a disabled login back (U-010) ---------------------------------------------------


def test_an_admin_brings_a_disabled_login_back_and_a_new_invite_signs_them_in(
    client, other_client, conn, app_conn, pmc, admin
):
    tenant = join_as_tenant(other_client, conn, app_conn, pmc)
    ok(client.post(f"/api/logins/{tenant.login_id}/disable", json={}), 204)
    assert other_client.get("/api/me").status_code == 401

    ok(client.post(f"/api/logins/{tenant.login_id}/enable", json={"reason": "By mistake"}), 204)

    # Its old session stays ended, and its old password signs in no more: it reads as invited.
    assert other_client.get("/api/me").status_code == 401
    assert people_row(client, tenant.login_id)["status"] == "invited"
    signing = {"pmc_id": str(pmc.pmc_id), "email": tenant.email, "password": PASSWORD}
    assert other_client.post("/api/sign-in", json=signing).status_code == 401
    # A new invite is shown (nobody signs in with the login), and signs them in again.
    made = ok(
        client.post(
            "/api/invites",
            json={"kind": "tenant", "person_id": str(tenant.person_id), "email": tenant.email},
        ),
        201,
    )
    token = made["url"].split("#", 1)[1]
    ok(other_client.post("/api/invites/accept", json=accept(token, NEW_PASSWORD)))
    assert people_row(client, tenant.login_id)["status"] == "active"
    assert conn.execute(
        "SELECT enabled_by, reason FROM trust_login_enablings WHERE login_id = %s",
        (tenant.login_id,),
    ).fetchall() == [(admin.person_id, "By mistake")]


def test_only_an_admin_brings_a_login_back(client, other_client, conn, app_conn, pmc, admin):
    tenant = join_as_tenant(other_client, conn, app_conn, pmc)
    ok(client.post(f"/api/logins/{tenant.login_id}/disable", json={}), 204)
    with TestClient(create_app(client.app.state.settings)) as clerk_client:
        join_as_staff(clerk_client, conn, app_conn, pmc, name="Clerk 1", roles=[])
        refused = clerk_client.post(
            f"/api/logins/{tenant.login_id}/enable", json={"reason": "Asked"}
        )
    assert refused.status_code == 403
    assert refused.json()["detail"] == "only an admin brings a login back"
    with TestClient(create_app(client.app.state.settings)) as nobody:
        signed_out = nobody.post(f"/api/logins/{tenant.login_id}/enable", json={"reason": "x"})
    assert signed_out.status_code == 401


@pytest.mark.parametrize("body", [{}, {"reason": ""}, {"reason": "x" * 501}, {"reason": 7}])
def test_bringing_a_login_back_says_why(client, conn, app_conn, pmc, admin, body):
    assert client.post(f"/api/logins/{uuid.uuid4()}/enable", json=body).status_code == 422


def test_only_a_disabled_login_of_the_company_comes_back(
    client, other_client, conn, app_conn, pmc, admin
):
    tenant = join_as_tenant(other_client, conn, app_conn, pmc)
    enabled = client.post(f"/api/logins/{tenant.login_id}/enable", json={"reason": "Again"})
    assert enabled.status_code == 409
    assert enabled.json()["detail"] == "this login isn't disabled"
    blank = client.post(f"/api/logins/{tenant.login_id}/enable", json={"reason": "   "})
    assert blank.status_code == 422
    assert client.post(f"/api/logins/{uuid.uuid4()}/enable", json={"reason": "x"}).status_code == (
        404
    )


# --- invites can't take over a login (U-014) --------------------------------------------------


def test_an_invite_to_a_login_in_use_is_only_emailed_and_its_person_told_of_the_change(
    client, other_client, conn, app_conn, pmc, admin, kept
):
    tenant = join_as_tenant(other_client, conn, app_conn, pmc)
    body = {"kind": "tenant", "person_id": str(tenant.person_id), "email": tenant.email}

    made = ok(client.post("/api/invites", json=body), 201)

    assert made["url"] is None
    assert made["sent_to"] == tenant.email
    assert made["emailed"] is True
    (message,) = [m for m in kept.sent if m.to == tenant.email]
    token = token_in(message)
    assert token not in str(made)
    # The person uses it from their own inbox; their password changed, and they are told.
    other_client.app.state.email = kept
    ok(other_client.post("/api/invites/accept", json=accept(token, NEW_PASSWORD)))
    assert emails_of(conn, pmc, "password_changed") == [
        (tenant.email, None, tenant.person_id, None)
    ]
    (told,) = [m for m in kept.sent if m.subject.endswith("password was changed")]
    assert told.to == tenant.email
    assert "/invite#" not in told.body


def test_without_email_an_invite_to_a_login_in_use_is_refused_in_words(
    client, other_client, conn, app_conn, pmc, admin
):
    tenant = join_as_tenant(other_client, conn, app_conn, pmc)
    invites = conn.execute("SELECT count(*) FROM trust_invites").fetchone()[0]

    refused = client.post(
        "/api/invites",
        json={"kind": "tenant", "person_id": str(tenant.person_id), "email": tenant.email},
    )

    assert refused.status_code == 409
    assert refused.json()["detail"].startswith("This tenant signs in already")
    assert conn.execute("SELECT count(*) FROM trust_invites").fetchone()[0] == invites


def test_a_first_invite_is_shown_and_tells_nobody_of_a_change(
    client, other_client, conn, app_conn, pmc, admin, kept
):
    made = ok(
        client.post(
            "/api/invites",
            json={
                "kind": "owner",
                "person_id": str(pmc.owners[0].owner_id),
                "email": "o@example.com",
            },
        ),
        201,
    )
    assert made["url"].startswith("http://testserver/invite#")
    assert made["sent_to"] is None
    ok(other_client.post("/api/invites/accept", json=accept(made["url"].split("#", 1)[1])))
    assert emails_of(conn, pmc, "password_changed") == []


# --- several logins for one tenant (a company) ------------------------------------------------


def test_a_company_tenant_signs_in_with_another_login_and_sees_its_leases(
    client, other_client, conn, app_conn, pmc, admin
):
    tenant_id = tenant_of(conn, pmc)
    place = conn.execute(
        "SELECT property_id FROM trust_tenants WHERE id = %s", (tenant_id,)
    ).fetchone()[0]
    unit = add_unit(conn, pmc.pmc_id, place, "Suite 200")
    lease = open_lease(conn, pmc.pmc_id, unit, date(2026, 1, 1), None, "4200.00", [tenant_id])
    first = ok(
        client.post(
            "/api/invites",
            json={"kind": "tenant", "person_id": str(tenant_id), "email": "ap@example.com"},
        ),
        201,
    )
    without = client.post(
        "/api/invites",
        json={"kind": "tenant", "person_id": str(tenant_id), "email": "fm@example.com"},
    )
    assert without.status_code == 409
    assert without.json()["detail"] == "this tenant signs in as ap@example.com"
    second = ok(
        client.post(
            "/api/invites",
            json={
                "kind": "tenant",
                "person_id": str(tenant_id),
                "email": "fm@example.com",
                "another": True,
            },
        ),
        201,
    )
    assert first["login_id"] != second["login_id"]

    for made, browser in ((first, other_client), (second, None)):
        token = made["url"].split("#", 1)[1]
        with TestClient(create_app(client.app.state.settings)) as fresh:
            signed = browser or fresh
            ok(signed.post("/api/invites/accept", json=accept(token)))
            assert ok(signed.get("/api/me"))["person_id"] == str(tenant_id)
            assert [row["lease_id"] for row in ok(signed.get("/api/tenant/leases"))] == [str(lease)]

    page = ok(client.get(f"/api/tenants/{tenant_id}"))
    assert [(login["email"], login["portal"]) for login in page["logins"]] == [
        ("ap@example.com", "active"),
        ("fm@example.com", "active"),
    ]
    assert (page["portal"], page["login_email"]) == ("active", "ap@example.com")
    rows = [p for p in ok(client.get("/api/people")) if p["person_id"] == str(tenant_id)]
    assert [p["email"] for p in rows] == ["ap@example.com", "fm@example.com"]
    lease_people = ok(client.get(f"/api/leases/{lease}"))["people"]
    assert [p["login_email"] for p in lease_people] == ["ap@example.com"]


def test_only_a_tenant_takes_another_login(client, conn, app_conn, pmc, admin):
    refused = client.post(
        "/api/invites",
        json={
            "kind": "owner",
            "person_id": str(pmc.owners[0].owner_id),
            "email": "o@example.com",
            "another": True,
        },
    )
    assert refused.status_code == 422
    assert refused.json()["detail"] == "only a tenant signs in with more than one login"
    assert (
        client.post(
            "/api/invites",
            json={
                "kind": "tenant",
                "person_id": str(tenant_of(conn, pmc)),
                "email": "t@example.com",
                "another": "maybe",
            },
        ).status_code
        == 422
    )


# --- inviting a staff member again takes a second admin (U-015) -------------------------------


@pytest.fixture
def two_admins(client, other_client, conn, app_conn, pmc, admin, kept):
    """A second admin on the other browser (both sending email) and a staff member who signs in."""
    second = join_as_staff(other_client, conn, app_conn, pmc, name="Admin 2")
    other_client.app.state.email = kept
    with TestClient(create_app(client.app.state.settings)) as third:
        broker = join_as_staff(third, conn, app_conn, pmc, name="Broker 3", roles=["approve"])
    return second, broker


def reinvite(client, broker):
    return client.post(
        "/api/invites",
        json={"kind": "staff", "person_id": str(broker.person_id), "email": broker.email},
    )


def test_inviting_again_a_staff_member_who_signs_in_waits_for_another_admin(
    client, other_client, conn, app_conn, pmc, admin, kept, two_admins
):
    second, broker = two_admins
    asked = ok(reinvite(client, broker), 202)
    assert (asked["url"], asked["sent_to"]) == (None, broker.email)
    # Asking again is the same request.
    assert ok(reinvite(client, broker), 202)["waiting_for"] == asked["waiting_for"]
    (mine,) = ok(client.get("/api/invites/requests"))
    assert (mine["id"], mine["name"], mine["email"], mine["asked_by"], mine["yours"]) == (
        asked["waiting_for"],
        "Broker 3",
        broker.email,
        "Admin 1",
        True,
    )
    (theirs,) = ok(other_client.get("/api/invites/requests"))
    assert theirs["yours"] is False
    assert ok(client.get("/api/today"))["staff_invites_waiting"][0]["id"] == asked["waiting_for"]
    invites = conn.execute("SELECT count(*) FROM trust_invites").fetchone()[0]

    # The admin who asked can't approve it; another can, and it is emailed, never shown.
    own = client.post(f"/api/invites/requests/{asked['waiting_for']}/approve", json={})
    assert own.status_code == 422
    assert own.json()["detail"] == "another admin approves it: not the one who asked"
    approved = ok(
        other_client.post(f"/api/invites/requests/{asked['waiting_for']}/approve", json={}), 201
    )

    assert (approved["url"], approved["sent_to"], approved["emailed"]) == (None, broker.email, True)
    assert conn.execute("SELECT count(*) FROM trust_invites").fetchone()[0] == invites + 1
    (message,) = [m for m in kept.sent if m.to == broker.email and "/invite#" in m.body]
    assert token_in(message) not in str(approved)
    assert ok(client.get("/api/invites/requests")) == []
    again = other_client.post(f"/api/invites/requests/{asked['waiting_for']}/approve", json={})
    assert again.status_code == 404


def test_only_an_admin_approves(client, other_client, conn, app_conn, pmc, admin, kept, two_admins):
    second, broker = two_admins
    asked = ok(reinvite(client, broker), 202)
    with TestClient(create_app(client.app.state.settings)) as clerk_client:
        clerk_client.app.state.email = kept
        join_as_staff(clerk_client, conn, app_conn, pmc, name="Clerk 4", roles=[])
        refused = clerk_client.post(
            f"/api/invites/requests/{asked['waiting_for']}/approve", json={}
        )
        assert refused.status_code == 403
        assert (
            clerk_client.post(
                "/api/invites",
                json={
                    "kind": "staff",
                    "person_id": str(broker.person_id),
                    "email": broker.email,
                },
            ).status_code
            == 403
        )
    with TestClient(create_app(client.app.state.settings)) as nobody:
        assert nobody.get("/api/invites/requests").status_code == 401
        approving = nobody.post(f"/api/invites/requests/{asked['waiting_for']}/approve", json={})
        assert approving.status_code == 401


def test_a_request_waiting_isnt_approved_once_the_server_sends_no_email(
    client, other_client, conn, app_conn, pmc, admin, kept, two_admins
):
    second, broker = two_admins
    asked = ok(reinvite(client, broker), 202)
    invites = conn.execute("SELECT count(*) FROM trust_invites").fetchone()[0]
    # The approving admin's server sends no email now: the invite would go nowhere, as it is
    # never shown, so the approval is refused in words and nothing is recorded.
    other_client.app.state.email = None
    approving = other_client.post(f"/api/invites/requests/{asked['waiting_for']}/approve", json={})
    assert (approving.status_code, approving.json()["detail"]) == (409, TAKEN_NO_EMAIL["staff"])
    assert conn.execute(
        "SELECT count(*) FROM trust_staff_invite_approvals WHERE request_id = %s",
        (asked["waiting_for"],),
    ).fetchone() == (0,)
    assert conn.execute("SELECT count(*) FROM trust_invites").fetchone()[0] == invites
    assert [m for m in kept.sent if m.to == broker.email and "/invite#" in m.body] == []
    # It still waits, and is approved once email is back.
    assert [r["id"] for r in ok(other_client.get("/api/invites/requests"))] == [
        asked["waiting_for"]
    ]
    other_client.app.state.email = kept
    ok(other_client.post(f"/api/invites/requests/{asked['waiting_for']}/approve", json={}), 201)


def test_a_malformed_or_unknown_request_is_refused(client, conn, app_conn, pmc, admin, kept):
    assert client.post("/api/invites/requests/nope/approve", json={}).status_code == 422
    assert client.post(f"/api/invites/requests/{uuid.uuid4()}/approve", json={}).status_code == 404


def test_without_email_a_staff_member_who_signs_in_isnt_invited_again(
    client, other_client, conn, app_conn, pmc, admin
):
    with TestClient(create_app(client.app.state.settings)) as third:
        broker = join_as_staff(third, conn, app_conn, pmc, name="Broker 3", roles=["approve"])
    refused = reinvite(client, broker)
    assert refused.status_code == 409
    assert "python -m pms.admin invite" in refused.json()["detail"]
    # No request waits (none is made without email), and an id the company doesn't have reads
    # as not found before the server's missing email is said, as another company's does.
    approve = client.post(f"/api/invites/requests/{uuid.uuid4()}/approve", json={})
    assert (approve.status_code, approve.json()["detail"]) == (
        404,
        "no invite waits for approval under that id",
    )


def test_a_new_staff_member_is_invited_by_one_admin_as_before(client, conn, app_conn, pmc, admin):
    newcomer = add_staff(conn, pmc.pmc_id, "Newcomer 5")
    made = ok(
        client.post(
            "/api/invites",
            json={"kind": "staff", "person_id": str(newcomer), "email": "newcomer@example.com"},
        ),
        201,
    )
    assert made["url"].startswith("http://testserver/invite#")
