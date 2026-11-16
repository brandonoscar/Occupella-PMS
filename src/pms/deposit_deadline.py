"""A lease's security deposit return deadline (migration 0120, the founder's review q040; since
migration 20261116000300 the founder's decisions of 11/15, docs/edge-cases.md D-129; docs/law.md).

A commercial lease (its property's use on its last day) sets its own terms: with return days on
file, its deposit is due back that many days after its last day. Any other lease follows the
strictest rule found, 14 days, 10 while it owes nothing, counted from the day its tenants actually
left, as New York counts. Read by Move-outs, the Dashboard and the deposit statement
(src/pms/api/moveout.py) and the lease and property pages (src/pms/api/commercial.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import psycopg
from fastapi import HTTPException

from pms.notice_letters import us

# The strictest deadlines found (docs/law.md): a deposit and its itemized statement within 14
# days of the tenancy's end (Hawaii, New York), within 10 while nothing is to be kept (Montana).
RETURN_WITHIN = timedelta(days=14)
NOTHING_KEPT_WITHIN = timedelta(days=10)

Use = Literal["residential", "commercial"]


@dataclass(frozen=True)
class Terms:
    """How a lease's deposit deadline counts (migration 20261116000300, docs/edge-cases.md
    D-129): its property's use on its last day; a commercial lease's own return days, if on
    file; the day staff recorded its tenants left; and the last day of its latest notice to move
    out."""

    use: Use = "residential"
    return_days: int | None = None
    vacated_on: date | None = None
    notice_on: date | None = None


RESIDENTIAL = Terms()


def left_on(ends_on: date | None, terms: Terms, day: date) -> date | None:
    """The day a lease's deadline counts from, none until it has a last day. A commercial lease
    counts from its last day; a residential one from the day its tenants actually left, as New
    York counts: the earliest of its last day, the day staff recorded they vacated, and its
    notice's last day once that has passed by `day`."""
    if ends_on is None:
        return None
    if terms.use == "commercial":
        return ends_on
    days = [ends_on]
    if terms.vacated_on is not None:
        days.append(terms.vacated_on)
    if terms.notice_on is not None and terms.notice_on < day:
        days.append(terms.notice_on)
    return min(days)


def return_by(
    ends_on: date | None, owes: Decimal, terms: Terms = RESIDENTIAL, day: date = date.max
) -> date | None:
    """The day a lease's deposit is due back, none until it has a last day. A commercial lease
    with return days on file: those days after its last day, as its terms set. Any other: the
    strictest deadline found, counted from the day its tenants left (left_on). `owes` is what it
    owes of the charges made by the tenth day after that (owing_in_time), so a fee charged once
    the ten days had run out never moves a deadline already missed to fourteen (D-128)."""
    start = left_on(ends_on, terms, day)
    if start is None:
        return None
    if terms.use == "commercial" and terms.return_days is not None:
        return start + timedelta(days=terms.return_days)
    return start + (RETURN_WITHIN if owes > 0 else NOTHING_KEPT_WITHIN)


def rule_of(ends_on: date | None, owes: Decimal, terms: Terms, day: date) -> str | None:
    """How the deadline was counted, in words: "14 days after 11/01/2026, the day the tenants
    left". None until the lease has a last day."""
    start = left_on(ends_on, terms, day)
    due = return_by(ends_on, owes, terms, day)
    if start is None or due is None:
        return None
    n = (due - start).days
    after = f"{n} day{'' if n == 1 else 's'} after {us(start)}"
    if terms.use == "commercial":
        if terms.return_days is not None:
            return f"{after}, the lease's last day, as its terms set"
        return f"{after}, the lease's last day: its terms set no return days, so the strictest rule"
    if start == ends_on:
        return f"{after}, the lease's last day"
    return f"{after}, the day the tenants left"


# A lease's terms for its deposit deadline: its property's use on its last day (today while it
# has none), its latest return days and vacate day, and the last day of the latest notice to move
# out given by a tenant still on it (one who left the lease gave notice of their own leaving).
TERMS = """
SELECT trust_property_use(u.property_id, coalesce(l.ends_on, %(day)s)),
       (SELECT d.return_days FROM trust_lease_deposit_return_days AS d
        WHERE d.lease_id = l.id ORDER BY d.created_at DESC, d.id DESC LIMIT 1),
       (SELECT v.vacated_on FROM trust_lease_vacate_days AS v
        WHERE v.lease_id = l.id ORDER BY v.created_at DESC, v.id DESC LIMIT 1),
       (SELECT n.leaving_on FROM trust_move_out_notices AS n
        WHERE n.lease_id = l.id
          AND NOT EXISTS (SELECT 1 FROM trust_lease_departures AS x
                          WHERE x.lease_id = n.lease_id AND x.tenant_id = n.tenant_id)
        ORDER BY n.created_at DESC, n.id DESC LIMIT 1)
FROM trust_leases AS l
JOIN trust_units AS u ON u.id = l.unit_id
WHERE l.pmc_id = %(pmc)s AND l.id = %(lease)s
"""


def terms_of(conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID, day: date) -> Terms:
    row = conn.execute(TERMS, {"pmc": pmc_id, "lease": lease_id, "day": day}).fetchone()
    if row is None:
        raise HTTPException(404, "no such lease")
    use, days, vacated, notice = row
    return Terms(use=use, return_days=days, vacated_on=vacated, notice_on=notice)
