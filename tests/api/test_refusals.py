"""A database refusal as the API says it (pms.api.deps.refusal): the trust_* refusal's own
words, and the ledger's below-zero refusal naming whose money is short, not an account id; and a
request that finds every database connection busy, told so in words."""

import psycopg
import pytest
from people import join_as_staff

from pms.api import deps
from pms.api.deps import refusal


@pytest.mark.parametrize(
    ("kind", "says"),
    [
        ("owner_property", "the owner's account"),
        ("prepaid_rent", "the tenant's prepaid rent"),
        ("tenant_deposit", "the tenant's deposit"),
        ("vendor_payable", "the vendor's account"),
        ("pmc_income", "the company's fee account"),
    ],
)
def test_a_below_zero_refusal_says_whose_money_is_short_and_by_how_much(kind, says):
    error = psycopg.errors.CheckViolation(
        f"trust: {kind} account pgla_01M4XVRFWBEB8RFX7SB01YKSP4 would go below zero"
        " (balance -1400.5)\nCONTEXT: PL/pgSQL function trust_check_balance()"
    )
    assert refusal(error) == f"not enough money: {says} would be $1,400.50 short"


def test_any_other_refusal_keeps_its_own_words_without_the_prefix():
    assert refusal(psycopg.errors.CheckViolation("trust: this bill was declined\nDETAIL: x")) == (
        "this bill was declined"
    )
    # A kind it doesn't know, or a balance that isn't below zero, is left as the database said it.
    for text in (
        "trust: bank_cash account pgla_1 would go below zero (balance -5.00)",
        "trust: owner_property account pgla_1 would go below zero (balance 5.00)",
    ):
        assert refusal(psycopg.errors.CheckViolation(text)) == text.removeprefix("trust: ")


def test_a_draw_over_what_is_available_says_how_much_is_and_why():
    def said(available, asked):
        return refusal(
            psycopg.errors.RaiseException(
                f"trust: {available} is available to draw from pgla_01M4XW7V6HFFHVB7XW4DP5B7Y5"
                f" (its balance less a reserve of 200.00 and unpaid bills of 1250.5); {asked} is"
                " too much"
            )
        )

    # Unpaid bills are named only when there are some.
    assert (
        refusal(
            psycopg.errors.CheckViolation(
                "trust: 0.00 is available to draw from pgla_1 (its balance less a reserve of 200.00"
                " and unpaid bills of 0); 0.00 is too much"
            )
        )
        == "nothing is available to draw: what the account holds is kept for the $200.00 reserve"
    )
    assert said("0.00", "0.00") == (
        "nothing is available to draw: what the account holds is kept for the $200.00 reserve"
        " and $1,250.50 of unpaid bills"
    )
    # Everything asked of an account holding less than its reserve: what it asks is negative.
    assert said("0", "-100.00") == (
        "nothing is available to draw: what the account holds is kept for the $200.00 reserve"
        " and $1,250.50 of unpaid bills"
    )
    assert said("75.25", "100.00") == (
        "only $75.25 is available to draw (the balance less the $200.00 reserve and $1,250.50 of"
        " unpaid bills); $100.00 is more than that"
    )


def test_a_draw_over_what_is_available_names_what_is_owed_back_to_the_company():
    # Since migration 20261116000200 a draw holds back what the account owes the company.
    def said(unpaid, available="0.00"):
        return refusal(
            psycopg.errors.CheckViolation(
                f"trust: {available} is available to draw from pgla_1 (its balance less a reserve"
                f" of 200.00 and unpaid bills of {unpaid}; 110.00 owed back to the company);"
                " 50.00 is too much"
            )
        )

    assert said("0") == (
        "nothing is available to draw: what the account holds is kept for the $200.00 reserve"
        " and $110.00 owed back to the company"
    )
    assert said("75.50", "20.00") == (
        "only $20.00 is available to draw (the balance less the $200.00 reserve, $75.50 of unpaid"
        " bills and $110.00 owed back to the company); $50.00 is more than that"
    )


def test_the_last_admin_refusal_says_what_to_do_not_whose_id():
    error = psycopg.errors.CheckViolation(
        "trust: staff member 3f1c2b9a-0000-4000-8000-000000000001 is the PMC's last admin"
    )
    assert refusal(error) == "the company keeps an admin: give another staff member admin first"


def test_a_tie_out_refusal_says_money_moves_with_its_cash():
    error = psycopg.errors.CheckViolation(
        "trust: trust bank account 3f1c2b9a-0000-4000-8000-000000000001 does not tie out"
        " (off by -300.00)\nHINT: Money held in one trust bank account moves to another only with"
    )
    assert refusal(error) == (
        "money moves to another trust bank account only with its cash: this would leave one off"
        " by $300.00"
    )


def test_a_closed_period_refusal_says_to_date_it_later():
    error = psycopg.errors.CheckViolation(
        "trust: trust bank account 3f1c2b9a-0000-4000-8000-000000000001 is reconciled and closed"
        " through 2026-02-01 00:00:00+00; a transfer dated 2026-01-15 00:00:00+00 can't be posted"
    )
    assert refusal(error) == (
        "that day is in a period already reconciled and closed: date it in the next open one"
    )


@pytest.mark.timing
def test_a_request_that_finds_every_connection_busy_is_told_so_in_words(
    client, conn, app_conn, pmc, monkeypatch
):
    # Every one of the pool's connections taken, as fifty staff on slow pages took them.
    join_as_staff(client, conn, app_conn, pmc)
    monkeypatch.setattr(deps, "BUSY_AFTER", 0.2)
    pool = client.app.state.pool
    held = [pool.getconn(timeout=10) for _ in range(pool.max_size)]
    try:
        busy = client.get("/api/dashboard")
    finally:
        for taken in held:
            pool.putconn(taken)

    assert busy.status_code == 503
    assert busy.json() == {"detail": "the PMS is busy just now: try again in a moment"}
    assert busy.headers["Retry-After"] == "5"
    # Once one is free again, the same request is answered.
    assert client.get("/api/dashboard").status_code == 200


@pytest.fixture
def full_disk(conn):
    """The database's disk full, as Postgres says it (SQLSTATE 53100, disk_full), on a write to
    trust_notes: when it is made, or when its transaction commits."""

    def fill(when):
        conn.execute(
            "CREATE FUNCTION pg_temp.disk_full() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN"
            " RAISE EXCEPTION 'could not extend file \"base/16384/2619\": No space left on device'"
            " USING ERRCODE = 'disk_full'; END $$"
        )
        timing = "DEFERRABLE INITIALLY DEFERRED" if when == "commit" else ""
        conn.execute(
            f"CREATE CONSTRAINT TRIGGER zz_disk_full AFTER INSERT ON trust_notes {timing}"
            " FOR EACH ROW EXECUTE FUNCTION pg_temp.disk_full()"
        )

    yield fill
    conn.execute("DROP TRIGGER IF EXISTS zz_disk_full ON trust_notes")
    conn.execute("DROP FUNCTION IF EXISTS pg_temp.disk_full()")


@pytest.mark.parametrize("when", ["write", "commit"])
def test_a_full_disk_is_told_in_words_not_as_a_server_error(
    client, conn, app_conn, pmc, full_disk, when, caplog
):
    """docs/edge-cases.md H-027: Postgres refuses every write once its disk is full. Each save
    said "the server answered 500"; it says what happened, that nothing was saved, and whom to
    tell, and the server's log says it too."""
    join_as_staff(client, conn, app_conn, pmc)
    prop = pmc.owners[0].property_id
    full_disk(when)

    note = {"about": "property", "about_id": str(prop), "body": "Gutters cleaned"}
    answer = client.post("/api/notes", json=note)

    assert answer.status_code == 503
    assert answer.json() == {"detail": deps.DISK_FULL}
    assert answer.headers["Retry-After"] == "60"
    assert any("disk is full" in r.getMessage() for r in caplog.records if r.name == "pms.api")
    # Nothing was saved.
    assert conn.execute(
        "SELECT count(*) FROM trust_notes WHERE body = 'Gutters cleaned' AND pmc_id = %s",
        (pmc.pmc_id,),
    ).fetchone() == (0,)
