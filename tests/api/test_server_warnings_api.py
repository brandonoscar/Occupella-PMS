"""What the server itself needs, on an admin's Dashboard (src/pms/api/today.py): backups that
stopped (docs/edge-cases.md H-031) and a proxy PMS_TRUSTED_PROXIES doesn't name (H-067). Other
staff see neither. Every name and address here is synthetic."""

import dataclasses
from datetime import timedelta

from fastapi.testclient import TestClient
from people import join_as_staff

from pms.api import throttle
from pms.api.app import create_app


def ran(conn, pmc, ok, hours_ago):
    conn.execute(
        "INSERT INTO trust_backup_runs (pmc_id, ok, detail, finished_at)"
        " VALUES (%s, %s, 'the backup failed', now() - %s)",
        (pmc.pmc_id, ok, timedelta(hours=hours_ago)),
    )


def today_of(client):
    answer = client.get("/api/today")
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_admins_see_backups_that_stopped_and_other_staff_dont(
    client, other_client, conn, app_conn, pmc
):
    join_as_staff(client, conn, app_conn, pmc, name="Admin 1")
    join_as_staff(other_client, conn, app_conn, pmc, name="Clerk 1", roles=["approve"])
    assert today_of(client)["backup_stale"] is None  # no backup service: nothing said
    ran(conn, pmc, True, 40)
    ran(conn, pmc, False, 2)

    stale = today_of(client)["backup_stale"]

    assert stale["failed"] == "the backup failed"
    assert stale["last_good_at"] is not None
    assert today_of(other_client)["backup_stale"] is None
    ran(conn, pmc, True, 0)
    assert today_of(client)["backup_stale"] is None


def test_admins_see_a_proxy_the_server_doesnt_trust_until_it_stops(settings, conn, app_conn, pmc):
    app = create_app(settings)
    with (
        TestClient(app, client=("10.20.30.40", 50000)) as proxied,
        TestClient(app, client=("198.51.100.60", 50000)) as clerk,
    ):
        join_as_staff(proxied, conn, app_conn, pmc, name="Admin 1")
        join_as_staff(clerk, conn, app_conn, pmc, name="Clerk 1", roles=["approve"])
        assert today_of(proxied)["untrusted_proxies"] == []

        proxied.get("/api/me", headers={"X-Forwarded-For": "198.51.100.61"})

        assert today_of(proxied)["untrusted_proxies"] == ["10.20.30.40"]
        assert today_of(clerk)["untrusted_proxies"] == []


def test_a_proxy_the_server_trusts_is_said_nothing_of(settings, conn, app_conn, pmc):
    trusting = dataclasses.replace(settings, trusted_proxies="10.20.30.40")
    with TestClient(create_app(trusting), client=("10.20.30.40", 50000)) as proxied:
        join_as_staff(proxied, conn, app_conn, pmc, name="Admin 1")
        proxied.get("/api/me", headers={"X-Forwarded-For": "198.51.100.61"})
        assert today_of(proxied)["untrusted_proxies"] == []


def test_a_proxy_heard_from_an_hour_ago_is_no_longer_said():
    now = [1000.0]
    seen = throttle.ProxiesSeen(clock=lambda: now[0])
    seen.saw("10.0.0.2")
    seen.saw("10.0.0.1")
    assert seen.recent() == ["10.0.0.1", "10.0.0.2"]
    now[0] += throttle.PROXY_SEEN_WINDOW - 1
    seen.saw("10.0.0.1")
    now[0] += 2
    assert seen.recent() == ["10.0.0.1"]
    for n in range(throttle.PROXIES_REMEMBERED + 5):
        seen.saw(f"10.1.0.{n}")
    assert len(seen.recent()) == throttle.PROXIES_REMEMBERED
