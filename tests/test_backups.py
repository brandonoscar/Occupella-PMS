"""Backups that fail reach the admins (docs/edge-cases.md H-031; migration 20261116000510;
src/pms/backups.py): the backup service records each run, and a company with none good in 26
hours has its admins emailed once a day by the nightly run. The script's own part is
tests/tools/test_backup_daily.py. Every name and address here is synthetic."""

from datetime import date, timedelta

import psycopg
import pytest
from helpers import add_staff, change_role, make_pmc

from pms import backups, nightly

DAY = date(2026, 11, 10)
URL = "http://pms.example.test"


@pytest.fixture
def pmc(conn):
    return make_pmc(conn)


def ran(conn, pmc, ok, hours_ago, detail="pms-2026-11-10.dump, made and read back"):
    """A backup's result, as the backup service records it, finished some hours ago."""
    conn.execute(
        "INSERT INTO trust_backup_runs (pmc_id, ok, detail, finished_at)"
        " VALUES (%s, %s, %s, now() - %s)",
        (pmc.pmc_id, ok, detail, timedelta(hours=hours_ago)),
    )


def admin_with_login(conn, pmc, name="Admin 1", address="admin.one@example.com"):
    staff = add_staff(conn, pmc.pmc_id, name)
    change_role(conn, pmc.pmc_id, staff, "admin")
    login = conn.execute(
        "INSERT INTO trust_logins (pmc_id, kind, staff_id, email) VALUES (%s, 'staff', %s, %s)"
        " RETURNING id",
        (pmc.pmc_id, staff, address),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO trust_login_secrets (login_id, pmc_id, password_hash)"
        " VALUES (%s, %s, '$argon2id$synthetic')",
        (login, pmc.pmc_id),
    )
    return staff


def told(conn, pmc):
    return conn.execute(
        "SELECT e.to_address, e.subject, a.day FROM trust_emails AS e"
        " JOIN trust_admin_alerts AS a ON a.id = e.alert_id"
        " WHERE e.pmc_id = %s AND a.kind = 'backup_failing' ORDER BY a.day",
        (pmc.pmc_id,),
    ).fetchall()


def test_a_server_that_records_no_backups_says_nothing(app_conn, pmc):
    assert backups.stale(app_conn, pmc.pmc_id) is None


def test_a_good_backup_in_the_last_26_hours_is_fine(conn, app_conn, pmc):
    ran(conn, pmc, False, 1, "the backup of 2026-11-10 failed")
    ran(conn, pmc, True, 25)
    assert backups.stale(app_conn, pmc.pmc_id) is None


def test_none_good_in_26_hours_says_when_the_last_was_and_what_failed_after(conn, app_conn, pmc):
    ran(conn, pmc, True, 50)
    ran(conn, pmc, False, 30, "the backup of 2026-11-09 failed: its reason is in the log")
    ran(conn, pmc, False, 6, "the backup of 2026-11-10 failed: its reason is in the log")

    found = backups.stale(app_conn, pmc.pmc_id)

    assert found is not None
    assert found.failed == "the backup of 2026-11-10 failed: its reason is in the log"
    words = found.words()
    assert words.startswith("The last good backup of the books finished ")
    assert words.endswith(
        "The latest one said: the backup of 2026-11-10 failed: its reason is in the log"
    )


def test_backups_that_stopped_with_no_failure_recorded_say_only_when_the_last_was(
    conn, app_conn, pmc
):
    """A database the script can't reach records nothing: the good ones simply stop."""
    ran(conn, pmc, False, 80, "an old failure")
    ran(conn, pmc, True, 40)

    found = backups.stale(app_conn, pmc.pmc_id)

    assert found is not None and found.failed is None
    assert "The latest one said" not in found.words()


def test_none_ever_good(conn, app_conn, pmc):
    ran(conn, pmc, False, 2, "the backup of 2026-11-10 failed")
    found = backups.stale(app_conn, pmc.pmc_id)
    assert found is not None
    assert found.words() == (
        "No backup of the books has worked yet."
        " The latest one said: the backup of 2026-11-10 failed"
    )


def test_each_admin_is_emailed_once_a_day_while_the_server_sends_email(conn, app_conn, pmc):
    admin_with_login(conn, pmc)
    ran(conn, pmc, True, 30)

    nightly.run_pmc(app_conn, pmc.pmc_id, DAY, URL)  # sends no email: none written
    assert told(conn, pmc) == []
    first = nightly.run_pmc(app_conn, pmc.pmc_id, DAY, URL, sending=True)
    nightly.run_pmc(app_conn, pmc.pmc_id, DAY, URL, sending=True)  # again that day
    nightly.run_pmc(app_conn, pmc.pmc_id, DAY + timedelta(days=1), URL, sending=True)

    assert first.emails == 1
    assert told(conn, pmc) == [
        (
            "admin.one@example.com",
            f"{pmc_name(conn, pmc)}: the books haven't been backed up in over a day",
            DAY,
        ),
        (
            "admin.one@example.com",
            f"{pmc_name(conn, pmc)}: the books haven't been backed up in over a day",
            DAY + timedelta(days=1),
        ),
    ]
    body = conn.execute(
        "SELECT body FROM trust_emails WHERE pmc_id = %s AND kind = 'admin_alert' LIMIT 1",
        (pmc.pmc_id,),
    ).fetchone()[0]
    assert "docker compose logs backup" in body
    assert "docs/support.md" in body


def test_a_fresh_backup_or_none_recorded_emails_nobody(conn, app_conn, pmc):
    admin_with_login(conn, pmc)
    other = make_pmc(conn)
    admin_with_login(conn, other, "Admin 2", "admin.two@example.com")
    ran(conn, pmc, True, 3)

    for company in (pmc, other):
        assert nightly.run_pmc(app_conn, company.pmc_id, DAY, URL, sending=True).emails == 0
        assert told(conn, company) == []


def test_only_the_backup_service_writes_a_result_and_none_is_rewritten(conn, app_conn, pmc):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute(
            "INSERT INTO trust_backup_runs (pmc_id, ok, detail) VALUES (%s, true, 'x')",
            (pmc.pmc_id,),
        )
    ran(conn, pmc, True, 1)
    for query in ("UPDATE trust_backup_runs SET ok = false", "DELETE FROM trust_backup_runs"):
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute(query)
    with pytest.raises(psycopg.errors.CheckViolation):
        ran(conn, pmc, True, 1, "")


def pmc_name(conn, pmc) -> str:
    return conn.execute(
        "SELECT display_name FROM trust_pmcs WHERE pmc_id = %s", (pmc.pmc_id,)
    ).fetchone()[0]
