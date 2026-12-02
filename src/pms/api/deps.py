"""What every endpoint needs: a connection in the request's transaction, and who is asking."""

from __future__ import annotations

import re
from collections.abc import Iterator
from decimal import Decimal
from typing import Annotated, Any

import psycopg
from fastapi import Depends, HTTPException, Request, Response
from psycopg_pool import ConnectionPool, PoolTimeout
from pydantic import BaseModel

from pms import accounts, exports

COOKIE = "pms_session"

# What a browser's Sec-Fetch-Site says of a request from another site, or from another origin
# of this site (a sibling subdomain): a change from one is refused (app.guard), and so is a GET
# that writes (from_this_site).
CROSS_SITE = frozenset({"cross-site", "same-site"})


def from_this_site(request: Request) -> None:
    """A GET that writes (a tax ID revealed, a payout file taken, each recorded) is the app's
    own: one a browser says another site asked for is refused, as every change is. The session
    cookie is SameSite=Strict, which a sibling subdomain's page still counts as the same site, so
    its <img> of the 1099 export recorded an admin revealing every tax ID (the AI pen test of
    11/06). Software that says nothing goes on as before; tests/api/test_gets_that_write.py finds
    every GET that writes and checks it takes this."""
    if request.headers.get("sec-fetch-site") in CROSS_SITE:
        raise HTTPException(403, "this request came from another site")


FromThisSite = Annotated[None, Depends(from_this_site)]
MEDIA = {
    "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pdf": "application/pdf",
    # QuickBooks Desktop's import file: tab-separated Windows text.
    "iif": "text/plain; charset=windows-1252",
    # An ACH file for the bank (NACHA): ASCII records of 94 characters.
    "ach": "text/plain; charset=us-ascii",
}


# What holds the money when the ledger refuses to take an account below zero (migration 0003:
# "trust: <kind> account <id> would go below zero (balance <n>)"). The account's id means
# nothing to staff, so the refusal names whose money it is and how much it is short.
HOLDERS = {
    "owner_property": "the owner's account",
    "prepaid_rent": "the tenant's prepaid rent",
    "tenant_deposit": "the tenant's deposit",
    "vendor_payable": "the vendor's account",
    "pmc_income": "the company's fee account",
    "unapplied_cash": "the unapplied cash",
}
BELOW_ZERO = re.compile(r"^(\w+) account \S+ would go below zero \(balance (-\d+(?:\.\d+)?)\)$")
# trust_draw_owner's refusal (migrations 0016 and 0017) names the owner's account by its id too.
# Drawing everything from an account holding less than its reserve asks for a negative amount.
NUMBER = r"(-?\d+(?:\.\d+)?)"
# Since migration 20261116000200 it names what the account owes the company back, when it does.
TOO_MUCH = re.compile(
    rf"^{NUMBER} is available to draw from \S+ \(its balance less a reserve of {NUMBER} and"
    rf" unpaid bills of {NUMBER}(?:; {NUMBER} owed back to the company)?\); {NUMBER} is too much$"
)
# trust_withdraw_pmc_fees' refusals (migration 0059) name the fee account and request key.
FEES_TOO_MUCH = re.compile(rf"^{NUMBER} of the company's fees is in \S+; {NUMBER} is too much$")
FEES_KEY_USED = re.compile(
    rf"^request key \S+ already took {NUMBER} of the company's fees from \S+$"
)
# trust_take_owner_fee's (migration 0082) names the owner's account by its id.
OWNER_FEE_KEY_USED = re.compile(rf"^request key \S+ already took a fee of {NUMBER} from \S+$")
# trust_repay_company_advance's (migration 20261115000100) names the owner's account by its id.
OWED_TOO_MUCH = re.compile(
    rf"^{NUMBER} is owed back to the company from \S+; {NUMBER} is too much$"
)

# trust_staff_roles' check (migration 0034) names the staff member by their id.
LAST_ADMIN = re.compile(r"^staff member \S+ is the PMC's last admin$")
# The ledger's commit-time tie-out (migration 0005) and closed periods (migration 0006) name the
# trust bank account by its id.
TIE_OUT = re.compile(rf"^trust bank account \S+ does not tie out \(off by {NUMBER}\)$")
CLOSED = re.compile(
    r"^trust bank account \S+ is reconciled and closed through .*; a transfer dated"
)


def dollars(amount: str) -> str:
    return f"${Decimal(amount):,.2f}"


def refusal(error: psycopg.Error) -> str:
    """A database refusal as the API says it: its first line, without the "trust: " every
    trust_* refusal starts with, and the ledger's refusals about money in words."""
    text = str(error).splitlines()[0].removeprefix("trust: ")
    short = BELOW_ZERO.match(text)
    if short is not None and short[1] in HOLDERS:
        return f"not enough money: {HOLDERS[short[1]]} would be {dollars(short[2][1:])} short"
    if LAST_ADMIN.match(text):
        return "the company keeps an admin: give another staff member admin first"
    off = TIE_OUT.match(text)
    if off is not None:
        return (
            "money moves to another trust bank account only with its cash: this would leave"
            f" one off by {dollars(off[1].removeprefix('-'))}"
        )
    if CLOSED.match(text):
        return "that day is in a period already reconciled and closed: date it in the next open one"
    draw = TOO_MUCH.match(text)
    if draw is not None:
        available, reserve, unpaid, owed, asked = draw.groups()
        kept = [f"the {dollars(reserve)} reserve"]
        if Decimal(unpaid) > 0:
            kept.append(f"{dollars(unpaid)} of unpaid bills")
        if owed is not None:
            kept.append(f"{dollars(owed)} owed back to the company")
        held = ", ".join(kept[:-1]) + f" and {kept[-1]}" if len(kept) > 1 else kept[0]
        if Decimal(available) == 0:
            return f"nothing is available to draw: what the account holds is kept for {held}"
        return (
            f"only {dollars(available)} is available to draw (the balance less {held});"
            f" {dollars(asked)} is more than that"
        )
    fees = FEES_TOO_MUCH.match(text)
    if fees is not None:
        held, asked = fees.groups()
        if Decimal(held) <= 0:
            return "none of the company's fees is in this trust bank account to take"
        return (
            f"only {dollars(held)} of the company's fees is in this trust bank account;"
            f" {dollars(asked)} is more than that"
        )
    used = FEES_KEY_USED.match(text)
    if used is not None:
        return (
            f"this request already took {dollars(used[1])} of the company's fees: start a new one"
        )
    owed = OWED_TOO_MUCH.match(text)
    if owed is not None:
        if Decimal(owed[1]) <= 0:
            return "nothing is owed back to the company from this account"
        return (
            f"only {dollars(owed[1])} is owed back to the company; {dollars(owed[2])} is more"
            " than that"
        )
    taken = OWNER_FEE_KEY_USED.match(text)
    if taken is not None:
        return f"this request already took a fee of {dollars(taken[1])}: start a new one"
    return text


# How long a request waits for one of the pool's connections while every one is busy, and
# what it is told then: a 503 in words, never a server error (the enterprise test, 2026-10-25:
# fifty staff on slow pages filled the pool, and the wait ran out as a 500).
BUSY_AFTER = 30.0
BUSY = "the PMS is busy just now: try again in a moment"
# Postgres refuses every write once its disk is full (docs/edge-cases.md H-027): said in words, with
# whom to tell, never as a server error.
DISK_FULL = "the PMS's database is out of disk space, so nothing was saved: tell whoever runs it"
# What a server whose password sign-in is off answers (PMS_PASSWORD_SIGN_IN; a host app signs
# people in instead, docs/adr/0013-sign-in-through-a-host.md).
NO_PASSWORDS_HERE = "this server signs people in through the app it is part of: sign in there"


def passwords_on(request: Request) -> None:
    """Refuses (403) what sets, resets or proves a password here, on a server whose password
    sign-in is off."""
    if not request.app.state.settings.password_sign_in:
        raise HTTPException(403, NO_PASSWORDS_HERE)


def connection(request: Request) -> Iterator[psycopg.Connection[Any]]:
    # Committed when the request succeeds, rolled back when it raises.
    pool: ConnectionPool[Any] = request.app.state.pool
    try:
        with pool.connection(timeout=BUSY_AFTER) as conn:
            yield conn
    except PoolTimeout:
        raise HTTPException(503, BUSY, headers={"Retry-After": "5"}) from None


# scope="function": the commit happens before the answer is sent, so a client never acts on a
# write that isn't committed yet.
Conn = Annotated[psycopg.Connection[Any], Depends(connection, scope="function")]


def current(request: Request, conn: Conn) -> accounts.Session:
    token = request.cookies.get(COOKIE)
    session = accounts.session_for(conn, token) if token else None
    if session is None:
        raise HTTPException(401, "sign in first")
    if session.kind == "staff":
        # The audit log records this staff member for every write the request causes.
        conn.execute("SELECT set_config('trust.staff_id', %s, true)", (str(session.person_id),))
    return session


Current = Annotated[accounts.Session, Depends(current)]


# The areas of staff work a custom role may allow (migration 0057), as staff read them.
AREAS = {
    "rent": "rent",
    "bills": "bills",
    "owners": "owners' money",
    "budgets": "budgets",
    "journal": "the journal",
    "month-end": "month-end",
    "switching": "switching",
    "setup": "setup",
    "move-out": "move-in and move-out",
    "documents": "documents",
    "leasing": "leasing",
    "maintenance": "maintenance",
    "people": "who can sign in",
    "email": "email to tenants, owners and vendors",
}
# The paths that change each area. A staff request that changes anything under one of them
# needs the area (tests/api/test_custom_roles.py checks every staff write is here or is said
# not to be an area's).
AREA_PATHS = (
    ("/api/rent/", "rent"),
    ("/api/assistance/", "rent"),  # a housing authority's part of the rent
    ("/api/utilities/", "rent"),  # utility bills charged to the leases
    ("/api/bank-accounts/", "rent"),  # bank deposits of what came in
    ("/api/unapplied", "rent"),  # money received not yet applied (a refund takes disburse too)
    ("/api/payments/settings", "setup"),  # whether tenants pay online, who pays the fee
    ("/api/payments/keys", "setup"),  # the company's own Stripe keys (an admin's, too)
    ("/api/payments/connect/", "setup"),  # its connected Stripe account, who pays a card fee
    ("/api/payments/", "rent"),  # online payments waiting, the company's cover of the fees
    ("/api/payables/bills", "bills"),
    ("/api/payables/recurring", "bills"),
    ("/api/payables/shared-bills", "bills"),
    ("/api/payables/management-fees", "owners"),
    ("/api/payables/leasing-fees", "owners"),
    ("/api/payables/owner-fees", "owners"),
    ("/api/payables/advance-repayments", "owners"),  # an owner paying back the company's cover
    ("/api/payables/draws", "owners"),
    ("/api/payables/contributions", "owners"),
    ("/api/payables/company-fees", "owners"),
    ("/api/payouts/draw-day", "owners"),  # the draw day, and how each owner is paid
    ("/api/payouts/owners/", "owners"),
    # A draw or a bill's payment that came back, or whose check is voided (migration
    # 20261116000400): the payout's own area.
    ("/api/payouts/draws/", "owners"),
    ("/api/payouts/bill-payments/", "bills"),
    ("/api/payouts/vendors/", "setup"),  # a vendor's bank account, as their profile
    ("/api/payouts/bank-accounts/", "setup"),  # what each bank asks in an ACH file
    ("/api/budgets", "budgets"),
    ("/api/journal", "journal"),
    ("/api/reconcile/", "month-end"),
    ("/api/year-close", "month-end"),
    ("/api/switching/", "switching"),
    ("/api/setup/", "setup"),
    ("/api/tax-credit/", "setup"),  # a property's income limits and a unit's designation
    ("/api/quickbooks/", "setup"),
    ("/api/company", "setup"),
    ("/api/properties/", "setup"),
    ("/api/property-groups", "setup"),
    ("/api/units/", "setup"),
    ("/api/tenants/", "setup"),
    ("/api/owners/", "setup"),
    ("/api/vendors", "setup"),
    ("/api/tax-ids/", "setup"),  # an owner's or vendor's tax ID, as their profile
    ("/api/move-out/", "move-out"),  # a tenant leaving a lease too
    ("/api/leases/", "setup"),  # who lives there and guarantees it
    ("/api/inspections", "move-out"),
    ("/api/documents", "documents"),
    ("/api/notes", "documents"),
    ("/api/notices", "documents"),  # notice templates and the notices made from them
    ("/api/leasing/", "leasing"),
    ("/api/maintenance/", "maintenance"),
    ("/api/work-orders", "maintenance"),
    ("/api/invites", "people"),
    ("/api/emails", "email"),
    ("/api/messages", "email"),  # answering a tenant or an owner in their conversation
    ("/api/announcements", "email"),  # what the tenants of a property see in their portal
)
READS = ("GET", "HEAD", "OPTIONS")


def area_of(path: str) -> str | None:
    return next((area for prefix, area in AREA_PATHS if path.startswith(prefix)), None)


def app_path(request: Request) -> str:
    """The request's path within the PMS: without the path an app mounted it at. Occupella's
    hosted app serves it at /books, where Starlette keeps the whole path (/books/api/rent/...)
    in the request and the mount's in root_path, so every rule that reads a path reads this one
    (/api/rent/...), or a custom role would hold nothing under a mount."""
    path: str = request.scope["path"]
    root: str = request.scope.get("root_path", "")
    if root and (path == root or path.startswith(f"{root}/")):
        return path[len(root) :] or "/"
    return path


def may(conn: psycopg.Connection[Any], session: accounts.Session, area: str) -> bool:
    row = conn.execute(
        "SELECT trust_staff_may(%s, %s, %s)", (session.pmc_id, session.person_id, area)
    ).fetchone()
    return bool(row and row[0])


def _only(kind: str, who: str) -> Any:
    def check(request: Request, session: Current, conn: Conn) -> accounts.Session:
        if session.kind != kind:
            raise HTTPException(403, f"only {who} may do this")
        area = None if request.method in READS else area_of(app_path(request))
        if kind == "staff" and area is not None and not may(conn, session, area):
            raise HTTPException(
                403, f"your roles don't let you change {AREAS[area]}: an admin can add it"
            )
        return session

    return check


# Every staff request passes this check, and every staff write its area's.
staff_only = _only("staff", "the PMC's staff")
Staff = Annotated[accounts.Session, Depends(staff_only)]
Owner = Annotated[accounts.Session, Depends(_only("owner", "an owner"))]
Tenant = Annotated[accounts.Session, Depends(_only("tenant", "a tenant"))]


def portal_only(session: Current) -> accounts.Session:
    if session.kind not in ("owner", "tenant"):
        raise HTTPException(403, "only an owner or a tenant may do this")
    return session


# An owner or a tenant, at what both portals share (their two-step sign-in).
Portal = Annotated[accounts.Session, Depends(portal_only)]


def download(data: bytes, name: str, ext: str) -> Response:
    disposition = f'attachment; filename="{name}.{ext}"'
    return Response(
        data,
        media_type=MEDIA.get(ext, "application/zip"),
        headers={"Content-Disposition": disposition},
    )


class Rows(BaseModel):
    """A report as a portal page shows it. Values are text, so no float ever rounds a cent."""

    title: str
    columns: list[str]
    rows: list[list[str | None]]

    @classmethod
    def of(cls, table: exports.Table) -> Rows:
        return cls(
            title=table.title,
            columns=list(table.columns),
            rows=[[None if v is None else exports.text(v) for v in row] for row in table.rows],
        )
