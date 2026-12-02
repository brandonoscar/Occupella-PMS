"""Removing a wrongly imported bank statement, and seeing a file before it goes in, through the API
(src/pms/api/reconcile.py, migration 20261116000410; docs/edge-cases.md P-130)."""

import json

import pytest
from people import join_as_owner, join_as_staff


@pytest.fixture
def staff(client, conn, app_conn, pmc):
    return join_as_staff(client, conn, app_conn, pmc, name="Reconciler 1")


def call(client, path, **body):
    return client.post(f"/api/reconcile/{path}", json=json.loads(json.dumps(body, default=str)))


def ok(answer, status=201):
    assert answer.status_code == status, answer.text
    return answer.json()


def refused(answer, status, detail=None):
    assert answer.status_code == status, answer.text
    if detail is not None:
        assert detail in answer.json()["detail"]


def csv(*rows):
    return "Date,Description,Amount,Reference\n" + "".join(
        f"{day},{what},{amount},{ref}\n" for day, what, amount, ref in rows
    )


JANUARY = csv(("2026-01-05", "Deposit", "1500.00", "D1"), ("2026-01-23", "Check 7", "(40.00)", "7"))
FEBRUARY = csv(("2026-02-03", "Deposit", "75.00", "D2"))


def body(pmc, content, **more):
    return {"bank_account_id": pmc.operating_bank_id, "format": "csv", "content": content} | more


def statements(client, pmc):
    (found,) = [b for b in ok(client.get("/api/reconcile"), 200) if b["kind"] == "operating"]
    return found["statements"]


def test_the_import_shows_a_files_days_lines_and_balances_before_it_goes_in(client, staff, pmc):
    seen = ok(
        call(
            client,
            "statements/preview",
            **body(pmc, JANUARY, first_day="2026-01-01", last_day="2026-01-31"),
        ),
        200,
    )

    assert seen == {
        "first_day": "2026-01-01",
        "last_day": "2026-01-31",
        "lines": 2,
        "opening_balance": "0.00",
        "closing_balance": "1460.00",
        "money_in": "1500.00",
        "money_out": "-40.00",
        "follows": None,
        "in_order": True,
        "imported_already": False,
    }
    assert statements(client, pmc) == []  # nothing came in
    ok(
        call(
            client,
            "statements",
            **body(pmc, JANUARY, first_day="2026-01-01", last_day="2026-01-31"),
        )
    )
    again = ok(
        call(
            client,
            "statements/preview",
            **body(pmc, JANUARY, first_day="2026-01-01", last_day="2026-01-31"),
        ),
        200,
    )
    assert (again["imported_already"], again["follows"], again["in_order"]) == (
        True,
        "2026-01-31",
        False,
    )
    february = ok(
        call(client, "statements/preview", **body(pmc, FEBRUARY, last_day="2026-02-28")), 200
    )
    assert (february["first_day"], february["opening_balance"], february["in_order"]) == (
        "2026-02-01",
        "1460.00",
        True,
    )
    out_of_turn = ok(
        call(
            client,
            "statements/preview",
            **body(pmc, FEBRUARY, first_day="2026-02-02", last_day="2026-02-28"),
        ),
        200,
    )
    assert out_of_turn["in_order"] is False
    refused(call(client, "statements/preview", **body(pmc, "not a statement")), 422)


def test_the_latest_statement_is_removed_and_the_right_file_comes_in(client, conn, staff, pmc):
    ok(
        call(
            client,
            "statements",
            **body(pmc, JANUARY, first_day="2026-01-01", last_day="2026-01-31"),
        )
    )
    wrong = ok(call(client, "statements", **body(pmc, FEBRUARY, last_day="2026-02-28")))
    january, february = statements(client, pmc)[1], statements(client, pmc)[0]
    assert (february["removable"], january["removable"]) == (True, False)

    refused(
        call(client, f"statements/{january['id']}/remove", reason="Wrong month"),
        409,
        "remove the one from 2026-02-01 first",
    )
    removed = ok(call(client, f"statements/{wrong['id']}/remove", reason="Another account's file"))

    assert removed == {"id": wrong["id"], "first_day": "2026-02-01", "last_day": "2026-02-28"}
    assert [s["id"] for s in statements(client, pmc)] == [january["id"]]
    assert conn.execute(
        "SELECT reason, s.display_name FROM trust_bank_statement_removals AS r"
        " JOIN trust_staff AS s ON s.id = r.recorded_by WHERE r.statement_id = %s",
        (wrong["id"],),
    ).fetchone() == ("Another account's file", "Reconciler 1")
    # Gone from the worksheet, and the same file comes in again.
    sheet = ok(client.get(f"/api/reconcile/{pmc.operating_bank_id}"), 200)
    assert sheet["through"] == "2026-01-31"
    assert all(line["posted_on"] < "2026-02-01" for line in sheet["open_lines"])
    ok(call(client, "statements", **body(pmc, FEBRUARY, last_day="2026-02-28")))
    refused(call(client, f"statements/{wrong['id']}/remove", reason="Twice"), 404)


def test_a_removal_says_why_and_names_a_statement_of_the_company(client, staff, pmc):
    imported = ok(
        call(
            client,
            "statements",
            **body(pmc, JANUARY, first_day="2026-01-01", last_day="2026-01-31"),
        )
    )
    refused(call(client, f"statements/{imported['id']}/remove", reason=" "), 422)
    refused(call(client, "statements/not-an-id/remove", reason="Wrong"), 422)
    refused(
        call(client, "statements/00000000-0000-4000-8000-000000000000/remove", reason="Wrong"), 404
    )


def test_only_staff_remove_a_statement(client, other_client, app_conn, staff, pmc):
    imported = ok(
        call(
            client,
            "statements",
            **body(pmc, JANUARY, first_day="2026-01-01", last_day="2026-01-31"),
        )
    )
    join_as_owner(other_client, app_conn, pmc)
    refused(call(other_client, f"statements/{imported['id']}/remove", reason="Wrong"), 403)
    refused(call(other_client, "statements/preview", **body(pmc, JANUARY)), 403)
    other_client.cookies.clear()
    refused(call(other_client, f"statements/{imported['id']}/remove", reason="Wrong"), 401)
    assert len(statements(client, pmc)) == 1
