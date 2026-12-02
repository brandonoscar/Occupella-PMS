"""Staff's rent work: charge the month's rent (with each lease's recurring charges) and late
fees, add a fee or a credit once or every month, record a tenant's payment or security deposit,
use prepaid rent, and undo a payment that bounced (charging the property's NSF fee).

What a lease owes (its rent and fees, less its credits, less what payments matched, plus what
bounced back) stays out of the trust ledger. Money is recorded as it reached the trust bank
account, and only through the database's write paths: trust_post_transfers (with a key built
from the request's id, so a retry posts nothing twice), trust_apply_payment and
trust_reverse_payment. A payment pays the owner's account for what the lease owes, matched to
its open charges oldest first, but a fee the company keeps (its type's payee, migration
20261106000220), which it pays into the company's fee account in the same trust bank account;
anything more is held for the tenant as prepaid rent.

Nothing here sends money anywhere: the PMS records what the bank already did.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID, uuid5

import psycopg
from fastapi import APIRouter, HTTPException
from psycopg import sql
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, StringConstraints, model_validator

from pms import autopay, autopay_homes, days, exports, notices
from pms.api import outbox
from pms.api.deps import Conn, Staff, refusal
from pms.api.owner_held import OwnerHeld, held_by_owner

router = APIRouter(prefix="/api/rent")

Amount = Annotated[Decimal, Field(gt=0, le=Decimal("1000000"), decimal_places=2)]
Memo = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ZERO = Decimal(0)
CENT = Decimal("0.01")


def cents(value: Decimal) -> str:
    """Money as text, always to the cent ("0.00", never "0")."""
    return exports.text(Decimal(value).quantize(CENT))


def today(conn: psycopg.Connection[Any], pmc_id: UUID) -> date:
    """The company's day (src/pms/days.py)."""
    return days.today(conn, pmc_id)


def at(day: date) -> datetime:
    """A day's postings are dated at its start, UTC, as every report reads them."""
    return datetime.combine(day, time(0), UTC)


# --- reading a lease ------------------------------------------------------------------------


@dataclass(frozen=True)
class LeaseRow:
    id: UUID
    property_id: UUID
    tenants: list[UUID]


def lease_of(conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID) -> LeaseRow:
    row = conn.execute(
        "SELECT u.property_id, array(SELECT lt.tenant_id FROM trust_lease_tenants AS lt"
        "  JOIN trust_tenants AS t ON t.id = lt.tenant_id WHERE lt.lease_id = l.id"
        # Tenants staying on the lease first: the first holds what is paid ahead.
        "  ORDER BY EXISTS (SELECT 1 FROM trust_lease_departures AS d"
        "                   WHERE d.lease_id = lt.lease_id AND d.tenant_id = lt.tenant_id),"
        '  t.display_name COLLATE "C", t.id)'
        " FROM trust_leases AS l JOIN trust_units AS u ON u.id = l.unit_id"
        " WHERE l.pmc_id = %s AND l.id = %s",
        (pmc_id, lease_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "no such lease")
    return LeaseRow(lease_id, row[0], row[1])


def lease_memo(conn: psycopg.Connection[Any], lease_id: UUID) -> str:
    """Whose money and for which home, for a receipt's memo: "Morgan Demo, Birch Flats Unit A"
    (the punch list, ADR 0006: the books side of a reconciliation said "No memo"). A unit whose
    name the property's already ends with is left out, so a house's unit named "House" reads
    "Cedar House", never "Cedar House House", on the owner's statement and the register."""
    row = conn.execute(
        "SELECT (SELECT string_agg(t.display_name, ', '"
        '                           ORDER BY t.display_name COLLATE "C", t.id)'
        "        FROM trust_lease_tenants AS lt JOIN trust_tenants AS t ON t.id = lt.tenant_id"
        "        WHERE lt.lease_id = l.id), p.display_name, u.display_name"
        " FROM trust_leases AS l JOIN trust_units AS u ON u.id = l.unit_id"
        " JOIN trust_properties AS p ON p.id = u.property_id WHERE l.id = %s",
        (lease_id,),
    ).fetchone()
    assert row is not None
    names, prop, unit = row
    if f" {prop.casefold().strip()}".endswith(f" {unit.casefold().strip()}"):
        return f"{names}, {prop}"
    return f"{names}, {prop} {unit}"


# What lease l owes: its rent and fees, less its credits, less what payments matched, plus
# what bounced back, plus what the company gave back as prepaid rent of a lease end's credit of a
# fee it keeps (trust_lease_owed; migration 20261116000220).
OWED = """
coalesce((SELECT sum(CASE WHEN c.kind = 'credit' THEN -c.amount ELSE c.amount END)
          FROM trust_charges AS c WHERE c.lease_id = l.id), 0)
- coalesce((SELECT sum(p.amount) FROM trust_charge_payments AS p
            JOIN trust_charges AS x ON x.id = p.charge_id WHERE x.lease_id = l.id), 0)
+ coalesce((SELECT sum(r.amount) FROM trust_payment_reversals AS r
            JOIN trust_charges AS x ON x.id = r.charge_id WHERE x.lease_id = l.id), 0)
+ coalesce((SELECT sum(g.amount) FROM trust_company_fee_givebacks AS g
            WHERE g.lease_id = l.id), 0)
"""


def owed(conn: psycopg.Connection[Any], lease_id: UUID) -> Decimal:
    row = conn.execute(f"SELECT {OWED} FROM trust_leases AS l WHERE l.id = %s", (lease_id,))  # noqa: S608
    found = row.fetchone()
    assert found is not None
    return Decimal(found[0])


# Rent and fees not fully paid, by due date (on one day rent, then monthly charges, then the
# rest), with what is still open of each: less what payments matched and plus what bounced,
# less the lease's credits, which come off its rent first (trust_open_charges, migration 0093).
OPEN_CHARGES = """
SELECT c.lease_id, c.id, c.due_on, c.kind, c.memo, c.amount, o.open
FROM trust_open_charges(%s, %s, 'infinity') AS o
JOIN trust_charges AS c ON c.id = o.charge_id
WHERE o.open > 0
ORDER BY c.due_on, trust_pay_rank(c), c.created_at, c.id
"""


def charges_open(
    conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID | None = None
) -> list[tuple[Any, ...]]:
    """The open charges of the PMC's leases, or of one of its leases."""
    return conn.execute(OPEN_CHARGES, (pmc_id, lease_id)).fetchall()


# The order money pays a lease's open charges (migration 0093): its rent and monthly charges
# first, oldest first, then the rest, oldest first (trust_pay_rank), each with what is open of it
# and whether it is one of the rest.
PAY_ORDER = """
SELECT o.charge_id, o.open, trust_pay_rank(c) = 2
FROM trust_open_charges(%s, %s, 'infinity') AS o
JOIN trust_charges AS c ON c.id = o.charge_id
WHERE o.open > 0
ORDER BY trust_pay_rank(c) = 2, c.due_on, trust_pay_rank(c), c.created_at, c.id
"""


def open_charges(
    conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID
) -> list[tuple[UUID, Decimal]]:
    """A lease's open charges in the order money pays them: rent first."""
    rows = conn.execute(PAY_ORDER, (pmc_id, lease_id)).fetchall()
    return [(charge, Decimal(left)) for charge, left, _ in rows]


def open_rent_and_fees(
    conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID
) -> tuple[Decimal, Decimal]:
    """What is open of a lease's rent (with its monthly charges), and of its other charges."""
    rows = conn.execute(PAY_ORDER, (pmc_id, lease_id)).fetchall()
    return (
        sum((Decimal(left) for _, left, fee in rows if not fee), ZERO),
        sum((Decimal(left) for _, left, fee in rows if fee), ZERO),
    )


def allocate(charges: list[tuple[UUID, Decimal]], amount: Decimal) -> list[tuple[UUID, Decimal]]:
    """`amount` spread over open charges in the order given, each up to what is open of it."""
    matches = []
    for charge, left in charges:
        if amount <= 0:
            break
        part = min(left, amount)
        matches.append((charge, part))
        amount -= part
    return matches


def plan(
    order: list[tuple[UUID, Decimal]],
    amount: Decimal,
    wanted: dict[UUID, Decimal] | None = None,
) -> list[tuple[UUID, Decimal]]:
    """What `amount` pays of a lease's open charges (`order`, in the order money pays them), in
    the order it pays them: first the charges staff chose (`wanted`, each with what is still to
    pay of it), then the rest in order, each up to what is open of it. A charge may come twice:
    what was chosen of it, then the rest of it."""
    if not wanted:
        return allocate(order, amount)
    opens = dict(order)
    first = allocate([(c, min(w, opens.get(c, ZERO))) for c, w in wanted.items() if w > 0], amount)
    for charge, part in first:
        opens[charge] -= part
    rest = allocate(
        [(c, opens[c]) for c, _ in order if opens[c] > 0],
        amount - sum((part for _, part in first), ZERO),
    )
    return first + rest


def take(pieces: list[list[Any]], amount: Decimal) -> list[tuple[UUID, Decimal]]:
    """The next `amount` of a plan's pieces (each [charge, what is left of it], used up as they
    are taken), a charge taken twice at once added up: what one transfer pays."""
    taken: dict[UUID, Decimal] = {}
    while amount > 0 and pieces:
        charge, left = pieces[0]
        part = min(left, amount)
        taken[charge] = taken.get(charge, ZERO) + part
        amount -= part
        if part == left:
            pieces.pop(0)
        else:
            pieces[0][1] = left - part
    return list(taken.items())


# Of a lease's charges, those whose money the company keeps (a fee of a type it keeps, as the
# type's payee was when it was charged; migration 20261106000220).
KEPT_BY_COMPANY = """
SELECT c.id FROM trust_charges AS c
WHERE c.id = ANY(%s) AND trust_charge_payee(c) = 'company'
"""


def kept_by_company(conn: psycopg.Connection[Any], charges: list[UUID]) -> set[UUID]:
    if not charges:
        return set()
    return {row[0] for row in conn.execute(KEPT_BY_COMPANY, (charges,)).fetchall()}


@dataclass
class Split:
    """A lease's part of a payment as its plan pays it: the pieces paying charges its owners
    keep, and those paying fees the company keeps, with what each comes to."""

    owners: list[list[Any]]
    company: list[list[Any]]

    @property
    def to_owners(self) -> Decimal:
        return sum((Decimal(left) for _, left in self.owners), ZERO)

    @property
    def to_company(self) -> Decimal:
        return sum((Decimal(left) for _, left in self.company), ZERO)


def split(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    lease_id: UUID,
    amount: Decimal,
    wanted: dict[UUID, Decimal] | None = None,
) -> Split:
    """`amount` over the lease's open charges as it pays them (rent first, or the charges staff
    chose first), parted into what its owners keep and what the company keeps."""
    pieces = plan(open_charges(conn, pmc_id, lease_id), amount, wanted)
    company = kept_by_company(conn, [c for c, _ in pieces])
    return Split(
        [[c, part] for c, part in pieces if c not in company],
        [[c, part] for c, part in pieces if c in company],
    )


# --- ledger accounts --------------------------------------------------------------------------


def owner_account(
    conn: psycopg.Connection[Any], pmc_id: UUID, property_id: UUID, chosen: str | None
) -> tuple[str, UUID]:
    """The owner's account a property's rent goes to, and its trust bank account: the only one,
    or the one staff chose when the property has more than one owner account."""
    rows = conn.execute(
        "SELECT ledger_account_id, bank_account_id FROM trust_ledger_accounts"
        " WHERE pmc_id = %s AND kind = 'owner_property' AND property_id = %s"
        " ORDER BY ledger_account_id",
        (pmc_id, property_id),
    ).fetchall()
    if chosen is not None:
        rows = [row for row in rows if row[0] == chosen]
        if not rows:
            raise HTTPException(404, "no such owner account for this lease's property")
    if not rows:
        raise HTTPException(409, "the lease's property has no owner account to pay rent into")
    if len(rows) > 1:
        raise HTTPException(422, "the property has more than one owner account; choose one")
    return rows[0][0], rows[0][1]


@dataclass(frozen=True)
class Owners:
    """Where a property's part of a payment goes on a day: its owners by their shares in force
    (migration 0094), or its one owner's account, or the one staff named."""

    property_id: UUID
    day: date
    bank: UUID
    single: str | None  # the account, when the property has no shares in force
    accounts: frozenset[str]

    def parts(self, conn: psycopg.Connection[Any], amount: Decimal) -> list[tuple[str, Decimal]]:
        """`amount` as each owner's part, to the cent; a part of nothing is left out."""
        if self.single is not None:
            return [(self.single, amount)] if amount > 0 else []
        return [
            (str(account), Decimal(part))
            for account, part in conn.execute(
                "SELECT ledger_account_id, amount FROM trust_split_by_ownership(%s, %s, %s)",
                (self.property_id, self.day, amount),
            ).fetchall()
        ]


OWNERSHIP = """
SELECT o.ledger_account_id, o.percent, a.bank_account_id
FROM trust_ownership_on(%s, %s) AS o
JOIN trust_ledger_accounts AS a ON a.ledger_account_id = o.ledger_account_id
"""


def owners_of(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    property_id: UUID,
    day: date,
    chosen: str | None,
) -> Owners:
    """A property's owners on a day: by their shares when it has shares in force then (staff
    name no account), else its one owner's account or the one staff chose."""
    shares = conn.execute(OWNERSHIP, (property_id, day)).fetchall()
    if not shares:
        account, bank = owner_account(conn, pmc_id, property_id, chosen)
        return Owners(property_id, day, bank, account, frozenset({account}))
    if chosen is not None:
        raise HTTPException(
            422, "the property's owners own it in shares: its payments split between them"
        )
    return Owners(property_id, day, shares[0][2], None, frozenset(str(a) for a, _, _ in shares))


def pair(
    sources: list[tuple[str, Decimal]], sinks: list[tuple[str, Decimal]]
) -> list[tuple[str, str, Decimal]]:
    """Transfers that move what the sources give into what the sinks take, in order: each
    source until it is spent, each sink until it is full."""
    moves: list[tuple[str, str, Decimal]] = []
    left = [amount for _, amount in sources]
    i = 0
    for sink, wanted in sinks:
        while wanted > 0 and i < len(sources):
            part = min(wanted, left[i])
            if part > 0:
                moves.append((sources[i][0], sink, part))
                left[i] -= part
                wanted -= part
            if left[i] <= 0:
                i += 1
    return moves


# The leases a lease's tenants moved from (migration 0091) or renewed (migration 20261115000230,
# docs/edge-cases.md M-073), oldest first: what each still owes is paid first, into the owner's
# account its move names, in that account's trust bank account; a lease renewed at the lease's
# property (no account named) into its owners', as the lease's own rent is.
MOVED_FROM = """
SELECT m.lease_id, m.owner_account, a.bank_account_id
FROM trust_lease_carried_from(%s) WITH ORDINALITY AS m (lease_id, owner_account, n)
LEFT JOIN trust_ledger_accounts AS a ON a.ledger_account_id = m.owner_account
ORDER BY m.n
"""


def moved_from(
    conn: psycopg.Connection[Any], lease_id: UUID
) -> list[tuple[UUID, str | None, UUID | None]]:
    return [(row[0], row[1], row[2]) for row in conn.execute(MOVED_FROM, (lease_id,)).fetchall()]


def company_income(conn: psycopg.Connection[Any], pmc_id: UUID, bank_id: UUID) -> str:
    """The company's fee account in a trust bank account, opened if it has none yet."""
    row = conn.execute(
        "SELECT ledger_account_id FROM trust_ledger_accounts"
        " WHERE pmc_id = %s AND bank_account_id = %s AND kind = 'pmc_income'",
        (pmc_id, bank_id),
    ).fetchone()
    if row is not None:
        return str(row[0])
    opened = conn.execute(
        "SELECT trust_open_ledger_account(%s, %s, 'pmc_income')", (pmc_id, bank_id)
    ).fetchone()
    assert opened is not None
    return str(opened[0])


def cash_of(conn: psycopg.Connection[Any], bank_id: UUID) -> str:
    row = conn.execute(
        "SELECT ledger_account_id FROM trust_ledger_accounts"
        " WHERE bank_account_id = %s AND kind = 'bank_cash'",
        (bank_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(409, "the trust bank account has no cash account; set it up again")
    return str(row[0])


def tenant_account(
    conn: psycopg.Connection[Any], pmc_id: UUID, bank_id: UUID, kind: str, tenant_id: UUID
) -> str:
    """The tenant's prepaid rent or deposit account in a trust bank account, opened if new."""
    row = conn.execute(
        "SELECT ledger_account_id FROM trust_ledger_accounts"
        " WHERE bank_account_id = %s AND kind = %s AND tenant_id = %s",
        (bank_id, kind, tenant_id),
    ).fetchone()
    if row is not None:
        return str(row[0])
    opened = conn.execute(
        "SELECT trust_open_ledger_account(%s, %s, %s, NULL, NULL, %s)",
        (pmc_id, bank_id, kind, tenant_id),
    ).fetchone()
    assert opened is not None
    return str(opened[0])


def balances(conn: psycopg.Connection[Any], accounts: list[str]) -> dict[str, Decimal]:
    return {
        account: Decimal(balance)
        for account, balance in conn.execute(
            "SELECT id, balance FROM pgledger_accounts WHERE id = ANY(%s)", (accounts,)
        ).fetchall()
    }


# --- posting ----------------------------------------------------------------------------------


class Conflict(Exception):
    """The request id was used for a different posting."""


def post(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    key: str,
    transfers: list[tuple[str, str, Decimal]],
    day: date,
    metadata: dict[str, Any],
) -> list[str] | None:
    """Posts the transfers under `key`; their ids, or None when the key was used before for
    something else (a retry after the books moved on, or another request)."""
    rows = sql.SQL(", ").join(sql.SQL("(%s, %s, %s::numeric)::transfer_request") for _ in transfers)
    query = sql.SQL(
        "SELECT id FROM trust_post_transfers(%s, %s, ARRAY[{}]::transfer_request[], %s, %s)"
    ).format(rows)
    params = [pmc_id, key, *(value for transfer in transfers for value in transfer)]
    try:
        with conn.transaction():  # a savepoint: a refused key leaves the request usable
            return [
                str(row[0])
                for row in conn.execute(query, [*params, at(day), Jsonb(metadata)]).fetchall()
            ]
    except psycopg.errors.UniqueViolation:
        return None


DESCRIBED = ("reference", "method", "memo")
# How a tenant's payment came: recorded as said, nothing sent (ADR 0006).
Method = Literal["check", "cashier's check", "money order", "EFT", "cash"]
# ... or paid online through the payments partner (pms.api.online_payments), never said by staff.
PaidBy = Method | Literal["online"]


def earlier(
    conn: psycopg.Connection[Any], pmc_id: UUID, key: str, metadata: dict[str, Any]
) -> list[str]:
    """The transfers an earlier request with this key posted, if it asked for the same thing
    (a retry); Conflict if it asked for something else."""
    rows = conn.execute(
        "SELECT t.id, t.metadata FROM pgledger_transfers AS t"
        " JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id"
        " WHERE a.pmc_id = %s AND t.metadata ->> 'key' = %s ORDER BY t.created_at, t.id",
        (pmc_id, key),
    ).fetchall()
    # What describes a payment (its check number, how it came) doesn't change what it asked for.
    asked = {k: v for k, v in metadata.items() if k not in DESCRIBED}
    if not rows or any(
        {k: v for k, v in m.items() if k not in DESCRIBED} != asked for _, m in rows
    ):
        raise Conflict
    return [str(row[0]) for row in rows]


def lock_lease(conn: psycopg.Connection[Any], lease_id: UUID) -> None:
    """Rent work on one lease waits for the rest (so what it owes is read once at a time)."""
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('rent of lease ' || %s, 0))",
        (str(lease_id),),
    )


def match(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    transfer: str,
    paying: list[tuple[UUID, Decimal]],
) -> list[tuple[UUID, Decimal]]:
    """Matches a transfer to the charges it pays (each with how much, as its plan took them). A
    transfer matched before (posted again by a retry that asked for the very same thing) is left
    as it was."""
    if conn.execute(
        "SELECT 1 FROM trust_charge_payments WHERE transfer_id = %s LIMIT 1", (transfer,)
    ).fetchone():
        return []
    for charge, part in paying:
        conn.execute("SELECT trust_apply_payment(%s, %s, %s, %s)", (pmc_id, charge, transfer, part))
    return paying


@dataclass(frozen=True)
class Recorded:
    transfers: list[str]
    # What paid the lease's charges: into its owners' accounts, and of it into the company's fee
    # account for fees the company keeps (to_company).
    to_owner: Decimal
    to_prepaid: Decimal
    to_company: Decimal = ZERO


# A tenant's payment like this one recorded to the lease already under another key: the same
# amount received the same day, by the same way and with the same check or reference where both
# say one (docs/edge-cases.md H-008, U-138; a payment file's line asks the same of amount and
# day, src/pms/api/payment_files.py).
ALIKE = """
SELECT 1 FROM pgledger_transfers AS t
JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id
WHERE a.pmc_id = %(pmc)s AND t.event_at = %(at)s
  AND t.metadata ->> 'kind' = 'tenant payment' AND t.metadata ->> 'lease_id' = %(lease)s
  AND t.metadata ->> 'amount' = %(amount)s AND t.metadata ->> 'key' <> %(key)s
  AND (t.metadata ->> 'method' IS NULL OR %(method)s::text IS NULL
       OR t.metadata ->> 'method' = %(method)s)
  AND (t.metadata ->> 'reference' IS NULL OR %(reference)s::text IS NULL
       OR lower(btrim(t.metadata ->> 'reference')) = lower(btrim(%(reference)s)))
LIMIT 1
"""


# A tenant's payment online to a lease that the books don't hold yet and that didn't fail, expire
# or come back, started in the last LOOKED_FOR_DAYS: its report, or the nightly look-up
# (src/pms/look_ups.py), brings it in under its own key, so a copy staff recorded by hand would
# count it twice (docs/edge-cases.md C-090). The day it was started, by the company's day.
ONLINE_WAITING = """
SELECT p.lease_id, p.amount, trust_pmc_day(p.pmc_id, p.created_at)
FROM trust_online_payments AS p
WHERE p.pmc_id = %(pmc)s AND (%(lease)s::uuid IS NULL OR p.lease_id = %(lease)s::uuid)
  AND p.created_at >= now() - make_interval(days => %(days)s)
  AND NOT EXISTS (SELECT 1 FROM trust_online_payment_events AS e
                  WHERE e.payment_id = p.id AND e.kind IN ('failed', 'expired', 'returned'))
  AND NOT EXISTS (SELECT 1 FROM pgledger_transfers AS t
                  WHERE t.metadata ->> 'key' = 'payment/' || p.id::text)
ORDER BY p.created_at DESC, p.id
"""
LOOKED_FOR_DAYS = 60  # look_ups.LOOK_FOR_DAYS: older ones are on Banking's list for staff


def online_waiting(
    conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID | None
) -> dict[UUID, list[OnlineWaiting]]:
    """Each lease's payments online not in the books yet (ONLINE_WAITING), newest first."""
    found: dict[UUID, list[OnlineWaiting]] = {}
    params = {"pmc": pmc_id, "lease": lease_id, "days": LOOKED_FOR_DAYS}
    for lease, amount, started_on in conn.execute(ONLINE_WAITING, params).fetchall():
        found.setdefault(lease, []).append(
            OnlineWaiting(amount=cents(amount), started_on=started_on)
        )
    return found


def refuse_alike(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    lease_id: UUID,
    key: str,
    amount: Decimal,
    received_on: date,
    method: str | None,
    reference: str | None,
) -> None:
    """Refuses a payment like one recorded to the lease (ALIKE) under another request id,
    unless this request id was recorded already (a retry, which returns it). Staff closing the
    panel after its answer was lost, or entering one check from two tabs, make a new request id
    each time; read under the lease's lock, so two at once see each other."""
    if conn.execute(
        "SELECT 1 FROM pgledger_transfers WHERE metadata ->> 'key' = %s LIMIT 1", (key,)
    ).fetchone():
        return
    params = {
        "pmc": pmc_id,
        "at": at(received_on),
        "lease": str(lease_id),
        "amount": cents(amount),
        "key": key,
        "method": method,
        "reference": reference,
    }
    if conn.execute(ALIKE, params).fetchone():
        raise HTTPException(
            409,
            f"a payment of ${amount:,.2f} received {received_on:%m/%d/%Y} is recorded on this"
            " lease already: refresh the page to see it, and record this one only if it is"
            " another payment, saying so",
        )
    coming = online_waiting(conn, pmc_id, lease_id).get(lease_id, [])
    online = next((w for w in coming if w.amount == cents(amount)), None)
    if online is not None:
        raise HTTPException(
            409,
            f"a payment of ${amount:,.2f} online, started {online.started_on:%m/%d/%Y}, isn't in"
            " the books yet: it goes in once the payments partner reports it (Banking, Online"
            " payments waiting). Record this one only if it is another payment, saying so",
        )


def record_payment(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    lease_id: UUID,
    request_id: UUID,
    amount: Decimal,
    received_on: date,
    reference: str | None = None,
    account: str | None = None,
    method: PaidBy | None = None,
    past_hold_by: str | None = None,
    chosen: list[tuple[UUID, Decimal]] | None = None,
    alike_refused: bool = False,
    source: tuple[str, UUID] | None = None,
    extra: dict[str, Any] | None = None,
) -> Recorded:
    """A tenant's payment into the operating trust bank account: the owner's account takes
    what the lease owes, matched to its rent first, then its other charges, each oldest first
    (migration 0093), but what pays a fee the company keeps (migration 20261106000220), which
    goes into the company's fee account in the same trust bank account; the rest is the first
    tenant's prepaid rent. A lease its tenants moved into
    (migration 0091) pays the rent each lease they moved from still owes first, oldest lease
    first, then this lease's rent, then the other charges in the same order, each part into the
    owner's account its lease or move names (or the company's fee account in its trust bank
    account). The same
    request id again returns the payment as it was recorded. A lease on a payment hold refuses
    it, unless staff accept it past the hold (`past_hold_by` names them): then every hold in
    force that day allows it, in the same transaction. Staff may choose the open charges it pays
    (`chosen`: each charge with how much, in that order); what is left of it pays the rest in the
    usual order. With `alike_refused`, a payment like one recorded to the lease is refused
    (refuse_alike). Unapplied cash applied to the lease (migration 20261106000240) pays from its
    own account (`source`: the account and its trust bank account) instead of the cash, every
    part in that trust bank account, with what names it in the metadata (`extra`). The lease's
    tenants, owners and shares are read under the lease's lock, once a departure or another
    payment waited for has committed (docs/edge-cases.md C-014, C-015)."""
    lock_lease(conn, lease_id)
    lease = lease_of(conn, pmc_id, lease_id)
    owners = owners_of(conn, pmc_id, lease.property_id, received_on, account)
    bank = owners.bank
    key = f"payment/{request_id}"
    if alike_refused:
        refuse_alike(conn, pmc_id, lease_id, key, amount, received_on, method, reference)
    earlier_leases = moved_from(conn, lease_id)
    for prior, _, _ in earlier_leases:
        lock_lease(conn, prior)
    # Each lease's part, oldest first. Every lease's rent comes before any lease's other charges.
    chain = [*(each for each, _, _ in earlier_leases), lease_id]
    still = {each: open_rent_and_fees(conn, pmc_id, each) for each in chain}
    # Staff choose no charges while a lease before this one is to be paid first: one moved from,
    # or one renewed that still owes.
    before = any(o is not None or sum(still[each]) > 0 for each, o, _ in earlier_leases)
    wanted = chosen_charges(conn, pmc_id, lease_id, amount, chosen, before)
    metadata: dict[str, Any] = {
        "key": key,
        "kind": "tenant payment",
        "lease_id": str(lease_id),
        "amount": cents(amount),
        "received_on": received_on.isoformat(),
        "reference": reference,
        "method": method,
        "memo": f"Rent – {lease_memo(conn, lease_id)}",
    }
    if chosen:
        metadata["charges"] = [[str(charge), cents(part)] for charge, part in chosen]
    if extra:
        metadata |= extra
    shares: dict[UUID, Decimal] = {}
    left = amount
    for kind in (0, 1):  # rent, then the rest
        for each in chain:
            share = min(left, still[each][kind])
            if share > 0:
                shares[each] = shares.get(each, ZERO) + share
                left -= share
    # Each part as (an account, that account's bank, amount, the pieces of charges it pays): a
    # lease moved from pays the owner's account its move names, this lease its owners by their
    # shares; a fee the company keeps, its fee account in the same bank.
    splits = {
        each: split(conn, pmc_id, each, shares[each], wanted if each == lease_id else None)
        for each in chain
        if each in shares
    }
    parts: list[tuple[UUID, str, UUID, Decimal, list[list[Any]]]] = []
    for each, o, b in earlier_leases:
        if each not in splits or splits[each].to_owners <= 0:
            continue
        if o is not None and b is not None:
            parts.append((each, o, b, splits[each].to_owners, splits[each].owners))
        else:  # renewed at this property: its owners', as this lease's own rent
            parts += [
                (each, own, bank, p, splits[each].owners)
                for own, p in owners.parts(conn, splits[each].to_owners)
                if p > 0
            ]
    here = splits.get(lease_id, Split([], []))
    parts += [
        (lease_id, o, bank, p, here.owners) for o, p in owners.parts(conn, here.to_owners) if p > 0
    ]
    banks = {each: b or bank for each, _, b in earlier_leases} | {lease_id: bank}
    parts += [
        (each, company_income(conn, pmc_id, banks[each]), banks[each], s.to_company, s.company)
        for each, s in splits.items()
        if s.to_company > 0
    ]
    to_owner = amount - left
    to_prepaid = left
    to_company = sum((s.to_company for s in splits.values()), ZERO)
    if source is not None and any(b != source[1] for _, _, b, _, _ in parts):
        raise HTTPException(
            409,
            "this lease's owners keep their money in another trust bank account than the one"
            " this unapplied cash is in",
        )

    def paid_from(b: UUID) -> str:
        return source[0] if source is not None else cash_of(conn, b)

    transfers = [(paid_from(b), o, part) for _, o, b, part, _ in parts]
    if to_prepaid > 0:
        if source is not None and source[1] != bank:
            raise HTTPException(
                409,
                "this lease's tenants hold prepaid rent in another trust bank account than the"
                " one this unapplied cash is in",
            )
        prepaid = tenant_account(conn, pmc_id, bank, "prepaid_rent", lease.tenants[0])
        transfers.append((paid_from(bank), prepaid, to_prepaid))
    posted = post(conn, pmc_id, key, transfers, received_on, metadata)
    if posted is None:
        return replay(conn, pmc_id, key, metadata)
    # The owners' parts come first, then the company's; prepaid rent, if any, last.
    for (each, _, _, part, pieces), transfer in zip(parts, posted[: len(parts)], strict=True):
        if past_hold_by is not None:
            allow_past_holds(conn, pmc_id, each, transfer, received_on, past_hold_by)
        match(conn, pmc_id, transfer, take(pieces, part))
    return Recorded(posted, to_owner, to_prepaid, to_company)


def chosen_charges(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    lease_id: UUID,
    amount: Decimal,
    chosen: list[tuple[UUID, Decimal]] | None,
    moved: bool,
) -> dict[UUID, Decimal] | None:
    """The charges staff chose for a payment to pay first, each with how much: each an open
    charge of the lease, once, never past what is open of it, together never past the payment."""
    if not chosen:
        return None
    if moved:
        raise HTTPException(
            422,
            "this lease's tenants moved from another lease: a payment pays what each lease owes,"
            " oldest lease first",
        )
    opens = dict(open_charges(conn, pmc_id, lease_id))
    wanted: dict[UUID, Decimal] = {}
    for charge, part in chosen:
        if charge in wanted:
            raise HTTPException(422, "choose each charge once")
        if charge not in opens:
            raise HTTPException(422, "a charge chosen isn't open on this lease")
        if part > opens[charge]:
            raise HTTPException(
                422,
                f"only {cents(opens[charge])} is open of a charge chosen; {cents(part)} is more",
            )
        wanted[charge] = part
    if sum(wanted.values(), ZERO) > amount:
        raise HTTPException(422, "the charges chosen come to more than the payment")
    return wanted


# The payment holds of a lease in force on a day: from a hold's first day until its release ends
# it, as trust_apply_payment reads them.
IN_FORCE = """
SELECT h.id FROM trust_payment_holds AS h
LEFT JOIN trust_payment_hold_releases AS r ON r.hold_id = h.id
WHERE h.pmc_id = %(pmc)s AND h.lease_id = %(lease)s AND h.starts_on <= %(day)s
  AND (r.ends_on IS NULL OR %(day)s < r.ends_on)
"""


def allow_past_holds(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    lease_id: UUID,
    transfer_id: str,
    day: date,
    by: str,
) -> None:
    """Lets one payment past every hold of the lease in force on its day, naming who did."""
    for (hold,) in conn.execute(IN_FORCE, {"pmc": pmc_id, "lease": lease_id, "day": day}):
        conn.execute(
            "INSERT INTO trust_payment_hold_allowances (hold_id, transfer_id, pmc_id, allowed_by)"
            " VALUES (%s, %s, %s, %s)",
            (hold, transfer_id, pmc_id, by),
        )


def replay(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    key: str,
    metadata: dict[str, Any],
) -> Recorded:
    try:
        posted = earlier(conn, pmc_id, key, metadata)
    except Conflict:
        raise HTTPException(409, "this request id was used for a different payment") from None
    rows = conn.execute(
        "SELECT a.kind, t.amount FROM pgledger_transfers AS t"
        " JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id"
        " WHERE t.id = ANY(%s)",
        (posted,),
    ).fetchall()
    total = sum((Decimal(a) for _, a in rows), ZERO)
    to_prepaid = sum((Decimal(a) for kind, a in rows if kind == "prepaid_rent"), ZERO)
    to_company = sum((Decimal(a) for kind, a in rows if kind == "pmc_income"), ZERO)
    return Recorded(posted, total - to_prepaid, to_prepaid, to_company)


def use_prepaid(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    lease_id: UUID,
    request_id: UUID,
    on: date,
    account: str | None = None,
) -> Recorded:
    """The lease's tenants' prepaid rent paid to the owner's account for what the lease owes,
    matched to its rent first, then its other charges, each oldest first; what pays a fee the
    company keeps goes to the company's fee account in the same trust bank account. Its tenants
    and owners are read under the lease's lock, as a payment's are."""
    lock_lease(conn, lease_id)
    lease = lease_of(conn, pmc_id, lease_id)
    owners = owners_of(conn, pmc_id, lease.property_id, on, account)
    bank = owners.bank
    key = f"prepaid/{request_id}"
    metadata = {
        "key": key,
        "kind": "prepaid rent used",
        "lease_id": str(lease_id),
        "on": on.isoformat(),
        "reference": None,
    }
    prepaid = {
        tenant: tenant_account(conn, pmc_id, bank, "prepaid_rent", tenant)
        for tenant in lease.tenants
    }
    held = balances(conn, list(prepaid.values()))
    sources = [(account_id, held.get(account_id, ZERO)) for account_id in prepaid.values()]
    using = min(sum((given for _, given in sources), ZERO), max(owed(conn, lease_id), ZERO))
    # Into the owner's account, or the owners' by their shares; a fee the company keeps into its
    # fee account.
    parted = split(conn, pmc_id, lease_id, using)
    to_company = parted.to_company
    company = company_income(conn, pmc_id, bank) if to_company > 0 else None
    sinks = [(o, p) for o, p in owners.parts(conn, using - to_company) if p > 0]
    if company is not None:
        sinks.append((company, to_company))
    transfers = pair(sources, sinks)
    if not transfers:
        try:  # a retry finds nothing left to use: what it used the first time
            earlier(conn, pmc_id, key, metadata)
        except Conflict:
            raise HTTPException(
                409, "there is no prepaid rent to use, or nothing is owed"
            ) from None
        return replay(conn, pmc_id, key, metadata)
    posted = post(conn, pmc_id, key, transfers, on, metadata)
    if posted is None:
        return replay(conn, pmc_id, key, metadata)
    for transfer, (_, sink, part) in zip(posted, transfers, strict=True):
        pieces = parted.company if sink == company else parted.owners
        match(conn, pmc_id, transfer, take(pieces, part))
    return Recorded(posted, sum((t[2] for t in transfers), ZERO), ZERO, to_company)


@dataclass(frozen=True)
class Returned:
    transfers: list[str]
    nsf_fee: Decimal | None  # the NSF fee charged for it, if the property's terms charge one
    # What the company covered of the owners' accounts' shortfall from its own money (migration
    # 20261115000100): 0 when no account was short.
    covered: Decimal = ZERO


# --- the company covers an owner's shortfall (migration 20261115000100, docs/edge-cases.md M-060)
#
# A payment that comes back after the owner's money went out (a draw, a fee) would take the
# owner's property account below zero, which the ledger refuses. The company deposits its own
# money into trust for exactly what the account is short, as the bounce posts, and the owner owes
# it back (trust_company_advance_owed; trust_repay_company_advance pays it back).

CAN_COVER = "The company can cover it from its own money, and the owner owes it back"


def short_words(short: Decimal) -> str:
    """A bounce an owner's account can't take, refused in words: how much it is short, and that
    the company may cover it (`cover_shortfall`)."""
    return f"not enough money: the owner's account would be ${short:,.2f} short. {CAN_COVER}"


def shortfall(conn: psycopg.Connection[Any], pmc_id: UUID, transfer_id: str) -> Decimal:
    """What the owners' accounts a payment paid into would be short together if it bounced now
    (trust_return_shortfall): 0 when they hold what it brought them."""
    found = conn.execute(
        "SELECT coalesce(sum(short), 0) FROM trust_return_shortfall(%s, %s)",
        (pmc_id, transfer_id),
    ).fetchone()
    return ZERO if found is None else Decimal(found[0])


def cover_key(request_id: UUID) -> str:
    return f"return cover/{request_id}"


def covered_by(conn: psycopg.Connection[Any], pmc_id: UUID, request_id: UUID) -> str | None:
    """The key of the payment a cover's request id covered, if it covered one."""
    found = conn.execute(
        "SELECT payment_key FROM trust_company_advances WHERE pmc_id = %s AND request_key = %s"
        " LIMIT 1",
        (pmc_id, cover_key(request_id)),
    ).fetchone()
    return None if found is None else str(found[0])


def cover_return(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    transfer_id: str,
    on: date,
    request_id: UUID | None,
) -> Decimal:
    """Before a payment's bounce posts: when it would leave an owner's account short, the
    company's cover of exactly that (trust_cover_returned_payment, which checks at commit that the
    bounce posted after it), or a 409 saying how much is short when staff didn't ask for one
    (`request_id`, the page's). What the company covered; 0 when nothing was short."""
    short = shortfall(conn, pmc_id, transfer_id)
    if short <= 0:
        return ZERO
    if request_id is None:
        raise HTTPException(409, short_words(short))
    found = conn.execute(
        "SELECT trust_cover_returned_payment(%s, %s, %s, %s)",
        (pmc_id, transfer_id, cover_key(request_id), at(on)),
    ).fetchone()
    return ZERO if found is None else Decimal(found[0])


def covered_amount(conn: psycopg.Connection[Any], pmc_id: UUID, request_id: UUID) -> Decimal:
    found = conn.execute(
        "SELECT coalesce(sum(amount), 0) FROM trust_company_advances"
        " WHERE pmc_id = %s AND request_key = %s",
        (pmc_id, cover_key(request_id)),
    ).fetchone()
    return ZERO if found is None else Decimal(found[0])


def bounce(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    transfer_id: str,
    on: date,
    cover: UUID | None = None,
) -> Returned:
    """A payment the bank returned: its transfers move back to cash, their matches to charges
    are reversed (trust_reverse_payment), and the lease is charged the property's NSF fee
    (trust_charge_nsf_fee). Once per payment. One that would take an owner's account below zero
    is refused in words saying how much (409), unless staff have the company cover it (`cover`,
    the page's request id): then the company's own money goes into each short account, exactly
    what it is short, and the bounce posts after it in the same transaction. The same cover's
    request id again returns the bounce as it was recorded."""
    rows = conn.execute(
        "SELECT t.id, t.from_account_id, t.to_account_id, t.amount, t.metadata, t.event_at"
        " FROM pgledger_transfers AS t"
        " JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id"
        " WHERE a.pmc_id = %s AND t.metadata ->> 'key' = ("
        "   SELECT p.metadata ->> 'key' FROM pgledger_transfers AS p WHERE p.id = %s"
        "     AND p.metadata ->> 'kind' = 'tenant payment')"
        " ORDER BY t.created_at, t.id",
        (pmc_id, transfer_id),
    ).fetchall()
    if not rows:
        raise HTTPException(404, "no such tenant payment")
    if rows[0][4].get("unapplied_id"):
        raise HTTPException(
            409,
            "this payment is unapplied cash applied to the lease: it came in before, so it can't"
            " bounce here",
        )
    payment_key = rows[0][4]["key"]
    lease_id = UUID(rows[0][4]["lease_id"])
    lock_lease(conn, lease_id)
    if on < rows[0][5].astimezone(UTC).date():
        raise HTTPException(422, "a payment bounces on or after the day it was received")
    key = f"bounce/{payment_key}"
    if cover is not None:
        earlier_cover = covered_by(conn, pmc_id, cover)
        if earlier_cover == payment_key:
            return returned_as_it_was(conn, pmc_id, key, cover)
        if earlier_cover is not None:
            raise HTTPException(409, "this request id covered another payment's return")
    covered = cover_return(conn, pmc_id, str(rows[0][0]), on, cover)
    metadata = {
        "key": key,
        "kind": "bounced payment",
        "lease_id": str(lease_id),
        "reference": None,
        "memo": f"Returned payment – {lease_memo(conn, lease_id)}",
    }
    transfers = [(to, frm, Decimal(amount)) for _, frm, to, amount, _, _ in rows]
    posted = post(conn, pmc_id, key, transfers, on, metadata)
    if posted is None:
        raise HTTPException(409, "this payment bounced already")
    for (payment, *_), reversal in zip(rows, posted, strict=True):
        for charge, matched in conn.execute(
            "SELECT charge_id, amount FROM trust_charge_payments WHERE transfer_id = %s",
            (payment,),
        ).fetchall():
            conn.execute(
                "SELECT trust_reverse_payment(%s, %s, %s, %s, %s)",
                (pmc_id, charge, payment, reversal, matched),
            )
    # Two statements: one that read the charge in the same statement as the call wouldn't see it.
    charged = conn.execute("SELECT trust_charge_nsf_fee(%s, %s)", (pmc_id, key)).fetchone()
    fee = charged[0] if charged else None  # None: the terms charge none
    amount = conn.execute("SELECT amount FROM trust_charges WHERE id = %s", (fee,)).fetchone()
    return Returned(posted, None if amount is None else amount[0], covered)


# The transfers a posting under a key moved, in order, with their amounts.
POSTED_UNDER = """
SELECT t.id, t.amount FROM pgledger_transfers AS t
JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id
WHERE a.pmc_id = %s AND t.metadata ->> 'key' = %s ORDER BY t.created_at, t.id
"""


def returned_as_it_was(
    conn: psycopg.Connection[Any], pmc_id: UUID, key: str, request_id: UUID
) -> Returned:
    """A bounce the company covered, as it was recorded: its transfers, its NSF fee and what the
    company covered (the same cover sent again)."""
    transfers = [str(row[0]) for row in conn.execute(POSTED_UNDER, (pmc_id, key)).fetchall()]
    fee = conn.execute(
        "SELECT fee FROM trust_nsf_fees WHERE pmc_id = %s AND returned_key = %s", (pmc_id, key)
    ).fetchone()
    return Returned(
        transfers,
        None if fee is None else Decimal(fee[0]),
        covered_amount(conn, pmc_id, request_id),
    )


# --- part of a payment given back: a refund, or a return of part of it (migration 20261116000100)
#
# A refund (src/pms/api/refunds.py), or a dispute for part of a payment online (P-167), gives back
# part of a payment (or all that is left of it) through the cash of the trust bank account that
# received it: first the prepaid rent it held, as far as the tenant's prepaid account still holds
# it; then what it paid of the lease's charges, the charges staff chose first, then the most
# recent first, each from the account it went to (an owner's, or the company's fee account for a
# fee the company keeps), its matches reversed so the charges are owed again; then the prepaid
# rent of it used since (its "prepaid rent used" matches reversed, the money back into the prepaid
# account first). Each posting carries the payment's key (`payment_key`), so what was given back
# before counts.


class CannotTakeBack(Exception):
    """The books hold less of the payment than asked: `left` is what they can give back."""

    def __init__(self, left: Decimal) -> None:
        super().__init__(f"only {cents(left)} of the payment can be given back")
        self.left = left

    @property
    def words(self) -> str:
        """As staff read it: what the books hold of the payment, and where the rest went (its
        prepaid rent given back at move-out, or used elsewhere; docs/edge-cases.md P-181)."""
        return (
            f"the books hold ${self.left:,.2f} of this payment to give back: the rest of its"
            " prepaid rent was used elsewhere since"
        )


@dataclass
class TakeBackPlan:
    # What the main posting moves to cash: (from, to the cash it came from, amount, the matches of
    # `transfer` it reverses as (charge, part)), each with the payment's transfer (or None).
    moves: list[tuple[str, str, Decimal, str | None, list[tuple[UUID, Decimal]]]]
    # What comes back into the prepaid account first, from what prepaid rent used paid:
    # (from, the prepaid account, amount, the "prepaid rent used" transfer, its matches reversed).
    back: list[tuple[str, str, Decimal, str, list[tuple[UUID, Decimal]]]]

    def takes(self) -> dict[str, Decimal]:
        """What it takes from each account, both postings."""
        found: dict[str, Decimal] = {}
        for frm, _, amount, _, _ in [*self.back, *self.moves]:
            found[frm] = found.get(frm, ZERO) + amount
        for _, to, amount, _, _ in self.back:
            found[to] = found.get(to, ZERO) - amount
        return found


PAYMENT_TRANSFERS = """
SELECT t.id, t.from_account_id, t.to_account_id, t.amount, a.kind
FROM pgledger_transfers AS t
JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id
WHERE a.pmc_id = %s AND t.metadata ->> 'key' = %s AND t.metadata ->> 'kind' = 'tenant payment'
ORDER BY t.created_at, t.id
"""
# What earlier postings gave back of a payment to cash (each names it by `payment_key`): its
# whole, and of it from its prepaid rent.
GIVEN_BACK = """
SELECT coalesce(sum(t.amount), 0),
       coalesce(sum(t.amount) FILTER (WHERE t.from_account_id = ANY(%(prepaid)s)), 0)
FROM pgledger_transfers AS t
JOIN trust_ledger_accounts AS c ON c.ledger_account_id = t.to_account_id AND c.kind = 'bank_cash'
WHERE t.metadata ->> 'payment_key' = %(key)s
"""
# What is left of each match of transfers to their charges, the most recent charge first.
MATCHES_LEFT = """
SELECT cp.transfer_id, cp.charge_id,
       cp.amount - coalesce((SELECT sum(r.amount) FROM trust_payment_reversals AS r
                             WHERE r.charge_id = cp.charge_id
                               AND r.transfer_id = cp.transfer_id), 0)
FROM trust_charge_payments AS cp
JOIN trust_charges AS c ON c.id = cp.charge_id
JOIN pgledger_transfers AS t ON t.id = cp.transfer_id
WHERE cp.transfer_id = ANY(%s)
ORDER BY c.due_on DESC, c.created_at DESC, c.id::text DESC, t.created_at DESC, t.id DESC
"""
# The prepaid rent used from the payment's prepaid account, the most recent first.
USED = """
SELECT t.id, t.to_account_id FROM pgledger_transfers AS t
WHERE t.from_account_id = ANY(%s) AND t.metadata ->> 'kind' = 'prepaid rent used'
ORDER BY t.created_at DESC, t.id DESC
"""


def given_back(conn: psycopg.Connection[Any], pmc_id: UUID, payment_key: str) -> Decimal:
    """What postings gave back of a payment so far (refunds and part returns)."""
    prepaid = [
        str(r[2])
        for r in conn.execute(PAYMENT_TRANSFERS, (pmc_id, payment_key))
        if r[4] == "prepaid_rent"
    ]
    found = conn.execute(GIVEN_BACK, {"prepaid": prepaid, "key": payment_key}).fetchone()
    assert found is not None
    return Decimal(found[0])


def plan_take_back(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    payment_key: str,
    amount: Decimal,
    chosen: list[UUID] | None = None,
) -> TakeBackPlan:
    """How `amount` of a payment comes back out of the books (above); CannotTakeBack when they
    hold less of it than that."""
    rows = conn.execute(PAYMENT_TRANSFERS, (pmc_id, payment_key)).fetchall()
    prepaid = [row for row in rows if row[4] == "prepaid_rent"]
    accounts = [str(row[2]) for row in prepaid]
    found = conn.execute(GIVEN_BACK, {"prepaid": accounts, "key": payment_key}).fetchone()
    assert found is not None
    # What of the payment's prepaid rent is still to give back, and what its account holds.
    still = sum((Decimal(row[3]) for row in prepaid), ZERO) - Decimal(found[1])
    held = balances(conn, accounts)
    left = amount
    moves: list[tuple[str, str, Decimal, str | None, list[tuple[UUID, Decimal]]]] = []
    for _, frm, to, _, _ in prepaid:
        part = min(left, still, held.get(str(to), ZERO))
        if part > 0:
            moves.append((str(to), str(frm), part, None, []))
            left, still = left - part, still - part
    # What the payment paid of each charge, those staff chose first in their order.
    paying = {str(row[0]): row for row in rows if row[4] != "prepaid_rent"}
    matched = [
        (str(t), c, Decimal(open_))
        for t, c, open_ in conn.execute(MATCHES_LEFT, (list(paying),)).fetchall()
        if Decimal(open_) > 0
    ]
    picked = chosen or []
    matched.sort(key=lambda m: picked.index(m[1]) if m[1] in picked else len(picked))
    taken: dict[str, list[tuple[UUID, Decimal]]] = {}
    for transfer, charge, open_ in matched:
        part = min(left, open_)
        if part > 0:
            taken.setdefault(transfer, []).append((charge, part))
            left -= part
    for transfer, pieces in taken.items():
        _, frm, to, _, _ = paying[transfer]
        total = sum((p for _, p in pieces), ZERO)
        moves.append((str(to), str(frm), total, transfer, pieces))
    # The prepaid rent of it used since: back into the prepaid account from where it went.
    back: list[tuple[str, str, Decimal, str, list[tuple[UUID, Decimal]]]] = []
    if left > 0 and still > 0:
        used = conn.execute(USED, (accounts,)).fetchall()
        targets = dict((str(u), str(to)) for u, to in used)
        for transfer, charge, open_ in conn.execute(MATCHES_LEFT, (list(targets),)).fetchall():
            part = min(left, still, Decimal(open_))
            if part > 0:
                back.append(
                    (targets[str(transfer)], accounts[0], part, str(transfer), [(charge, part)])
                )
                left, still = left - part, still - part
        given = sum((b[2] for b in back), ZERO)
        if given > 0:
            moves.insert(0, (accounts[0], str(prepaid[0][1]), given, None, []))
    if left > 0:
        raise CannotTakeBack(amount - left)
    return TakeBackPlan(moves, back)


def take_back(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    payment_key: str,
    amount: Decimal,
    on: date,
    key: str,
    kind: str,
    memo: str,
    chosen: list[UUID] | None = None,
    cover: str | None = None,
) -> list[str] | None:
    """`amount` of a payment given back under `key` (a refund's, or a return's), as planned
    (plan_take_back), dated `on`; None when that key is in the books already. An owner's account
    it would take below zero is refused in words saying how much (409), unless `cover` names the
    request key the company covers it under (trust_cover_take_back): then the company's own money
    goes into it first, exactly what it is short."""
    if conn.execute(
        "SELECT 1 FROM pgledger_transfers WHERE metadata ->> 'key' = %s LIMIT 1", (key,)
    ).fetchone():
        return None
    plan = plan_take_back(conn, pmc_id, payment_key, amount, chosen)
    first = conn.execute(PAYMENT_TRANSFERS, (pmc_id, payment_key)).fetchone()
    assert first is not None  # it was planned from them
    lease_id = conn.execute(
        "SELECT metadata ->> 'lease_id' FROM pgledger_transfers WHERE id = %s", (first[0],)
    ).fetchone()
    assert lease_id is not None
    owners = {
        str(account): Decimal(balance)
        for account, balance in conn.execute(
            "SELECT a.ledger_account_id, l.balance FROM trust_ledger_accounts AS a"
            " JOIN pgledger_accounts AS l ON l.id = a.ledger_account_id"
            " WHERE a.ledger_account_id = ANY(%s) AND a.kind = 'owner_property'",
            (list(plan.takes()),),
        ).fetchall()
    }
    needs = {account: need for account, need in plan.takes().items() if account in owners}
    short = sum((max(need - owners[account], ZERO) for account, need in needs.items()), ZERO)
    if short > 0 and cover is None:
        raise HTTPException(409, short_words(short))
    if short > 0:
        conn.execute(
            "SELECT trust_cover_take_back(%s, %s, %s, %s, %s::numeric[], %s, %s)",
            (pmc_id, first[0], key, list(needs), list(needs.values()), cover, at(on)),
        )
    metadata = {
        "lease_id": lease_id[0],
        "payment_key": payment_key,
        "reference": None,
        "memo": f"{memo} – {lease_memo(conn, UUID(lease_id[0]))}",
    }
    if plan.back:
        back_key = f"{key}/prepaid"
        posted = post(
            conn,
            pmc_id,
            back_key,
            [(frm, to, part) for frm, to, part, _, _ in plan.back],
            on,
            {"key": back_key, "kind": "prepaid rent given back", "back_of": kind, **metadata},
        )
        assert posted is not None  # its key goes with the main one's, checked above
        for (_, _, _, used, pieces), reversal in zip(plan.back, posted, strict=True):
            reverse(conn, pmc_id, used, reversal, pieces)
    posted = post(
        conn,
        pmc_id,
        key,
        [(frm, to, part) for frm, to, part, _, _ in plan.moves],
        on,
        {"key": key, "kind": kind, **metadata},
    )
    assert posted is not None  # the key wasn't in the books, checked above
    for (_, _, _, transfer, pieces), reversal in zip(plan.moves, posted, strict=True):
        if transfer is not None:
            reverse(conn, pmc_id, transfer, reversal, pieces)
    return posted


def refundable(conn: psycopg.Connection[Any], payment_id: UUID) -> Refundable | None:
    from pms.api import refunds  # it reads this module

    return refunds.refundable(conn, payment_id)


def owners_short(conn: psycopg.Connection[Any], takes: dict[str, Decimal]) -> Decimal:
    """What the owners' accounts among `takes` (a plan's) would be short together of it."""
    held = balances(conn, list(takes))
    owners = {
        a
        for (a,) in conn.execute(
            "SELECT ledger_account_id FROM trust_ledger_accounts"
            " WHERE ledger_account_id = ANY(%s) AND kind = 'owner_property'",
            (list(takes),),
        ).fetchall()
    }
    return sum((max(n - held.get(a, ZERO), ZERO) for a, n in takes.items() if a in owners), ZERO)


def reverse(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    transfer: str,
    reversal: str,
    pieces: list[tuple[UUID, Decimal]],
) -> None:
    for charge, part in pieces:
        conn.execute(
            "SELECT trust_reverse_payment(%s, %s, %s, %s, %s)",
            (pmc_id, charge, transfer, reversal, part),
        )


def record_deposit(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    tenant_id: UUID,
    request_id: UUID,
    amount: Decimal,
    received_on: date,
    bank_id: UUID | None = None,
    reference: str | None = None,
    kind: DepositKind = "security",
) -> list[str]:
    """A tenant's deposit (security, pet or key; migration 0092) into a security-deposit trust
    bank account: the only one, or the one staff chose. Each kind is held in a deposit account of
    its own."""
    banks = [
        row[0]
        for row in conn.execute(
            "SELECT id FROM trust_bank_accounts WHERE pmc_id = %s AND kind = 'security_deposit'"
            " AND (%s::uuid IS NULL OR id = %s::uuid) ORDER BY id",
            (pmc_id, bank_id, bank_id),
        ).fetchall()
    ]
    if not banks:
        raise HTTPException(409, "set up a security deposit trust bank account first")
    if len(banks) > 1:
        raise HTTPException(422, "the PMC has more than one security deposit account; choose one")
    key = f"deposit/{request_id}"
    who = conn.execute(
        "SELECT t.display_name, p.display_name FROM trust_tenants AS t"
        " JOIN trust_properties AS p ON p.id = t.property_id WHERE t.pmc_id = %s AND t.id = %s",
        (pmc_id, tenant_id),
    ).fetchone()
    metadata = {
        "key": key,
        "kind": f"{kind} deposit",
        "tenant_id": str(tenant_id),
        "amount": cents(amount),
        "received_on": received_on.isoformat(),
        "reference": reference,
        "memo": None if who is None else f"{kind.capitalize()} deposit – {who[0]}, {who[1]}",
    }
    opened = conn.execute(
        "SELECT trust_open_deposit_account(%s, %s, %s, %s)", (pmc_id, banks[0], tenant_id, kind)
    ).fetchone()
    assert opened is not None
    deposit = str(opened[0])
    posted = post(
        conn, pmc_id, key, [(cash_of(conn, banks[0]), deposit, amount)], received_on, metadata
    )
    if posted is None:
        try:
            return earlier(conn, pmc_id, key, metadata)
        except Conflict:
            raise HTTPException(409, "this request id was used for a different deposit") from None
    return posted


# --- the API ------------------------------------------------------------------------------------


class OpenCharge(BaseModel):
    id: UUID
    due_on: date
    kind: Literal["rent", "fee"]
    memo: str | None
    amount: str
    open: str


class Paid(BaseModel):
    transfer_id: str
    received_on: date
    amount: str
    reference: str | None
    # How it came: as staff record one, or online (src/pms/api/online_payments.py).
    method: PaidBy | None
    bounced: bool
    # What staff wrote about it as they received it, and its files (a check's photo, a PDF).
    note: str | None = None
    attachments: list[UUID] = []
    # On a lease's own page, for a payment not bounced: what its owners' accounts would be short
    # if it bounced now, which the company covers from its own money if staff say (M-060).
    short_by: str | None = None
    # A payment online, on a lease's own page: what is left to refund of it, and its refunds
    # (src/pms/api/refunds.py).
    refund: Refundable | None = None


class RefundLine(BaseModel):
    id: UUID
    amount: str
    status: Literal["pending", "succeeded", "failed"]
    # Whether it is in the books: they move only once the partner says it succeeded.
    booked: bool
    asked_on: date


class Refundable(BaseModel):
    payment_id: UUID
    # What is left to refund: none once all of it came back or was refunded.
    left: str
    refunds: list[RefundLine]


# A deposit's kind (migration 0092): each held in its own account.
DepositKind = Literal["security", "pet", "key"]


class Held(BaseModel):
    kind: DepositKind
    amount: str


class LeaseTenant(BaseModel):
    id: UUID
    name: str
    prepaid: str
    deposit: str
    # What the deposit is, by kind: the security deposit first; only kinds holding something.
    deposits: list[Held]


class RecurringCharge(BaseModel):
    id: UUID
    kind: Literal["fee", "credit"]
    memo: str
    amount: str
    starts_on: date
    ends_on: date | None  # the first due date it is no longer charged for
    charge_type: str | None = None  # the company's type of fee it is
    concession: bool = False  # a monthly credit given as a concession


class RentChange(BaseModel):
    id: UUID
    effective_on: date
    monthly_rent: str
    notice_given_on: date
    served_by: str
    lease_terms: str | None


class DueDay(BaseModel):
    id: UUID
    # The first of the month the due day holds from.
    starts_on: date
    due_day: int


class RentersInsurance(BaseModel):
    required: bool
    minimum_liability: str | None
    # The policy that counts on the day: of those started by then, the one that runs out last.
    carrier: str | None
    policy_number: str | None
    expires_on: date | None
    liability_limit: str | None
    # current, expires today, expires in N days (30 or fewer), expired, or none on file.
    standing: str
    below_minimum: bool


RENTERS_INSURANCE = """
SELECT lease_id, required, minimum_liability, carrier, policy_number, expires_on,
       liability_limit, standing, below_minimum
FROM trust_report_renters_insurance(%s, %s)
"""


def renters_insurance(
    conn: psycopg.Connection[Any], pmc_id: UUID, on: date
) -> dict[UUID, RentersInsurance]:
    """Each lease in effect on the day: what its renters insurance stands at."""
    return {
        lease: RentersInsurance(
            required=required,
            minimum_liability=None if minimum is None else cents(minimum),
            carrier=carrier,
            policy_number=number,
            expires_on=expires,
            liability_limit=None if limit is None else cents(limit),
            standing=standing,
            below_minimum=below,
        )
        for lease, required, minimum, carrier, number, expires, limit, standing, below in (
            conn.execute(RENTERS_INSURANCE, (pmc_id, on)).fetchall()
        )
    }


class Move(BaseModel):
    # The other lease of the move (migration 0091): where the tenants moved from, or to.
    lease_id: UUID
    property: str
    unit: str
    # The new lease's first day; the old one's last is the day before.
    moved_on: date


class LeaseOwner(BaseModel):
    """An owner's account at the lease's property, and their percent in its ownership shares in
    force on the day (migration 0094); None without shares, when staff pick the account."""

    account: str
    owner: str
    percent: str | None


class DepositAsked(BaseModel):
    """The security deposit a lease's signed offer asked (migration 0071). Asking holds nothing:
    staff record the deposit when it comes in (Record deposit), into the security deposit trust
    account. Held counts the security deposits held for the lease's tenants (a pet or key
    deposit is its own)."""

    asked: str
    held: str
    to_receive: str


class OnlineWaiting(BaseModel):
    """A payment online to the lease that the books don't hold yet (ONLINE_WAITING): Receive
    payment asks staff whether one of its amount is another payment (C-090)."""

    amount: str
    started_on: date


class RentLease(BaseModel):
    id: UUID
    property: str
    unit: str
    starts_on: date
    ends_on: date | None
    # The rent in force on the day; changes recorded, past and to come, in rent_changes.
    monthly_rent: str
    rent_changes: list[RentChange]
    # The day of the month rent is due, in the month of the day (1 unless the lease picked
    # another); its changes, past and to come, in due_days (migration 0081).
    rent_due_day: int
    due_days: list[DueDay]
    tenants: list[LeaseTenant]
    # Where its payments go: its property's owners, by their shares when it has shares in force.
    owners: list[LeaseOwner]
    owed: str
    # What the leases its tenants moved from still owe (owed to their owners): a payment pays it
    # first. "0.00" for a lease no one moved into.
    carried: str
    moved_from: Move | None
    moved_to: Move | None
    on_hold: bool
    open_charges: list[OpenCharge]
    payments: list[Paid]
    recurring: list[RecurringCharge]
    # A lease in effect on the day: its renters insurance; None for one that isn't.
    renters_insurance: RentersInsurance | None
    # The security deposit its signed lease offer asked, what is held of it and what is still to
    # receive; None when no offer asked one, or once its deposits were returned.
    deposit_asked: DepositAsked | None = None
    # Its tenants' deposits the owner holds, outside trust (migration 20261106000241).
    owner_held: list[OwnerHeld] = []
    # Its payments online not in the books yet, newest first (C-090).
    online_waiting: list[OnlineWaiting] = []


# The security deposit each lease's signed offer asked, and the security deposits held for its
# tenants: of the PMC, or one lease, or those not ended by a day; none once its deposits were
# returned at move-out.
DEPOSITS_ASKED = """
SELECT c.lease_id, o.security_deposit,
       coalesce((SELECT sum(b.balance) FROM trust_lease_tenants AS lt
                 JOIN trust_ledger_accounts AS a
                   ON a.tenant_id = lt.tenant_id AND a.kind = 'tenant_deposit'
                  AND coalesce(a.deposit_kind, 'security') = 'security'
                 JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id
                 WHERE lt.lease_id = c.lease_id), 0)
FROM trust_lease_offer_completions AS c
JOIN trust_lease_offers AS o ON o.id = c.offer_id
JOIN trust_leases AS l ON l.id = c.lease_id
WHERE c.pmc_id = %(pmc)s AND o.security_deposit IS NOT NULL
  AND (%(lease)s::uuid IS NULL OR c.lease_id = %(lease)s)
  AND (%(open_on)s::date IS NULL OR l.ends_on IS NULL OR l.ends_on >= %(open_on)s)
  AND NOT EXISTS (SELECT 1 FROM trust_deposit_returns AS r WHERE r.lease_id = c.lease_id)
"""


def deposits_asked(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    lease_id: UUID | None = None,
    open_on: date | None = None,
) -> dict[UUID, DepositAsked]:
    """The deposit each lease's signed offer asked, of the PMC's leases (or the one named, or
    those not ended by `open_on`)."""
    found = {}
    for lease, asked, held in conn.execute(
        DEPOSITS_ASKED, {"pmc": pmc_id, "lease": lease_id, "open_on": open_on}
    ).fetchall():
        found[lease] = DepositAsked(
            asked=cents(asked), held=cents(held), to_receive=cents(max(asked - held, ZERO))
        )
    return found


LEASES = f"""
SELECT l.id, p.display_name, u.display_name, l.starts_on, l.ends_on,
       trust_rent_on(l.id, %(as_of)s), trust_rent_due_day(l.id, %(as_of)s), {OWED},
       EXISTS (SELECT 1 FROM trust_payment_holds AS h
               LEFT JOIN trust_payment_hold_releases AS r ON r.hold_id = h.id
               WHERE h.lease_id = l.id AND h.starts_on <= %(as_of)s
                 AND (r.ends_on IS NULL OR %(as_of)s < r.ends_on))
FROM trust_leases AS l
JOIN trust_units AS u ON u.id = l.unit_id
JOIN trust_properties AS p ON p.id = u.property_id
WHERE l.pmc_id = %(pmc)s AND (%(lease)s::uuid IS NULL OR l.id = %(lease)s)
ORDER BY p.display_name COLLATE "C", u.display_name COLLATE "C", l.starts_on, l.id
"""  # noqa: S608

LEASE_OWNERS = """
SELECT l.id, a.ledger_account_id, o.display_name,
       (SELECT s.percent FROM trust_ownership_on(u.property_id, %(as_of)s) AS s
        WHERE s.ledger_account_id = a.ledger_account_id)
FROM trust_leases AS l
JOIN trust_units AS u ON u.id = l.unit_id
JOIN trust_ledger_accounts AS a ON a.property_id = u.property_id AND a.kind = 'owner_property'
JOIN trust_owners AS o ON o.id = a.owner_id
WHERE l.pmc_id = %(pmc)s AND (%(lease)s::uuid IS NULL OR l.id = %(lease)s)
ORDER BY o.display_name COLLATE "C", a.ledger_account_id
"""

TENANTS = """
SELECT lt.lease_id, t.id, t.display_name,
       coalesce((SELECT sum(b.balance) FROM trust_ledger_accounts AS a
                 JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id
                 WHERE a.tenant_id = t.id AND a.kind = 'prepaid_rent'), 0),
       coalesce((SELECT sum(b.balance) FROM trust_ledger_accounts AS a
                 JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id
                 WHERE a.tenant_id = t.id AND a.kind = 'tenant_deposit'), 0),
       coalesce((SELECT json_agg(json_build_object('kind', d.kind, 'amount', d.held::text)
                                 ORDER BY d.kind <> 'security', d.kind)
                 FROM (SELECT coalesce(a.deposit_kind, 'security') AS kind, sum(b.balance) AS held
                       FROM trust_ledger_accounts AS a
                       JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id
                       WHERE a.tenant_id = t.id AND a.kind = 'tenant_deposit'
                       GROUP BY 1 HAVING sum(b.balance) <> 0) AS d), '[]')
FROM trust_lease_tenants AS lt JOIN trust_tenants AS t ON t.id = lt.tenant_id
WHERE lt.pmc_id = %(pmc)s AND (%(lease)s::uuid IS NULL OR lt.lease_id = %(lease)s)
ORDER BY t.display_name COLLATE "C", t.id
"""

RENT_CHANGES = """
SELECT c.lease_id, c.id, c.effective_on, c.monthly_rent, c.notice_given_on, c.served_by,
       c.lease_terms
FROM trust_rent_changes AS c
WHERE c.pmc_id = %(pmc)s AND (%(lease)s::uuid IS NULL OR c.lease_id = %(lease)s)
ORDER BY c.effective_on, c.id
"""

DUE_DAYS = """
SELECT d.lease_id, d.id, d.starts_on, d.due_day
FROM trust_rent_due_days AS d
WHERE d.pmc_id = %(pmc)s AND (%(lease)s::uuid IS NULL OR d.lease_id = %(lease)s)
ORDER BY d.starts_on, d.id
"""

# Recurring charges not stopped by the day: still charged, or to be.
RECURRING = """
SELECT r.lease_id, r.id, r.kind, r.memo, r.amount, r.starts_on, e.ends_on,
       trust_charge_type_name(t.id), r.concession
FROM trust_recurring_charges AS r
LEFT JOIN trust_recurring_charge_ends AS e ON e.recurring_charge_id = r.id
LEFT JOIN trust_charge_types AS t ON t.id = r.charge_type_id
WHERE r.pmc_id = %(pmc)s AND (e.ends_on IS NULL OR %(as_of)s < e.ends_on)
  AND (%(lease)s::uuid IS NULL OR r.lease_id = %(lease)s)
ORDER BY r.starts_on, r.memo COLLATE "C", r.id
"""

# Each tenant payment as it was received: its transfers (to the owner's account, to prepaid
# rent, or both) are one payment under one key, its amount what came in, and it bounced once a
# bounce was posted under its key. A payment all of it prepaid rent is listed too, so it can
# bounce like any other.
PAYMENTS = """
SELECT p.lease_id, p.first_id, p.received_at, p.amount, p.reference, p.method,
       EXISTS (SELECT 1 FROM pgledger_transfers AS b
               JOIN trust_ledger_accounts AS ba ON ba.ledger_account_id = b.to_account_id
               WHERE ba.pmc_id = %(pmc)s AND b.metadata ->> 'key' = 'bounce/' || p.key),
       -- Its note and files, kept with the transfer the answer named, whichever of the
       -- payment's that was.
       (SELECT n.note FROM trust_payment_notes AS n
        JOIN pgledger_transfers AS o ON o.id = n.transfer_id
        WHERE o.metadata ->> 'key' = p.key
        ORDER BY n.created_at LIMIT 1),
       ARRAY(SELECT d.id FROM trust_documents AS d
             JOIN pgledger_transfers AS o ON o.id = d.transfer_id
             WHERE o.metadata ->> 'key' = p.key AND d.kind = 'payment_attachment'
               AND NOT EXISTS (SELECT 1 FROM trust_document_removals AS r
                               WHERE r.document_id = d.id)
             ORDER BY d.created_at, d.id),
       -- On one lease's page: what its owners' accounts would be short if it bounced now
       -- (migration 20261115000100), which the company may cover.
       CASE WHEN %(lease)s::uuid IS NOT NULL THEN
           (SELECT coalesce(sum(s.short), 0) FROM trust_return_shortfall(%(pmc)s, p.first_id) AS s)
       END,
       -- A payment online's own id, on one lease's page: it may be refunded.
       CASE WHEN %(lease)s::uuid IS NOT NULL THEN
           (SELECT o.id FROM trust_online_payments AS o WHERE 'payment/' || o.id::text = p.key)
       END
FROM (SELECT t.metadata ->> 'key' AS key,
             (t.metadata ->> 'lease_id')::uuid AS lease_id,
             (array_agg(t.id ORDER BY t.created_at, t.id))[1] AS first_id,
             min(t.event_at) AS received_at,
             min(t.created_at) AS created_at,
             sum(t.amount) AS amount,
             t.metadata ->> 'reference' AS reference,
             t.metadata ->> 'method' AS method
      FROM pgledger_transfers AS t
      JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id
      WHERE a.pmc_id = %(pmc)s AND t.metadata ->> 'kind' = 'tenant payment'
        AND (%(lease)s::uuid IS NULL OR t.metadata ->> 'lease_id' = %(lease)s::text)
      GROUP BY t.metadata ->> 'key', t.metadata ->> 'lease_id', t.metadata ->> 'reference',
               t.metadata ->> 'method') AS p
ORDER BY p.received_at DESC, p.created_at DESC, p.first_id
"""


# Each move of the PMC's leases (or of the one lease), with both homes.
MOVES = """
SELECT t.from_lease_id, t.to_lease_id, t.moved_on, fp.display_name, fu.display_name,
       tp.display_name, tu.display_name,
       (SELECT coalesce(sum(trust_lease_owed(m.lease_id)), 0)
        FROM trust_lease_moved_from(t.to_lease_id) AS m)
FROM trust_lease_transfers AS t
JOIN trust_leases AS f ON f.id = t.from_lease_id
JOIN trust_units AS fu ON fu.id = f.unit_id
JOIN trust_properties AS fp ON fp.id = fu.property_id
JOIN trust_leases AS n ON n.id = t.to_lease_id
JOIN trust_units AS tu ON tu.id = n.unit_id
JOIN trust_properties AS tp ON tp.id = tu.property_id
WHERE t.pmc_id = %(pmc)s
  AND (%(lease)s::uuid IS NULL OR %(lease)s::uuid IN (t.from_lease_id, t.to_lease_id))
"""


def leases(session: Staff, conn: Conn, as_of: date | None = None) -> list[RentLease]:
    """Leases in effect on `as_of` (today, UTC, by default) and any other lease that owes
    something or is owed, with their open charges and tenant payments (what the Dashboard's
    late rent reads)."""
    return built(conn, session.pmc_id, as_of or today(conn, session.pmc_id))


def lease_detail(
    conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID, day: date
) -> RentLease:
    """One lease of the PMC as the rent page shows it, in effect or not, with every payment."""
    found = built(conn, pmc_id, day, lease_id)
    if not found:
        raise HTTPException(404, "no such lease")
    return found[0]


def built(
    conn: psycopg.Connection[Any], pmc: UUID, day: date, only: UUID | None = None
) -> list[RentLease]:
    """The PMC's leases as the rent page shows them, or the one lease `only` names. Of the
    whole PMC: those in effect on the day, and others only while something is owed, each with
    its latest 12 payments; one lease named: whatever it is, with all of them."""
    names = {"pmc": pmc, "as_of": day, "lease": only}
    tenants: dict[UUID, list[LeaseTenant]] = {}
    for lease, i, name, prepaid, deposit, kinds in conn.execute(TENANTS, names).fetchall():
        tenants.setdefault(lease, []).append(
            LeaseTenant(
                id=i,
                name=name,
                prepaid=cents(prepaid),
                deposit=cents(deposit),
                deposits=[Held(kind=k["kind"], amount=cents(Decimal(k["amount"]))) for k in kinds],
            )
        )
    owners: dict[UUID, list[LeaseOwner]] = {}
    for lease, account, owner, percent in conn.execute(LEASE_OWNERS, names).fetchall():
        owners.setdefault(lease, []).append(
            LeaseOwner(
                account=account,
                owner=owner,
                percent=None if percent is None else exports.text(percent),
            )
        )
    payments: dict[UUID, list[Paid]] = {}
    for (
        lease,
        transfer,
        event_at,
        amount,
        reference,
        method,
        bounced,
        note,
        files,
        short,
        online_id,
    ) in conn.execute(PAYMENTS, names).fetchall():
        payments.setdefault(lease, []).append(
            Paid(
                transfer_id=transfer,
                received_on=event_at.astimezone(UTC).date(),
                amount=cents(amount),
                reference=reference,
                method=method,
                bounced=bounced,
                note=note,
                attachments=list(files),
                short_by=cents(short) if short and not bounced else None,
                refund=None if online_id is None else refundable(conn, online_id),
            )
        )
    charges: dict[UUID, list[OpenCharge]] = {}
    for lease, c, due_on, kind, memo, amount, left in charges_open(conn, pmc, only):
        charges.setdefault(lease, []).append(
            OpenCharge(
                id=c,
                due_on=due_on,
                kind=kind,
                memo=memo,
                amount=cents(amount),
                open=cents(left),
            )
        )
    recurring: dict[UUID, list[RecurringCharge]] = {}
    for lease, r, kind, memo, amount, starts, ends, typed, given in conn.execute(
        RECURRING, names
    ).fetchall():
        recurring.setdefault(lease, []).append(
            RecurringCharge(
                id=r,
                kind=kind,
                memo=memo,
                amount=cents(amount),
                starts_on=starts,
                ends_on=ends,
                charge_type=typed,
                concession=given,
            )
        )
    changes: dict[UUID, list[RentChange]] = {}
    for lease, c, effective, monthly, notice, served, terms in conn.execute(
        RENT_CHANGES, names
    ).fetchall():
        changes.setdefault(lease, []).append(
            RentChange(
                id=c,
                effective_on=effective,
                monthly_rent=cents(monthly),
                notice_given_on=notice,
                served_by=served,
                lease_terms=terms,
            )
        )
    due_days: dict[UUID, list[DueDay]] = {}
    for lease, d, starts, due_day in conn.execute(DUE_DAYS, names).fetchall():
        due_days.setdefault(lease, []).append(DueDay(id=d, starts_on=starts, due_day=due_day))
    moved_from: dict[UUID, Move] = {}
    moved_to: dict[UUID, Move] = {}
    carried: dict[UUID, Decimal] = {}
    for old, new, on, old_prop, old_unit, new_prop, new_unit, owing in conn.execute(
        MOVES, names
    ).fetchall():
        moved_to[old] = Move(lease_id=new, property=new_prop, unit=new_unit, moved_on=on)
        moved_from[new] = Move(lease_id=old, property=old_prop, unit=old_unit, moved_on=on)
        carried[new] = owing
    insured = renters_insurance(conn, pmc, day)
    asked = deposits_asked(conn, pmc, only)
    owners_hold = held_by_owner(conn, pmc, only)
    coming = online_waiting(conn, pmc, only)
    found = []
    for i, prop, unit, starts, ends, rent, due_day, due, on_hold in conn.execute(
        LEASES, names
    ).fetchall():
        in_effect = starts <= day and (ends is None or day <= ends)
        if only is None and not in_effect and due == 0:
            continue
        found.append(
            RentLease(
                id=i,
                property=prop,
                unit=unit,
                starts_on=starts,
                ends_on=ends,
                monthly_rent=cents(rent),
                rent_changes=changes.get(i, []),
                rent_due_day=due_day,
                due_days=due_days.get(i, []),
                tenants=tenants.get(i, []),
                owners=owners.get(i, []),
                owed=cents(due),
                carried=cents(carried.get(i, ZERO)),
                moved_from=moved_from.get(i),
                moved_to=moved_to.get(i),
                on_hold=on_hold,
                open_charges=charges.get(i, []),
                payments=payments.get(i, []) if only else payments.get(i, [])[:12],
                recurring=recurring.get(i, []),
                renters_insurance=insured.get(i),
                deposit_asked=asked.get(i),
                owner_held=owners_hold.get(i, []),
                online_waiting=coming.get(i, []),
            )
        )
    return found


class Day(BaseModel):
    on: date


class RunRent(BaseModel):
    due_on: date
    late_fees_as_of: date


class RentRun(BaseModel):
    rents: int  # leases charged their rent
    recurring: int  # recurring charges charged
    late_fees: int  # rents charged a late fee


class RentRunDone(RentRun):
    # Rent reminders, late notices and owner statements written (src/pms/notices.py).
    emails: int
    # Housing authorities' parts of rents charged their late payment fee (migration 0116).
    authority_late_fees: int = 0
    # Leases whose tenants' prepaid rent paid what they owe, for a company that turned it on.
    prepaid_used: int = 0
    # Autopay payments started (src/pms/autopay.py); they go to the payments partner once the
    # run is in the books.
    autopay: int = 0
    # Fixed-term leases that ran out with no renewal signed and went month to month.
    leases_rolled_over: int = 0


class RentRunLine(RentRun):
    at: datetime
    due_on: date
    late_fees_as_of: date
    # The staff member who ran it by hand; None for the nightly run.
    by: str | None


@router.post("/run")
def run_rent(session: Staff, conn: Conn, run: RunRent) -> RentRunDone:
    """Runs by hand what posts by itself every night (pms.nightly), an admin's catch-up: every
    lease's rent and recurring charges for a due date (each lease in effect on it for the days of
    the month it is in effect, and each starting later that month its first part month), then a
    late fee for each rent still open after its grace days as of a day. Each once per lease (or
    recurring charge, or rent) and date, so running it again charges nothing new. While the
    server sends email, it also writes today's emails the company's settings ask for, as the
    nightly run does, and starts the autopay payments due by today (src/pms/autopay.py). First, as
    each night, each fixed-term lease that ran out with no renewal signed goes month to month."""
    if run.late_fees_as_of > today(conn, session.pmc_id):
        raise HTTPException(422, "late fees are assessed as of today or an earlier day")
    # Rent due on a day still to come would be charged today, a month early (D-026).
    if run.due_on > today(conn, session.pmc_id):
        raise HTTPException(422, "rent is charged for today or an earlier day")
    # The company's partner now and the account it acts for, asked before the run takes a lock:
    # autopays saved at another account stop before any payment starts, as each night (P-065).
    partners = outbox.PARTNER.get()
    by_bank = (
        None if partners is None else autopay_homes.partners_now(conn, partners, session.pmc_id)
    )
    chosen = None if partners is None else partners.for_pmc(conn, session.pmc_id)
    account = autopay_homes.account_of(chosen)
    # Fixed-term leases that ran out with no renewal go month to month first, as each night.
    rolled = conn.execute(
        "SELECT trust_roll_over_leases(%s, %s)", (session.pmc_id, today(conn, session.pmc_id))
    ).fetchone()
    assert rolled is not None
    # Charged today, whatever day its late fees are as of: a rent charged after its grace ran out
    # takes its grace from today (D-083, migration 20261115000310).
    conn.execute(
        "SELECT set_config('trust.charged_on', %s, true)",
        (today(conn, session.pmc_id).isoformat(),),
    )
    made = conn.execute(
        "SELECT trust_run_rent(%s, %s, %s)", (session.pmc_id, run.due_on, run.late_fees_as_of)
    ).fetchone()
    assert made is not None
    row = conn.execute(
        "SELECT rents, recurring, late_fees FROM trust_rent_runs WHERE id = %s", (made[0],)
    ).fetchone()
    assert row is not None
    authority = conn.execute(
        "SELECT trust_assess_authority_late_fees(%s, %s)", (session.pmc_id, run.late_fees_as_of)
    ).fetchone()
    assert authority is not None
    prepaid_used = use_prepaid_by_itself(conn, session.pmc_id, today(conn, session.pmc_id))
    moved = autopay_homes.stop_moved(
        conn,
        session.pmc_id,
        chosen,
        account,
        today(conn, session.pmc_id),
        outbox.SENDING.get(),
        outbox.PUBLIC_URL.get(),
        by_bank,
    )
    started = autopay.start_due(
        conn,
        session.pmc_id,
        today(conn, session.pmc_id),
        None if partners is None else partners.name_for(conn, session.pmc_id),
        outbox.SENDING.get(),
        outbox.PUBLIC_URL.get(),
        by_bank=None if by_bank is None else autopay_homes.names_of(by_bank),
    )
    written = (
        notices.write_scheduled(
            conn, session.pmc_id, today(conn, session.pmc_id), outbox.PUBLIC_URL.get()
        )
        if outbox.SENDING.get()
        else notices.Written()
    )
    return RentRunDone(
        rents=row[0],
        recurring=row[1],
        late_fees=row[2],
        emails=moved.emails + started.emails + sum(vars(written).values()),
        authority_late_fees=authority[0],
        prepaid_used=prepaid_used,
        autopay=started.payments,
        leases_rolled_over=rolled[0],
    )


@router.get("/runs")
def rent_runs(session: Staff, conn: Conn) -> list[RentRunLine]:
    """The latest ten rent runs, nightly or by hand, newest first."""
    rows = conn.execute(
        "SELECT r.created_at, r.due_on, r.late_fees_as_of, r.rents, r.recurring, r.late_fees,"
        " s.display_name FROM trust_rent_runs AS r"
        " LEFT JOIN trust_staff AS s ON s.id = r.recorded_by"
        " WHERE r.pmc_id = %s ORDER BY r.created_at DESC, r.id DESC LIMIT 10",
        (session.pmc_id,),
    ).fetchall()
    return [
        RentRunLine(
            at=at,
            due_on=due,
            late_fees_as_of=as_of,
            rents=rents,
            recurring=recurring,
            late_fees=late,
            by=by,
        )
        for at, due, as_of, rents, recurring, late, by in rows
    ]


class NewCharge(BaseModel):
    # The panel's own id: sent again (its answer lost), it returns the charge it made (C-025).
    request_id: UUID
    kind: Literal["fee", "credit"]
    amount: Amount
    due_on: date
    memo: Memo
    # The work order it charges the tenant for (a repair they caused): a fee, of a lease at the
    # work order's unit or property (migration 0085).
    work_order_id: UUID | None = None
    # The company's type of fee it is (migration 0100), counted on its own income line.
    charge_type_id: UUID | None = None
    # A credit given as a concession, a discount on rent (migration 20261106000242), which the
    # owner's accrual income statement counts on a line of its own.
    concession: bool = False


def check_concession(kind: str, concession: bool) -> None:
    if concession and kind != "credit":
        raise HTTPException(422, "only a credit is a concession")


class Created(BaseModel):
    id: UUID


def made_before(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    table: Literal["trust_charges", "trust_recurring_charges"],
    request_id: UUID,
    asked: dict[str, Any],
    what: str,
) -> UUID | None:
    """What this request id made already (a charge or a recurring charge), None the first time;
    the same request sent twice at once waits for the first. The same request id asking for
    something else is refused (409), as a payment's is (docs/edge-cases.md C-025, C-026)."""
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('request ' || %s, 0))", (str(request_id),)
    )
    row = conn.execute(
        sql.SQL("SELECT id, {} FROM {} WHERE pmc_id = %s AND request_id = %s").format(
            sql.SQL(", ").join(sql.Identifier(c) for c in asked), sql.Identifier(table)
        ),
        (pmc_id, request_id),
    ).fetchone()
    if row is None:
        return None
    if tuple(row[1:]) != tuple(asked.values()):
        raise HTTPException(409, f"this request id was used for a different {what}")
    made: UUID = row[0]
    return made


def check_charge_type(
    conn: psycopg.Connection[Any], pmc_id: UUID, kind: str, charge_type: UUID | None
) -> None:
    """A charge type names a fee of the company's own types, one not archived."""
    if charge_type is None:
        return
    if kind != "fee":
        raise HTTPException(422, "only a fee has a charge type")
    row = conn.execute(
        "SELECT trust_charge_type_name(id), trust_charge_type_archived(id)"
        " FROM trust_charge_types WHERE pmc_id = %s AND id = %s",
        (pmc_id, charge_type),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "no such charge type")
    if row[1]:
        raise HTTPException(409, f"{row[0]} is archived; bring it back or choose another type")


@router.post("/leases/{lease_id}/charges", status_code=201)
def add_charge(session: Staff, conn: Conn, lease_id: UUID, new: NewCharge) -> Created:
    """A one-off fee the lease owes, or a credit that takes its amount off what it owes; maybe a
    fee for a work order, charging the tenant for a repair. The same request id again returns
    the charge it made."""
    lease_of(conn, session.pmc_id, lease_id)
    asked = {
        "lease_id": lease_id,
        "kind": new.kind,
        "amount": new.amount,
        "due_on": new.due_on,
        "memo": new.memo,
        "work_order_id": new.work_order_id,
        "charge_type_id": new.charge_type_id,
        "concession": new.concession,
    }
    made = made_before(conn, session.pmc_id, "trust_charges", new.request_id, asked, "charge")
    if made is not None:
        return Created(id=made)
    if new.work_order_id is not None:
        if new.kind != "fee":
            raise HTTPException(422, "a work order is charged to a tenant as a fee")
        if (
            conn.execute(
                "SELECT 1 FROM trust_work_orders WHERE pmc_id = %s AND id = %s",
                (session.pmc_id, new.work_order_id),
            ).fetchone()
            is None
        ):
            raise HTTPException(404, "no such work order")
    check_charge_type(conn, session.pmc_id, new.kind, new.charge_type_id)
    check_concession(new.kind, new.concession)
    try:
        row = conn.execute(
            "INSERT INTO trust_charges (pmc_id, lease_id, due_on, kind, amount, memo,"
            " work_order_id, charge_type_id, request_id, concession)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (
                session.pmc_id,
                lease_id,
                new.due_on,
                new.kind,
                new.amount,
                new.memo,
                new.work_order_id,
                new.charge_type_id,
                new.request_id,
                new.concession,
            ),
        ).fetchone()
    except psycopg.errors.CheckViolation as refused:
        # A lease at another unit or property than the work order's.
        raise HTTPException(409, refusal(refused)) from None
    assert row is not None
    return Created(id=row[0])


class NewRecurringCharge(BaseModel):
    request_id: UUID  # the panel's own id, as a one-off charge's (C-026)
    kind: Literal["fee", "credit"]
    amount: Amount
    memo: Memo
    starts_on: date
    charge_type_id: UUID | None = None  # its type, as a one-off fee's (migration 0100)
    # A monthly credit given as a concession, each month's credit one (migration 20261106000242).
    concession: bool = False


@router.post("/leases/{lease_id}/recurring-charges", status_code=201)
def add_recurring_charge(
    session: Staff, conn: Conn, lease_id: UUID, new: NewRecurringCharge
) -> Created:
    """A fee the lease owes every month besides its rent (pet rent, parking), or a credit it
    gets every month, charged by the rent run from the first due date on or after starts_on. The
    same request id again returns the recurring charge it added."""
    lease_of(conn, session.pmc_id, lease_id)
    asked = {
        "lease_id": lease_id,
        "kind": new.kind,
        "amount": new.amount,
        "memo": new.memo,
        "starts_on": new.starts_on,
        "charge_type_id": new.charge_type_id,
        "concession": new.concession,
    }
    made = made_before(
        conn, session.pmc_id, "trust_recurring_charges", new.request_id, asked, "recurring charge"
    )
    if made is not None:
        return Created(id=made)
    check_charge_type(conn, session.pmc_id, new.kind, new.charge_type_id)
    check_concession(new.kind, new.concession)
    row = conn.execute(
        "INSERT INTO trust_recurring_charges"
        " (pmc_id, lease_id, kind, amount, memo, starts_on, charge_type_id, request_id,"
        " concession) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            session.pmc_id,
            lease_id,
            new.kind,
            new.amount,
            new.memo,
            new.starts_on,
            new.charge_type_id,
            new.request_id,
            new.concession,
        ),
    ).fetchone()
    assert row is not None
    return Created(id=row[0])


class NewRentChange(BaseModel):
    effective_on: date  # the first of a month
    monthly_rent: Amount
    # The day written notice was given to the tenants, and how.
    notice_given_on: date
    served_by: Literal["in person", "mail", "posted", "email", "other"]
    # A lease with an end date: the lease term that lets its rent change during it.
    lease_terms: Annotated[
        str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
    ] = None


def first_of_month_before(day: date) -> date:
    return (day.replace(day=1) - timedelta(days=1)).replace(day=1)


@router.post("/leases/{lease_id}/rent-changes", status_code=201)
def change_rent(session: Staff, conn: Conn, lease_id: UUID, new: NewRentChange) -> Created:
    """The lease's rent from the first of a month on, without a renewal: after written notice of a
    full month (given by the first of the month before), and for a lease with an end date only as
    its terms allow (docs/law.md). The rent run charges it from that month."""
    lease_of(conn, session.pmc_id, lease_id)
    if new.effective_on.day != 1:
        raise HTTPException(422, "a rent change starts on the first of a month")
    if new.notice_given_on > today(conn, session.pmc_id):
        raise HTTPException(422, "notice is recorded once it was given, not before")
    by = first_of_month_before(new.effective_on)
    if new.notice_given_on > by:
        raise HTTPException(
            422,
            f"written notice of a full month comes first: for a change from {new.effective_on},"
            f" give it by {by}",
        )
    try:
        with conn.transaction():
            row = conn.execute(
                "INSERT INTO trust_rent_changes (pmc_id, lease_id, effective_on, monthly_rent,"
                " notice_given_on, served_by, lease_terms) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " RETURNING id",
                (
                    session.pmc_id,
                    lease_id,
                    new.effective_on,
                    new.monthly_rent,
                    new.notice_given_on,
                    new.served_by,
                    new.lease_terms,
                ),
            ).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "this lease's rent changes from that month already") from None
    except psycopg.errors.CheckViolation as refused:
        raise HTTPException(409, refusal(refused)) from None
    assert row is not None
    return Created(id=row[0])


class NewDueDay(BaseModel):
    starts_on: date  # the first of a month
    due_day: Annotated[int, Field(ge=1, le=28)]


@router.post("/leases/{lease_id}/due-day", status_code=201)
def change_due_day(session: Staff, conn: Conn, lease_id: UUID, new: NewDueDay) -> DueDay:
    """The day of the month the lease's rent is due, from the first of a month on (the founder's
    review, q013): the rent run charges it on that day, kept within the lease's days. A month
    whose rent is charged already keeps its due date."""
    lease_of(conn, session.pmc_id, lease_id)
    if new.starts_on.day != 1:
        raise HTTPException(422, "a due day starts on the first of a month")
    try:
        with conn.transaction():
            row = conn.execute(
                "INSERT INTO trust_rent_due_days (pmc_id, lease_id, starts_on, due_day)"
                " VALUES (%s, %s, %s, %s) RETURNING id",
                (session.pmc_id, lease_id, new.starts_on, new.due_day),
            ).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "this lease's due day changes from that month already") from None
    except psycopg.errors.CheckViolation as refused:
        raise HTTPException(409, refusal(refused)) from None
    assert row is not None
    return DueDay(id=row[0], starts_on=new.starts_on, due_day=new.due_day)


Coverage = Annotated[Decimal, Field(gt=0, le=Decimal("100000000"), decimal_places=2)]


class InsuranceTerms(BaseModel):
    required: bool
    # The least liability coverage the lease asks; only when it requires insurance.
    minimum_liability: Coverage | None = None
    starts_on: date


@router.post("/leases/{lease_id}/renters-insurance-terms", status_code=201)
def renters_insurance_terms(
    session: Staff, conn: Conn, lease_id: UUID, terms: InsuranceTerms
) -> Created:
    """Whether the lease requires renters insurance, and the least liability it asks, from a
    day. The tenant picks the insurer; the PMS charges nothing for it (docs/law.md)."""
    lease_of(conn, session.pmc_id, lease_id)
    if not terms.required and terms.minimum_liability is not None:
        raise HTTPException(422, "a minimum is asked only of insurance the lease requires")
    row = conn.execute(
        "INSERT INTO trust_renters_insurance_terms (pmc_id, lease_id, required,"
        " minimum_liability, starts_on) VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (session.pmc_id, lease_id, terms.required, terms.minimum_liability, terms.starts_on),
    ).fetchone()
    assert row is not None
    return Created(id=row[0])


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class NewPolicy(BaseModel):
    carrier: Text
    policy_number: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]
    starts_on: date
    expires_on: date
    liability_limit: Coverage | None = None
    landlord_interested_party: bool = False


def add_policy(
    conn: psycopg.Connection[Any],
    pmc_id: UUID,
    lease_id: UUID,
    policy: NewPolicy,
    submitted_by: UUID | None = None,
) -> Created:
    if policy.expires_on < policy.starts_on:
        raise HTTPException(422, "a policy runs out on or after the day it starts")
    row = conn.execute(
        "INSERT INTO trust_renters_insurance (pmc_id, lease_id, carrier, policy_number,"
        " starts_on, expires_on, liability_limit, landlord_interested_party, submitted_by)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            pmc_id,
            lease_id,
            policy.carrier,
            policy.policy_number,
            policy.starts_on,
            policy.expires_on,
            policy.liability_limit,
            policy.landlord_interested_party,
            submitted_by,
        ),
    ).fetchone()
    assert row is not None
    return Created(id=row[0])


@router.post("/leases/{lease_id}/renters-insurance", status_code=201)
def record_policy(session: Staff, conn: Conn, lease_id: UUID, policy: NewPolicy) -> Created:
    """A tenant's renters insurance policy for the lease, with whatever insurer they chose; a
    renewal is a new policy."""
    lease_of(conn, session.pmc_id, lease_id)
    return add_policy(conn, session.pmc_id, lease_id, policy)


class Stop(BaseModel):
    ends_on: date  # the first due date it is no longer charged for


@router.post("/recurring-charges/{recurring_id}/stop", status_code=201)
def stop_recurring_charge(session: Staff, conn: Conn, recurring_id: UUID, stop: Stop) -> None:
    """Stops a recurring charge: the rent run charges it for no due date from the day on."""
    if (
        conn.execute(
            "SELECT 1 FROM trust_recurring_charges WHERE pmc_id = %s AND id = %s",
            (session.pmc_id, recurring_id),
        ).fetchone()
        is None
    ):
        raise HTTPException(404, "no such recurring charge")
    try:
        conn.execute(
            "INSERT INTO trust_recurring_charge_ends (pmc_id, recurring_charge_id, ends_on)"
            " VALUES (%s, %s, %s)",
            (session.pmc_id, recurring_id, stop.ends_on),
        )
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "this recurring charge has stopped already") from None


Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ChargePart(BaseModel):
    charge_id: UUID
    amount: Amount


class PaymentFile(BaseModel):
    """A check's photo or a PDF kept with the payment, as Files keeps a document."""

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    content_type: Literal["application/pdf", "image/jpeg", "image/png"]
    # The file, base64: 5 MB comes to about 7 million characters.
    content_base64: str = Field(min_length=4, max_length=7_000_000)


class NewPayment(BaseModel):
    # Made by the page once per payment it records, so sending it again records nothing new.
    request_id: UUID
    amount: Amount
    received_on: date
    reference: Memo | None = None
    method: Method | None = None
    # The owner's account it pays, when the property has more than one.
    account: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    # Accept it although the lease is on a payment hold (an eviction filed): the PMC's choice.
    past_hold: bool = False
    # Staff say it is another payment, though one of the same amount received the same day is
    # recorded to the lease already; without it such a payment is refused (H-008, U-138).
    not_a_duplicate: bool = False
    # What staff write about it (ADR 0010 phase 1c): kept with the payment; the AI never reads it.
    note: Note | None = None
    # The open charges it pays, each with how much, in this order; what is left of the payment
    # pays the rest as before (rent first, oldest first). None: the usual order.
    charges: Annotated[list[ChargePart], Field(min_length=1, max_length=100)] | None = None
    # Its file, kept with it (about its lease too, so the lease's Files tab lists it).
    attachment: PaymentFile | None = None


class Payment(BaseModel):
    transfers: list[str]
    # What paid the lease's charges, and of it what went to the company for fees it keeps.
    to_owner: str
    to_prepaid: str
    to_company: str = "0.00"


def answer(recorded: Recorded) -> Payment:
    return Payment(
        transfers=recorded.transfers,
        to_owner=cents(recorded.to_owner),
        to_prepaid=cents(recorded.to_prepaid),
        to_company=cents(recorded.to_company),
    )


def not_after_today(conn: psycopg.Connection[Any], pmc_id: UUID, day: date) -> None:
    if day > today(conn, pmc_id):
        raise HTTPException(422, "money is recorded on the day it arrived, not a later one")


@router.post("/leases/{lease_id}/payments", status_code=201)
def pay(session: Staff, conn: Conn, lease_id: UUID, new: NewPayment) -> Payment:
    """Records a tenant's payment, maybe paying the charges staff chose first, with what they
    wrote about it and its file; each tenant of the lease is emailed its receipt while the server
    sends email (once per payment, ADR 0010)."""
    not_after_today(conn, session.pmc_id, new.received_on)
    try:
        recorded = record_payment(
            conn,
            session.pmc_id,
            lease_id,
            new.request_id,
            new.amount,
            new.received_on,
            new.reference,
            new.account,
            new.method,
            staff_name(conn, session.pmc_id, session.person_id) if new.past_hold else None,
            [(c.charge_id, c.amount) for c in new.charges] if new.charges else None,
            alike_refused=not new.not_a_duplicate,
        )
    except (psycopg.errors.CheckViolation, psycopg.errors.UniqueViolation) as refused:
        # a payment hold, a closed period, or a match made differently before
        raise HTTPException(409, refusal(refused)) from None
    if new.note is not None:
        # Sent again, the note stays as first written.
        conn.execute(
            "INSERT INTO trust_payment_notes (transfer_id, pmc_id, note) VALUES (%s, %s, %s)"
            " ON CONFLICT (transfer_id) DO NOTHING",
            (recorded.transfers[0], session.pmc_id, new.note),
        )
    if (
        new.attachment is not None
        and not conn.execute(
            "SELECT 1 FROM trust_documents WHERE transfer_id = ANY(%s)", (recorded.transfers,)
        ).fetchone()
    ):
        # Kept once: sent again, the payment keeps the file it came with. A file that isn't what
        # it says refuses the payment too.
        from pms.api import documents  # documents reads the rent roll's leases (rentals, rent)

        documents.keep(
            conn,
            session.pmc_id,
            documents.NewDocument(
                kind="payment_attachment", about_id=lease_id, **new.attachment.model_dump()
            ),
            recorded.transfers[0],
        )
    if outbox.SENDING.get():
        notices.write_payment_receipts(
            conn,
            session.pmc_id,
            lease_id,
            recorded.transfers[0],
            new.amount,
            new.received_on,
        )
    return answer(recorded)


class UsePrepaid(BaseModel):
    request_id: UUID
    on: date
    account: Annotated[str, Field(min_length=1, max_length=100)] | None = None


@router.post("/leases/{lease_id}/use-prepaid", status_code=201)
def prepaid(session: Staff, conn: Conn, lease_id: UUID, use: UsePrepaid) -> Payment:
    not_after_today(conn, session.pmc_id, use.on)
    try:
        return answer(
            use_prepaid(conn, session.pmc_id, lease_id, use.request_id, use.on, use.account)
        )
    except psycopg.errors.CheckViolation as refused:
        raise HTTPException(409, refusal(refused)) from None


# --- prepaid rent used by itself (migration 0117, the founder's review q031) -------------------


class AutomaticPrepaid(BaseModel):
    automatic: bool


class AutomaticPrepaidSet(AutomaticPrepaid):
    # When it was last changed, and by whom (None: never, or by the command line).
    changed_at: datetime | None
    changed_by: str | None


PREPAID_SETTINGS = (
    "SELECT s.automatic, s.created_at, st.display_name FROM trust_prepaid_rent_settings AS s"
    " LEFT JOIN trust_staff AS st ON st.id = s.recorded_by"
    " WHERE s.pmc_id = %s ORDER BY s.created_at DESC, s.id DESC LIMIT 1"
)


def prepaid_settings(conn: psycopg.Connection[Any], pmc_id: UUID) -> AutomaticPrepaidSet:
    row = conn.execute(PREPAID_SETTINGS, (pmc_id,)).fetchone()
    if row is None:
        return AutomaticPrepaidSet(automatic=False, changed_at=None, changed_by=None)
    return AutomaticPrepaidSet(automatic=row[0], changed_at=row[1], changed_by=row[2])


@router.get("/prepaid/automatic")
def automatic_prepaid(session: Staff, conn: Conn) -> AutomaticPrepaidSet:
    """Whether tenants' prepaid rent pays what their lease owes by itself, each night once new
    charges post; off until a company turns it on."""
    return prepaid_settings(conn, session.pmc_id)


@router.post("/prepaid/automatic")
def set_automatic_prepaid(
    session: Staff, conn: Conn, wanted: AutomaticPrepaid
) -> AutomaticPrepaidSet:
    """Turns using prepaid rent by itself on or off. Saving what holds already writes nothing."""
    if prepaid_settings(conn, session.pmc_id).automatic != wanted.automatic:
        conn.execute(
            "INSERT INTO trust_prepaid_rent_settings (pmc_id, automatic) VALUES (%s, %s)",
            (session.pmc_id, wanted.automatic),
        )
    return prepaid_settings(conn, session.pmc_id)


# The leases whose tenants hold prepaid rent, in the order they were made.
PREPAID_LEASES = """
SELECT l.id FROM trust_leases AS l
WHERE l.pmc_id = %s AND EXISTS (
    SELECT 1 FROM trust_lease_tenants AS lt
    JOIN trust_ledger_accounts AS a ON a.tenant_id = lt.tenant_id AND a.kind = 'prepaid_rent'
    JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id
    WHERE lt.lease_id = l.id AND a.pmc_id = l.pmc_id AND b.balance > 0
)
ORDER BY l.created_at, l.id
"""
# Each day's use of a lease's prepaid rent is keyed by the lease and the day, so a run again
# that day uses nothing more.
PREPAID_DAYS = UUID("0f7c6c0e-6b1a-5c55-9a59-2f1f7d5d0117")


def use_prepaid_by_itself(conn: psycopg.Connection[Any], pmc_id: UUID, day: date) -> int:
    """For a company that turned it on: each lease's tenants' prepaid rent pays what the lease
    owes, as Use prepaid rent does, once a day per lease; the number of leases it paid. A lease on
    a payment hold that day, or one whose owner's account staff must choose, is left for staff,
    each in a savepoint of its own."""
    if not prepaid_settings(conn, pmc_id).automatic:
        return 0
    used = 0
    for (lease_id,) in conn.execute(PREPAID_LEASES, (pmc_id,)).fetchall():
        if owed(conn, lease_id) <= 0:
            continue
        if conn.execute(IN_FORCE, {"pmc": pmc_id, "lease": lease_id, "day": day}).fetchone():
            continue
        request = uuid5(PREPAID_DAYS, f"{lease_id}/{day.isoformat()}")
        if conn.execute(
            "SELECT 1 FROM pgledger_transfers AS t"
            " JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id"
            " WHERE a.pmc_id = %s AND t.metadata ->> 'key' = %s LIMIT 1",
            (pmc_id, f"prepaid/{request}"),
        ).fetchone():
            continue  # used already that day
        try:
            with conn.transaction():
                use_prepaid(conn, pmc_id, lease_id, request, day)
        except (HTTPException, psycopg.errors.CheckViolation):
            continue  # an owner's account to choose, a period closed, or nothing to use after all
        used += 1
    return used


class NewDeposit(BaseModel):
    request_id: UUID
    tenant_id: UUID
    amount: Amount
    received_on: date
    reference: Memo | None = None
    bank_account_id: UUID | None = None
    # A security deposit unless staff say it is a pet or key deposit (migration 0092).
    kind: DepositKind = "security"


# The animals on a tenant's leases in effect or to come, and whether each is an assistance animal
# (migration 0080), not taken off.
ANIMALS = """
SELECT p.assistance_animal FROM trust_lease_pets AS p
JOIN trust_lease_tenants AS lt ON lt.lease_id = p.lease_id
JOIN trust_leases AS l ON l.id = p.lease_id
WHERE p.pmc_id = %s AND lt.tenant_id = %s AND (l.ends_on IS NULL OR l.ends_on >= %s)
  AND NOT EXISTS (SELECT 1 FROM trust_lease_household_removals AS r WHERE r.pet_id = p.id)
"""


class Posted(BaseModel):
    transfers: list[str]


@router.post("/deposits", status_code=201)
def deposit(session: Staff, conn: Conn, new: NewDeposit) -> Posted:
    not_after_today(conn, session.pmc_id, new.received_on)
    if (
        conn.execute(
            "SELECT 1 FROM trust_tenants WHERE pmc_id = %s AND id = %s",
            (session.pmc_id, new.tenant_id),
        ).fetchone()
        is None
    ):
        raise HTTPException(404, "no such tenant")
    if new.kind == "pet":
        found = conn.execute(
            ANIMALS, (session.pmc_id, new.tenant_id, today(conn, session.pmc_id))
        ).fetchall()
        animals = [row[0] for row in found]
        if animals and all(animals):
            raise HTTPException(
                409,
                "the tenant's only animal is an assistance animal, which takes no pet deposit"
                " (Fair Housing Act)",
            )
    try:
        return Posted(
            transfers=record_deposit(
                conn,
                session.pmc_id,
                new.tenant_id,
                new.request_id,
                new.amount,
                new.received_on,
                new.bank_account_id,
                new.reference,
                new.kind,
            )
        )
    except psycopg.errors.CheckViolation as refused:
        raise HTTPException(409, refusal(refused)) from None


class Bounced(Posted):
    nsf_fee: str | None  # the NSF fee charged for it, if the property's terms charge one
    # What the company covered of the owners' shortfall from its own money, if any.
    covered: str | None = None


class Return(Day):
    """The day a payment came back; and, when the owner's account can't take it, whether the
    company covers what it is short from its own money (the owner owes it back), with the page's
    request id, so the same cover sent again records nothing new."""

    cover_shortfall: bool = False
    request_id: UUID | None = None

    @model_validator(mode="after")
    def a_cover_has_a_request_id(self) -> Return:
        if self.cover_shortfall and self.request_id is None:
            raise ValueError("covering the shortfall needs the page's request id")
        return self

    @property
    def cover(self) -> UUID | None:
        return self.request_id if self.cover_shortfall else None


@router.post("/payments/{transfer_id}/bounce", status_code=201)
def bounced(session: Staff, conn: Conn, transfer_id: str, returned: Return) -> Bounced:
    """Records a returned payment: its money leaves the owner's account (and prepaid rent)
    back to cash, what it paid of each charge is owed again, and the lease is charged the
    property's NSF fee in force that day. When the owner's account can't take it, the answer says
    how much it is short (409), unless staff have the company cover that (`cover_shortfall`)."""
    not_after_today(conn, session.pmc_id, returned.on)
    try:
        done = bounce(conn, session.pmc_id, transfer_id, returned.on, returned.cover)
    except psycopg.errors.CheckViolation as refused:  # another account would go negative
        raise HTTPException(409, refusal(refused)) from None
    return Bounced(
        transfers=done.transfers,
        nsf_fee=None if done.nsf_fee is None else cents(done.nsf_fee),
        covered=cents(done.covered) if done.covered > 0 else None,
    )


# --- payment holds (an eviction filed) ------------------------------------------------------------

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class Hold(BaseModel):
    id: UUID
    starts_on: date
    reason: str
    # The day its release ends it, and who released it; none while it isn't released.
    ends_on: date | None
    released_by: str | None
    # Payments staff accepted past it.
    allowed: int
    in_force: bool


HOLDS = """
SELECT h.id, h.starts_on, h.reason, r.ends_on, r.released_by,
       (SELECT count(*) FROM trust_payment_hold_allowances AS a WHERE a.hold_id = h.id)
FROM trust_payment_holds AS h
LEFT JOIN trust_payment_hold_releases AS r ON r.hold_id = h.id
WHERE h.pmc_id = %s AND h.lease_id = %s
ORDER BY h.starts_on DESC, h.created_at DESC, h.id
"""


def holds_of(conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID, day: date) -> list[Hold]:
    """A lease's payment holds, newest first."""
    return [
        Hold(
            id=i,
            starts_on=starts,
            reason=reason,
            ends_on=ends,
            released_by=by,
            allowed=allowed,
            in_force=starts <= day and (ends is None or day < ends),
        )
        for i, starts, reason, ends, by, allowed in conn.execute(HOLDS, (pmc_id, lease_id))
    ]


def staff_name(conn: psycopg.Connection[Any], pmc_id: UUID, staff_id: UUID) -> str:
    row = conn.execute(
        "SELECT display_name FROM trust_staff WHERE pmc_id = %s AND id = %s", (pmc_id, staff_id)
    ).fetchone()
    assert row is not None  # the session's own staff member
    return str(row[0])


class NewHold(BaseModel):
    starts_on: date
    reason: Reason


@router.post("/leases/{lease_id}/holds", status_code=201)
def place_hold(session: Staff, conn: Conn, lease_id: UUID, new: NewHold) -> Hold:
    """Puts a lease on a payment hold from a day (an eviction filed): from then on a payment to
    it is refused unless staff accept it past the hold. One hold at a time: a lease with one not
    released is refused another."""
    lease_of(conn, session.pmc_id, lease_id)
    if new.starts_on > today(conn, session.pmc_id):
        raise HTTPException(422, "a hold starts today or on an earlier day")
    lock_lease(conn, lease_id)
    if any(
        h.ends_on is None
        for h in holds_of(conn, session.pmc_id, lease_id, today(conn, session.pmc_id))
    ):
        raise HTTPException(409, "this lease is on a payment hold already: release it first")
    made = conn.execute(
        "INSERT INTO trust_payment_holds (pmc_id, lease_id, starts_on, reason)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (session.pmc_id, lease_id, new.starts_on, new.reason),
    ).fetchone()
    assert made is not None
    return next(
        h
        for h in holds_of(conn, session.pmc_id, lease_id, today(conn, session.pmc_id))
        if h.id == made[0]
    )


class Release(BaseModel):
    ends_on: date


@router.post("/holds/{hold_id}/release", status_code=201)
def release_hold(session: Staff, conn: Conn, hold_id: UUID, release: Release) -> Hold:
    """Ends a payment hold from a day, after it started, naming who released it; once."""
    row = conn.execute(
        "SELECT lease_id FROM trust_payment_holds WHERE pmc_id = %s AND id = %s",
        (session.pmc_id, hold_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "no such hold")
    try:
        conn.execute(
            "INSERT INTO trust_payment_hold_releases (hold_id, pmc_id, ends_on, released_by)"
            " VALUES (%s, %s, %s, %s)",
            (
                hold_id,
                session.pmc_id,
                release.ends_on,
                staff_name(conn, session.pmc_id, session.person_id),
            ),
        )
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "this hold is released already") from None
    except psycopg.errors.CheckViolation:
        raise HTTPException(422, "a hold ends after the day it started") from None
    return next(
        h
        for h in holds_of(conn, session.pmc_id, row[0], today(conn, session.pmc_id))
        if h.id == hold_id
    )


# --- waiving a charge -------------------------------------------------------------------------


class Waive(BaseModel):
    amount: Amount
    reason: Reason


class Waived(BaseModel):
    credit_id: UUID
    charge_id: UUID
    amount: str
    # What is still open of the charge once waived.
    open: str


KINDS = {"rent": "Rent", "fee": "Fee"}


@router.post("/charges/{charge_id}/waive", status_code=201)
def waive(session: Staff, conn: Conn, charge_id: UUID, waive: Waive) -> Waived:
    """Takes a charge (a late fee, an NSF fee, any fee or rent) off its lease, all of it or part,
    with why: a credit of today linked to it, which comes off that charge first. Never more than
    is left of it once its payments and earlier waivers count."""
    row = conn.execute(
        "SELECT lease_id, kind, due_on, memo FROM trust_charges WHERE pmc_id = %s AND id = %s",
        (session.pmc_id, charge_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "no such charge")
    lease, kind, due_on, memo = row
    if kind == "credit":
        raise HTTPException(422, "a credit is not waived")
    lock_lease(conn, lease)
    what = memo or KINDS.get(kind, kind)
    credit = conn.execute(
        "INSERT INTO trust_charges (pmc_id, lease_id, due_on, kind, amount, memo)"
        " VALUES (%s, %s, %s, 'credit', %s, %s) RETURNING id",
        (
            session.pmc_id,
            lease,
            today(conn, session.pmc_id),
            waive.amount,
            f"Waived: {what}, due {due_on:%m/%d/%Y}",
        ),
    ).fetchone()
    assert credit is not None
    try:
        conn.execute(
            "INSERT INTO trust_charge_waivers (credit_charge_id, pmc_id, waived_charge_id, reason)"
            " VALUES (%s, %s, %s, %s)",
            (credit[0], session.pmc_id, charge_id, waive.reason),
        )
    except psycopg.errors.CheckViolation as refused:  # more than is left of it
        raise HTTPException(409, refusal(refused)) from None
    left = next(
        (Decimal(o) for _, c, *_, o in charges_open(conn, session.pmc_id, lease) if c == charge_id),
        ZERO,
    )
    return Waived(
        credit_id=credit[0], charge_id=charge_id, amount=cents(waive.amount), open=cents(left)
    )


# --- fees the company gives back (migration 20261116000220, docs/edge-cases.md M-153) -----------


class FeesBack(BaseModel):
    # What the company owes back of the fees it keeps that the lease's end credited after they
    # were paid in full: the days after its end, given back as the tenant's prepaid rent.
    owed: str
    # What the company's fee accounts they were paid into hold toward it, and what the company
    # must deposit of its own money first, its fees there taken out of trust already.
    held: str
    short: str
    # What this request deposited of the company's own money (a POST only).
    deposited: str = "0.00"


# Each fee account a lease's fees owed back were paid into: what is owed back from it and what
# it holds.
FEES_BACK = """
SELECT o.fee_account, sum(o.amount), l.balance
FROM trust_company_fees_owed_back(%s, %s) AS o
JOIN pgledger_accounts AS l ON l.id = o.fee_account
GROUP BY o.fee_account, l.balance
ORDER BY o.fee_account
"""


def fees_back(conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID) -> FeesBack:
    rows = [
        (str(a), Decimal(owed), Decimal(held))
        for a, owed, held in conn.execute(FEES_BACK, (pmc_id, lease_id)).fetchall()
    ]
    return FeesBack(
        owed=cents(sum((owed for _, owed, _ in rows), ZERO)),
        held=cents(sum((min(owed, held) for _, owed, held in rows), ZERO)),
        short=cents(sum((max(owed - held, ZERO) for _, owed, held in rows), ZERO)),
    )


@router.get("/leases/{lease_id}/company-fees-back")
def company_fees_back(session: Staff, conn: Conn, lease_id: UUID) -> FeesBack:
    """What the company owes back of the fees it keeps that the lease's end credited once they
    were paid, and whether its fee accounts hold it. The end gives it back by itself when they
    do; what waits is given back here."""
    lease_of(conn, session.pmc_id, lease_id)
    return fees_back(conn, session.pmc_id, lease_id)


class GiveBack(BaseModel):
    request_id: UUID


@router.post("/leases/{lease_id}/company-fees-back", status_code=201)
def give_back_company_fees(session: Staff, conn: Conn, lease_id: UUID, body: GiveBack) -> FeesBack:
    """Gives back what the company owes of the fees it keeps that the lease's end credited, as
    the tenant's prepaid rent. Where its fee account no longer holds it (its fees were taken out
    of trust), the company's own deposit of what is short goes in first, never more. The same
    request id again deposits nothing more."""
    lock_lease(conn, lease_id)
    lease_of(conn, session.pmc_id, lease_id)
    key = f"fees back/{body.request_id}"
    day = today(conn, session.pmc_id)
    short = [
        (str(account), owed - Decimal(held))
        for account, owed, held in conn.execute(FEES_BACK, (session.pmc_id, lease_id)).fetchall()
        if owed > held
    ]
    metadata = {
        "key": key,
        "kind": "company cover",
        "lease_id": str(lease_id),
        "memo": "The company's deposit to give back fees it keeps",
    }
    try:
        if short:
            bank = {
                account: UUID(str(b))
                for account, b in conn.execute(
                    "SELECT ledger_account_id, bank_account_id FROM trust_ledger_accounts"
                    " WHERE ledger_account_id = ANY(%s)",
                    ([account for account, _ in short],),
                ).fetchall()
            }
            # A retry finds its key used: what it deposited stands, and nothing more goes in.
            post(
                conn,
                session.pmc_id,
                key,
                [(cash_of(conn, bank[account]), account, amount) for account, amount in short],
                day,
                metadata,
            )
        with conn.transaction():
            conn.execute(
                "SELECT trust_give_back_company_fees(%s, %s, %s)",
                (session.pmc_id, lease_id, at(day)),
            )
    except psycopg.errors.CheckViolation as refused:  # a closed period, say
        raise HTTPException(409, refusal(refused)) from None
    deposited = conn.execute(
        "SELECT coalesce(sum(t.amount), 0) FROM pgledger_transfers AS t"
        " JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id"
        " WHERE a.pmc_id = %s AND t.metadata ->> 'key' = %s",
        (session.pmc_id, key),
    ).fetchone()
    assert deposited is not None
    return fees_back(conn, session.pmc_id, lease_id).model_copy(
        update={"deposited": cents(Decimal(deposited[0]))}
    )
