"""Staff's day at a glance (/today): late rent, bills due, months not reconciled, applications
waiting for a decision, lease offers waiting for signatures, journal entries waiting to be
posted, vendor insurance expired or running out, the company's earned fees still in trust,
trust bank accounts with no broker on file or a signer's bond running out, security deposits a
signed lease asked that are not all held yet, the owner draws prepared on the draw day, and the
fixed-term leases gone month to month with no renewal signed, the drafts software proposed
with an API key waiting for a decision (ADR 0011), and rent that stopped posting: no rent run in
two days (docs/edge-cases.md H-021). For admins alone, what the server itself needs: no good
backup in over a day (H-031), a proxy PMS_TRUSTED_PROXIES doesn't name (H-067), and staff members
to invite again waiting for a second admin (U-015).

Read only. Each part comes from the route of the page that does that work (rent, bills,
month-end, leasing, the journal, vendors), so the two never disagree; this only picks out what needs
someone today.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

import psycopg
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from pms import backups, connect, payments
from pms.api import (
    disputes,
    drafts,
    journal,
    leasing,
    messages,
    moveout,
    offers,
    payables,
    payouts,
    reconcile,
    rent,
    signers,
    staff,
    staff_invites,
    throttle,
    vendors,
)
from pms.api.deps import Conn, Staff
from pms.api.payment_keys import is_admin

router = APIRouter(prefix="/api/today")

# A bill shows from a week before it is due.
BILLS_AHEAD = timedelta(days=7)


class LateLease(BaseModel):
    lease_id: UUID
    property: str
    unit: str
    tenants: list[str]
    rent_past_due: str  # rent still open of charges due before the day
    oldest_due_on: date


class Unreconciled(BaseModel):
    bank_account_id: UUID
    name: str
    closed_through: date | None
    months: list[str]  # each month ended and not reconciled, "YYYY-MM"
    # A month-end prepared through this day, waiting for someone who holds approve.
    waiting_for_approval: date | None
    # That preparation, for Approve on the Dashboard (another staff member who holds approve).
    prepared: reconcile.Prepared | None = None


class Lapsing(BaseModel):
    vendor_id: UUID
    vendor: str
    coverage: str
    expires_on: date
    standing: str


class SignerNote(BaseModel):
    bank_account_id: UUID
    bank_account: str
    signer: str | None
    standing: str  # "no broker on file", "bond runs out in N days" or "bond ran out"


class Uninsured(BaseModel):
    lease_id: UUID
    property: str
    unit: str
    tenants: str
    # none on file, expired, expires today, expires in N days, or below the minimum.
    standing: str


class DepositDue(BaseModel):
    lease_id: UUID
    property: str
    unit: str
    tenants: list[str]
    asked: str  # what the signed lease offer asked
    to_receive: str  # what is not held yet


class Holdover(BaseModel):
    lease_id: UUID
    property: str
    unit: str
    tenants: list[str]
    term_ended_on: date
    rolled_on: date


HOLDOVERS = """
SELECT h.lease_id, p.display_name, u.display_name,
       ARRAY(SELECT t.display_name FROM trust_lease_tenants AS lt
             JOIN trust_tenants AS t ON t.id = lt.tenant_id
             WHERE lt.lease_id = h.lease_id ORDER BY t.display_name COLLATE "C", t.id),
       h.term_ended_on, h.rolled_on
FROM trust_lease_holdovers AS h
JOIN trust_leases AS l ON l.id = h.lease_id
JOIN trust_units AS u ON u.id = l.unit_id
JOIN trust_properties AS p ON p.id = u.property_id
WHERE h.pmc_id = %(pmc)s AND h.rolled_on > %(day)s::date - 30 AND h.rolled_on <= %(day)s
  AND l.ends_on IS NULL
ORDER BY h.rolled_on DESC, p.display_name COLLATE "C", u.display_name COLLATE "C"
"""


def holdovers(conn: psycopg.Connection[Any], pmc_id: UUID, day: date) -> list[Holdover]:
    """The leases gone month to month in the 30 days to the day, still month to month."""
    return [
        Holdover(
            lease_id=row[0],
            property=row[1],
            unit=row[2],
            tenants=list(row[3]),
            term_ended_on=row[4],
            rolled_on=row[5],
        )
        for row in conn.execute(HOLDOVERS, {"pmc": pmc_id, "day": day}).fetchall()
    ]


class NoticeGiven(BaseModel):
    lease_id: UUID
    property: str
    unit: str
    tenants: list[str]
    leaving_on: date
    given_at: datetime


NOTICES = """
SELECT l.id, p.display_name, u.display_name,
       ARRAY(SELECT t.display_name FROM trust_lease_tenants AS lt
             JOIN trust_tenants AS t ON t.id = lt.tenant_id
             WHERE lt.lease_id = l.id ORDER BY t.display_name COLLATE "C", t.id),
       n.leaving_on, n.created_at
FROM trust_leases AS l
JOIN trust_units AS u ON u.id = l.unit_id
JOIN trust_properties AS p ON p.id = u.property_id
JOIN LATERAL (
    SELECT n.leaving_on, n.created_at FROM trust_move_out_notices AS n
    WHERE n.lease_id = l.id ORDER BY n.created_at DESC, n.id DESC LIMIT 1
) AS n ON true
WHERE l.pmc_id = %(pmc)s AND (l.ends_on IS NULL OR l.ends_on > n.leaving_on)
  AND n.leaving_on >= %(day)s::date - 30
ORDER BY n.leaving_on, p.display_name COLLATE "C", u.display_name COLLATE "C", l.id
"""


def notices_given(conn: psycopg.Connection[Any], pmc_id: UUID, day: date) -> list[NoticeGiven]:
    """Notices to move out whose lease staff haven't ended by the day the tenant leaves (left
    out once that day is 30 days past)."""
    return [
        NoticeGiven(
            lease_id=row[0],
            property=row[1],
            unit=row[2],
            tenants=list(row[3]),
            leaving_on=row[4],
            given_at=row[5],
        )
        for row in conn.execute(NOTICES, {"pmc": pmc_id, "day": day}).fetchall()
    ]


class AutopayMoved(BaseModel):
    lease_id: UUID
    property: str
    unit: str
    tenant: str
    stopped_on: date


# Autopays that stopped by themselves in the 30 days to the day because the company now takes
# payments through another account than the one their bank account was saved at (P-065): their
# tenants were emailed to set autopay up again, and staff may want to tell them too.
AUTOPAYS_MOVED = """
SELECT a.lease_id, p.display_name, u.display_name, t.display_name,
       trust_pmc_day(s.pmc_id, s.created_at)
FROM trust_autopay_stops AS s
JOIN trust_autopay AS a ON a.id = s.autopay_id
JOIN trust_tenants AS t ON t.id = a.tenant_id
JOIN trust_leases AS l ON l.id = a.lease_id
JOIN trust_units AS u ON u.id = l.unit_id
JOIN trust_properties AS p ON p.id = u.property_id
WHERE s.pmc_id = %(pmc)s AND s.why = 'account changed'
  AND trust_pmc_day(s.pmc_id, s.created_at) > %(day)s::date - 30
  AND trust_pmc_day(s.pmc_id, s.created_at) <= %(day)s
  AND NOT EXISTS (SELECT 1 FROM trust_autopay AS again
                  WHERE again.lease_id = a.lease_id AND again.tenant_id = a.tenant_id
                    AND again.created_at > s.created_at)
ORDER BY s.created_at DESC, p.display_name COLLATE "C", u.display_name COLLATE "C", a.id
"""


def autopays_moved(conn: psycopg.Connection[Any], pmc_id: UUID, day: date) -> list[AutopayMoved]:
    """The autopays stopped because the payments account changed, until their tenant sets one up
    again or 30 days pass."""
    return [
        AutopayMoved(
            lease_id=row[0], property=row[1], unit=row[2], tenant=row[3], stopped_on=row[4]
        )
        for row in conn.execute(AUTOPAYS_MOVED, {"pmc": pmc_id, "day": day}).fetchall()
    ]


class PayoutBank(BaseModel):
    bank_account_id: UUID
    bank_account: str
    # "doesn't match": Stripe pays out to another bank account than this trust account;
    # "unknown": Stripe didn't show where it pays out, or the trust account's own last four
    # isn't on file.
    standing: str
    payout_last4: str | None
    bank_last4: str | None


def payout_banks(conn: psycopg.Connection[Any], pmc_id: UUID) -> list[PayoutBank]:
    """Each operating trust bank account whose connected Stripe account doesn't pay out to it,
    or isn't known to: it takes no payment online until it does (docs/edge-cases.md P-169)."""
    found = []
    for bank in payments.operating_banks(conn, pmc_id):
        connection = connect.connection_of(conn, pmc_id, bank)
        if connection is None or connection.payout_ok:
            continue
        name = conn.execute(
            "SELECT display_name FROM trust_bank_accounts WHERE id = %s", (bank,)
        ).fetchone()
        assert name is not None
        known = connection.payout_last4 is not None and connection.bank_last4 is not None
        found.append(
            PayoutBank(
                bank_account_id=bank,
                bank_account=name[0],
                standing="doesn't match" if known else "unknown",
                payout_last4=connection.payout_last4,
                bank_last4=connection.bank_last4,
            )
        )
    return found


class RentNotPosted(BaseModel):
    # The last day a rent run ran for (the nightly run's or an admin's Run rent now), or None.
    last_posted_on: date | None
    # That day, or with none the day the company's first lease was entered: since when rent waits.
    waiting_since: date


# Rent posts every night (pms.nightly); two days without a run is a run that stopped: its thread
# died, it fails every night or it is off (docs/edge-cases.md H-021).
RENT_RUN_LATE = timedelta(days=2)

RENT_RUNS = """
SELECT (SELECT max(r.late_fees_as_of) FROM trust_rent_runs AS r WHERE r.pmc_id = %(pmc)s),
       (SELECT min((l.created_at AT TIME ZONE 'UTC')::date) FROM trust_leases AS l
        WHERE l.pmc_id = %(pmc)s)
"""


def rent_not_posted(conn: psycopg.Connection[Any], pmc_id: UUID, day: date) -> RentNotPosted | None:
    """When the company has leases and no rent run ran in the two days before `day`."""
    found = conn.execute(RENT_RUNS, {"pmc": pmc_id}).fetchone()
    last, first_lease = found if found is not None else (None, None)
    since = last or first_lease
    if since is None or day - since < RENT_RUN_LATE:
        return None
    return RentNotPosted(last_posted_on=last, waiting_since=since)


class BackupStale(BaseModel):
    # When the last good backup finished, if one ever did, and what the latest failure said.
    last_good_at: datetime | None
    failed: str | None


class Today(BaseModel):
    on: date
    late_rent: list[LateLease]
    bills_due: list[payables.Bill]  # to pay (not paid or declined), due within a week or past
    unreconciled: list[Unreconciled]
    applications: list[leasing.ApplicationOut]  # new or being screened: not decided, nor withdrawn
    unsigned_offers: list[offers.OfferOut]  # sent to sign, not signed by everyone
    journal_waiting: list[journal.Entry]  # proposed, not yet posted or declined
    vendor_insurance: list[Lapsing]  # expired, or expiring within 30 days
    # The company's earned fees still in a trust bank account, to take out (commingling).
    company_fees: list[payables.CompanyFees]
    # Trust bank accounts whose broker isn't on file, and signers' bonds running out.
    signers: list[SignerNote]
    # Leases that require renters insurance with none current on file, or below the minimum.
    renters_insurance: list[Uninsured]
    # Leases not ended whose signed offer asked a security deposit not all held yet.
    deposits_to_receive: list[DepositDue]
    # Leases past their last day whose deposits are still held, with the day they are due back
    # by the strictest deadline found (migration 0120, docs/law.md).
    deposits_to_return: list[moveout.DueBack]
    # The owner draws the nightly run prepared on the draw day, waiting for staff to pay them
    # (migration 0153).
    owner_draws: payouts.DrawRun | None = None
    # Fixed-term leases that went month to month in the last 30 days, their term run out with no
    # renewal signed (migration 0154).
    month_to_month: list[Holdover] = []
    # Notices to move out tenants gave in the portal for leases staff haven't ended by that day
    # (the portals' second version, migration 20261103000100).
    move_out_notices: list[NoticeGiven] = []
    # Conversations whose latest message is a tenant's or an owner's: waiting for an answer.
    messages_waiting: list[messages.Thread] = []
    # What software proposed with an API key, waiting for a staff member to decide (ADR 0011).
    drafts_waiting: list[drafts.DraftRow] = []
    # Rent that stopped posting: no rent run in two days while the company has leases (H-021).
    rent_not_posted: RentNotPosted | None = None
    # Autopays stopped because the company's payments account changed (P-065).
    autopays_moved: list[AutopayMoved] = []
    # Card disputes open for part of a payment: only that part came off the books (P-167).
    part_disputes: list[disputes.PartDispute] = []
    # Admins only. No good backup of the books in over a day, on a server whose backup service
    # records them (H-031); none on a server that records none.
    backup_stale: BackupStale | None = None
    # Admins only. Proxies whose requests carry X-Forwarded-For that PMS_TRUSTED_PROXIES doesn't
    # name, heard from in the last hour by this server process (H-067).
    untrusted_proxies: list[str] = []
    # Admins only. Staff members to invite again, waiting for a second admin (U-015).
    staff_invites_waiting: list[staff_invites.Waiting] = []
    # To an admin: trust bank accounts whose Stripe account pays out elsewhere, or isn't known
    # to pay out to them, so they take no payment online (P-169).
    payout_banks: list[PayoutBank] = []


# The leases named as the rent page names them: property, unit and every tenant on it.
LATE = """
SELECT l.id, p.display_name, u.display_name,
       ARRAY(SELECT t.display_name FROM trust_lease_tenants AS lt
             JOIN trust_tenants AS t ON t.id = lt.tenant_id
             WHERE lt.lease_id = l.id ORDER BY t.display_name COLLATE "C", t.id)
FROM trust_leases AS l
JOIN trust_units AS u ON u.id = l.unit_id
JOIN trust_properties AS p ON p.id = u.property_id
WHERE l.pmc_id = %s AND l.id = ANY(%s)
ORDER BY p.display_name COLLATE "C", u.display_name COLLATE "C", l.starts_on, l.id
"""


def months_ended(start: date, on: date) -> list[str]:
    """Each calendar month from start's through the last one ended before on's month."""
    found = []
    month = start.replace(day=1)
    while month < on.replace(day=1):
        found.append(month.strftime("%Y-%m"))
        month = (month + timedelta(days=32)).replace(day=1)
    return found


# How many of a company's rents due before a day, and which leases have one that their own
# payments (net of bounces) have not covered. Every lease with rent still open is one of these:
# credits and waivers only take more off.
UNCOVERED = """
SELECT count(*),
       coalesce(array_agg(DISTINCT c.lease_id)
                FILTER (WHERE c.amount > coalesce(paid.amount, 0) - coalesce(back.amount, 0)),
                '{}')
FROM trust_charges AS c
LEFT JOIN (SELECT p.charge_id, sum(p.amount) AS amount FROM trust_charge_payments AS p
           WHERE p.pmc_id = %(pmc)s GROUP BY p.charge_id) AS paid ON paid.charge_id = c.id
LEFT JOIN (SELECT r.charge_id, sum(r.amount) AS amount FROM trust_payment_reversals AS r
           WHERE r.pmc_id = %(pmc)s GROUP BY r.charge_id) AS back ON back.charge_id = c.id
WHERE c.pmc_id = %(pmc)s AND c.kind = 'rent' AND c.due_on < %(day)s
"""
# What is open of those leases' rents due before the day: each lease's open charges read alone
# (by its index, migration 20261028000200), or the company's all at once.
OPEN_RENT_OF = """
SELECT o.lease_id, c.due_on, o.open
FROM unnest(%(leases)s::uuid[]) AS k (lease_id)
CROSS JOIN LATERAL trust_open_charges(%(pmc)s, k.lease_id, 'infinity') AS o
JOIN trust_charges AS c ON c.id = o.charge_id
WHERE o.open > 0 AND c.kind = 'rent' AND c.due_on < %(day)s
"""
OPEN_RENT = """
SELECT o.lease_id, c.due_on, o.open
FROM trust_open_charges(%(pmc)s, NULL, 'infinity') AS o
JOIN trust_charges AS c ON c.id = o.charge_id
WHERE o.open > 0 AND c.kind = 'rent' AND c.due_on < %(day)s
"""
# One lease's open charges read alone cost about what this many charges cost read all at once:
# on a company of 20,000 units, 0.32 ms a lease against 335 ms for its 22,053 charges (10/29).
ALONE = 20


def rent_past_due(
    conn: psycopg.Connection[Any], pmc_id: UUID, day: date
) -> list[tuple[UUID, date, Decimal]]:
    """Each rent due before the day and still open: lease, due day, what is open of it. Read
    lease by lease for the few leases whose payments haven't covered their rent (most days,
    most leases have paid), all at once when most leases haven't (the days after rent is due);
    either way the same."""
    found = conn.execute(UNCOVERED, {"pmc": pmc_id, "day": day}).fetchone()
    assert found is not None
    rents, leases = found
    if not leases:
        return []
    if len(leases) * ALONE <= rents:
        query, params = OPEN_RENT_OF, {"pmc": pmc_id, "day": day, "leases": leases}
    else:
        query, params = OPEN_RENT, {"pmc": pmc_id, "day": day}
    return [(lease, due_on, Decimal(left)) for lease, due_on, left in conn.execute(query, params)]


def for_admins(
    conn: psycopg.Connection[Any], session: Staff, seen: throttle.ProxiesSeen | None
) -> tuple[BackupStale | None, list[str], list[staff_invites.Waiting]]:
    """What the server needs of an admin: the backups, a proxy to name, invites to approve."""
    if "admin" not in staff.roles_of(conn, session):
        return None, [], []
    stale = backups.stale(conn, session.pmc_id)
    backup = (
        None if stale is None else BackupStale(last_good_at=stale.last_good_at, failed=stale.failed)
    )
    return backup, [] if seen is None else seen.recent(), staff_invites.waiting(conn, session)


@router.get("")
def today_page(
    session: Staff, conn: Conn, request: Request, on: Annotated[date | None, Query()] = None
) -> Today:
    """What needs someone on the day (the company's today by default)."""
    return today(session, conn, on, getattr(request.app.state, "proxies_seen", None))


def today(
    session: Staff,
    conn: Conn,
    on: date | None = None,
    seen: throttle.ProxiesSeen | None = None,
) -> Today:
    """What needs someone on the day (the company's today by default); `seen`, the proxies this
    server process heard from that PMS_TRUSTED_PROXIES doesn't name."""
    day = on or rent.today(conn, session.pmc_id)
    stale, proxies, invites = for_admins(conn, session, seen)
    # Rent due before the day and still open, by the rent page's own open charges: only these
    # leases are read further, not every lease's whole rent page.
    due: dict[UUID, list[tuple[date, Decimal]]] = {}
    for lease, due_on, left in rent_past_due(conn, session.pmc_id, day):
        due.setdefault(lease, []).append((due_on, Decimal(left)))
    late = [
        LateLease(
            lease_id=lease,
            property=prop,
            unit=unit,
            tenants=tenants,
            rent_past_due=rent.cents(sum((left for _, left in due[lease]), Decimal(0))),
            oldest_due_on=min(when for when, _ in due[lease]),
        )
        for lease, prop, unit, tenants in conn.execute(LATE, (session.pmc_id, list(due)))
    ]
    asked = {
        lease: d
        for lease, d in rent.deposits_asked(conn, session.pmc_id, open_on=day).items()
        if Decimal(d.to_receive) > 0
    }
    deposits = [
        DepositDue(
            lease_id=lease,
            property=prop,
            unit=unit,
            tenants=tenants,
            asked=asked[lease].asked,
            to_receive=asked[lease].to_receive,
        )
        for lease, prop, unit, tenants in conn.execute(LATE, (session.pmc_id, list(asked)))
    ]
    unreconciled = []
    for bank in reconcile.books(session, conn):
        start = bank.closed_through + timedelta(days=1) if bank.closed_through else bank.next_start
        months = months_ended(start, day) if start else []
        if months or bank.prepared:
            unreconciled.append(
                Unreconciled(
                    bank_account_id=bank.id,
                    name=bank.name,
                    closed_through=bank.closed_through,
                    months=months,
                    waiting_for_approval=bank.prepared.through if bank.prepared else None,
                    prepared=bank.prepared,
                )
            )
    return Today(
        on=day,
        late_rent=late,
        bills_due=[
            b
            for b in payables.find_bills(conn, session.pmc_id, "open")[0]
            if b.due_on <= day + BILLS_AHEAD
        ],
        unreconciled=unreconciled,
        applications=[
            a
            for a in leasing.applications_of(conn, session.pmc_id, show="open")[0]
            if a.status in ("new", "screening")
        ],
        unsigned_offers=[
            o
            for o in offers.offers_of(conn, session.pmc_id, show="open")[0]
            if o.status in ("sent", "partially signed")
        ],
        vendor_insurance=[
            Lapsing(
                vendor_id=v.id,
                vendor=v.name,
                coverage=p.coverage,
                expires_on=p.expires_on,
                standing=p.standing,
            )
            for v in vendors.coverage(conn, session.pmc_id, day)
            for p in v.insurance
            if p.standing != "current"
        ],
        journal_waiting=[
            e for e in journal.journal(session, conn).entries if e.status == "waiting"
        ],
        company_fees=[
            f for f in payables.held_fees(conn, session.pmc_id, day) if Decimal(f.held) > 0
        ],
        deposits_to_receive=deposits,
        deposits_to_return=moveout.due_back(conn, session.pmc_id, day),
        owner_draws=payouts.waiting_draws_of(conn, session.pmc_id),
        month_to_month=holdovers(conn, session.pmc_id, day),
        move_out_notices=notices_given(conn, session.pmc_id, day),
        autopays_moved=autopays_moved(conn, session.pmc_id, day),
        part_disputes=disputes.part_disputes(conn, session.pmc_id),
        payout_banks=payout_banks(conn, session.pmc_id) if is_admin(conn, session) else [],
        messages_waiting=[t for t in messages.threads(conn, session.pmc_id) if t.waiting],
        drafts_waiting=[
            drafts.row_of(d) for d in drafts.drafts_of(conn, session.pmc_id, show="waiting")[0]
        ],
        rent_not_posted=rent_not_posted(conn, session.pmc_id, day),
        backup_stale=stale,
        untrusted_proxies=proxies,
        staff_invites_waiting=invites,
        renters_insurance=[
            Uninsured(
                lease_id=lease,
                property=prop,
                unit=unit,
                tenants=tenants or "",
                standing="below the minimum" if below and standing == "current" else standing,
            )
            for lease, prop, unit, tenants, standing, below in conn.execute(
                "SELECT lease_id, property, unit, tenants, standing, below_minimum"
                " FROM trust_report_renters_insurance(%s, %s)"
                " WHERE required AND (standing <> 'current' OR below_minimum) ORDER BY line",
                (session.pmc_id, day),
            ).fetchall()
        ],
        signers=[
            note
            for account in signers.signers_on(conn, session.pmc_id, day)
            for note in (
                [
                    SignerNote(
                        bank_account_id=account.bank_account_id,
                        bank_account=account.bank_account,
                        signer=None,
                        standing="no broker on file",
                    )
                ]
                if not account.signers
                else [
                    SignerNote(
                        bank_account_id=account.bank_account_id,
                        bank_account=account.bank_account,
                        signer=s.name,
                        standing=s.standing,
                    )
                    for s in account.signers
                    if s.standing.startswith("bond ")
                ]
            )
        ],
    )
