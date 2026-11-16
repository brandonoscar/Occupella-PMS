"""The daily backup, as the app sees it (docs/edge-cases.md H-031; migration 20261116000510).

The self-host install's backup service (scripts/backup-daily.sh, compose.selfhost.yaml) records
each run in trust_backup_runs, one row per company, as the database's owner it dumps with: the app
never sees the backup's own container, so the database is where the two meet. A company with rows
and no good one in the last STALE hours is shown so to its admins on the Dashboard, and while the
server sends email each admin is emailed once a day by the nightly run (email.write_admin_alert,
'backup_failing'). A company with no rows (a hosted server, whose backups are its database host's,
or one whose backup service isn't set up) hears nothing: unknown is never said as failing, nor as
fine.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

import psycopg

from pms import email

# A day between dumps, and two of the hourly tries after one that failed: the backup service's own
# health check counts the same (scripts/backup-daily.sh healthy).
STALE_HOURS = 26

STANDING = """
SELECT count(*),
       max(finished_at) FILTER (WHERE ok),
       max(finished_at) FILTER (WHERE NOT ok),
       coalesce(max(finished_at) FILTER (WHERE ok) > now() - make_interval(hours => %(hours)s),
                false),
       (SELECT r.detail FROM trust_backup_runs AS r WHERE r.pmc_id = %(pmc)s AND NOT r.ok
        ORDER BY r.finished_at DESC, r.id DESC LIMIT 1)
FROM trust_backup_runs WHERE pmc_id = %(pmc)s
"""


@dataclass(frozen=True)
class Stale:
    """No good backup in STALE_HOURS: when the last good one finished, if ever, and what the
    latest failure after it said, if one was recorded."""

    last_good_at: datetime | None
    failed: str | None

    def words(self) -> str:
        said = (
            f"The last good backup of the books finished {self.last_good_at:%m/%d/%Y at %H:%M} UTC."
            if self.last_good_at is not None
            else "No backup of the books has worked yet."
        )
        return said + (f" The latest one said: {self.failed}" if self.failed else "")


def stale(conn: psycopg.Connection[Any], pmc_id: UUID) -> Stale | None:
    """The company's backups when none good is newer than STALE_HOURS; None when one is, or when
    the server records no backups at all."""
    found = conn.execute(STANDING, {"pmc": pmc_id, "hours": STALE_HOURS}).fetchone()
    assert found is not None
    runs, good_at, failed_at, fresh, detail = found
    if runs == 0 or fresh:
        return None
    later = failed_at is not None and (good_at is None or failed_at > good_at)
    return Stale(good_at, detail if later else None)


def alert_if_stale(
    conn: psycopg.Connection[Any], pmc_id: UUID, day: date, public_url: str = ""
) -> int:
    """Emails each of the company's admins that its backups stopped, once a day (in the caller's
    transaction); the number written."""
    found = stale(conn, pmc_id)
    if found is None:
        return 0
    return email.write_admin_alert(conn, pmc_id, "backup_failing", day, found.words(), public_url)
