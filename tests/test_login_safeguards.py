"""Logins brought back, invites that can't take a login over, several logins for one tenant
(migration 20261116000500; docs/edge-cases.md U-010, U-014, U-015; the founder, 11/15). The rules
the database keeps whoever writes; the API's behaviour is tests/api/test_login_safeguards_api.py.
Every name and address here is synthetic."""

from datetime import timedelta

import psycopg
import pytest
from helpers import acting_as, add_staff, admin_of, change_role, make_pmc

from pms import accounts


@pytest.fixture
def pmc(conn):
    return make_pmc(conn)


def staff_login(conn, pmc, name, email, roles=("admin",)):
    """A staff member signing in with a password (their invite accepted), holding these roles."""
    staff_id = add_staff(conn, pmc.pmc_id, name)
    for role in roles:
        change_role(conn, pmc.pmc_id, staff_id, role, by=admin_of(conn, pmc.pmc_id))
    invite = accounts.create_invite(conn, pmc.pmc_id, "staff", staff_id, email, None)
    accounts.accept_invite(conn, invite.token, "a long synthetic passphrase")
    login = conn.execute("SELECT id FROM trust_logins WHERE staff_id = %s", (staff_id,)).fetchone()
    return staff_id, login[0]


def owner_login(conn, pmc, email="owner.one@example.com"):
    invite = accounts.create_invite(conn, pmc.pmc_id, "owner", pmc.owners[0].owner_id, email, None)
    accounts.accept_invite(conn, invite.token, "a long synthetic passphrase")
    return invite.login_id


def in_use(conn, login_id) -> bool:
    return conn.execute("SELECT trust_login_in_use(%s)", (login_id,)).fetchone()[0]


def disable(conn, login_id):
    conn.execute("UPDATE trust_logins SET disabled_at = now() WHERE id = %s", (login_id,))


def enable(conn, pmc, login_id, by, reason="Disabled by mistake"):
    with conn.transaction(), acting_as(conn, by):
        accounts.enable_login(conn, pmc.pmc_id, login_id, by, reason)


# --- a login brought back (U-010) ---------------------------------------------------------------


def test_an_admin_brings_a_disabled_login_back_naming_themselves_and_why(conn, pmc):
    admin = admin_of(conn, pmc.pmc_id)
    login = owner_login(conn, pmc)
    disable(conn, login)

    enable(conn, pmc, login, admin, "  Disabled   by mistake ")

    assert (
        conn.execute("SELECT disabled_at FROM trust_logins WHERE id = %s", (login,)).fetchone()[0]
        is None
    )
    assert conn.execute(
        "SELECT enabled_by, reason FROM trust_login_enablings WHERE login_id = %s", (login,)
    ).fetchall() == [(admin, "Disabled by mistake")]
    assert conn.execute(
        "SELECT count(*) FROM trust_audit_log WHERE table_name = 'trust_login_enablings'"
        " AND row_data ->> 'login_id' = %s",
        (str(login),),
    ).fetchone() == (1,)


def test_a_login_comes_back_only_while_disabled_and_only_by_an_admin(conn, pmc):
    login = owner_login(conn, pmc)
    admin = admin_of(conn, pmc.pmc_id)
    clerk = add_staff(conn, pmc.pmc_id, "Clerk 1")
    insert = (
        "INSERT INTO trust_login_enablings (pmc_id, login_id, enabled_by, reason)"
        " VALUES (%s, %s, %s, 'why')"
    )
    with pytest.raises(psycopg.errors.CheckViolation, match="this login is not disabled"):
        conn.execute(insert, (pmc.pmc_id, login, admin))
    disable(conn, login)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="may not enable a login"):
        conn.execute(insert, (pmc.pmc_id, login, clerk))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO trust_login_enablings (pmc_id, login_id, enabled_by, reason)"
            " VALUES (%s, %s, %s, ' ')",
            (pmc.pmc_id, login, admin),
        )


def test_a_disabled_login_comes_back_only_with_an_enabling_in_its_transaction(conn, pmc):
    login = owner_login(conn, pmc)
    disable(conn, login)

    for to in ("NULL", "now() + interval '1 day'"):
        with pytest.raises(psycopg.errors.CheckViolation, match="only as an admin enables it"):
            conn.execute(f"UPDATE trust_logins SET disabled_at = {to} WHERE id = %s", (login,))  # noqa: S608
    # An enabling made in another transaction brings back nothing later.
    with conn.transaction():
        conn.execute(
            "INSERT INTO trust_login_enablings (pmc_id, login_id, enabled_by, reason)"
            " VALUES (%s, %s, %s, 'why')",
            (pmc.pmc_id, login, admin_of(conn, pmc.pmc_id)),
        )
    with pytest.raises(psycopg.errors.CheckViolation, match="only as an admin enables it"):
        conn.execute("UPDATE trust_logins SET disabled_at = NULL WHERE id = %s", (login,))


def test_enabling_is_append_only(conn, pmc):
    login = owner_login(conn, pmc)
    disable(conn, login)
    enable(conn, pmc, login, admin_of(conn, pmc.pmc_id))
    for query in (
        "UPDATE trust_login_enablings SET reason = 'z'",
        "DELETE FROM trust_login_enablings",
    ):
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute(query)


def test_a_login_brought_back_signs_in_again_only_after_a_new_invite(conn, pmc):
    """Its old password is dead, an invite made before it never opens, and once a new invite is
    accepted it signs in with that password."""
    login = owner_login(conn, pmc)
    assert in_use(conn, login)
    before = accounts.create_invite(
        conn, pmc.pmc_id, "owner", pmc.owners[0].owner_id, "owner.one@example.com", None
    )
    disable(conn, login)
    enable(conn, pmc, login, admin_of(conn, pmc.pmc_id))

    assert not in_use(conn, login)
    with pytest.raises(accounts.SignInRefused):
        accounts.sign_in(
            conn, pmc.pmc_id, "owner.one@example.com", "a long synthetic passphrase", None
        )
    with pytest.raises(accounts.NotFound):
        accounts.view_invite(conn, before.token)

    again = accounts.create_invite(
        conn, pmc.pmc_id, "owner", pmc.owners[0].owner_id, "owner.one@example.com", None
    )
    assert not again.in_use
    accounts.accept_invite(conn, again.token, "a new long synthetic passphrase")

    assert in_use(conn, login)
    assert (
        accounts.sign_in(
            conn, pmc.pmc_id, "owner.one@example.com", "a new long synthetic passphrase", None
        ).session.login_id
        == login
    )


def test_a_login_in_use_is_one_with_a_password_or_a_hosts_link(conn, pmc):
    fresh = accounts.create_invite(
        conn, pmc.pmc_id, "owner", pmc.owners[1].owner_id, "owner.two@example.com", None
    )
    assert not in_use(conn, fresh.login_id)
    conn.execute(
        "INSERT INTO trust_external_identities (pmc_id, login_id, issuer, subject)"
        " VALUES (%s, %s, 'host', 'person-2')",
        (pmc.pmc_id, fresh.login_id),
    )
    assert in_use(conn, fresh.login_id)
    assert in_use(conn, owner_login(conn, pmc))


# --- inviting a staff member again takes two admins (U-015) -----------------------------------


@pytest.fixture
def staff(conn, pmc):
    """Two admins and a staff member, each signing in with a password."""
    first, _ = staff_login(conn, pmc, "Admin A", "admin.a@example.com")
    second, _ = staff_login(conn, pmc, "Admin B", "admin.b@example.com")
    member, login = staff_login(conn, pmc, "Broker C", "broker.c@example.com", roles=("approve",))
    return first, second, member, login


def ask(conn, pmc, login, by, as_who=None):
    with acting_as(conn, by if as_who is None else as_who):
        return conn.execute(
            "INSERT INTO trust_staff_invite_requests (pmc_id, login_id, asked_by)"
            " VALUES (%s, %s, %s) RETURNING id",
            (pmc.pmc_id, login, by),
        ).fetchone()[0]


def approve(conn, pmc, request, by, as_who=None):
    with acting_as(conn, by if as_who is None else as_who):
        return conn.execute(
            "INSERT INTO trust_staff_invite_approvals (pmc_id, request_id, approved_by)"
            " VALUES (%s, %s, %s) RETURNING id",
            (pmc.pmc_id, request, by),
        ).fetchone()[0]


def invite(conn, pmc, member, by, approval=None):
    with acting_as(conn, by):
        return accounts.create_invite(
            conn, pmc.pmc_id, "staff", member, "broker.c@example.com", by, approval_id=approval
        )


def test_an_admin_alone_cant_invite_again_a_staff_member_who_signs_in(conn, pmc, staff):
    first, _, member, _ = staff

    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="second admin's approval"):
        invite(conn, pmc, member, first)


def test_another_admins_approval_lets_them_invite_once(conn, pmc, staff):
    first, second, member, login = staff
    request = ask(conn, pmc, login, first)
    approval = approve(conn, pmc, request, second)

    made = invite(conn, pmc, member, second, approval)

    assert made.in_use
    # The approval is the approver's own, and used once.
    other = approve(conn, pmc, ask(conn, pmc, login, first), second)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="second admin's approval"):
        invite(conn, pmc, member, first, other)
    with pytest.raises(psycopg.errors.UniqueViolation):
        invite(conn, pmc, member, second, approval)


def test_the_command_line_and_a_staff_member_not_signing_in_need_no_approval(conn, pmc, staff):
    first, _, member, _ = staff
    assert invite(conn, pmc, member, None).in_use  # the server's operator names nobody
    newcomer = add_staff(conn, pmc.pmc_id, "Newcomer D")
    with acting_as(conn, first):
        made = accounts.create_invite(
            conn, pmc.pmc_id, "staff", newcomer, "newcomer.d@example.com", first
        )
    assert not made.in_use


def test_a_request_is_the_signed_in_admins_for_a_staff_login_in_use(conn, pmc, staff):
    first, second, member, login = staff
    owner = owner_login(conn, pmc)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="signed-in admin's"):
        ask(conn, pmc, login, first, as_who=second)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="may not invite a staff"):
        ask(conn, pmc, login, member)
    with pytest.raises(psycopg.errors.CheckViolation, match="only a staff login that signs in"):
        ask(conn, pmc, owner, first)


def test_an_approval_is_another_admins_within_seven_days(conn, pmc, staff):
    first, second, member, login = staff
    request = ask(conn, pmc, login, first)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="signed-in admin's"):
        approve(conn, pmc, request, second, as_who=first)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="may not approve inviting"):
        approve(conn, pmc, request, member)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="not the one who asked"):
        approve(conn, pmc, request, first)
    # A request eight days old, as one made then would be (its own trigger skipped to date it).
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        old = conn.execute(
            "INSERT INTO trust_staff_invite_requests (pmc_id, login_id, asked_by, created_at)"
            " VALUES (%s, %s, %s, now() - %s) RETURNING id",
            (pmc.pmc_id, login, first, timedelta(days=8)),
        ).fetchone()[0]
    with pytest.raises(psycopg.errors.CheckViolation, match="more than 7 days old"):
        approve(conn, pmc, old, second)


def test_requests_and_approvals_are_append_only(conn, pmc, staff):
    first, second, _, login = staff
    approve(conn, pmc, ask(conn, pmc, login, first), second)
    for table in ("trust_staff_invite_requests", "trust_staff_invite_approvals"):
        for query in (f"UPDATE {table} SET created_at = now()", f"DELETE FROM {table}"):  # noqa: S608
            with pytest.raises(psycopg.errors.RestrictViolation):
                conn.execute(query)


# --- several logins for one tenant ------------------------------------------------------------


def test_a_tenant_signs_in_with_several_logins_each_its_own_email(conn, pmc):
    tenant = conn.execute(
        "SELECT tenant_id FROM trust_ledger_accounts WHERE ledger_account_id = %s",
        (pmc.prepaid_rent,),
    ).fetchone()[0]
    first = accounts.create_invite(conn, pmc.pmc_id, "tenant", tenant, "ap@example.com", None)

    with pytest.raises(accounts.Conflict, match="this tenant signs in as ap@example.com"):
        accounts.create_invite(conn, pmc.pmc_id, "tenant", tenant, "fm@example.com", None)
    second = accounts.create_invite(
        conn, pmc.pmc_id, "tenant", tenant, "fm@example.com", None, another=True
    )
    # Inviting again at an email one of them signs in with is that login's.
    again = accounts.create_invite(
        conn, pmc.pmc_id, "tenant", tenant, "FM@example.com", None, another=True
    )

    assert first.login_id != second.login_id == again.login_id
    signed = [
        accounts.accept_invite(conn, made.token, "a long synthetic passphrase")
        for made in (first, again)
    ]
    assert [s.session.person_id for s in signed] == [tenant, tenant]
    with pytest.raises(accounts.Refused, match="only a tenant signs in with more than one"):
        accounts.create_invite(
            conn, pmc.pmc_id, "owner", pmc.owners[0].owner_id, "o@example.com", None, another=True
        )


def test_owners_and_staff_keep_one_login_each(conn, pmc):
    accounts.create_invite(conn, pmc.pmc_id, "owner", pmc.owners[0].owner_id, "o@example.com", None)
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(
            "INSERT INTO trust_logins (pmc_id, kind, owner_id, email)"
            " VALUES (%s, 'owner', %s, 'o2@example.com')",
            (pmc.pmc_id, pmc.owners[0].owner_id),
        )


def test_a_password_changed_email_goes_to_the_person_it_names(conn, pmc):
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO trust_emails (pmc_id, kind, to_address, subject, body)"
            " VALUES (%s, 'password_changed', 'o@example.com', 's', 'b')",
            (pmc.pmc_id,),
        )
    conn.execute(
        "INSERT INTO trust_emails (pmc_id, kind, owner_id, to_address, subject, body)"
        " VALUES (%s, 'password_changed', %s, 'o@example.com', 's', 'b')",
        (pmc.pmc_id, pmc.owners[0].owner_id),
    )
