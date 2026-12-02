"""Inviting again a staff member who signs in already takes two admins (docs/edge-cases.md U-015;
migration 20261116000500; the founder, 11/15).

An invite sets a password and an authenticator, so an admin who could see one for another staff
member (an approver, the trust account's broker) could become them, and prepared-by-one,
approved-by-another would mean nothing. Instead the admin asks (trust_staff_invite_requests), and
another admin approves, once, within seven days (trust_staff_invite_approvals): the invite is made
then, by the approver, and only emailed to the staff member's own address, never shown. The
database refuses an invite to such a login that doesn't come of the inviting admin's own approval,
and an approval by the admin who asked.

The routes are the app's (src/pms/api/app.py), which knows how to email an invite.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg
from pydantic import BaseModel

from pms import accounts

# How long a request waits for a second admin (the database's own limit).
WAITS_DAYS = 7

WAITING = """
SELECT r.id, l.staff_id, s.display_name, l.email, a.display_name, r.asked_by, r.created_at,
       r.login_id
FROM trust_staff_invite_requests AS r
JOIN trust_logins AS l ON l.id = r.login_id
JOIN trust_staff AS s ON s.id = l.staff_id
JOIN trust_staff AS a ON a.id = r.asked_by
WHERE r.pmc_id = %(pmc)s AND l.disabled_at IS NULL
  AND r.created_at > now() - make_interval(days => %(days)s)
  AND NOT EXISTS (SELECT 1 FROM trust_staff_invite_approvals AS p WHERE p.request_id = r.id)
  AND NOT EXISTS (SELECT 1 FROM trust_staff_invite_requests AS n
                  WHERE n.login_id = r.login_id AND n.created_at > r.created_at)
  AND (%(request)s::uuid IS NULL OR r.id = %(request)s::uuid)
ORDER BY r.created_at, r.id
"""


class Waiting(BaseModel):
    id: UUID
    login_id: UUID
    staff_id: UUID
    name: str
    # Where the invite goes once approved: the staff member's own login.
    email: str
    asked_by: str
    asked_at: datetime
    # Whether the signed-in staff member asked it (the one admin who may not approve it).
    yours: bool


def waiting(
    conn: psycopg.Connection[Any], session: accounts.Session, request_id: UUID | None = None
) -> list[Waiting]:
    """The requests waiting for a second admin: not approved, not replaced by a newer one for the
    same login, at most WAITS_DAYS old, of a login not disabled."""
    return [
        Waiting(
            id=row[0],
            login_id=row[7],
            staff_id=row[1],
            name=row[2],
            email=row[3],
            asked_by=row[4],
            asked_at=row[6],
            yours=row[5] == session.person_id,
        )
        for row in conn.execute(
            WAITING, {"pmc": session.pmc_id, "days": WAITS_DAYS, "request": request_id}
        ).fetchall()
    ]


def ask(conn: psycopg.Connection[Any], session: accounts.Session, login_id: UUID) -> UUID:
    """The signed-in admin asks to invite this staff login again; one waiting already for it is
    the answer again (the database checks the admin and that the login signs in)."""
    for found in waiting(conn, session):
        if found.login_id == login_id and found.yours:
            return found.id
    made = conn.execute(
        "INSERT INTO trust_staff_invite_requests (pmc_id, login_id, asked_by)"
        " VALUES (%s, %s, %s) RETURNING id",
        (session.pmc_id, login_id, session.person_id),
    ).fetchone()
    assert made is not None
    return UUID(str(made[0]))


def approve(conn: psycopg.Connection[Any], session: accounts.Session, request_id: UUID) -> Waiting:
    """Another admin approves a request waiting; the approval the invite is then made of (the
    database checks the admin, that they didn't ask it, and its age)."""
    found = waiting(conn, session, request_id)
    if not found:
        raise accounts.NotFound("no invite waits for approval under that id")
    if found[0].yours:
        raise accounts.Refused("another admin approves it: not the one who asked")
    return found[0]


def record_approval(
    conn: psycopg.Connection[Any], session: accounts.Session, request_id: UUID
) -> UUID:
    made = conn.execute(
        "INSERT INTO trust_staff_invite_approvals (pmc_id, request_id, approved_by)"
        " VALUES (%s, %s, %s) RETURNING id",
        (session.pmc_id, request_id, session.person_id),
    ).fetchone()
    assert made is not None
    return UUID(str(made[0]))
