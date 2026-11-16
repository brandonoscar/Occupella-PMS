"""scripts/backup-daily.sh, the self-host install's daily backup (compose.selfhost.yaml).

Each test runs the script for real, through the real scripts/backup.sh, against stand-ins for
pg_dump and pg_restore 16 put first on PATH: what is tested here is the script's own part (the
file's name, its mode, what is kept and what goes, a failed dump). That a real dump of the
install's database restores and ties out is selfhost.yml's install step, with Docker.

Days are taken from the dump the script made, never from this test's clock, and the old dumps
sit days away from each limit, so a run crossing midnight UTC reads the same.
"""

import os
import stat
import subprocess
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from helpers import make_pmc

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/backup-daily.sh"

PG_DUMP = """#!/usr/bin/env bash
if [ "$1" = --version ]; then echo "pg_dump (PostgreSQL) 16.9"; exit 0; fi
for arg in "$@"; do case "$arg" in --file=*) out=${arg#--file=} ;; esac; done
echo "a dump of $PGDATABASE" > "$out"
"""
PG_RESTORE = """#!/usr/bin/env bash
if [ "$1" = --version ]; then echo "pg_restore (PostgreSQL) 16.9"; exit 0; fi
[ -z "$FAKE_UNREADABLE" ] && grep -q "^a dump of" "$2"
"""
# psql's stand-in keeps what each run would record (its arguments, then the script it read), so no
# test reaches a database by accident; FAKE_PSQL_DOWN plays a database it can't reach.
PSQL = """#!/usr/bin/env bash
{ printf '%s\\n' "$@"; cat; } >> "$PMS_BACKUP_DIR/../psql.log"
[ -z "$FAKE_PSQL_DOWN" ]
"""


def run(
    tmp_path: Path, *args: str, real_psql: bool = False, **env: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stand_ins = [("pg_dump", PG_DUMP), ("pg_restore", PG_RESTORE)]
    if not real_psql:
        stand_ins.append(("psql", PSQL))
    for name, text in stand_ins:
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    return subprocess.run(
        [str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "PGDATABASE": "pms",
            "PMS_BACKUP_DIR": str(tmp_path / "backups"),
            **env,
        },
    )


def dumps(where: Path) -> list[str]:
    return sorted(path.name for path in where.iterdir())


def made_today(where: Path) -> date:
    """The day the script dated its dump: the newest name."""
    return date.fromisoformat(dumps(where)[-1].removeprefix("pms-").removesuffix(".dump"))


def test_once_dumps_today_readable_by_its_owner_only(tmp_path):
    done = run(tmp_path, "once")

    assert done.returncode == 0, done.stderr
    backups = tmp_path / "backups"
    (name,) = dumps(backups)
    assert name == f"pms-{made_today(backups).isoformat()}.dump"
    assert (backups / name).read_text() == "a dump of pms\n"
    assert stat.S_IMODE((backups / name).stat().st_mode) == 0o600
    assert stat.S_IMODE(backups.stat().st_mode) == 0o700


def test_once_keeps_35_days_and_every_months_first(tmp_path):
    backups = tmp_path / "backups"
    run(tmp_path, "once")
    today = made_today(backups)
    (backups / f"pms-{today.isoformat()}.dump").unlink()

    def day(days_ago: int) -> date:
        return today - timedelta(days=days_ago)

    old_first = (today.replace(day=1) - timedelta(days=70)).replace(day=1)
    recent, past = day(30), day(40)
    if past.day == 1:  # a month's first is kept for good: take the day after
        past = day(41)
    for kept in (recent, past, old_first):
        (backups / f"pms-{kept.isoformat()}.dump").write_text("old")
    (backups / f"pms-{day(2).isoformat()}.dump.partial").write_text("half")
    (backups / "notes.txt").write_text("not a dump")

    done = run(tmp_path, "once")

    assert done.returncode == 0, done.stderr
    assert dumps(backups) == sorted(
        [
            f"pms-{old_first.isoformat()}.dump",
            f"pms-{recent.isoformat()}.dump",
            f"pms-{today.isoformat()}.dump",
            "notes.txt",
        ]
    )
    assert f"removed: {backups}/pms-{past.isoformat()}.dump" in done.stderr


def test_a_dump_that_fails_frees_its_partial_and_the_dumps_past_keeping(tmp_path):
    """docs/edge-cases.md H-028: a dump that failed left its .partial, and dumps past keeping
    went only after a dump succeeded, so a disk the backups had filled never freed itself. The
    dumps still kept (the 35 days, each month's first) stay."""
    backups = tmp_path / "backups"
    run(tmp_path, "once")
    today = made_today(backups)
    ancient, recent = today - timedelta(days=90), today - timedelta(days=3)
    if ancient.day == 1:
        ancient -= timedelta(days=1)
    for old in (ancient, recent):
        (backups / f"pms-{old.isoformat()}.dump").write_text("old")
    (backups / f"pms-{today.isoformat()}.dump").unlink()

    done = run(tmp_path, "once", FAKE_UNREADABLE="1")

    assert done.returncode != 0
    assert dumps(backups) == [f"pms-{recent.isoformat()}.dump"]
    assert f"removed: {backups}/pms-{ancient.isoformat()}.dump" in done.stderr


def test_healthy_while_a_good_dump_is_less_than_26_hours_old(tmp_path):
    """docs/edge-cases.md H-031: a failed backup said so in its container's log alone. The
    backup service is now unhealthy in `docker compose ps` once no good dump is that recent."""
    backups = tmp_path / "backups"
    assert run(tmp_path, "healthy").returncode == 1  # none yet
    run(tmp_path, "once")
    assert run(tmp_path, "healthy").returncode == 0
    (dump,) = backups.iterdir()
    stale = dump.stat().st_mtime - 27 * 60 * 60
    os.utime(dump, (stale, stale))
    (backups / "notes.txt").write_text("not a dump")

    done = run(tmp_path, "healthy")

    assert done.returncode == 1
    assert done.stderr == "unhealthy: no good dump in the last 26 hours\n"


def recorded(tmp_path: Path) -> str:
    return (tmp_path / "psql.log").read_text()


def test_each_dump_is_recorded_for_the_app_made_or_failed(tmp_path):
    """docs/edge-cases.md H-031: a backup that failed told nobody but its own log. Each dump's
    result now goes to trust_backup_runs, a row per company, which the Dashboard and the admins'
    email read."""
    made = run(tmp_path, "once")
    assert made.returncode == 0, made.stderr
    today = made_today(tmp_path / "backups").isoformat()
    log = recorded(tmp_path)
    assert "ON_ERROR_STOP=1" in log
    assert "ok=true" in log
    assert f"detail=pms-{today}.dump, made and read back" in log
    assert (
        "INSERT INTO trust_backup_runs (pmc_id, ok, detail)"
        " SELECT pmc_id, :'ok', :'detail' FROM trust_pmcs;" in log
    )
    (tmp_path / "psql.log").unlink()

    failed = run(tmp_path, "once", FAKE_UNREADABLE="1")

    assert failed.returncode != 0
    log = recorded(tmp_path)
    assert "ok=false" in log
    assert f"detail=the backup of {today} failed: its reason is in the backup service's log" in log


def test_a_result_that_cant_be_recorded_never_stops_the_backup(tmp_path):
    done = run(tmp_path, "once", FAKE_PSQL_DOWN="1")

    assert done.returncode == 0, done.stderr
    assert len(dumps(tmp_path / "backups")) == 1
    assert "note: this backup's result could not be recorded for the app" in done.stderr


def test_the_record_lands_in_the_books_for_every_company(tmp_path, conn, database_url):
    """The script's own SQL, through the real psql, against a database migrated as the install's
    is: one row per company, as the database's owner the backup service dumps with."""
    first, second = make_pmc(conn), make_pmc(conn)
    url = urlsplit(database_url)
    done = run(
        tmp_path,
        "once",
        real_psql=True,
        PGHOST=url.hostname or "localhost",
        PGPORT=str(url.port or 5432),
        PGUSER=url.username or "postgres",
        PGDATABASE=url.path.lstrip("/"),
    )

    assert done.returncode == 0, done.stderr
    assert "could not be recorded" not in done.stderr
    rows = conn.execute(
        "SELECT pmc_id, ok, detail FROM trust_backup_runs WHERE pmc_id = ANY(%s) ORDER BY pmc_id",
        ([first.pmc_id, second.pmc_id],),
    ).fetchall()
    today = made_today(tmp_path / "backups").isoformat()
    assert sorted(rows) == sorted(
        (pmc, True, f"pms-{today}.dump, made and read back")
        for pmc in (first.pmc_id, second.pmc_id)
    )


def test_the_next_dump_is_within_a_day(tmp_path):
    for at in ("00:00", "07:00", "23:59"):
        done = run(tmp_path, "next", PMS_BACKUP_AT=at)

        assert done.returncode == 0, done.stderr
        assert 0 < int(done.stdout) <= 24 * 60 * 60


def test_a_time_of_day_that_isnt_hh_mm_is_refused(tmp_path):
    for at in ("7:00", "24:00", "07:60", "seven"):
        done = run(tmp_path, "next", PMS_BACKUP_AT=at)

        assert done.returncode == 2, at
        assert "PMS_BACKUP_AT is a time of day in UTC" in done.stderr


def test_the_install_runs_it_each_day_into_a_folder_git_ignores():
    compose = (ROOT / "compose.selfhost.yaml").read_text()

    assert '["bash", "/scripts/backup-daily.sh"]' in compose
    assert '["CMD", "bash", "/scripts/backup-daily.sh", "healthy"]' in compose
    assert "./scripts:/scripts:ro" in compose
    assert "/backups/" in (ROOT / ".gitignore").read_text().splitlines()
