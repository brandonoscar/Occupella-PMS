"""A company's own Stripe keys (migration 20261104000800; the founder's review of 11/03, item 4,
and his call of 11/04: in Settings, the server's keys from the environment still working).

An admin enters the company's secret key and its webhook's signing secret in Company setup. The
app checks they look like Stripe's, seals each under the server's key (src/pms/sealed.py) and keeps
only the secret key's last four and whether it's a test or a live key, to show. Neither key ever
comes back: not in an answer, a refusal, a log or the audit log. With them, the company's tenants
and owners pay through its own Stripe account, and its Stripe webhook reports to an address of its
own (/api/payments/webhook/stripe/<company>). Taken away, the company goes back to the server's
partner (PMS_PAYMENTS), if any. Payments started under keys since changed still report in (the
webhook takes every secret the company has used); a tenant's saved autopay bank account stays with
the Stripe account it was saved at, so after a change the tenant sets autopay up again.
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from pms import payments, sealed
from pms.api import outbox
from pms.api.deps import Conn, Staff
from pms.api.online_payments import refusals_said, resolver_of
from pms.api.staff import roles_of

router = APIRouter(prefix="/api/payments/keys")

# Longer than any key Stripe writes; a body past it is refused before anything reads it.
LONGEST = 400
NO_DATA_KEY = "This server can't keep keys. Ask whoever runs it to set PMS_DATA_KEY."


class KeysBank(BaseModel):
    id: UUID
    name: str


class KeysView(BaseModel):
    # Whose account the company's payments go through now: its own keys, the server's partner,
    # or none (no payment online). "unreadable": it has keys of its own that don't open here;
    # "test_refused": its keys are Stripe's test keys, and this server is live (P-048).
    using: Literal["own", "server", "none", "unreadable", "test_refused"]
    # The server's partner, when the company has no keys of its own: "stripe" or "fake".
    server_partner: str | None
    mode: Literal["test", "live"] | None
    # The secret key's last four characters: all that is ever shown of it.
    ends_in: str | None
    # Where the company's own Stripe webhook sends its reports, and the events it must send.
    webhook_url: str
    webhook_events: list[str]
    changed_at: datetime | None
    changed_by: str | None
    # What Stripe says is wrong with the company's own keys now, in words (docs/edge-cases.md
    # P-006, P-007): empty when it takes them and its webhook here is sent every event.
    stripe_says: list[str] = []
    # Whether this server can keep keys at all (it has a PMS_DATA_KEY), and whether the staff
    # member asking may change them (an admin).
    can_keep: bool
    may_change: bool
    # The company's operating trust bank accounts, and the one its Stripe keys (or the server's)
    # pay out to: only that account's payments go through them (docs/edge-cases.md P-034). With
    # one account, that one; with several, the one an admin chose, else none.
    banks: list[KeysBank] = []
    pays_out_to: UUID | None = None


class PaysOutTo(BaseModel):
    bank_account_id: UUID


class NewKeys(BaseModel):
    # Plain strings, checked by hand: a refusal never echoes them back.
    secret_key: str
    webhook_secret: str


def latest(conn: psycopg.Connection[Any], pmc_id: UUID) -> Any:
    return conn.execute(
        "SELECT k.secret_key_sealed IS NOT NULL, k.mode, k.secret_key_last4, k.created_at,"
        " s.display_name, k.id FROM trust_payment_keys AS k"
        " JOIN trust_staff AS s ON s.id = k.recorded_by"
        " WHERE k.pmc_id = %s ORDER BY k.created_at DESC, k.id DESC LIMIT 1",
        (pmc_id,),
    ).fetchone()


def is_admin(conn: psycopg.Connection[Any], session: Any) -> bool:
    return "admin" in roles_of(conn, session)


# What Stripe said of each kept keys (by their row), and when: asked again after this many seconds,
# so Company setup doesn't call Stripe on every look and a key revoked since shows within minutes.
CHECKED_FOR = 600.0
CHECKED: dict[UUID, tuple[float, payments.KeysChecked]] = {}


def webhook_url(pmc_id: UUID) -> str:
    return f"{outbox.PUBLIC_URL.get()}/api/payments/webhook/stripe/{pmc_id}"


def checked(
    request: Request, secret_key: str, webhook_secret: str, url: str
) -> payments.KeysChecked:
    """What Stripe says of keys an admin entered; nothing is asked on a server whose partner is
    the fake one (development and the browser tests), where they are taken as they are."""
    server = resolver_of(request).server
    if server is not None and server.name == "fake":
        return payments.KeysChecked(True, ())
    return payments.StripePartner(secret_key, webhook_secret, timeout=10.0).check(url)


def stripe_says(request: Request, own: Any, row: Any, url: str) -> list[str]:
    """What Stripe says is wrong with the company's keys in use (P-006), asked at most every ten
    minutes; nothing on a server whose partner is the fake one."""
    server = resolver_of(request).server
    if not isinstance(own, payments.StripePartner) or row is None:
        return []
    if server is not None and server.name == "fake":
        return []
    now = time.monotonic()
    kept = CHECKED.get(row[5])
    if kept is None or now - kept[0] > CHECKED_FOR:
        kept = (now, own.check(url))
        CHECKED[row[5]] = kept
    return [problem.says for problem in kept[1].problems]


def view(conn: psycopg.Connection[Any], request: Request, session: Any) -> KeysView:
    resolver = resolver_of(request)
    row = latest(conn, session.pmc_id)
    own = resolver.own(conn, session.pmc_id)
    server = resolver.server_for(conn)
    using: Literal["own", "server", "none", "unreadable", "test_refused"] = (
        "test_refused"
        if own is False and resolver.live and row is not None and row[1] == "test"
        else "unreadable"
        if own is False
        else "own"
        if own is not None
        else "server"
        if server is not None
        else "none"
    )
    has = row is not None and row[0]
    try:
        sealed.key_from(os.environ, "payments keys")
        can_keep = True
    except sealed.NoKey:
        can_keep = False
    return KeysView(
        using=using,
        server_partner=None if server is None else server.name,
        mode=row[1] if has else None,
        ends_in=row[2] if has else None,
        webhook_url=webhook_url(session.pmc_id),
        webhook_events=list(payments.STRIPE_EVENTS),
        changed_at=None if row is None else row[3],
        changed_by=None if row is None else row[4],
        stripe_says=stripe_says(request, own, row, webhook_url(session.pmc_id))
        + refusals_said(conn, session.pmc_id),
        can_keep=can_keep,
        may_change=is_admin(conn, session),
        banks=[
            KeysBank(id=bank, name=name)
            for bank, name in conn.execute(
                "SELECT id, display_name FROM trust_bank_accounts WHERE pmc_id = %s"
                " AND kind = 'operating' ORDER BY created_at, id",
                (session.pmc_id,),
            ).fetchall()
        ],
        pays_out_to=payments.keys_bank(conn, session.pmc_id),
    )


def refuse_unless_admin(conn: psycopg.Connection[Any], session: Any) -> None:
    if not is_admin(conn, session):
        raise HTTPException(403, "Only an admin can change the payments keys.")


@router.get("")
def get_keys(session: Staff, conn: Conn, request: Request) -> KeysView:
    return view(conn, request, session)


@router.post("")
def save_keys(session: Staff, conn: Conn, request: Request, new: NewKeys) -> KeysView:
    """Keeps the company's keys, sealed; the company's payments go through them from now on."""
    refuse_unless_admin(conn, session)
    secret_key, webhook_secret = new.secret_key.strip(), new.webhook_secret.strip()
    if len(secret_key) > LONGEST or len(webhook_secret) > LONGEST:
        raise HTTPException(422, "That's longer than any Stripe key.")
    try:
        mode, last4 = payments.check_keys(secret_key, webhook_secret)
    except payments.BadKeys as bad:
        raise HTTPException(422, str(bad)) from None
    if mode == "test" and resolver_of(request).live:
        # A test payment would be booked as real money (docs/edge-cases.md P-048).
        raise HTTPException(
            422,
            "Those are test keys, and this server takes real payments. Enter your live keys"
            " (they start with sk_live_).",
        )
    try:
        key = sealed.key_from(os.environ, "payments keys")
    except sealed.NoKey:
        raise HTTPException(409, NO_DATA_KEY) from None
    # Asked of Stripe before they are kept (docs/edge-cases.md P-006, P-007): keys that only
    # look right, or a key of an account with no webhook here, would take payments that never
    # reach the books. What doesn't block (a webhook missing an event) shows in Company setup.
    said = checked(request, secret_key, webhook_secret, webhook_url(session.pmc_id))
    blocking = [problem.says for problem in said.problems if problem.blocks]
    if blocking:
        raise HTTPException(422 if said.reached else 502, " ".join(blocking))
    made = conn.execute("SELECT gen_random_uuid()").fetchone()
    assert made is not None
    row: UUID = made[0]
    CHECKED[row] = (time.monotonic(), said)
    sealed_secret, sealed_webhook = payments.seal_keys(row, secret_key, webhook_secret, key)
    conn.execute(
        "INSERT INTO trust_payment_keys (id, pmc_id, secret_key_sealed, webhook_secret_sealed,"
        " secret_key_last4, mode) VALUES (%s, %s, %s, %s, %s, %s)",
        (row, session.pmc_id, sealed_secret, sealed_webhook, last4, mode),
    )
    return view(conn, request, session)


@router.post("/bank")
def choose_bank(session: Staff, conn: Conn, request: Request, body: PaysOutTo) -> KeysView:
    """The trust bank account the company's Stripe keys pay out to, which an admin reads from the
    Stripe dashboard: only its payments go through them; the company's other operating accounts
    take none online but through a Stripe account connected for each (P-034)."""
    refuse_unless_admin(conn, session)
    if (
        conn.execute(
            "SELECT 1 FROM trust_bank_accounts WHERE id = %s AND pmc_id = %s"
            " AND kind = 'operating'",
            (body.bank_account_id, session.pmc_id),
        ).fetchone()
        is None
    ):
        raise HTTPException(404, "no such operating trust bank account")
    if payments.keys_bank(conn, session.pmc_id) != body.bank_account_id:
        conn.execute(
            "INSERT INTO trust_payment_key_banks (pmc_id, bank_account_id) VALUES (%s, %s)",
            (session.pmc_id, body.bank_account_id),
        )
    return view(conn, request, session)


@router.post("/remove", status_code=204)
def remove_keys(session: Staff, conn: Conn) -> Response:
    """Takes the company's keys away: its payments go through the server's partner, if any."""
    refuse_unless_admin(conn, session)
    row = latest(conn, session.pmc_id)
    if row is not None and row[0]:
        conn.execute(
            "INSERT INTO trust_payment_keys (pmc_id) VALUES (%s)", (session.pmc_id,)
        )  # no keys: taken away
    return Response(status_code=204)
