"""Seeds a synthetic PMC for the browser tests, on the database in DATABASE_URL (already
migrated), and prints what the tests need as JSON: invite tokens and emails.

usage: PYTHONPATH=src python frontend/e2e/seed.py > frontend/e2e/.seed.json

Last month's rent goes to the owner's two properties, so the statement the owner portal shows
first (last month) has postings. A second owner's property has a tenant on a lease, with last
month's rent paid, this month's due and a maintenance request; a vacant unit there has an open
application link. For lease offers, another vacant unit has an approved application, and a
third unit a tenant on a month-to-month lease to renew. Then the demo PMC (src/pms/demo.py),
with invites for its manager and its owner of three properties, and another for the
accessibility sweep. Last, a demo PMC's books
(`demo.books`, without what the demo adds to every other page) for each feature test
(frontend/e2e/features.spec.ts), so each starts from the same books and none sees another's
changes, and one more for the month run start to end (frontend/e2e/journey.spec.ts). Every
name is synthetic.
"""

import json
import os
import secrets
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg

from pms import accounts, demo
from pms.api import rent


def main() -> None:
    tag = uuid.uuid4().hex[:6]
    today = datetime.now(UTC)
    last_month = (today.replace(day=1) - timedelta(days=1)).replace(day=5, hour=12)
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        one = lambda q, p=(): conn.execute(q, p).fetchone()[0]  # noqa: E731
        pmc = one(
            "INSERT INTO trust_pmcs (display_name) VALUES (%s) RETURNING pmc_id",
            (f"E2E PMC {tag}",),
        )
        # Every company seeded here keeps its day in UTC, as the tests count days; the time zone
        # test picks another.
        conn.execute(
            "INSERT INTO trust_company_profiles (pmc_id, time_zone) VALUES (%s, 'UTC')", (pmc,)
        )
        bank = one(
            "INSERT INTO trust_bank_accounts (pmc_id, kind, display_name)"
            " VALUES (%s, 'operating', 'E2E operating trust account') RETURNING id",
            (pmc,),
        )
        cash = one(
            "SELECT trust_open_ledger_account(%s, %s, 'bank_cash', NULL, NULL, NULL)", (pmc, bank)
        )
        owner = one(
            "INSERT INTO trust_owners (pmc_id, display_name) VALUES (%s, 'Owner E2E') RETURNING id",
            (pmc,),
        )
        for n, rent in ((1, "1500.00"), (2, "1250.00")):
            prop = one(
                "INSERT INTO trust_properties (pmc_id, display_name) VALUES (%s, %s) RETURNING id",
                (pmc, f"E2E Property {n}"),
            )
            account = one(
                "SELECT trust_open_ledger_account(%s, %s, 'owner_property', %s, %s, NULL)",
                (pmc, bank, owner, prop),
            )
            conn.execute(
                "SELECT pgledger_create_transfer(%s, %s, %s, %s, %s)",
                (cash, account, rent, last_month, json.dumps({"memo": "Rent"})),
            )
        tenant = one(
            "INSERT INTO trust_tenants (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'Tenant E2E') RETURNING id",
            (pmc, prop),
        )
        staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Staff E2E') RETURNING id",
            (pmc,),
        )
        # The tenant portal's tenant: on a lease of a second owner's property (so the owner
        # test's numbers stay as they are), last month's rent paid and this month's due.
        owner_two = one(
            "INSERT INTO trust_owners (pmc_id, display_name) VALUES (%s, 'Owner Two E2E')"
            " RETURNING id",
            (pmc,),
        )
        prop_three = one(
            "INSERT INTO trust_properties (pmc_id, display_name) VALUES (%s, 'E2E Property 3')"
            " RETURNING id",
            (pmc,),
        )
        account_three = one(
            "SELECT trust_open_ledger_account(%s, %s, 'owner_property', %s, %s, NULL)",
            (pmc, bank, owner_two, prop_three),
        )
        unit = one(
            "INSERT INTO trust_units (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'E2E Unit 1') RETURNING id",
            (pmc, prop_three),
        )
        renter = one(
            "INSERT INTO trust_tenants (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'Tenant Two E2E') RETURNING id",
            (pmc, prop_three),
        )
        first_of_last_month, first_of_this_month = (
            last_month.date().replace(day=1),
            today.date().replace(day=1),
        )
        lease = one(
            "SELECT trust_open_lease(%s, %s, %s, NULL, 950.00, %s::uuid[])",
            (pmc, unit, first_of_last_month, [renter]),
        )
        charges = [
            one(
                "INSERT INTO trust_charges (pmc_id, lease_id, due_on, kind, amount, memo)"
                " VALUES (%s, %s, %s, 'rent', 950.00, 'Rent') RETURNING id",
                (pmc, lease, due),
            )
            for due in (first_of_last_month, first_of_this_month)
        ]
        paid = one(
            "SELECT id FROM pgledger_create_transfer(%s, %s, 950.00, %s, %s)",
            (cash, account_three, last_month, json.dumps({"memo": "Check 101"})),
        )
        conn.execute("SELECT trust_apply_payment(%s, %s, %s, 950.00)", (pmc, charges[0], paid))
        conn.execute(
            "INSERT INTO trust_vendors (pmc_id, display_name) VALUES (%s, 'Vendor E2E')", (pmc,)
        )
        # Leasing: a vacant unit with an open application link, and a second staff member to
        # take its applications (the first one's invite is used by another test).
        vacant = one(
            "INSERT INTO trust_units (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'E2E Unit 2') RETURNING id",
            (pmc, prop_three),
        )
        leasing_staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Leasing E2E')"
            " RETURNING id",
            (pmc,),
        )
        apply_token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO trust_application_links"
            " (pmc_id, unit_id, token_sha256, monthly_rent, opened_by)"
            " VALUES (%s, %s, %s, 1200.00, %s)",
            (pmc, vacant, accounts.digest(apply_token), leasing_staff),
        )
        conn.execute(
            "INSERT INTO trust_maintenance_requests"
            " (pmc_id, lease_id, tenant_id, summary, entry_allowed)"
            " VALUES (%s, %s, %s, 'The back door sticks', true)",
            (pmc, lease, renter),
        )
        # Lease offers: an approved application for a vacant unit, a tenant whose lease is to be
        # renewed, and a staff member of their own to offer both.
        offers_staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Offers E2E') RETURNING id",
            (pmc,),
        )
        unit_four = one(
            "INSERT INTO trust_units (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'E2E Unit 4') RETURNING id",
            (pmc, prop_three),
        )
        link_four = one(
            "INSERT INTO trust_application_links"
            " (pmc_id, unit_id, token_sha256, monthly_rent, opened_by)"
            " VALUES (%s, %s, %s, 1100.00, %s) RETURNING id",
            (pmc, unit_four, accounts.digest(secrets.token_urlsafe(32)), offers_staff),
        )
        approved = one(
            "INSERT INTO trust_applications"
            " (pmc_id, link_id, status_token_sha256, move_in_on, monthly_income)"
            " VALUES (%s, %s, %s, %s, 4000.00) RETURNING id",
            (
                pmc,
                link_four,
                accounts.digest(secrets.token_urlsafe(32)),
                today.date() + timedelta(days=30),
            ),
        )
        mover = one(
            "INSERT INTO trust_applicants (pmc_id, application_id, position, display_name, email)"
            " VALUES (%s, %s, 1, 'Mover E2E', %s) RETURNING id",
            (pmc, approved, f"mover.{tag}@example.com"),
        )
        # What they gave with the application (ADR 0010, part G), which their lease carries over.
        conn.execute(
            "INSERT INTO trust_applicant_details (applicant_id, pmc_id, phone, address_line_1,"
            " city, state, postal_code, employer)"
            " VALUES (%s, %s, '555-555-0120', '20 Sample Street', 'Sampleton', 'ST', '00001',"
            " 'Mover Employer')",
            (mover, pmc),
        )
        conn.execute(
            "INSERT INTO trust_emergency_contacts (pmc_id, applicant_id, display_name, phone)"
            " VALUES (%s, %s, 'Mover Contact', '555-555-0121')",
            (pmc, mover),
        )
        conn.execute(
            "INSERT INTO trust_application_pets (pmc_id, application_id, display_name, kind)"
            " VALUES (%s, %s, 'Pepper', 'Cat')",
            (pmc, approved),
        )
        conn.execute(
            "INSERT INTO trust_application_decisions"
            " (pmc_id, application_id, decision, decided_by) VALUES (%s, %s, 'approved', %s)",
            (pmc, approved, offers_staff),
        )
        unit_three = one(
            "INSERT INTO trust_units (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'E2E Unit 3') RETURNING id",
            (pmc, prop_three),
        )
        renewer = one(
            "INSERT INTO trust_tenants (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'Renewer E2E') RETURNING id",
            (pmc, prop_three),
        )
        conn.execute(
            "SELECT trust_open_lease(%s, %s, %s, NULL, 1000.00, %s::uuid[])",
            (pmc, unit_three, first_of_last_month, [renewer]),
        )
        # Setup: a staff member of their own, to set up a property from nothing.
        setup_staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Setup E2E') RETURNING id",
            (pmc,),
        )
        # Rent: a tenant owing this month's rent on a lease of their own, and a staff member to
        # record their payment.
        rent_staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Rent E2E') RETURNING id",
            (pmc,),
        )
        unit_five = one(
            "INSERT INTO trust_units (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'E2E Unit 5') RETURNING id",
            (pmc, prop_three),
        )
        payer = one(
            "INSERT INTO trust_tenants (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'Payer E2E') RETURNING id",
            (pmc, prop_three),
        )
        payer_lease = one(
            "SELECT trust_open_lease(%s, %s, %s, NULL, 800.00, %s::uuid[])",
            (pmc, unit_five, first_of_last_month, [payer]),
        )
        conn.execute(
            "INSERT INTO trust_charges (pmc_id, lease_id, due_on, kind, amount, memo)"
            " VALUES (%s, %s, %s, 'rent', 800.00, 'Rent')",
            (pmc, payer_lease, first_of_this_month),
        )
        # Bills and owners: an owner of their own holding last month's rent, and a staff member
        # to pay a vendor's bill from it and draw the rest.
        bills_staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Bills E2E') RETURNING id",
            (pmc,),
        )
        payee = one(
            "INSERT INTO trust_owners (pmc_id, display_name) VALUES (%s, 'Payee E2E') RETURNING id",
            (pmc,),
        )
        prop_seven = one(
            "INSERT INTO trust_properties (pmc_id, display_name) VALUES (%s, 'E2E Property 7')"
            " RETURNING id",
            (pmc,),
        )
        payee_account = one(
            "SELECT trust_open_ledger_account(%s, %s, 'owner_property', %s, %s, NULL)",
            (pmc, bank, payee, prop_seven),
        )
        conn.execute(
            "SELECT pgledger_create_transfer(%s, %s, 1000.00, %s, %s)",
            (cash, payee_account, last_month, json.dumps({"memo": "Rent"})),
        )
        # Month-end: a staff member to reconcile last month from the bank's statement.
        month_end_staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Month-end E2E')"
            " RETURNING id",
            (pmc,),
        )
        # Switching: a staff member, and an operating trust account with nothing in it yet, to
        # open with balances from the old system.
        switch_staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Switch E2E') RETURNING id",
            (pmc,),
        )
        cutover_bank = one(
            "INSERT INTO trust_bank_accounts (pmc_id, kind, display_name)"
            " VALUES (%s, 'operating', 'E2E cutover trust account') RETURNING id",
            (pmc,),
        )
        for kind in ("bank_cash", "pmc_income"):
            conn.execute(
                "SELECT trust_open_ledger_account(%s, %s, %s, NULL, NULL, NULL)",
                (pmc, cutover_bank, kind),
            )
        # Documents: a staff member who keeps an owner's document for Owner E2E to read.
        documents_staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Documents E2E')"
            " RETURNING id",
            (pmc,),
        )
        # Move-out: a lease that ended last month, its tenant's deposit held in a security
        # deposit trust account, and a staff member who may pay it back.
        move_out_staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Move-out E2E')"
            " RETURNING id",
            (pmc,),
        )
        deposit_bank = one(
            "INSERT INTO trust_bank_accounts (pmc_id, kind, display_name)"
            " VALUES (%s, 'security_deposit', 'E2E security deposit trust account') RETURNING id",
            (pmc,),
        )
        deposit_cash = one(
            "SELECT trust_open_ledger_account(%s, %s, 'bank_cash', NULL, NULL, NULL)",
            (pmc, deposit_bank),
        )
        landlord = one(
            "INSERT INTO trust_owners (pmc_id, display_name) VALUES (%s, 'Landlord E2E')"
            " RETURNING id",
            (pmc,),
        )
        prop_eight = one(
            "INSERT INTO trust_properties (pmc_id, display_name) VALUES (%s, 'E2E Property 8')"
            " RETURNING id",
            (pmc,),
        )
        conn.execute(
            "SELECT trust_open_ledger_account(%s, %s, 'owner_property', %s, %s, NULL)",
            (pmc, bank, landlord, prop_eight),
        )
        unit_eight = one(
            "INSERT INTO trust_units (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'E2E Unit 8') RETURNING id",
            (pmc, prop_eight),
        )
        leaver = one(
            "INSERT INTO trust_tenants (pmc_id, property_id, display_name)"
            " VALUES (%s, %s, 'Leaver E2E') RETURNING id",
            (pmc, prop_eight),
        )
        conn.execute(
            "SELECT trust_open_lease(%s, %s, %s, %s, 900.00, %s::uuid[])",
            (
                pmc,
                unit_eight,
                first_of_last_month - timedelta(days=60),
                first_of_this_month - timedelta(days=1),
                [leaver],
            ),
        )
        leaver_deposit = one(
            "SELECT trust_open_ledger_account(%s, %s, 'tenant_deposit', NULL, NULL, %s)",
            (pmc, deposit_bank, leaver),
        )
        conn.execute(
            "SELECT pgledger_create_transfer(%s, %s, 900.00, %s, %s)",
            (
                deposit_cash,
                leaver_deposit,
                last_month - timedelta(days=60),
                json.dumps({"memo": "Security deposit"}),
            ),
        )
        # Month-end is approved by someone other than whoever prepared it.
        approver_staff = one(
            "INSERT INTO trust_staff (pmc_id, display_name) VALUES (%s, 'Approver E2E')"
            " RETURNING id",
            (pmc,),
        )
        # Roles: Staff E2E is the PMC's first admin and grants the rest, as an admin would.
        conn.execute(
            "INSERT INTO trust_staff_roles (pmc_id, staff_id, role, granted)"
            " VALUES (%s, %s, 'admin', true)",
            (pmc, staff),
        )
        conn.execute("SELECT set_config('trust.staff_id', %s, false)", (str(staff),))
        for member, role in (
            (bills_staff, "disburse"),
            (switch_staff, "approve"),
            (approver_staff, "approve"),
            (move_out_staff, "disburse"),
        ):
            conn.execute(
                "INSERT INTO trust_staff_roles (pmc_id, staff_id, role, granted)"
                " VALUES (%s, %s, %s, true)",
                (pmc, member, role),
            )
        conn.execute("SELECT set_config('trust.staff_id', '', false)")
        owner_email, staff_email = f"owner.{tag}@example.com", f"staff.{tag}@example.com"
        seeded = {
            "pmc_id": str(pmc),
            "owner_email": owner_email,
            "owner_invite": accounts.create_invite(
                conn, pmc, "owner", owner, owner_email, None
            ).token,
            "staff_email": staff_email,
            "staff_invite": accounts.create_invite(
                conn, pmc, "staff", staff, staff_email, None
            ).token,
            "tenant_id": str(tenant),
            "apply_token": apply_token,
            "leasing_email": f"leasing.{tag}@example.com",
            "leasing_invite": accounts.create_invite(
                conn, pmc, "staff", leasing_staff, f"leasing.{tag}@example.com", None
            ).token,
            "offers_invite": accounts.create_invite(
                conn, pmc, "staff", offers_staff, f"offers.{tag}@example.com", None
            ).token,
            "renewer_invite": accounts.create_invite(
                conn, pmc, "tenant", renewer, f"renewer.{tag}@example.com", None
            ).token,
            "rent_invite": accounts.create_invite(
                conn, pmc, "staff", rent_staff, f"rent.{tag}@example.com", None
            ).token,
            "bills_invite": accounts.create_invite(
                conn, pmc, "staff", bills_staff, f"bills.{tag}@example.com", None
            ).token,
            "month_end_invite": accounts.create_invite(
                conn, pmc, "staff", month_end_staff, f"month-end.{tag}@example.com", None
            ).token,
            "approver_invite": accounts.create_invite(
                conn, pmc, "staff", approver_staff, f"approver.{tag}@example.com", None
            ).token,
            "move_out_invite": accounts.create_invite(
                conn, pmc, "staff", move_out_staff, f"move-out.{tag}@example.com", None
            ).token,
            "documents_invite": accounts.create_invite(
                conn, pmc, "staff", documents_staff, f"documents.{tag}@example.com", None
            ).token,
            "switch_invite": accounts.create_invite(
                conn, pmc, "staff", switch_staff, f"switch.{tag}@example.com", None
            ).token,
            "setup_invite": accounts.create_invite(
                conn, pmc, "staff", setup_staff, f"setup.{tag}@example.com", None
            ).token,
            "renter_email": f"renter.{tag}@example.com",
            "renter_invite": accounts.create_invite(
                conn, pmc, "tenant", renter, f"renter.{tag}@example.com", None
            ).token,
        }
    # The demo PMC (src/pms/demo.py), built as staff build one: its manager and owner.
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as app:
        app.execute("SET ROLE trust_app")
        made = demo.build(app, time_zone="UTC")
        seeded["demo_manager_invite"] = accounts.create_invite(
            app, made.pmc_id, "staff", made.manager, f"demo-manager.{tag}@example.com", None
        ).token
        seeded["demo_owner_invite"] = accounts.create_invite(
            app,
            made.pmc_id,
            "owner",
            made.owners["Demo Owner A"],
            f"demo-owner.{tag}@example.com",
            None,
        ).token
        # Another demo for the accessibility sweep (portal.spec.ts), so it reads every page as
        # the demo first shows it: its manager, an owner and a tenant.
        sweep = demo.build(app, time_zone="UTC")
        # Its housing authority's page, which no list opens (ADR 0010 phase 3, part O).
        (authority,) = app.execute(
            "SELECT id FROM trust_housing_authorities WHERE pmc_id = %s", (sweep.pmc_id,)
        ).fetchone()
        seeded["accessibility"] = {
            "pmc_id": str(sweep.pmc_id),
            "authority": str(authority),
            **{
                who: accounts.create_invite(
                    app, sweep.pmc_id, kind, person, f"a11y-{who}.{tag}@example.com", None
                ).token
                for who, kind, person in (
                    ("manager", "staff", sweep.manager),
                    ("owner", "owner", sweep.owners["Demo Owner A"]),
                    ("tenant", "tenant", sweep.tenants["Taylor Demo"]),
                )
            },
        }
        seeded["features"] = {name: feature_pmc(app, tag, name) for name in FEATURES}
        autopay_saved_before(app, seeded["features"]["autopay"]["pmc_id"])
        draws_prepared(app, seeded["features"]["payouts"]["pmc_id"])
        payouts_to_come_back(app, seeded["features"]["payout-returns"]["pmc_id"])
        for name in ("rent", "rent-terms"):
            rent_posted_on_the_first(app, seeded["features"][name]["pmc_id"])
        rent_past_due(app, seeded["features"]["reminders"]["pmc_id"])
        package_paid_and_fees_taken_out(app, seeded["features"]["company-fees-back"]["pmc_id"])
        seeded["features"]["drafts"]["ids"] = drafts_named(
            app, seeded["features"]["drafts"]["pmc_id"]
        )
        backups_stopped(seeded["features"]["staff-reinvite"]["pmc_id"])
        # Year close: books as of this year's first day, so last year's November is approved and
        # its December waits for approval in each trust bank account, whatever the day today.
        seeded["features"]["year-close"] = feature_pmc(
            app, tag, "year-close", today=date(datetime.now(UTC).year, 1, 1)
        )
        # A month of a company, start to end (frontend/e2e/journey.spec.ts), on books of its own:
        # the manager does the month's work, the bookkeeper prepares its month-end and the manager
        # approves it; an owner, two tenants, an applicant and a vendor play their parts.
        seeded["journey"] = feature_pmc(app, tag, "journey")
    print(json.dumps(seeded))


def autopay_saved_before(app: psycopg.Connection[Any], pmc_id: str) -> None:
    """The autopay feature's PMC takes payments online, and Drew Sample's autopay of their lease
    (the balance due, up to $2,000.00) had its bank account saved 40 days ago, so this month's
    rent due day falls after it and Run rent now starts its payment."""
    app.execute(
        "INSERT INTO trust_payment_settings (pmc_id, online, ach_fee_payer)"
        " VALUES (%s, true, 'company')",
        (pmc_id,),
    )
    lease, tenant = app.execute(
        "SELECT lt.lease_id, lt.tenant_id FROM trust_lease_tenants AS lt"
        " JOIN trust_tenants AS t ON t.id = lt.tenant_id"
        " WHERE t.pmc_id = %s AND t.display_name = 'Drew Sample'",
        (pmc_id,),
    ).fetchone()
    autopay = app.execute(
        "INSERT INTO trust_autopay (pmc_id, lease_id, tenant_id, rule, amount, partner)"
        " VALUES (%s, %s, %s, 'balance', 2000, 'fake') RETURNING id",
        (pmc_id, lease, tenant),
    ).fetchone()[0]
    app.execute(
        "INSERT INTO trust_autopay_accounts (pmc_id, autopay_id, partner_customer, partner_method,"
        " label, partner_event, saved_at) VALUES (%s, %s, 'fake_cus_seed', 'fake_pm_seed',"
        " 'Test bank ••••0000', 'fake_saved_seed', %s)",
        (pmc_id, autopay, datetime.now(UTC) - timedelta(days=40)),
    )


def rent_posted_on_the_first(app: psycopg.Connection[Any], pmc_id: str) -> None:
    """The night of this month's first day posted the month's rent and monthly charges then, as
    the nightly run does (PMS_NIGHTLY is off for the tests), naming nobody. So Run rent now in the
    rent features charges the late fees of rents whose grace really ran out: a rent it charges
    itself takes its grace from today (docs/edge-cases.md D-083)."""
    first = datetime.now(UTC).date().replace(day=1)
    app.execute("SELECT trust_run_rent(%s, %s, %s)", (pmc_id, first, first))


def draws_prepared(app: psycopg.Connection[Any], pmc_id: str) -> None:
    """The payouts feature's PMC: Demo Owner A sent $400.00 for Birch Flats and Demo Owner B
    $300.00 for Aspen Row, its draw day came this month (today, or the 28th), and the nightly
    run prepared the owners' draws, which wait for staff on Pay owners."""
    today = datetime.now(UTC).date()
    for owner, place, amount in (
        ("Demo Owner A", "Birch Flats", "400.00"),
        ("Demo Owner B", "Aspen Row", "300.00"),
    ):
        account = app.execute(
            "SELECT a.ledger_account_id FROM trust_ledger_accounts AS a"
            " JOIN trust_owners AS o ON o.id = a.owner_id"
            " JOIN trust_properties AS p ON p.id = a.property_id"
            " WHERE a.pmc_id = %s AND o.display_name = %s AND p.display_name = %s",
            (pmc_id, owner, place),
        ).fetchone()[0]
        app.execute(
            "SELECT trust_record_owner_contribution(%s, %s, %s, %s, %s, %s)",
            (pmc_id, account, f"seed-{place}", amount, datetime.now(UTC), "For the draw"),
        )
    app.execute(
        "INSERT INTO trust_owner_draw_settings (pmc_id, draw_day) VALUES (%s, %s)",
        (pmc_id, min(today.day, 28)),
    )
    app.execute("SELECT trust_prepare_owner_draws(%s, %s)", (pmc_id, today))


def package_paid_and_fees_taken_out(app: psycopg.Connection[Any], pmc_id: str) -> None:
    """The company-fees-back feature's PMC (docs/edge-cases.md M-153): Drew Sample's lease owes a
    $30.00 resident benefit package every month, which the company keeps; this month's was
    charged on the first and paid in full, and then the company took its fees out of trust. So
    when the lease ends early this month, what the company owes back waits for its own deposit."""
    first = datetime.now(UTC).date().replace(day=1)
    lease = app.execute(
        "SELECT lt.lease_id FROM trust_lease_tenants AS lt"
        " JOIN trust_tenants AS t ON t.id = lt.tenant_id"
        " WHERE t.pmc_id = %s AND t.display_name = 'Drew Sample'",
        (pmc_id,),
    ).fetchone()[0]
    kind = app.execute(
        "SELECT id FROM trust_charge_types WHERE pmc_id = %s"
        " AND trust_charge_type_name(id) = 'Resident benefit package'",
        (pmc_id,),
    ).fetchone()[0]
    recurring = app.execute(
        "INSERT INTO trust_recurring_charges (pmc_id, lease_id, kind, amount, memo, starts_on,"
        " charge_type_id) VALUES (%s, %s, 'fee', 30.00, 'Resident benefit package', %s, %s)"
        " RETURNING id",
        (pmc_id, lease, first, kind),
    ).fetchone()[0]
    charge = app.execute(
        "INSERT INTO trust_charges (pmc_id, lease_id, due_on, kind, amount, memo,"
        " recurring_charge_id) VALUES (%s, %s, %s, 'fee', 30.00, 'Resident benefit package', %s)"
        " RETURNING id",
        (pmc_id, lease, first, recurring),
    ).fetchone()[0]
    with app.transaction():
        paid = rent.record_payment(
            app,
            uuid.UUID(pmc_id),
            lease,
            uuid.uuid4(),
            Decimal("30.00"),
            first,
            "Check 3030",
            method="check",
            chosen=[(charge, Decimal("30.00"))],
        )
    bank = app.execute(
        "SELECT a.bank_account_id FROM pgledger_transfers AS t"
        " JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id"
        " WHERE t.id = %s",
        (paid.transfers[0],),
    ).fetchone()[0]
    app.execute("SELECT trust_withdraw_pmc_fees(%s, %s, 'seed-fees', NULL, now())", (pmc_id, bank))


def payouts_to_come_back(app: psycopg.Connection[Any], pmc_id: str) -> None:
    """The payout-returns feature's PMC (docs/edge-cases.md P-115, P-116, P-121), as of today:
    Demo Owner A was paid $400.00 for Birch Flats by ACH; Demo Owner B $200.00 for Aspen Row by
    check 6001 from a run whose checks the PMS printed; and Demo Plumbing Co's bill PLB-R1 of
    $120.00 for Cedar House was paid by ACH and PLB-R2 of $80.00 by check 5900, a number from before
    the account's checks were printed. Each owner sent the money in first."""
    today = datetime.now(UTC)

    def account(owner: str, place: str) -> str:
        return app.execute(
            "SELECT a.ledger_account_id FROM trust_ledger_accounts AS a"
            " JOIN trust_owners AS o ON o.id = a.owner_id"
            " JOIN trust_properties AS p ON p.id = a.property_id"
            " WHERE a.pmc_id = %s AND o.display_name = %s AND p.display_name = %s",
            (pmc_id, owner, place),
        ).fetchone()[0]

    def way(transfer: str, method: str, number: str | None = None) -> None:
        app.execute(
            "INSERT INTO trust_payout_methods (pmc_id, transfer_id, method, check_number)"
            " VALUES (%s, %s, %s, %s)",
            (pmc_id, transfer, method, number),
        )

    def draw(owner: str, place: str, amount: str) -> str:
        key = f"seed-draw-{place}"
        app.execute(
            "SELECT trust_record_owner_contribution(%s, %s, %s, %s, %s, %s)",
            (pmc_id, account(owner, place), f"seed-in-{place}", amount, today, "For the draw"),
        )
        app.execute(
            "SELECT trust_draw_owner(%s, %s, %s, %s, %s)",
            (pmc_id, account(owner, place), key, amount, today),
        )
        return app.execute(
            "SELECT transfer_id FROM trust_owner_draws WHERE pmc_id = %s AND request_key = %s",
            (pmc_id, key),
        ).fetchone()[0]

    way(draw("Demo Owner A", "Birch Flats", "400.00"), "EFT")
    by_check = draw("Demo Owner B", "Aspen Row", "200.00")
    way(by_check, "check", "6001")
    bank = app.execute(
        "SELECT bank_account_id FROM trust_ledger_accounts WHERE ledger_account_id = %s",
        (account("Demo Owner B", "Aspen Row"),),
    ).fetchone()[0]
    app.execute(
        "INSERT INTO trust_bank_payout_settings (pmc_id, bank_account_id, first_check_number)"
        " VALUES (%s, %s, 6001)",
        (pmc_id, bank),
    )
    run = app.execute(
        "INSERT INTO trust_payout_runs (pmc_id, bank_account_id, kind, method, paid_on, request_id)"
        " VALUES (%s, %s, 'owners', 'check', %s, gen_random_uuid()) RETURNING id",
        (pmc_id, bank, today.date()),
    ).fetchone()[0]
    owner_b = app.execute(
        "SELECT id FROM trust_owners WHERE pmc_id = %s AND display_name = 'Demo Owner B'", (pmc_id,)
    ).fetchone()[0]
    app.execute(
        "INSERT INTO trust_payout_run_items (run_id, pmc_id, transfer_id, owner_id)"
        " VALUES (%s, %s, %s, %s)",
        (run, pmc_id, by_check, owner_b),
    )
    cedar = account("Demo Owner A", "Cedar House")
    app.execute(
        "SELECT trust_record_owner_contribution(%s, %s, 'seed-in-bill', 200.00, %s,"
        " 'For the bills')",
        (pmc_id, cedar, today),
    )
    vendor = app.execute(
        "SELECT id FROM trust_vendors WHERE pmc_id = %s AND display_name = 'Demo Plumbing Co'",
        (pmc_id,),
    ).fetchone()[0]
    for reference, amount, method, number in (
        ("PLB-R1", "120.00", "EFT", None),
        ("PLB-R2", "80.00", "check", "5900"),
    ):
        bill = app.execute(
            "INSERT INTO trust_bills (pmc_id, vendor_id, ledger_account_id, reference, bill_date,"
            " due_on, amount, memo) VALUES (%s, %s, %s, %s, %s, %s, %s, 'Drain') RETURNING id",
            (pmc_id, vendor, cedar, reference, today.date(), today.date(), amount),
        ).fetchone()[0]
        app.execute(
            "INSERT INTO trust_bill_approvals (pmc_id, bill_id, approved_on, approved_by)"
            " VALUES (%s, %s, %s, 'Demo Owner A')",
            (pmc_id, bill, today.date()),
        )
        paid = app.execute(
            "SELECT trust_pay_bill_part(%s, %s, %s, %s, %s)",
            (pmc_id, bill, amount, f"seed-pay-{reference}", today),
        ).fetchone()[0]
        way(paid, method, number)


def rent_past_due(app: psycopg.Connection[Any], pmc_id: str) -> None:
    """The reminders feature's PMC: Drew Sample's lease owes $1,180.00 of rent due ten days ago,
    whatever the day today, and Drew has an email on file, so the Dashboard's Send reminder has
    someone to write to."""
    lease, tenant = app.execute(
        "SELECT lt.lease_id, lt.tenant_id FROM trust_lease_tenants AS lt"
        " JOIN trust_tenants AS t ON t.id = lt.tenant_id"
        " WHERE t.pmc_id = %s AND t.display_name = 'Drew Sample'",
        (pmc_id,),
    ).fetchone()
    app.execute(
        "INSERT INTO trust_charges (pmc_id, lease_id, due_on, kind, amount)"
        " VALUES (%s, %s, %s, 'rent', 1180.00)",
        (pmc_id, lease, datetime.now(UTC).date() - timedelta(days=10)),
    )
    app.execute(
        "INSERT INTO trust_contacts (pmc_id, tenant_id, email) VALUES (%s, %s, %s)",
        (pmc_id, tenant, "drew.sample.reminders@example.com"),
    )


def drafts_named(app: psycopg.Connection[Any], pmc_id: str) -> dict[str, str]:
    """The drafts feature's PMC (ADR 0011): the ids the software names its drafts by, which it
    would read through the API, and an email on file for Drew Sample, whom one draft writes to."""
    tenant = app.execute(
        "SELECT id FROM trust_tenants WHERE pmc_id = %s AND display_name = 'Drew Sample'", (pmc_id,)
    ).fetchone()[0]
    prop = app.execute(
        "SELECT id FROM trust_properties WHERE pmc_id = %s AND display_name = 'Aspen Row'",
        (pmc_id,),
    ).fetchone()[0]
    app.execute(
        "INSERT INTO trust_contacts (pmc_id, tenant_id, email) VALUES (%s, %s, %s)",
        (pmc_id, tenant, "drew.sample.drafts@example.com"),
    )
    return {"drew": str(tenant), "aspen_row": str(prop)}


def backups_stopped(pmc_id: str) -> None:
    """The backup service's last good dump two days ago and a failure since (H-031), written as
    the backup service writes them, as the database's owner: the Dashboard tells the admins."""
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as owner:
        owner.execute(
            "INSERT INTO trust_backup_runs (pmc_id, ok, detail, finished_at) VALUES"
            " (%s, true, 'pms-synthetic.dump, made and read back', now() - interval '50 hours'),"
            " (%s, false, 'the backup failed: its reason is in the backup service''s log',"
            "  now() - interval '2 hours')",
            (pmc_id, pmc_id),
        )


# The feature tests (frontend/e2e/features.spec.ts), each on a demo PMC of its own.
FEATURES = (
    "rent",
    "recurring",
    "bills",
    "bill-payments",
    "recurring-bills",
    "owners",
    "roles",
    "owner-portal",
    "tenant-portal",
    "listings",
    "downloads",
    "move-out",
    "switching",
    "documents",
    "setup",
    "expenses",
    "budgets",
    "custom-roles",
    "journal",
    "vendors",
    "inspections",
    "company-fees",
    "cutover-bills",
    "signers",
    "rent-changes",
    "rent-terms",
    "renters-insurance",
    "rentals",
    "people",
    "general-ledger",
    "maintenance-pages",
    "groups",
    "company",
    "email",
    "automatic-email",
    "rent-in",
    "waive",
    "lease-people",
    "rent-due-day",
    "owner-fees",
    "company-covers",
    "company-fees-back",
    "prepaid-rent",
    "shared-bills",
    "ownership",
    "housing-assistance",
    "utility-billing",
    "emergencies",
    "recurring-work-orders",
    "vendor-links",
    "listing-photos",
    "leads",
    "screening-criteria",
    "lease-transfers",
    "calendar",
    "own-contact",
    "charge-types",
    "chart-of-accounts",
    "unapplied-cash",
    "owner-held-deposits",
    "phone",
    "quickbooks",
    "two-homes",
    "history",
    "switching-balances",
    "assistance-compliance",
    "property-addresses",
    "vendor-archive",
    "payment-files",
    "notice-templates",
    "lease-templates",
    "deposit-interest",
    "tax-credit",
    "unit-details",
    "online-payments",
    "owners-pay-online",
    "refunds",
    "autopay",
    "payouts",
    "payout-returns",
    "statement-removals",
    "receive-payment",
    "tax-ids",
    "ai-keys",
    "drafts",
    "events",
    "mcp",
    "reminders",
    "owner-portal-two",
    "portal-messages",
    "move-out-notice",
    "announcements",
    "tenant-uploads",
    "ledger-sources",
    "request-details",
    "signup-phone",
    "payment-keys",
    "stripe-connect",
    "time-zone",
    "portal-two-step",
    "commercial-leases",
    "logins-back",
    "staff-reinvite",
    "company-logins",
)


def feature_pmc(
    app: psycopg.Connection[Any], tag: str, name: str, today: date | None = None
) -> dict[str, Any]:
    """A demo PMC's books (as of today, or another day) and invites (with their emails) for its
    people: the manager (admin, approve, disburse), the bookkeeper (no role), both owners and two
    tenants."""
    made = demo.books(app, today, "UTC")
    people = {
        "manager": ("staff", made.manager),
        "bookkeeper": ("staff", made.bookkeeper),
        "owner_a": ("owner", made.owners["Demo Owner A"]),
        "owner_b": ("owner", made.owners["Demo Owner B"]),
        "taylor": ("tenant", made.tenants["Taylor Demo"]),
        "drew": ("tenant", made.tenants["Drew Sample"]),
    }
    emails = {who: f"{name}-{who}.{tag}@example.com" for who in people}
    invites = {
        who: accounts.create_invite(app, made.pmc_id, kind, person, emails[who], None).token
        for who, (kind, person) in people.items()
    }
    return {"pmc_id": str(made.pmc_id), "emails": emails, **invites}


if __name__ == "__main__":
    main()
