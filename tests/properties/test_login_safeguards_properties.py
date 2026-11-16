"""Property-based tests for logins brought back and staff invited again (migration 20261116000500;
docs/edge-cases.md U-010, U-015).

Hypothesis picks a sequence of what happens to one tenant's login (disabled, brought back by an
admin, invited, the latest invite accepted) and, after each, signs in with the password the person
last set and reads whether the login is in use. It also picks which of three admins asks to invite
a staff member again, which approves and which makes the invite.

Invariants (ci/registry.toml maps them to this test):
  - a login signs in by password only while it isn't disabled and a password was accepted since it
    was last brought back; trust_login_in_use says the same;
  - an invite opens only while its login isn't disabled, if made since the login was last brought
    back and not used already;
  - an invite to a staff member who signs in already stands only when it comes of another admin's
    approval than the one who asked, and the approver makes it.

Run more examples locally with HYPOTHESIS_PROFILE=nightly.
"""

import psycopg
import pytest
from helpers import acting_as, add_staff, admin_of, change_role, make_pmc
from hypothesis import event, given
from hypothesis import strategies as st

from pms import accounts

STEPS = st.lists(st.sampled_from(["disable", "enable", "invite", "accept"]), min_size=1, max_size=8)


def tenant_of(conn, pmc):
    return conn.execute(
        "SELECT id FROM trust_tenants WHERE pmc_id = %s LIMIT 1", (pmc.pmc_id,)
    ).fetchone()[0]


@given(steps=STEPS)
def check_a_login(owner, conn, steps):
    pmc = make_pmc(owner)
    admin = admin_of(owner, pmc.pmc_id)
    tenant = tenant_of(owner, pmc)
    email = f"tenant.{tenant.hex[:8]}@example.com"
    first = accounts.create_invite(conn, pmc.pmc_id, "tenant", tenant, email, None)
    password = "password number zero"
    signed = accounts.accept_invite(conn, first.token, password)
    login = signed.session.login_id
    disabled, dead = False, False
    # The latest invite: its token, whether it was used, and how many times the login had been
    # brought back when it was made.
    invite: tuple[str, bool, int] | None = None
    enablings = 0

    for n, step in enumerate(steps):
        event(step)
        if step == "disable" and not disabled:
            accounts.disable_login(conn, pmc.pmc_id, login)
            disabled = True
        elif step == "enable" and disabled:
            with conn.transaction(), acting_as(conn, admin):
                accounts.enable_login(conn, pmc.pmc_id, login, admin, "Disabled by mistake")
            disabled, dead = False, True
            enablings += 1
        elif step == "invite":
            made = accounts.create_invite(conn, pmc.pmc_id, "tenant", tenant, email, None)
            invite = (made.token, False, enablings)
        elif step == "accept" and invite is not None:
            token, used, made_at = invite
            opens = not disabled and not used and made_at == enablings
            new = f"password number {n + 1}"
            if opens:
                accounts.accept_invite(conn, token, new)
                password, dead = new, False
                invite = (token, True, made_at)
            else:
                with pytest.raises(accounts.NotFound):
                    accounts.accept_invite(conn, token, new)

        signs_in = not disabled and not dead
        assert accounts.in_use(conn, login) == (not dead)
        if signs_in:
            assert accounts.sign_in(conn, pmc.pmc_id, email, password, None).session.login_id == (
                login
            )
        else:
            with pytest.raises(accounts.SignInRefused):
                accounts.sign_in(conn, pmc.pmc_id, email, password, None)


ADMINS = st.integers(min_value=0, max_value=2)


@given(asker=ADMINS, approver=ADMINS, inviter=ADMINS)
def check_a_second_admin(conn, asker, approver, inviter):
    pmc = make_pmc(conn)
    admins = [admin_of(conn, pmc.pmc_id)]
    for n in (2, 3):
        admins.append(add_staff(conn, pmc.pmc_id, f"Admin {n}"))
        change_role(conn, pmc.pmc_id, admins[-1], "admin", by=admins[0])
    member = add_staff(conn, pmc.pmc_id, "Broker 1")
    email = f"broker.{member.hex[:8]}@example.com"
    first = accounts.create_invite(conn, pmc.pmc_id, "staff", member, email, None)
    accounts.accept_invite(conn, first.token, "a long synthetic passphrase")

    with acting_as(conn, admins[asker]):
        request = conn.execute(
            "INSERT INTO trust_staff_invite_requests (pmc_id, login_id, asked_by)"
            " VALUES (%s, %s, %s) RETURNING id",
            (pmc.pmc_id, first.login_id, admins[asker]),
        ).fetchone()[0]
    approval = None
    try:
        with acting_as(conn, admins[approver]):
            approval = conn.execute(
                "INSERT INTO trust_staff_invite_approvals (pmc_id, request_id, approved_by)"
                " VALUES (%s, %s, %s) RETURNING id",
                (pmc.pmc_id, request, admins[approver]),
            ).fetchone()[0]
    except psycopg.errors.InsufficientPrivilege:
        assert approver == asker
    else:
        assert approver != asker

    stands = approval is not None and inviter == approver
    event("stands" if stands else "refused")
    try:
        with acting_as(conn, admins[inviter]):
            made = accounts.create_invite(
                conn, pmc.pmc_id, "staff", member, email, admins[inviter], approval_id=approval
            )
    except psycopg.errors.InsufficientPrivilege:
        assert not stands
    else:
        assert stands and made.in_use


def test_a_login_signs_in_only_with_a_password_set_since_it_was_last_brought_back(database_url):
    with (
        psycopg.connect(database_url, autocommit=True) as owner,
        psycopg.connect(database_url, autocommit=True) as conn,
    ):
        conn.execute("SET ROLE trust_app")
        check_a_login(owner, conn)


def test_a_staff_member_is_invited_again_only_on_another_admins_approval(database_url):
    with psycopg.connect(database_url, autocommit=True) as conn:
        check_a_second_admin(conn)
