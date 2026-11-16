"""Migration 20261116000600 on a database that had Stripe Connect already (docs/adr/
0014-stripe-connect.md, "One Stripe account per trust bank account"): each company's connected
account, every row of it, and each payment started on it, become its oldest operating trust bank
account's, even where it has several; a company with none keeps them unattached. Rolled back
while nothing more was kept, it comes off; once a company keeps a Stripe account for a second
bank account, it refuses. Every id here is synthetic."""

import shutil
import tempfile
from pathlib import Path

import psycopg
from helpers import MIGRATIONS

from tools.check_rollback import Dbmate
from tools.scratch_db import scratch_database

MINE = "20261116000600_stripe_accounts_per_bank.sql"


def before_and_after(url: str, folder: Path) -> tuple[Dbmate, Path]:
    """Every migration before this one in `folder`, applied; this one copied in after."""
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name < MINE:
            shutil.copy(path, folder / path.name)
    dbmate = Dbmate(shutil.which("dbmate") or "dbmate", folder, url)
    applied = dbmate.run("--no-dump-schema", "up")
    assert applied.returncode == 0, applied.stderr
    return dbmate, MIGRATIONS / MINE


def company(conn, banks: list[str]) -> tuple:
    pmc = conn.execute(
        "INSERT INTO trust_pmcs (display_name) VALUES ('Synthetic Upgrade PMC') RETURNING pmc_id"
    ).fetchone()[0]
    made = []
    for n, kind in enumerate(banks):
        made.append(
            conn.execute(
                "INSERT INTO trust_bank_accounts (pmc_id, kind, display_name, created_at)"
                " VALUES (%s, %s, %s, now() - make_interval(days => %s)) RETURNING id",
                (pmc, kind, f"Synthetic trust account {n}", 10 - n),
            ).fetchone()[0]
        )
    admin = conn.execute(
        "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Admin 1') RETURNING id",
        (pmc,),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO trust_staff_roles (pmc_id, staff_id, role, granted) VALUES (%s, %s, 'admin',"
        " true)",
        (pmc, admin),
    )
    return pmc, made, admin


def connected_before(conn, pmc, admin, account):
    conn.execute("SELECT set_config('trust.staff_id', %s, false)", (str(admin),))
    for account_id in (account, None, account):  # connected, disconnected, connected again
        conn.execute(
            "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode)"
            " VALUES (%s, %s, 'fake_connect', false)",
            (pmc, account_id),
        )
    conn.execute("SELECT set_config('trust.staff_id', '', false)")


def test_the_account_a_company_had_becomes_its_oldest_operating_trust_accounts(database_url):
    with (
        scratch_database(database_url, "pms_cre_upgrade") as url,
        tempfile.TemporaryDirectory() as folder,
    ):
        dbmate, mine = before_and_after(url, Path(folder))
        with psycopg.connect(url, autocommit=True) as conn:
            # Two operating accounts (the oldest second in the list) and a deposit account; and a
            # company with no operating account at all.
            two, (newer, deposits, oldest), admin = company(
                conn, ["operating", "security_deposit", "operating"]
            )
            conn.execute(
                "UPDATE trust_bank_accounts SET created_at = now() - interval '30 days'"
                " WHERE id = %s",
                (oldest,),
            )
            none, _, other_admin = company(conn, ["security_deposit"])
            connected_before(conn, two, admin, "fake_acct_SyntheticUpgrade01")
            connected_before(conn, none, other_admin, "fake_acct_SyntheticUpgrade02")
            owner = conn.execute(
                "INSERT INTO trust_owners (pmc_id, display_name) VALUES (%s, 'Owner 1')"
                " RETURNING id",
                (two,),
            ).fetchone()[0]
            prop = conn.execute(
                "INSERT INTO trust_properties (pmc_id, display_name) VALUES (%s, 'Property 1')"
                " RETURNING id",
                (two,),
            ).fetchone()[0]
            account = conn.execute(
                "SELECT trust_open_ledger_account(%s, %s, 'owner_property', %s, %s, NULL)",
                (two, oldest, owner, prop),
            ).fetchone()[0]
            payment = conn.execute(
                "INSERT INTO trust_owner_online_payments (pmc_id, ledger_account_id, amount,"
                " method, partner, partner_ref, platform_fee) VALUES (%s, %s, '50.00', 'ach',"
                " 'fake_connect', 'fake_connect_Upgrade01', '0.50') RETURNING id",
                (two, account),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO trust_connected_payments (pmc_id, account_id, owner_payment_id)"
                " VALUES (%s, 'fake_acct_SyntheticUpgrade01', %s)",
                (two, payment),
            )
        shutil.copy(mine, Path(folder) / MINE)
        applied = dbmate.run("--no-dump-schema", "up")
        assert applied.returncode == 0, applied.stderr
        with psycopg.connect(url, autocommit=True) as conn:
            rows = conn.execute(
                "SELECT pmc_id, bank_account_id FROM trust_connected_accounts ORDER BY created_at"
            ).fetchall()
            assert rows == [(two, oldest)] * 3 + [(none, None)] * 3
            assert conn.execute(
                "SELECT bank_account_id FROM trust_connected_payments WHERE owner_payment_id = %s",
                (payment,),
            ).fetchone() == (oldest,)
            # Nothing is known yet of where Stripe pays out: no payment starts on it until it is.
            assert conn.execute(
                "SELECT trust_connected_payout_ok(%s, 'fake_acct_SyntheticUpgrade01', %s)",
                (two, oldest),
            ).fetchone() == (False,)
            assert newer != oldest and deposits not in (newer, oldest)
        # Nothing more kept: it rolls back, and up again.
        assert dbmate.run("--no-dump-schema", "rollback").returncode == 0
        assert dbmate.run("--no-dump-schema", "up").returncode == 0
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("SELECT set_config('trust.staff_id', %s, false)", (str(admin),))
            conn.execute(
                "INSERT INTO trust_connected_accounts (pmc_id, account_id, partner, livemode,"
                " bank_account_id) VALUES (%s, 'fake_acct_SyntheticUpgrade03', 'fake_connect',"
                " false, %s)",
                (two, newer),
            )
        # A Stripe account for a second trust bank account: rolling back would lose where its
        # money goes, so it refuses.
        refused = dbmate.run("--no-dump-schema", "rollback")
        assert refused.returncode != 0
        assert "not rolled back" in refused.stderr + refused.stdout
