"""Paying owners and vendors (ADR 0010 phase 1b; ADR 0009): the company's draw day and the draws
the nightly run prepares on it, how each owner is paid, owners' and vendors' bank accounts for
ACH, what each trust bank account's bank asks in an ACH file and the first number of its checks,
and the files of payouts recorded together: an ACH file (NACHA) for the company to upload to its
own bank, or the checks to print on its pre-printed stock. Pay owners and Pay bills
(src/pms/api/payables.py) record the payouts and make the runs these files are of. The PMS never
moves money: it records what was paid and writes the file the bank acts on.

A bank account number is sealed by the app with the server's key (src/pms/sealed.py); only its
last four come back. It is opened only to write an ACH file, which takes the disburse role, and
each file taken is logged with who took it. The AI role reads none of it.
"""

from __future__ import annotations

import string
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field, StringConstraints, model_validator

from pms import days, sealed
from pms.api.deps import Conn, FromThisSite, Staff, download, refusal
from pms.payouts import checks, nacha
from pms.wording import us_day

router = APIRouter(prefix="/api/payouts")

PayoutMethod = Literal["check", "EFT"]
Kind = Literal["owners", "bills"]
Routing = Annotated[str, StringConstraints(pattern=r"^[0-9]{9}$")]
BankText = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9 .,&'-]+$")]
Id10 = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9 ]{10}$")]
CENT = Decimal("0.01")


def money(value: Decimal) -> str:
    return f"{Decimal(value).quantize(CENT)}"


def routing_ok(number: str) -> bool:
    d = [int(c) for c in number]
    return (3 * (d[0] + d[3] + d[6]) + 7 * (d[1] + d[4] + d[7]) + d[2] + d[5] + d[8]) % 10 == 0


def refuse_routing(number: str | None) -> None:
    if number is not None and not routing_ok(number):
        raise HTTPException(422, "that routing number's last digit doesn't check: look at it again")


# --- the draw day ------------------------------------------------------------------------------


class DrawDay(BaseModel):
    # The day of the month the nightly run prepares every owner's draw; none: no draw day.
    draw_day: Annotated[int, Field(ge=1, le=28)] | None


class DrawDaySet(DrawDay):
    changed_at: datetime | None
    changed_by: str | None


def draw_day_of(conn: psycopg.Connection[Any], pmc_id: UUID) -> DrawDaySet:
    row = conn.execute(
        "SELECT s.draw_day, s.created_at, st.display_name FROM trust_owner_draw_settings AS s"
        " LEFT JOIN trust_staff AS st ON st.id = s.recorded_by"
        " WHERE s.pmc_id = %s ORDER BY s.created_at DESC, s.id DESC LIMIT 1",
        (pmc_id,),
    ).fetchone()
    if row is None:
        return DrawDaySet(draw_day=None, changed_at=None, changed_by=None)
    return DrawDaySet(draw_day=row[0], changed_at=row[1], changed_by=row[2])


@router.get("/draw-day")
def draw_day(session: Staff, conn: Conn) -> DrawDaySet:
    """The company's draw day, and when it was last changed and by whom."""
    return draw_day_of(conn, session.pmc_id)


@router.post("/draw-day")
def set_draw_day(session: Staff, conn: Conn, wanted: DrawDay) -> DrawDaySet:
    """Sets the draw day (1 to 28), or none. Saving what holds already writes nothing."""
    if draw_day_of(conn, session.pmc_id).draw_day != wanted.draw_day:
        conn.execute(
            "INSERT INTO trust_owner_draw_settings (pmc_id, draw_day) VALUES (%s, %s)",
            (session.pmc_id, wanted.draw_day),
        )
    return draw_day_of(conn, session.pmc_id)


# --- payees: how an owner is paid, and an owner's or vendor's bank account --------------------


class BankAccountIn(BaseModel):
    routing_number: Routing
    account_number: Annotated[str, StringConstraints(pattern=r"^[0-9]{4,17}$")]
    account_type: Literal["checking", "savings"]
    holder_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]


class BankShown(BaseModel):
    routing_number: str
    account_type: str
    # Only the last four of the account number ever come back.
    last4: str
    holder_name: str
    recorded_at: datetime
    recorded_by: str | None


class AchReturned(BaseModel):
    """An owner's last ACH draw the bank returned, since their bank account or way of being paid
    last changed: the next draw by ACH asks staff to check it first."""

    on: date
    reason: str


class Payee(BaseModel):
    # How an owner is paid (a check unless they chose ACH); a vendor's is on their profile.
    method: PayoutMethod | None
    bank: BankShown | None
    # An owner's last ACH draw the bank returned, until their bank account or way of being paid
    # is recorded again (migration 20261116000400).
    ach_returned: AchReturned | None = None


Who = Literal["owner", "vendor"]


def bank_of(
    conn: psycopg.Connection[Any], pmc_id: UUID, who: Who, payee: UUID, by: datetime | None = None
) -> tuple[UUID, str, bool, bytes, str, BankShown] | None:
    """The payee's bank account (the latest recorded by a moment, if given): its row's id,
    routing number, whether it is savings, the sealed number, the name on it, and what shows."""
    row = conn.execute(
        "SELECT b.id, b.routing_number, b.account_type, b.account_sealed, b.account_last4,"  # noqa: S608
        " b.holder_name, b.created_at, st.display_name FROM trust_payee_bank_accounts AS b"
        " LEFT JOIN trust_staff AS st ON st.id = b.recorded_by"
        f" WHERE b.pmc_id = %s AND b.{who}_id = %s"
        " AND (%s::timestamptz IS NULL OR b.created_at <= %s)"
        " ORDER BY b.created_at DESC, b.id DESC LIMIT 1",
        (pmc_id, payee, by, by),
    ).fetchone()
    if row is None:
        return None
    shown = BankShown(
        routing_number=row[1],
        account_type=row[2],
        last4=row[4],
        holder_name=row[5],
        recorded_at=row[6],
        recorded_by=row[7],
    )
    return row[0], row[1], row[2] == "savings", bytes(row[3]), row[5], shown


def owner_method(conn: psycopg.Connection[Any], pmc_id: UUID, owner: UUID) -> PayoutMethod:
    row = conn.execute(
        "SELECT method FROM trust_owner_payout_methods WHERE pmc_id = %s AND owner_id = %s"
        " ORDER BY created_at DESC, id DESC LIMIT 1",
        (pmc_id, owner),
    ).fetchone()
    return "EFT" if row and row[0] == "EFT" else "check"


def payee_of(conn: psycopg.Connection[Any], pmc_id: UUID, who: Who, payee: UUID) -> None:
    if not conn.execute(
        f"SELECT 1 FROM trust_{who}s WHERE pmc_id = %s AND id = %s",  # noqa: S608 (who is owner or vendor)
        (pmc_id, payee),
    ).fetchone():
        raise HTTPException(404, f"no such {who}")


@router.get("/owners/{owner_id}")
def owner_payee(session: Staff, conn: Conn, owner_id: UUID) -> Payee:
    """How the owner is paid and the bank account their ACH goes to (its last four only)."""
    payee_of(conn, session.pmc_id, "owner", owner_id)
    found = bank_of(conn, session.pmc_id, "owner", owner_id)
    return Payee(
        method=owner_method(conn, session.pmc_id, owner_id),
        bank=found[5] if found else None,
        ach_returned=ach_returned(conn, session.pmc_id, [owner_id]).get(owner_id),
    )


@router.get("/vendors/{vendor_id}")
def vendor_payee(session: Staff, conn: Conn, vendor_id: UUID) -> Payee:
    """The bank account a vendor's ACH goes to (its last four only)."""
    payee_of(conn, session.pmc_id, "vendor", vendor_id)
    found = bank_of(conn, session.pmc_id, "vendor", vendor_id)
    return Payee(method=None, bank=found[5] if found else None)


class MethodIn(BaseModel):
    method: PayoutMethod


@router.post("/owners/{owner_id}/method")
def set_owner_method(session: Staff, conn: Conn, owner_id: UUID, wanted: MethodIn) -> Payee:
    """How the owner is paid: ACH or check. Saving what holds already writes nothing."""
    payee_of(conn, session.pmc_id, "owner", owner_id)
    if owner_method(conn, session.pmc_id, owner_id) != wanted.method:
        conn.execute(
            "INSERT INTO trust_owner_payout_methods (pmc_id, owner_id, method) VALUES (%s, %s, %s)",
            (session.pmc_id, owner_id, wanted.method),
        )
    return owner_payee(session, conn, owner_id)


def save_bank(
    conn: psycopg.Connection[Any], pmc_id: UUID, who: Who, payee: UUID, new: BankAccountIn
) -> None:
    payee_of(conn, pmc_id, who, payee)
    refuse_routing(new.routing_number)
    try:
        key = sealed.key_from()
    except sealed.NoKey as missing:
        raise HTTPException(409, f"{missing}; ask whoever runs it to set one") from None
    row = conn.execute("SELECT gen_random_uuid()").fetchone()
    assert row is not None
    row_id: UUID = row[0]
    conn.execute(
        "INSERT INTO trust_payee_bank_accounts (id, pmc_id, owner_id, vendor_id, routing_number,"
        " account_type, account_sealed, account_last4, holder_name)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            row_id,
            pmc_id,
            payee if who == "owner" else None,
            payee if who == "vendor" else None,
            new.routing_number,
            new.account_type,
            sealed.seal(new.account_number, str(row_id), key),
            new.account_number[-4:],
            new.holder_name,
        ),
    )


@router.post("/owners/{owner_id}/bank-account", status_code=201)
def set_owner_bank(session: Staff, conn: Conn, owner_id: UUID, new: BankAccountIn) -> Payee:
    """The bank account the owner's ACH goes to, from now on: its number is sealed before it is
    kept, and only its last four come back."""
    save_bank(conn, session.pmc_id, "owner", owner_id, new)
    return owner_payee(session, conn, owner_id)


@router.post("/vendors/{vendor_id}/bank-account", status_code=201)
def set_vendor_bank(session: Staff, conn: Conn, vendor_id: UUID, new: BankAccountIn) -> Payee:
    """The bank account a vendor's ACH goes to, from now on, kept as an owner's is."""
    save_bank(conn, session.pmc_id, "vendor", vendor_id, new)
    return vendor_payee(session, conn, vendor_id)


# --- what a trust bank account's bank asks -----------------------------------------------------


class BankSettingsIn(BaseModel):
    # What the bank gives the company for its ACH files: all of them, or none.
    bank_routing_number: Routing | None = None
    bank_name: Annotated[BankText, StringConstraints(max_length=23)] | None = None
    origin_id: Id10 | None = None
    origin_name: Annotated[BankText, StringConstraints(max_length=23)] | None = None
    company_id: Id10 | None = None
    company_name: Annotated[BankText, StringConstraints(max_length=16)] | None = None
    # The number of the first check the PMS prints from this account.
    first_check_number: Annotated[int, Field(ge=1, le=999_999_999_999_999)] | None = None

    @model_validator(mode="after")
    def whole(self) -> BankSettingsIn:
        given = [
            self.bank_routing_number,
            self.bank_name,
            self.origin_id,
            self.origin_name,
            self.company_id,
            self.company_name,
        ]
        if any(given) and not all(given):
            raise ValueError("an ACH file needs every one of the bank's details, or none")
        return self


class BankSettings(BankSettingsIn):
    bank_account_id: UUID
    # Whether ACH files can be made from this account.
    ach_ready: bool
    # The number the next printed check takes.
    next_check_number: int
    changed_at: datetime | None
    changed_by: str | None


SETTING_COLUMNS = (
    "bank_routing_number",
    "bank_name",
    "origin_id",
    "origin_name",
    "company_id",
    "company_name",
    "first_check_number",
)


def bank_account_of(conn: psycopg.Connection[Any], pmc_id: UUID, bank: UUID) -> None:
    if not conn.execute(
        "SELECT 1 FROM trust_bank_accounts WHERE pmc_id = %s AND id = %s", (pmc_id, bank)
    ).fetchone():
        raise HTTPException(404, "no such trust bank account")


def next_check(conn: psycopg.Connection[Any], pmc_id: UUID, bank: UUID) -> int:
    """The next check's number: one past the highest recorded on a payout from the account or
    reissued from it (a check voided, migration 20261116000400), and no lower than the first
    number its settings give (1 without one)."""
    row = conn.execute("SELECT trust_next_check_number(%s, %s)", (pmc_id, bank)).fetchone()
    assert row is not None
    return int(row[0])


def bank_settings_of(
    conn: psycopg.Connection[Any], pmc_id: UUID, bank: UUID, by: datetime | None = None
) -> BankSettings:
    """What the account's bank asks in an ACH file: the latest recorded, or by a moment (a payout
    run's, so its file reads the same whenever it is taken again)."""
    row = conn.execute(
        "SELECT " + ", ".join(f"s.{c}" for c in SETTING_COLUMNS) + ", s.created_at,"  # noqa: S608
        " st.display_name FROM trust_bank_payout_settings AS s"
        " LEFT JOIN trust_staff AS st ON st.id = s.recorded_by"
        " WHERE s.pmc_id = %s AND s.bank_account_id = %s"
        " AND (%s::timestamptz IS NULL OR s.created_at <= %s)"
        " ORDER BY s.created_at DESC, s.id DESC LIMIT 1",
        (pmc_id, bank, by, by),
    ).fetchone()
    values: dict[str, Any] = dict(zip(SETTING_COLUMNS, row[:7], strict=True)) if row else {}
    return BankSettings(
        **values,
        bank_account_id=bank,
        ach_ready=bool(row and row[0]),
        next_check_number=next_check(conn, pmc_id, bank),
        changed_at=row[7] if row else None,
        changed_by=row[8] if row else None,
    )


@router.get("/bank-accounts/{bank_account_id}")
def bank_settings(session: Staff, conn: Conn, bank_account_id: UUID) -> BankSettings:
    """What the account's bank asks in an ACH file, and the number of its next check."""
    bank_account_of(conn, session.pmc_id, bank_account_id)
    return bank_settings_of(conn, session.pmc_id, bank_account_id)


@router.post("/bank-accounts/{bank_account_id}")
def set_bank_settings(
    session: Staff, conn: Conn, bank_account_id: UUID, wanted: BankSettingsIn
) -> BankSettings:
    """Keeps what the bank gave the company for ACH files and the first check number. Saving
    what holds already writes nothing."""
    bank_account_of(conn, session.pmc_id, bank_account_id)
    refuse_routing(wanted.bank_routing_number)
    now = bank_settings_of(conn, session.pmc_id, bank_account_id)
    if any(getattr(now, c) != getattr(wanted, c) for c in SETTING_COLUMNS):
        conn.execute(
            "INSERT INTO trust_bank_payout_settings (pmc_id, bank_account_id, "  # noqa: S608
            + ", ".join(SETTING_COLUMNS)
            + ") VALUES (%s, %s, "
            + ", ".join(["%s"] * len(SETTING_COLUMNS))
            + ")",
            (session.pmc_id, bank_account_id, *(getattr(wanted, c) for c in SETTING_COLUMNS)),
        )
    return bank_settings_of(conn, session.pmc_id, bank_account_id)


# --- runs: made by Pay owners and Pay bills ---------------------------------------------------


@dataclass(frozen=True)
class Payout:
    """A payout about to be recorded: from which trust bank account, to whom, and how."""

    bank: UUID
    method: PayoutMethod
    owner_id: UUID | None
    vendor_id: UUID | None
    name: str


def ready(conn: psycopg.Connection[Any], pmc_id: UUID, payouts: list[Payout]) -> None:
    """Refuses, before any money is recorded, payouts whose file can't be made: an ACH file
    needs the server's key, its bank's details and every payee's bank account."""
    by_ach = [p for p in payouts if p.method == "EFT"]
    if not by_ach:
        return
    try:
        key = sealed.key_from()
    except sealed.NoKey as missing:
        raise HTTPException(409, f"{missing}, so it makes no ACH file") from None
    for bank in sorted({p.bank for p in by_ach}, key=str):
        if not bank_settings_of(conn, pmc_id, bank).ach_ready:
            name = conn.execute(
                "SELECT display_name FROM trust_bank_accounts WHERE id = %s", (bank,)
            ).fetchone()
            raise HTTPException(
                409,
                f"{name[0] if name else 'This trust bank account'} has no ACH details from its "
                "bank yet: add them on its Payouts tab first",
            )
    lacking, unreadable = set(), set()
    for p in by_ach:
        found = bank_of(
            conn,
            pmc_id,
            "owner" if p.owner_id else "vendor",
            p.owner_id or p.vendor_id,  # type: ignore[arg-type]
        )
        if found is None:
            lacking.add(p.name)
            continue
        # Another key set than the one that sealed the number (docs/edge-cases.md P-111): the
        # file couldn't be made, so nothing is recorded.
        try:
            sealed.unseal(found[3], str(found[0]), key)
        except sealed.Unreadable:
            unreadable.add(p.name)
    if lacking:
        raise HTTPException(
            409, f"no bank account on file for {', '.join(sorted(lacking))}: add it or pay by check"
        )
    if unreadable:
        raise HTTPException(
            409,
            f"{', '.join(sorted(unreadable))}'s bank account number doesn't open under this"
            " server's key, so it makes no ACH file: pay by check, or run the PMS with the key"
            " that sealed it (PMS_DATA_KEY)",
        )


def checks_for(
    conn: psycopg.Connection[Any], pmc_id: UUID, payouts: list[Payout]
) -> dict[Any, str]:
    """A check number for each payee paid by printed check, by (bank, payee): one check each,
    numbered on from each account's next. Two runs at once wait for each other."""
    numbers: dict[Any, str] = {}
    next_of: dict[UUID, int] = {}
    for p in payouts:
        if p.method != "check":
            continue
        key = (p.bank, p.owner_id or p.vendor_id)
        if key in numbers:
            continue
        if p.bank not in next_of:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"checks:{p.bank}",)
            )
            next_of[p.bank] = next_check(conn, pmc_id, p.bank)
        numbers[key] = str(next_of[p.bank])
        next_of[p.bank] += 1
    return numbers


def record(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    kind: Kind,
    request_id: UUID,
    paid_on: date,
    payout: Payout,
    transfer_id: str,
) -> UUID:
    """Puts a payout's transfer in its run (made on the first), once; the run's id."""
    conn.execute(
        "INSERT INTO trust_payout_runs (pmc_id, bank_account_id, kind, method, paid_on,"
        " request_id) VALUES (%s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (pmc_id, request_id, bank_account_id, method) DO NOTHING",
        (pmc_id, payout.bank, kind, payout.method, paid_on, request_id),
    )
    row = conn.execute(
        "SELECT id FROM trust_payout_runs WHERE pmc_id = %s AND request_id = %s"
        " AND bank_account_id = %s AND method = %s",
        (pmc_id, request_id, payout.bank, payout.method),
    ).fetchone()
    assert row is not None
    conn.execute(
        "INSERT INTO trust_payout_run_items (run_id, pmc_id, transfer_id, owner_id, vendor_id)"
        " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (transfer_id) DO NOTHING",
        (row[0], pmc_id, transfer_id, payout.owner_id, payout.vendor_id),
    )
    run: UUID = row[0]
    return run


class RunShown(BaseModel):
    id: UUID
    kind: Kind
    # 'EFT': an ACH file; 'check': checks to print.
    method: PayoutMethod
    bank_account_id: UUID
    bank_account: str
    paid_on: date
    payouts: int
    total: str
    recorded_by: str | None
    recorded_at: datetime
    # How many times its file was taken.
    downloads: int


RUNS = """
SELECT r.id, r.kind, r.method, r.bank_account_id, b.display_name, r.paid_on,
       count(i.transfer_id), coalesce(sum(t.amount), 0), st.display_name, r.created_at,
       (SELECT count(*) FROM trust_payout_file_downloads AS d WHERE d.run_id = r.id)
FROM trust_payout_runs AS r
JOIN trust_bank_accounts AS b ON b.id = r.bank_account_id
LEFT JOIN trust_payout_run_items AS i ON i.run_id = r.id
LEFT JOIN pgledger_transfers AS t ON t.id = i.transfer_id
LEFT JOIN trust_staff AS st ON st.id = r.recorded_by
WHERE r.pmc_id = %(pmc)s AND (%(kind)s::text IS NULL OR r.kind = %(kind)s)
  AND (%(run)s::uuid IS NULL OR r.id = %(run)s)
  AND (%(bank)s::uuid IS NULL OR r.bank_account_id = %(bank)s)
GROUP BY r.id, b.display_name, st.display_name
ORDER BY r.created_at DESC, r.id DESC
LIMIT 20
"""


def runs_of(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    kind: Kind | None = None,
    run: UUID | None = None,
    bank: UUID | None = None,
) -> list[RunShown]:
    return [
        RunShown(
            id=row[0],
            kind=row[1],
            method=row[2],
            bank_account_id=row[3],
            bank_account=row[4],
            paid_on=row[5],
            payouts=row[6],
            total=money(row[7]),
            recorded_by=row[8],
            recorded_at=row[9],
            downloads=row[10],
        )
        for row in conn.execute(
            RUNS, {"pmc": pmc_id, "kind": kind, "run": run, "bank": bank}
        ).fetchall()
    ]


@router.get("/runs")
def runs(
    session: Staff, conn: Conn, kind: Kind | None = None, bank_account_id: UUID | None = None
) -> list[RunShown]:
    """The latest runs that made a payout file, newest first, maybe of one trust bank account."""
    return runs_of(conn, session.pmc_id, kind, bank=bank_account_id)


@dataclass(frozen=True)
class Item:
    owner_id: UUID | None
    vendor_id: UUID | None
    name: str
    amount: Decimal
    check_number: str | None
    # What it pays: "Owner draw, Elm Court" or "Bill PLB-1001".
    detail: str
    reference: str
    # Its money came back (returned by the bank, or its check voided and not reissued).
    came_back: bool = False


ITEMS = """
SELECT i.owner_id, i.vendor_id, coalesce(o.display_name, v.display_name), t.amount,
       trust_payout_check_number(i.transfer_id), pr.display_name, bl.reference,
       EXISTS (SELECT 1 FROM trust_payout_returns AS r WHERE r.transfer_id = i.transfer_id)
FROM trust_payout_run_items AS i
JOIN pgledger_transfers AS t ON t.id = i.transfer_id
LEFT JOIN trust_payout_methods AS m ON m.transfer_id = i.transfer_id
LEFT JOIN trust_owners AS o ON o.id = i.owner_id
LEFT JOIN trust_vendors AS v ON v.id = i.vendor_id
LEFT JOIN trust_owner_draws AS d ON d.transfer_id = i.transfer_id
LEFT JOIN trust_ledger_accounts AS a ON a.ledger_account_id = d.ledger_account_id
LEFT JOIN trust_properties AS pr ON pr.id = a.property_id
LEFT JOIN trust_bill_payments AS p ON p.transfer_id = i.transfer_id AND p.step = 'paid'
LEFT JOIN trust_bills AS bl ON bl.id = p.bill_id
WHERE i.run_id = %s
ORDER BY coalesce(o.display_name, v.display_name) COLLATE "C", t.id
"""


def items_of(conn: psycopg.Connection[Any], run: UUID) -> list[Item]:
    return [
        Item(
            owner_id=row[0],
            vendor_id=row[1],
            name=row[2],
            amount=Decimal(row[3]),
            check_number=row[4],
            detail=f"Owner draw, {row[5]}" if row[0] else f"Bill {row[6]}",
            reference="OWNER DRAW" if row[0] else row[6],
            came_back=row[7],
        )
        for row in conn.execute(ITEMS, (run,)).fetchall()
    ]


# docs/edge-cases.md C-055: the bank pays every ACH file it is given, so one uploaded twice pays
# everyone in it twice. Checks print again as often as needed (a jam, a lost page).
TAKEN = (
    "this ACH file was taken already: uploading it to the bank again pays everyone in it twice,"
    " so ask for it again only to replace a file the bank never took"
)


def take_file(
    conn: psycopg.Connection[Any],
    session: Any,
    run_id: UUID,
    method: PayoutMethod,
    again: bool = True,
) -> RunShown:
    """The run, once staff who may pay out money ask for its file; logs who took it. A file
    taken before is given again only when asked for `again`."""
    # Two takes at once wait for each other, so the second sees the first (C-143).
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"payout-file:{run_id}",)
    )
    found = runs_of(conn, session.pmc_id, run=run_id)
    if not found:
        raise HTTPException(404, "no such payout run")
    run = found[0]
    if run.method != method:
        raise HTTPException(
            409,
            "this run was paid by check: print its checks"
            if method == "EFT"
            else "this run was paid by ACH: take its ACH file",
        )
    holds = conn.execute(
        "SELECT trust_staff_holds(%s, %s, 'disburse')", (session.pmc_id, session.person_id)
    ).fetchone()
    if not (holds and holds[0]):
        raise HTTPException(
            403, "only staff who may pay out money (the disburse role) take a payout file"
        )
    if run.downloads and not again:
        raise HTTPException(409, TAKEN)
    conn.execute(
        "INSERT INTO trust_payout_file_downloads (pmc_id, run_id, file) VALUES (%s, %s, %s)",
        (session.pmc_id, run_id, "ach" if method == "EFT" else "checks"),
    )
    return run


@router.get("/runs/{run_id}/ach")
def ach_file(
    _site: FromThisSite, session: Staff, conn: Conn, run_id: UUID, again: bool = False
) -> Response:
    """The run's ACH file (NACHA) for the company to upload to its bank: one credit to each
    payee's bank account, their payouts in the run summed. Taken before, it comes again only
    with `again` (the portal asks first)."""
    run = take_file(conn, session, run_id, "EFT", again)
    try:
        key = sealed.key_from()
    except sealed.NoKey as missing:
        raise HTTPException(409, f"{missing}, so it makes no ACH file") from None
    created = conn.execute(
        "SELECT created_at FROM trust_payout_runs WHERE id = %s", (run_id,)
    ).fetchone()
    assert created is not None
    # The bank's details and each payee's account as they were when the run was paid.
    settings = bank_settings_of(conn, session.pmc_id, run.bank_account_id, by=created[0])
    assert settings.ach_ready
    summed: dict[Any, list[Item]] = defaultdict(list)
    for item in items_of(conn, run_id):
        summed[item.owner_id or item.vendor_id].append(item)
    entries = []
    for payee, items in summed.items():
        who: Who = "owner" if items[0].owner_id else "vendor"
        found = bank_of(conn, session.pmc_id, who, payee, by=created[0])
        if found is None:
            raise HTTPException(409, f"no bank account on file for {items[0].name}")
        row_id, routing, savings, sealed_number, holder, _ = found
        try:
            account = sealed.unseal(sealed_number, str(row_id), key)
        except sealed.Unreadable:
            raise HTTPException(
                409, f"{items[0].name}'s account number doesn't open under this server's key"
            ) from None
        entries.append(
            nacha.Entry(
                routing_number=routing,
                account_number=account,
                savings=savings,
                amount=sum((i.amount for i in items), Decimal(0)),
                name=holder,
                reference=items[0].reference if len(items) == 1 else f"{len(items)} PAYMENTS",
            )
        )
    origin = nacha.Origin(
        bank_routing_number=settings.bank_routing_number or "",
        bank_name=settings.bank_name or "",
        origin_id=settings.origin_id or "",
        origin_name=settings.origin_name or "",
        company_id=settings.company_id or "",
        company_name=settings.company_name or "",
    )
    batch = nacha.Batch(
        sec_code="PPD" if run.kind == "owners" else "CCD",
        description="OWNER DRAW" if run.kind == "owners" else "VENDOR PAY",
        effective_on=run.paid_on,
        entries=entries,
    )
    text = nacha.write(
        origin, [batch], created[0], file_id_of(conn, session.pmc_id, run_id, created[0])
    )
    return download(text.encode("ascii"), f"ach-{run.paid_on}-{str(run_id)[:8]}", "ach")


# A file's File ID Modifier (NACHA's file header, position 34): A for the company's first ACH run of
# the day its file is dated, B for the second, and on to Z, then 0 to 9.
FILE_IDS = string.ascii_uppercase + string.digits


def file_id_of(
    conn: psycopg.Connection[Any], pmc_id: UUID, run_id: UUID, created_at: datetime
) -> str:
    """The run's own File ID Modifier: a bank refuses a second file of a day with the same
    one as a duplicate (docs/edge-cases.md P-114, F-137). Its place among the company's ACH
    runs made that day, so the same run's file taken again keeps it."""
    day = created_at.replace(hour=0, minute=0, second=0, microsecond=0)
    row = conn.execute(
        "SELECT count(*) FROM trust_payout_runs WHERE pmc_id = %s AND method = 'EFT'"
        " AND created_at >= %s AND (created_at, id) < (%s, %s)",
        (pmc_id, day, created_at, run_id),
    ).fetchone()
    assert row is not None
    if row[0] >= len(FILE_IDS):
        raise HTTPException(
            409,
            f"this is the company's ACH run number {row[0] + 1} of the day, and a bank tells only"
            f" {len(FILE_IDS)} files of one day apart: ask the bank how to send it",
        )
    return FILE_IDS[row[0]]


ADDRESS = """
SELECT c.address_line_1, c.address_line_2, c.city, c.state, c.postal_code
FROM trust_contacts AS c
WHERE c.pmc_id = %s AND (c.owner_id = %s OR c.vendor_id = %s)
ORDER BY c.created_at DESC, c.id DESC LIMIT 1
"""


CheckNumber = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,15}$")]


@router.get("/runs/{run_id}/checks")
def checks_file(
    _site: FromThisSite,
    session: Staff,
    conn: Conn,
    run_id: UUID,
    number: CheckNumber | None = None,
) -> Response:
    """The run's checks, one a page, to print on the company's pre-printed stock: one to each
    payee, its stubs listing what it pays, each under the number it carries today (a voided
    check's reissue; one voided and not reissued prints no more). With a number, that check
    alone, to print again."""
    run = take_file(conn, session, run_id, "check")
    company = conn.execute(
        "SELECT display_name FROM trust_pmcs WHERE pmc_id = %s", (session.pmc_id,)
    ).fetchone()
    grouped: dict[Any, list[Item]] = defaultdict(list)
    for item in items_of(conn, run_id):
        if item.came_back or (number is not None and item.check_number != number):
            continue
        grouped[(item.check_number, item.owner_id or item.vendor_id)].append(item)
    if not grouped:
        raise HTTPException(404, "no check of that number in this run")
    printed = []
    for (number, payee), items in sorted(grouped.items(), key=lambda g: int(g[0][0] or 0)):
        address = conn.execute(ADDRESS, (session.pmc_id, payee, payee)).fetchone()
        lines = []
        if address and address[0]:
            lines = [address[0], *([address[1]] if address[1] else [])]
            lines.append(f"{address[2]}, {address[3]} {address[4]}")
        printed.append(
            checks.Check(
                number=number or "",
                on=run.paid_on,
                payee=items[0].name,
                amount=sum((i.amount for i in items), Decimal(0)),
                memo=items[0].detail if len(items) == 1 else f"{len(items)} payments",
                address=lines,
                lines=[f"{i.detail}: ${i.amount:,.2f}" for i in items],
            )
        )
    pdf = checks.write(company[0] if company else "", printed)
    return download(pdf, f"checks-{run.paid_on}-{str(run_id)[:8]}", "pdf")


# --- prepared draws ---------------------------------------------------------------------------


class DrawLine(BaseModel):
    account: str
    owner_id: UUID
    owner: str
    property: str
    # What it had available on the day the draws were prepared, and has now.
    amount: str
    available_now: str
    method: PayoutMethod


class DrawRun(BaseModel):
    id: UUID
    month: date
    prepared_on: date
    lines: list[DrawLine]
    total: str


@router.get("/draw-runs/waiting")
def waiting_draws(session: Staff, conn: Conn) -> DrawRun | None:
    """The draws the nightly run prepared on the draw day and nobody has paid yet, if any."""
    return waiting_draws_of(conn, session.pmc_id)


def waiting_draws_of(conn: psycopg.Connection[Any], pmc_id: UUID) -> DrawRun | None:
    row = conn.execute(
        "SELECT r.id, r.month, r.prepared_on FROM trust_draw_runs AS r"
        " WHERE r.pmc_id = %s AND NOT EXISTS ("
        "  SELECT 1 FROM trust_draw_run_approvals AS a WHERE a.run_id = r.id)"
        " ORDER BY r.month DESC LIMIT 1",
        (pmc_id,),
    ).fetchone()
    if row is None:
        return None
    # What each account has available now, as the owners page and a draw count it.
    from pms.api import payables  # payables records the runs this module makes

    found = conn.execute(
        "SELECT l.ledger_account_id, a.owner_id, o.display_name, p.display_name, l.amount, l.method"
        " FROM trust_draw_run_lines AS l"
        " JOIN trust_ledger_accounts AS a ON a.ledger_account_id = l.ledger_account_id"
        " JOIN trust_owners AS o ON o.id = a.owner_id"
        " JOIN trust_properties AS p ON p.id = a.property_id"
        " WHERE l.run_id = %s"
        ' ORDER BY o.display_name COLLATE "C", p.display_name COLLATE "C"',
        (row[0],),
    ).fetchall()
    now = {
        m.account: m.available
        for m in payables.owner_money(conn, pmc_id, owners=sorted({line[1] for line in found}))
    }
    lines = [
        DrawLine(
            account=line[0],
            owner_id=line[1],
            owner=line[2],
            property=line[3],
            amount=money(line[4]),
            available_now=now.get(line[0], "0.00"),
            method=line[5],
        )
        for line in found
    ]
    return DrawRun(
        id=row[0],
        month=row[1],
        prepared_on=row[2],
        lines=lines,
        total=money(sum((Decimal(line.amount) for line in lines), Decimal(0))),
    )


# --- payouts that came back, and checks voided (migration 20261116000400) --------------------


class CameBack(BaseModel):
    # 'bank return': sent by ACH and returned by the bank; 'check void': its check voided and
    # not reissued.
    cause: Literal["bank return", "check void"]
    on: date
    reason: str
    recorded_by: str


class VoidedCheck(BaseModel):
    # The number voided (none: recorded without one) and the one it was reissued as (none: not
    # reissued, the money came back).
    number: str | None
    reissued_as: str | None
    on: date
    reason: str
    recorded_by: str


PayoutKind = Literal["draw", "bill"]


class Sent(BaseModel):
    """A payout: an owner's draw or a bill's payment, how it went, and what became of it."""

    transfer_id: str
    kind: PayoutKind
    paid_on: date
    amount: str
    method: PayoutMethod | None
    # The number its check carries today: its last reissue's, else the one it was paid with.
    check_number: str | None
    payee: str
    owner_id: UUID | None
    vendor_id: UUID | None
    bill_id: UUID | None
    # "Owner draw, Elm Court" or "Bill PLB-1001".
    detail: str
    bank_account: str
    # The payout run whose file it is in, if the PMS wrote one.
    run_id: UUID | None
    came_back: CameBack | None
    voided_checks: list[VoidedCheck]
    # 'paid'; 'returned' by the bank; 'void': its check voided and not reissued.
    status: Literal["paid", "returned", "void"]


SENT = """
WITH payouts AS (
    SELECT d.transfer_id, 'draw' AS kind FROM trust_owner_draws AS d
    WHERE d.pmc_id = %(pmc)s AND %(bill)s::uuid IS NULL
      AND coalesce(%(kind)s::text, 'owners') = 'owners'
    UNION ALL
    SELECT p.transfer_id, 'bill' FROM trust_bill_payments AS p
    WHERE p.pmc_id = %(pmc)s AND p.step = 'paid' AND %(owner)s::uuid IS NULL
      AND coalesce(%(kind)s::text, 'bills') = 'bills'
      AND (%(bill)s::uuid IS NULL OR p.bill_id = %(bill)s::uuid)
)
SELECT t.id, x.kind, (t.event_at AT TIME ZONE 'UTC')::date, t.amount, m.method,
       trust_payout_check_number(t.id), coalesce(o.display_name, v.display_name), o.id, v.id,
       b.id, pr.display_name, b.reference, ba.display_name, i.run_id,
       r.cause, r.returned_on, r.reason, rs.display_name
FROM payouts AS x
JOIN pgledger_transfers AS t ON t.id = x.transfer_id
JOIN trust_ledger_accounts AS c ON c.ledger_account_id = t.to_account_id
JOIN trust_bank_accounts AS ba ON ba.id = c.bank_account_id
LEFT JOIN trust_owner_draws AS d ON d.transfer_id = t.id
LEFT JOIN trust_ledger_accounts AS oa ON oa.ledger_account_id = d.ledger_account_id
LEFT JOIN trust_owners AS o ON o.id = oa.owner_id
LEFT JOIN trust_properties AS pr ON pr.id = oa.property_id
LEFT JOIN trust_bill_payments AS p ON p.transfer_id = t.id AND p.step = 'paid'
LEFT JOIN trust_bills AS b ON b.id = p.bill_id
LEFT JOIN trust_vendors AS v ON v.id = b.vendor_id
LEFT JOIN trust_payout_methods AS m ON m.transfer_id = t.id
LEFT JOIN trust_payout_run_items AS i ON i.transfer_id = t.id
LEFT JOIN trust_payout_returns AS r ON r.transfer_id = t.id
LEFT JOIN trust_staff AS rs ON rs.id = r.recorded_by
WHERE (%(owner)s::uuid IS NULL OR o.id = %(owner)s::uuid)
  AND (%(run)s::uuid IS NULL OR i.run_id = %(run)s::uuid)
  AND (%(transfer)s::text IS NULL OR t.id = %(transfer)s::text)
ORDER BY t.event_at DESC, t.id DESC
LIMIT 50
"""

VOIDS = """
SELECT v.transfer_id, v.check_number, v.reissued_as, v.voided_on, v.reason, s.display_name
FROM trust_check_voids AS v JOIN trust_staff AS s ON s.id = v.recorded_by
WHERE v.transfer_id = ANY(%s)
ORDER BY v.created_at, v.id
"""


def sent_of(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    *,
    kind: Kind | None = None,
    owner: UUID | None = None,
    bill: UUID | None = None,
    run: UUID | None = None,
    transfer: str | None = None,
) -> list[Sent]:
    """The company's latest payouts, newest first, maybe an owner's, a bill's or a run's."""
    rows = conn.execute(
        SENT,
        {
            "pmc": pmc_id,
            "kind": kind,
            "owner": owner,
            "bill": bill,
            "run": run,
            "transfer": transfer,
        },
    ).fetchall()
    voided: dict[str, list[VoidedCheck]] = defaultdict(list)
    for t, number, reissued, on, reason, by in conn.execute(
        VOIDS, ([row[0] for row in rows],)
    ).fetchall():
        voided[t].append(
            VoidedCheck(number=number, reissued_as=reissued, on=on, reason=reason, recorded_by=by)
        )
    found = []
    for (
        t,
        what,
        paid_on,
        amount,
        method,
        number,
        payee,
        owner_id,
        vendor_id,
        bill_id,
        place,
        reference,
        bank,
        run_id,
        cause,
        back_on,
        reason,
        by,
    ) in rows:
        back = (
            None
            if cause is None
            else CameBack(cause=cause, on=back_on, reason=reason, recorded_by=by)
        )
        found.append(
            Sent(
                transfer_id=t,
                kind=what,
                paid_on=paid_on,
                amount=money(amount),
                method=method,
                check_number=number,
                payee=payee,
                owner_id=owner_id,
                vendor_id=vendor_id,
                bill_id=bill_id,
                detail=f"Owner draw, {place}" if what == "draw" else f"Bill {reference}",
                bank_account=bank,
                run_id=run_id,
                came_back=back,
                voided_checks=voided[t],
                status=STATUS[cause],
            )
        )
    return found


STATUS: dict[str | None, Literal["paid", "returned", "void"]] = {
    None: "paid",
    "bank return": "returned",
    "check void": "void",
}


@router.get("/sent")
def sent(
    session: Staff,
    conn: Conn,
    kind: Kind | None = None,
    owner_id: UUID | None = None,
    bill_id: UUID | None = None,
    run_id: UUID | None = None,
) -> list[Sent]:
    """The latest payouts (owners' draws and bills' payments), newest first, maybe of a kind, an
    owner, a bill or a payout run: how each went, its check's number today, and whether its money
    came back."""
    return sent_of(conn, session.pmc_id, kind=kind, owner=owner_id, bill=bill_id, run=run_id)


Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class Returned(BaseModel):
    # Made by the page, so sending it again puts nothing back twice.
    request_id: UUID
    # The day the bank returned it.
    on: date
    # Why, as the bank said: "Account closed".
    reason: Reason


class Voided(BaseModel):
    request_id: UUID
    on: date
    reason: Reason
    # True: the next check number pays it instead, and no money moves. False: void only, and its
    # money comes back into trust.
    reissue: bool


def payout_of(conn: psycopg.Connection[Any], pmc_id: UUID, kind: PayoutKind, transfer: str) -> Sent:
    found = sent_of(conn, pmc_id, kind="owners" if kind == "draw" else "bills", transfer=transfer)
    if not found:
        raise HTTPException(404, "no such draw" if kind == "draw" else "no such bill payment")
    return found[0]


# What the database refuses of a return or a void: a closed period, the roles and the signers.
COME_BACK_REFUSALS = (
    psycopg.errors.CheckViolation,
    psycopg.errors.InvalidParameterValue,
    psycopg.errors.UniqueViolation,
    psycopg.errors.InsufficientPrivilege,
)


def refused(error: psycopg.Error) -> HTTPException:
    status = 403 if isinstance(error, psycopg.errors.InsufficientPrivilege) else 409
    return HTTPException(status, refusal(error))


def put_back(
    conn: psycopg.Connection[Any], session: Any, kind: PayoutKind, transfer: str, why: Returned
) -> Sent:
    payout = payout_of(conn, session.pmc_id, kind, transfer)
    key = f"returned:{why.request_id}"
    if payout.came_back is not None:
        if conn.execute(
            "SELECT 1 FROM trust_payout_returns WHERE transfer_id = %s AND request_key = %s",
            (transfer, key),
        ).fetchone():
            return payout  # a retry: recorded already
        raise HTTPException(409, f"this payout came back already, on {us_day(payout.came_back.on)}")
    if payout.method != "EFT":
        raise HTTPException(
            409, "this payout was not sent by ACH: void its check instead if it was never cashed"
        )
    on_a_day_since(conn, session.pmc_id, payout, why.on)
    try:
        with conn.transaction():  # a savepoint: a refusal leaves the request's transaction usable
            conn.execute(
                "SELECT trust_return_payout(%s, %s, %s, %s, %s)",
                (session.pmc_id, transfer, why.on, why.reason, key),
            )
    except COME_BACK_REFUSALS as error:
        raise refused(error) from None
    return payout_of(conn, session.pmc_id, kind, transfer)


def on_a_day_since(conn: psycopg.Connection[Any], pmc_id: UUID, payout: Sent, on: date) -> None:
    if on > days.today(conn, pmc_id):
        raise HTTPException(422, "it is recorded on the day it happened, not a later one")
    if on < payout.paid_on:
        raise HTTPException(
            422, f"the payout was made on {us_day(payout.paid_on)}: pick that day or a later one"
        )


def void(
    conn: psycopg.Connection[Any], session: Any, kind: PayoutKind, transfer: str, why: Voided
) -> Sent:
    payout = payout_of(conn, session.pmc_id, kind, transfer)
    key = f"void:{why.request_id}"
    if conn.execute(
        "SELECT 1 FROM trust_check_voids WHERE transfer_id = %s AND request_key = %s",
        (transfer, key),
    ).fetchone():
        return payout  # a retry: voided already
    if payout.came_back is not None:
        raise HTTPException(409, f"this payout came back already, on {us_day(payout.came_back.on)}")
    if payout.method != "check":
        raise HTTPException(409, "this payout was sent by ACH: record it returned by the bank")
    on_a_day_since(conn, session.pmc_id, payout, why.on)
    try:
        with conn.transaction():
            conn.execute(
                "SELECT trust_void_check(%s, %s, %s, %s, %s, %s)",
                (session.pmc_id, transfer, why.reissue, why.on, why.reason, key),
            )
    except COME_BACK_REFUSALS as error:
        raise refused(error) from None
    return payout_of(conn, session.pmc_id, kind, transfer)


@router.post("/draws/{transfer_id}/returned", status_code=201)
def draw_returned(session: Staff, conn: Conn, transfer_id: str, why: Returned) -> Sent:
    """Records that the bank returned an owner's draw sent by ACH (an account closed, no such
    account): its money comes back into the owner's balance, dated the day the bank returned it,
    once. The owner's way of being paid reads as returned until staff check their bank account.
    Takes disburse, and the trust bank account's signers once it has a broker."""
    return put_back(conn, session, "draw", transfer_id, why)


@router.post("/bill-payments/{transfer_id}/returned", status_code=201)
def bill_payment_returned(session: Staff, conn: Conn, transfer_id: str, why: Returned) -> Sent:
    """Records that the bank returned a bill's payment sent by ACH: its money comes back into the
    vendor's account the bill was set aside in, and the bill is owed again by that part, once."""
    return put_back(conn, session, "bill", transfer_id, why)


@router.post("/draws/{transfer_id}/void-check", status_code=201)
def draw_check_void(session: Staff, conn: Conn, transfer_id: str, why: Voided) -> Sent:
    """Voids the check an owner's draw was paid by, with every payout on that check: reissued, it
    takes the trust bank account's next check number and no money moves; not reissued, its money
    comes back into the owner's balance. Once per request."""
    return void(conn, session, "draw", transfer_id, why)


@router.post("/bill-payments/{transfer_id}/void-check", status_code=201)
def bill_payment_check_void(session: Staff, conn: Conn, transfer_id: str, why: Voided) -> Sent:
    """Voids the check a bill's payment went by, with every payout on that check: reissued, the
    next check number pays it; not reissued, its money comes back and the bill is owed again."""
    return void(conn, session, "bill", transfer_id, why)


def ach_returned(
    conn: psycopg.Connection[Any], pmc_id: UUID, owners: list[UUID]
) -> dict[UUID, AchReturned]:
    """Each of these owners whose last ACH draw came back after their bank account and way of
    being paid were last recorded."""
    return {
        owner: AchReturned(on=on, reason=reason)
        for owner, on, reason in conn.execute(
            "SELECT DISTINCT ON (a.owner_id) a.owner_id, r.returned_on, r.reason"
            " FROM trust_payout_returns AS r"
            " JOIN trust_owner_draws AS d ON d.transfer_id = r.transfer_id"
            " JOIN trust_ledger_accounts AS a ON a.ledger_account_id = d.ledger_account_id"
            " WHERE r.pmc_id = %s AND r.cause = 'bank return' AND a.owner_id = ANY(%s)"
            "  AND NOT EXISTS (SELECT 1 FROM trust_payee_bank_accounts AS k"
            "   WHERE k.pmc_id = r.pmc_id AND k.owner_id = a.owner_id"
            "   AND k.created_at > r.created_at)"
            "  AND NOT EXISTS (SELECT 1 FROM trust_owner_payout_methods AS m"
            "   WHERE m.pmc_id = r.pmc_id AND m.owner_id = a.owner_id"
            "   AND m.created_at > r.created_at)"
            " ORDER BY a.owner_id, r.created_at DESC",
            (pmc_id, owners),
        ).fetchall()
    }
