"""Commercial leases (migration 20261116000300; the founder, 11/15, for commercial real estate
companies; docs/edge-cases.md D-129; docs/law.md): a property's use, residential or commercial,
from a day, set on the property's page, and a commercial lease's own deposit return days, set
when the lease is added or on its page. Both are area setup, append-only rows naming who, the
latest holding; neither moves money.

A lease is commercial when its property is on the lease's last day (today while it has none). Its
deposit is due back its own days after its last day; a residential lease's by the strictest rule
found, from the day its tenants actually left (src/pms/deposit_deadline.py).
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any
from uuid import UUID

import psycopg
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from pms import deposit_deadline
from pms.api import rent
from pms.api.deps import Conn, Staff

router = APIRouter(prefix="/api")

ReturnDays = Annotated[int, Field(ge=0, le=365)]
Use = deposit_deadline.Use


class PropertyUse(BaseModel):
    use: deposit_deadline.Use
    starts_on: date
    recorded_by: str | None
    recorded_at: date


class NewPropertyUse(BaseModel):
    use: deposit_deadline.Use
    starts_on: date


class Saved(BaseModel):
    # False when what was sent is what holds already: nothing was written.
    changed: bool


class DepositTerms(BaseModel):
    """What a lease's deposit deadline counts by: its property's use on its last day (today
    while it has none), its own return days and the day staff recorded its tenants left."""

    use: deposit_deadline.Use
    return_days: int | None
    vacated_on: date | None


class NewReturnDays(BaseModel):
    return_days: ReturnDays


USES = """
SELECT x.use, x.starts_on, s.display_name, trust_pmc_day(x.pmc_id, x.created_at)
FROM trust_property_uses AS x
LEFT JOIN trust_staff AS s ON s.id = x.recorded_by
WHERE x.pmc_id = %s AND x.property_id = %s
ORDER BY x.starts_on DESC, x.created_at DESC, x.id DESC
"""


def uses_of(conn: psycopg.Connection[Any], pmc_id: UUID, property_id: UUID) -> list[PropertyUse]:
    """A property's uses from each day, the latest first (what was set again for a day it had
    one already shadows the earlier)."""
    return [
        PropertyUse(use=u, starts_on=s, recorded_by=by, recorded_at=at)
        for u, s, by, at in conn.execute(USES, (pmc_id, property_id)).fetchall()
    ]


def use_on(conn: psycopg.Connection[Any], property_id: UUID, day: date) -> deposit_deadline.Use:
    row = conn.execute("SELECT trust_property_use(%s, %s)", (property_id, day)).fetchone()
    assert row is not None
    use: deposit_deadline.Use = row[0]
    return use


@router.post("/properties/{property_id}/use", status_code=201)
def set_use(session: Staff, conn: Conn, property_id: UUID, new: NewPropertyUse) -> Saved:
    """A property's use from a day: commercial, or residential again. Its leases ending from
    then count their deposits' deadlines by it. The use already in force that day, set from that
    same day, writes nothing."""
    if (
        conn.execute(
            "SELECT 1 FROM trust_properties WHERE pmc_id = %s AND id = %s",
            (session.pmc_id, property_id),
        ).fetchone()
        is None
    ):
        raise HTTPException(404, "no such property")
    held = next((u for u in uses_of(conn, session.pmc_id, property_id)), None)
    if held is not None and held.starts_on == new.starts_on and held.use == new.use:
        return Saved(changed=False)
    conn.execute(
        "INSERT INTO trust_property_uses (pmc_id, property_id, use, starts_on)"
        " VALUES (%s, %s, %s, %s)",
        (session.pmc_id, property_id, new.use, new.starts_on),
    )
    return Saved(changed=True)


def terms_of(conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID) -> DepositTerms:
    """A lease's deposit terms as its page shows them; 404 for a lease not of the PMC."""
    terms = deposit_deadline.terms_of(conn, pmc_id, lease_id, rent.today(conn, pmc_id))
    return DepositTerms(use=terms.use, return_days=terms.return_days, vacated_on=terms.vacated_on)


def keep_return_days(
    conn: psycopg.Connection[Any], pmc_id: UUID, lease_id: UUID, days: int
) -> bool:
    """Records a lease's deposit return days (the latest holds); the same again writes nothing.
    Whether it wrote."""
    if terms_of(conn, pmc_id, lease_id).return_days == days:
        return False
    conn.execute(
        "INSERT INTO trust_lease_deposit_return_days (pmc_id, lease_id, return_days)"
        " VALUES (%s, %s, %s)",
        (pmc_id, lease_id, days),
    )
    return True


@router.post("/leases/{lease_id}/deposit-return-days", status_code=201)
def set_return_days(session: Staff, conn: Conn, lease_id: UUID, new: NewReturnDays) -> Saved:
    """A commercial lease's deposit return days, as its terms set them: its deposit is due back
    that many days after its last day. A residential lease keeps them on file but counts by the
    strictest rule found."""
    return Saved(changed=keep_return_days(conn, session.pmc_id, lease_id, new.return_days))
