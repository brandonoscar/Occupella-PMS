"""The exact privileges of the app role, and of a role nobody granted anything.

Money can only move through the ledger functions, so trust_app's grants are a money guard. This
pins them down completely: any grant added, dropped or widened by a migration fails here.
`pms_nobody` stands in for any other role on the server (PUBLIC), such as a Supabase `anon`.

trust_ai_agent, the role behind the API key Occupella will hold, reads what trust_app reads and
runs the reports: it can't call a function that writes (the AI never moves money), and its one
write is AI_WRITES, a draft proposed for staff to decide (ADR 0011). The one exception to what it
reads is AI_NEVER_READS: who can sign in, sessions and credentials, rental
applicants with their screenings, and the files of documents. Their copies in the audit log are
hidden from it too, by the log's row-level security.

Every table, view and function in the schema is pinned, not just the ones that exist today:
test_every_relation_and_function_is_pinned fails on a new one until it is listed here, so no
migration adds one without deciding who may use it. That matters most for functions, because
Postgres lets PUBLIC call a new function unless the migration revokes it.
"""

import psycopg
import pytest
from helpers import NOT_FROM_AN_EXTENSION

TABLES = {
    "pgledger_accounts": {"SELECT"},
    "pgledger_transfers": {"SELECT"},
    "pgledger_entries": {"SELECT"},
    "pgledger_accounts_view": {"SELECT"},
    "pgledger_transfers_view": {"SELECT"},
    "pgledger_entries_view": {"SELECT"},
    "trust_pmcs": {"SELECT", "INSERT"},
    "trust_bank_accounts": {"SELECT", "INSERT"},
    "trust_owners": {"SELECT", "INSERT"},
    "trust_properties": {"SELECT", "INSERT"},
    "trust_tenants": {"SELECT", "INSERT"},
    "trust_vendors": {"SELECT", "INSERT"},
    "trust_ledger_accounts": {"SELECT"},
    "trust_idempotency_keys": set(),  # only trust_post_transfers reads and writes it
    "trust_reconciliations": {"SELECT"},  # written only by trust_approve_reconciliation
    "trust_units": {"SELECT", "INSERT"},
    "trust_leases": {"SELECT"},  # written only by trust_open_lease and trust_end_lease
    "trust_lease_tenants": {"SELECT"},  # written only by trust_open_lease
    "trust_charges": {"SELECT", "INSERT"},
    "trust_charge_waivers": {"SELECT", "INSERT"},
    "trust_charge_payments": {"SELECT"},  # written only by trust_apply_payment
    "trust_payment_reversals": {"SELECT"},  # written only by trust_reverse_payment
    "trust_management_agreements": {"SELECT", "INSERT"},
    "trust_management_fees": {"SELECT"},  # written only by trust_post_management_fee
    "trust_leasing_fees": {"SELECT"},  # written only by trust_post_leasing_fee
    "trust_owner_draws": {"SELECT"},  # written only by trust_draw_owner
    "trust_pmc_fee_withdrawals": {"SELECT"},  # written only by trust_withdraw_pmc_fees
    "trust_bills": {"SELECT", "INSERT"},
    "trust_bill_approvals": {"SELECT", "INSERT"},
    "trust_bill_declines": {"SELECT", "INSERT"},
    "trust_emails": {"SELECT", "INSERT"},
    "trust_email_deliveries": {"SELECT", "INSERT"},
    "trust_email_settings": {"SELECT", "INSERT"},
    "trust_owner_approval_settings": {"SELECT", "INSERT"},
    "trust_payment_instructions": {"SELECT", "INSERT"},
    # A company's status, set by the server's operator with pms.admin (migration 20261105000100).
    "trust_company_statuses": {"SELECT", "INSERT"},
    "trust_bill_payments": {"SELECT"},  # written only by trust_set_aside_bill, trust_pay_bill
    "trust_work_orders": {"SELECT", "INSERT"},
    "trust_work_order_steps": {"SELECT", "INSERT"},
    "trust_work_order_details": {"SELECT", "INSERT"},
    "trust_late_fee_policies": {"SELECT", "INSERT"},
    "trust_late_fees": {"SELECT"},  # written only by trust_assess_late_fees
    # Rents a rent run charged after their due day (D-083): written only by
    # trust_note_rents_charged_late, as the owner.
    "trust_rents_charged_late": {"SELECT"},
    "trust_nsf_fee_policies": {"SELECT", "INSERT"},
    "trust_nsf_fees": {"SELECT"},  # written only by trust_charge_nsf_fee
    "trust_opening_balances": {"SELECT"},  # written only by trust_post_opening_balances
    "trust_staff": {"SELECT", "INSERT"},
    "trust_audit_log": {"SELECT"},  # written only by the trust_audit trigger
    "trust_audit_log_id_seq": set(),  # the log's ids; only the trigger draws them
    "trust_payment_holds": {"SELECT", "INSERT"},
    "trust_payment_hold_releases": {"SELECT", "INSERT"},
    "trust_payment_hold_allowances": {"SELECT", "INSERT"},
    "trust_owner_contributions": {"SELECT"},  # written only by trust_record_owner_contribution
    "trust_recurring_bills": {"SELECT", "INSERT"},
    "trust_recurring_bill_ends": {"SELECT", "INSERT"},
    "trust_recurring_charges": {"SELECT", "INSERT"},
    "trust_recurring_charge_ends": {"SELECT", "INSERT"},
    "trust_vendor_payments_carried_over": {"SELECT", "INSERT"},
    # Logins (the API writes them; UPDATE only on the columns in COLUMN_UPDATES).
    "trust_logins": {"SELECT", "INSERT"},
    "trust_invites": {"SELECT", "INSERT"},
    "trust_sessions": {"SELECT", "INSERT"},
    # When each session was last used, for the idle timeout (migration 20261105000200).
    "trust_session_activity": {"SELECT", "INSERT"},
    "trust_login_secrets": {"SELECT", "INSERT"},
    # Maintenance requests: tenants file them through the API, staff link a work order.
    "trust_maintenance_requests": {"SELECT", "INSERT"},
    "trust_maintenance_request_work_orders": {"SELECT", "INSERT"},
    # A request its tenant took back, and a tenant's notes on an open one (fix-list item 12).
    "trust_maintenance_request_cancellations": {"SELECT", "INSERT"},
    "trust_maintenance_request_notes": {"SELECT", "INSERT"},
    # A tenant's or an owner's phone and answer to "OK to text me" at sign-up (fix-list item 14).
    "trust_text_consents": {"SELECT", "INSERT"},
    "trust_payment_keys": {"SELECT", "INSERT"},
    # Rental applications: applicants apply through the API, staff screen and decide.
    "trust_application_links": {"SELECT", "INSERT"},
    "trust_application_link_closings": {"SELECT", "INSERT"},
    "trust_listings": {"SELECT", "INSERT"},
    # Expense accounts (migration 0052): staff add accounts and put bills in them; a bill's
    # latest row is its account, so a correction is an insert too. The ids order the rows.
    "trust_expense_accounts": {"SELECT", "INSERT"},
    "trust_charge_types": {"SELECT", "INSERT"},
    # The chart of accounts (migrations 20261106000205 to 20261106000220): an account's code, an
    # expense account's or charge type's name, whether it is archived, and who keeps a type's
    # fees, each the latest row holding, so a change is an insert. The ids order the rows.
    "trust_account_codes": {"SELECT", "INSERT"},
    "trust_account_codes_id_seq": set(),
    "trust_expense_account_names": {"SELECT", "INSERT"},
    "trust_expense_account_names_id_seq": set(),
    "trust_charge_type_names": {"SELECT", "INSERT"},
    "trust_charge_type_names_id_seq": set(),
    "trust_expense_account_archivals": {"SELECT", "INSERT"},
    "trust_expense_account_archivals_id_seq": set(),
    "trust_charge_type_archivals": {"SELECT", "INSERT"},
    "trust_charge_type_archivals_id_seq": set(),
    "trust_charge_type_payees": {"SELECT", "INSERT"},
    "trust_charge_type_payees_id_seq": set(),
    # Unapplied cash (migration 20261106000240): staff record a receipt and its application to a
    # lease; a refund is written only by trust_refund_unapplied_cash, a payout.
    "trust_unapplied_receipts": {"SELECT", "INSERT"},
    "trust_unapplied_applications": {"SELECT", "INSERT"},
    "trust_unapplied_refunds": {"SELECT"},
    # Unapplied cash recorded as an owner's contribution (migration 20261116000210): written only
    # by trust_contribute_unapplied_cash.
    "trust_unapplied_contributions": {"SELECT"},
    # Deposits the owner holds, outside trust (migration 20261106000241), and what the owner did
    # with each at move-out: records the app writes; no money moves.
    "trust_owner_held_deposits": {"SELECT", "INSERT"},
    "trust_owner_held_deposit_outcomes": {"SELECT", "INSERT"},
    # The company's cover of an owner's shortfall when a payment bounced, and the owner paying it
    # back (migration 20261115000100): written only by trust_cover_returned_payment and
    # trust_repay_company_advance.
    "trust_company_advances": {"SELECT"},
    # What the company gave back of a fee it keeps, a lease end's credit of it paid out as prepaid
    # rent (migration 20261116000220): written only by trust_give_back_company_fees.
    "trust_company_fee_givebacks": {"SELECT"},
    "trust_company_advance_repayments": {"SELECT"},
    # Refunds of payments online (migration 20261116000100): staff's request, or one the partner
    # reports, and what the partner said became of it, each an insert; the money moves only
    # through trust_post_transfers and trust_reverse_payment.
    "trust_refunds": {"SELECT", "INSERT"},
    "trust_refund_outcomes": {"SELECT", "INSERT"},
    # A payout whose money came back, and a check voided (migration 20261116000400): written
    # only by trust_return_payout and trust_void_check.
    "trust_payout_returns": {"SELECT"},
    "trust_check_voids": {"SELECT"},
    # QuickBooks names (migration 0102): staff name a ledger account for QuickBooks; the latest
    # row holds, so a change is an insert. The ids order the rows.
    "trust_quickbooks_accounts": {"SELECT", "INSERT"},
    "trust_quickbooks_accounts_id_seq": set(),
    "trust_bill_expense_accounts": {"SELECT", "INSERT"},
    "trust_bill_expense_accounts_id_seq": set(),
    "trust_bill_splits": {"SELECT", "INSERT"},
    "trust_bill_splits_id_seq": set(),
    "trust_recurring_bill_expense_accounts": {"SELECT", "INSERT"},
    "trust_recurring_bill_expense_accounts_id_seq": set(),
    # Journal entries (migration 0053): written only by their three functions, so a posting is
    # always proposed by one staff member and posted by another.
    "trust_journal_entries": {"SELECT"},
    "trust_journal_entry_lines": {"SELECT"},
    "trust_journal_entry_decisions": {"SELECT"},
    # Budgets (migration 0055): staff enter a month's budget; a change is a new row, so the
    # latest row is the budget and nothing is updated. The ids order the rows.
    "trust_budgets": {"SELECT", "INSERT"},
    "trust_budgets_id_seq": set(),
    # Custom roles (migration 0057): an admin's inserts; the latest row of each holds, so a
    # change is an insert too. The ids order the rows.
    "trust_custom_roles": {"SELECT", "INSERT"},
    "trust_custom_role_areas": {"SELECT", "INSERT"},
    "trust_custom_role_areas_id_seq": set(),
    "trust_staff_custom_roles": {"SELECT", "INSERT"},
    "trust_staff_custom_roles_id_seq": set(),
    # Vendor insurance and inspections (migration 0058): staff record them; a renewal or a
    # redone inspection is a new row.
    "trust_vendor_insurance": {"SELECT", "INSERT"},
    "trust_vendor_profiles": {"SELECT", "INSERT"},
    "trust_account_signers": {"SELECT", "INSERT"},
    "trust_rent_changes": {"SELECT", "INSERT"},
    "trust_renters_insurance_terms": {"SELECT", "INSERT"},
    "trust_renters_insurance": {"SELECT", "INSERT"},
    "trust_archivals": {"SELECT", "INSERT"},
    "trust_contacts": {"SELECT", "INSERT"},
    "trust_company_profiles": {"SELECT", "INSERT"},
    # Property groups (migration 0065): a group is renamed (UPDATE of display_name only), a
    # property joins or leaves it by an insert.
    "trust_property_groups": {"SELECT", "INSERT"},
    "trust_property_group_members": {"SELECT", "INSERT"},
    # Notes (migration 0066): written once each; a correction is a new note.
    "trust_notes": {"SELECT", "INSERT"},
    # Rent runs (migration 0067): recorded by trust_run_rent, which runs with the app's grants.
    "trust_rent_runs": {"SELECT", "INSERT"},
    # How a payout was sent (migration 0068): recorded once each, never changed.
    "trust_payout_methods": {"SELECT", "INSERT"},
    "trust_inspections": {"SELECT", "INSERT"},
    "trust_inspection_items": {"SELECT", "INSERT"},
    "trust_listing_removals": {"SELECT", "INSERT"},
    "trust_lease_end_adjustments": {"SELECT"},  # written only by trust_end_lease
    "trust_applications": {"SELECT", "INSERT"},
    "trust_applicants": {"SELECT", "INSERT"},
    "trust_screenings": {"SELECT", "INSERT"},
    "trust_application_decisions": {"SELECT", "INSERT"},
    "trust_adverse_actions": {"SELECT", "INSERT"},
    "trust_application_withdrawals": {"SELECT", "INSERT"},
    "trust_lease_offer_charges": {"SELECT", "INSERT"},
    "trust_lease_offer_voids": {"SELECT", "INSERT"},
    # Lease offers: staff offer and send them, the partner's signatures are recorded.
    "trust_lease_offers": {"SELECT", "INSERT"},
    "trust_lease_offer_signers": {"SELECT", "INSERT"},
    "trust_signature_requests": {"SELECT", "INSERT"},
    "trust_signatures": {"SELECT", "INSERT"},
    "trust_lease_offer_completions": {"SELECT"},  # written only by trust_complete_lease_offer
    # Bank statements: staff import them; matches are written only by their functions.
    "trust_bank_statements": {"SELECT", "INSERT"},
    "trust_bank_statement_lines": {"SELECT", "INSERT"},
    # A statement imported by mistake, removed (migration 20261116000410): staff record it.
    "trust_bank_statement_removals": {"SELECT", "INSERT"},
    "trust_bank_matches": {"SELECT"},
    "trust_bank_match_lines": {"SELECT"},
    "trust_bank_match_transfers": {"SELECT"},
    "trust_bank_deposits": {"SELECT", "INSERT"},
    "trust_bank_deposit_items": {"SELECT", "INSERT"},
    "trust_bank_unmatches": {"SELECT"},
    # The switching tool: items carried over and the sign-off; their matches by function only.
    "trust_cutover_items": {"SELECT", "INSERT"},
    "trust_cutover_signoffs": {"SELECT", "INSERT"},
    "trust_bank_match_cutover_items": {"SELECT"},
    # Staff roles: an admin changes them with inserts (the trigger refuses anyone else);
    # month-end preparations are written only by trust_prepare_bank_reconciliation.
    "trust_staff_roles": {"SELECT", "INSERT"},
    "trust_reconciliation_preparations": {"SELECT"},
    # Deposits returned at move-out: written only by trust_return_deposit.
    "trust_deposit_returns": {"SELECT"},
    "trust_deposit_return_lines": {"SELECT"},
    # Documents: staff upload and remove them with inserts; the triggers keep them whole.
    "trust_documents": {"SELECT", "INSERT"},
    "trust_document_files": {"SELECT", "INSERT"},
    "trust_document_removals": {"SELECT", "INSERT"},
    # A tenant leaving a lease: written only by trust_remove_lease_tenant. Who else lives there,
    # guarantors and lease-break fee terms: staff add them with inserts; a removal is a row.
    "trust_lease_departures": {"SELECT"},
    # A lease's tenants moving to another unit: written only by trust_transfer_lease (0091).
    "trust_lease_transfers": {"SELECT"},
    "trust_lease_occupants": {"SELECT", "INSERT"},
    "trust_lease_pets": {"SELECT", "INSERT"},
    "trust_lease_vehicles": {"SELECT", "INSERT"},
    "trust_lease_guarantors": {"SELECT", "INSERT"},
    "trust_lease_household_removals": {"SELECT", "INSERT"},
    "trust_lease_break_fees": {"SELECT", "INSERT"},
    # A lease's rent due day from a month: staff record it with an insert (migration 0081).
    "trust_rent_due_days": {"SELECT", "INSERT"},
    "trust_management_fee_settings": {"SELECT", "INSERT"},
    "trust_prepaid_rent_settings": {"SELECT", "INSERT"},
    "trust_owner_fees": {"SELECT"},  # written only by trust_take_owner_fee
    # One invoice shared across properties: staff enter it and its parts with inserts, and a
    # markup on a bill too; the markup taken is written only by trust_set_aside_bill
    # (migration 0083).
    "trust_shared_bills": {"SELECT", "INSERT"},
    "trust_shared_bill_parts": {"SELECT", "INSERT"},
    "trust_bill_markups": {"SELECT", "INSERT"},
    "trust_bill_markup_fees": {"SELECT"},
    # A property's ownership shares from a day: staff record them and their lines with inserts
    # (migration 0094).
    "trust_ownership_shares": {"SELECT", "INSERT"},
    "trust_ownership_share_lines": {"SELECT", "INSERT"},
    # Housing authorities, a lease's assistance from a month, and what an authority owes: staff
    # add them with inserts, and the rent run splits each month's part with one (migration 0095).
    # An authority's payments are written only by trust_apply_assistance_payment.
    "trust_housing_authorities": {"SELECT", "INSERT"},
    "trust_rent_assistance": {"SELECT", "INSERT"},
    "trust_assistance_charges": {"SELECT", "INSERT"},
    "trust_assistance_payments": {"SELECT"},
    # An authority's late fee terms, inserted by staff; its returned payments, written only by
    # trust_reverse_assistance_payment (migration 0116).
    "trust_authority_late_fees": {"SELECT", "INSERT"},
    "trust_assistance_payment_reversals": {"SELECT"},
    # Utility billing (migration 0096): staff record units' square feet, a property's plans and
    # which utilities a lease is billed for; bills and their shares are written only by
    # trust_bill_back_utility, with the lease charges they make.
    "trust_unit_areas": {"SELECT", "INSERT"},
    "trust_utility_plans": {"SELECT", "INSERT"},
    "trust_lease_utilities": {"SELECT", "INSERT"},
    "trust_utility_bills": {"SELECT"},
    "trust_utility_shares": {"SELECT"},
    "trust_on_call_staff": {"SELECT", "INSERT"},
    "trust_recurring_work_orders": {"SELECT", "INSERT"},
    "trust_recurring_work_order_ends": {"SELECT", "INSERT"},
    "trust_vendor_links": {"SELECT", "INSERT"},
    "trust_vendor_link_revocations": {"SELECT", "INSERT"},
    # E-signing on the PMS's own page (migration 0097): a signer's links, what they did through
    # one and their signature's evidence, each written by the app as it happens.
    "trust_signing_links": {"SELECT", "INSERT"},
    "trust_signing_events": {"SELECT", "INSERT"},
    "trust_signature_evidence": {"SELECT", "INSERT"},
    # Calendar feeds (migration 0098): a person's link, kept as its SHA-256, and taking it back.
    "trust_calendar_feeds": {"SELECT", "INSERT"},
    "trust_calendar_feed_revocations": {"SELECT", "INSERT"},
    "trust_leads": {"SELECT", "INSERT"},
    "trust_screening_criteria": {"SELECT", "INSERT"},
    "trust_lead_closings": {"SELECT", "INSERT"},
    "trust_showings": {"SELECT", "INSERT"},
    "trust_showing_outcomes": {"SELECT", "INSERT"},
    # A tenant's records at other properties, the same person (migration 0105).
    "trust_tenant_links": {"SELECT", "INSERT"},
    # A link taken back (docs/edge-cases.md U-099): staff insert it; it names who.
    "trust_tenant_unlinks": {"SELECT", "INSERT"},
    # Each lease the switching tool brought in, the day it came (migration 20261115000220, M-152).
    "trust_switched_leases": {"SELECT", "INSERT"},
    # A login linked to the person a host app signs in (docs/adr/0013-sign-in-through-a-host.md):
    # the app inserts it at that sign-in, through an owner's or a tenant's invite or a staff
    # member's first sign-in.
    "trust_external_identities": {"SELECT", "INSERT"},
    # Logins brought back, and staff invited again by two admins (migration 20261116000500):
    # each an admin's insert, which the database checks.
    "trust_login_enablings": {"SELECT", "INSERT"},
    "trust_staff_invite_requests": {"SELECT", "INSERT"},
    "trust_staff_invite_approvals": {"SELECT", "INSERT"},
    # Each daily backup's result (migration 20261116000510): written by the backup service as the
    # database's owner; the app reads it for the Dashboard and the admins' email.
    "trust_backup_runs": {"SELECT"},
    # Years closed (migration 0106): written only by trust_close_year.
    "trust_year_closes": {"SELECT"},
    # The old system's past transactions (migration 0107), never posted.
    "trust_history_files": {"SELECT", "INSERT"},
    "trust_history_lines": {"SELECT", "INSERT"},
    # A housing-assistance household's certifications and the home's inspections (migration 0108).
    "trust_income_certifications": {"SELECT", "INSERT"},
    "trust_assistance_inspections": {"SELECT", "INSERT"},
    # A property's street address and where it is (migration 0109); the AI reads both.
    "trust_property_addresses": {"SELECT", "INSERT"},
    "trust_property_locations": {"SELECT", "INSERT"},
    # A bank's or lockbox's payment files (migration 0118): what each line says, and the payment
    # it became or why staff set it aside. The money moves through rent.record_payment.
    "trust_payment_files": {"SELECT", "INSERT"},
    "trust_payment_file_lines": {"SELECT", "INSERT"},
    "trust_payment_file_postings": {"SELECT", "INSERT"},
    "trust_payment_file_skips": {"SELECT", "INSERT"},
    # The company's notice templates and the notices made from them (migration 0119).
    "trust_notice_templates": {"SELECT", "INSERT"},
    "trust_notice_template_versions": {"SELECT", "INSERT"},
    "trust_notice_template_removals": {"SELECT", "INSERT"},
    "trust_notices": {"SELECT", "INSERT"},
    # A receipt for a fee a deposit keeps: one of the lease's documents linked to the fee
    # (migration 0120). The AI reads the link, never the file.
    "trust_deduction_receipts": {"SELECT", "INSERT"},
    # The lease template version a lease offer's document was filled from (migration 0121).
    "trust_lease_offer_templates": {"SELECT", "INSERT"},
    # Interest on security deposits (migration 0122): a property's rate from a day, which staff
    # record; payments and their lines, written only by trust_pay_deposit_interest.
    "trust_deposit_interest_terms": {"SELECT", "INSERT"},
    "trust_deposit_interest_payments": {"SELECT"},
    "trust_deposit_interest_lines": {"SELECT"},
    # Tax credit (LIHTC) terms (migration 0123): a property's income limits and a unit's
    # designation, each from a day, which staff record.
    "trust_tax_credit_limits": {"SELECT", "INSERT"},
    "trust_tax_credit_units": {"SELECT", "INSERT"},
    # Owners' accounts fallen below their reserve and back (migration 0150), read by the AI as
    # the ledger is; what failed, told to the company's admins, which it never reads.
    "trust_reserve_events": {"SELECT", "INSERT"},
    "trust_admin_alerts": {"SELECT", "INSERT"},
    # A payments partner's reports refused, a day a reason (migration 20261115000400, P-010,
    # P-011): about the company's keys and the server's clock, which the AI never reads.
    "trust_payment_report_refusals": {"SELECT", "INSERT"},
    # A unit's details (migration 0124): bedrooms, bathrooms, square feet and market rent, which
    # staff record; the latest row holds.
    "trust_unit_details": {"SELECT", "INSERT"},
    # Commercial leases (migration 20261116000300, D-129): a property's use from a day, a
    # commercial lease's own deposit return days and the day staff record its tenants left; the
    # latest holds.
    "trust_property_uses": {"SELECT", "INSERT"},
    "trust_lease_deposit_return_days": {"SELECT", "INSERT"},
    "trust_lease_vacate_days": {"SELECT", "INSERT"},
    # Online payments (migration 0150): a company's choices, each payment and what its partner
    # reported. The AI role reads them: amounts, leases, references, no account number.
    "trust_payment_settings": {"SELECT", "INSERT"},
    "trust_online_payments": {"SELECT", "INSERT"},
    "trust_online_payment_events": {"SELECT", "INSERT"},
    "trust_owner_online_payments": {"SELECT", "INSERT"},
    "trust_owner_online_payment_events": {"SELECT", "INSERT"},
    "trust_autopay": {"SELECT", "INSERT"},
    # The portals, second version (migration 20261103000100): conversations with tenants and
    # owners, tenants' notices to move out, and staff's announcements with their removals.
    "trust_messages": {"SELECT", "INSERT"},
    "trust_move_out_notices": {"SELECT", "INSERT"},
    "trust_announcements": {"SELECT", "INSERT"},
    "trust_announcement_removals": {"SELECT", "INSERT"},
    "trust_autopay_accounts": {"SELECT", "INSERT"},
    # The payments account an autopay's bank account was saved at (P-065).
    "trust_autopay_account_homes": {"SELECT", "INSERT"},
    "trust_autopay_stops": {"SELECT", "INSERT"},
    "trust_autopay_runs": {"SELECT", "INSERT"},
    "trust_autopay_submissions": {"SELECT", "INSERT"},
    # Stripe Connect (docs/adr/0014-stripe-connect.md): a company's connected account and what
    # Stripe says of it, the account each payment started on, who pays the card fee, and card
    # disputes. The AI role reads the card fee choice and the disputes, never an account.
    "trust_connected_accounts": {"SELECT", "INSERT"},
    "trust_connected_account_states": {"SELECT", "INSERT"},
    "trust_connected_payments": {"SELECT", "INSERT"},
    "trust_card_fee_settings": {"SELECT", "INSERT"},
    "trust_connect_disputes": {"SELECT", "INSERT"},
    # One Stripe account per trust bank account (migration 20261116000600, P-034, P-169): a trust
    # account's own last four, where a connected account pays out, and the trust account a
    # company's own keys pay out to, each an insert; the AI role reads none of them.
    "trust_bank_last_fours": {"SELECT", "INSERT"},
    "trust_connected_payout_banks": {"SELECT", "INSERT"},
    "trust_payment_key_banks": {"SELECT", "INSERT"},
    # Owner draws and payout files (migration 0153): the draw day, how each owner is paid, payees'
    # bank accounts, what each bank asks in an ACH file, runs of payouts and their files' downloads,
    # each an insert by staff; the draws prepared on the draw day are written only by
    # trust_prepare_owner_draws, and staff approve them with an insert.
    "trust_owner_draw_settings": {"SELECT", "INSERT"},
    "trust_owner_payout_methods": {"SELECT", "INSERT"},
    "trust_payee_bank_accounts": {"SELECT", "INSERT"},
    "trust_bank_payout_settings": {"SELECT", "INSERT"},
    "trust_payout_runs": {"SELECT", "INSERT"},
    "trust_payout_run_items": {"SELECT", "INSERT"},
    "trust_payout_file_downloads": {"SELECT", "INSERT"},
    "trust_draw_runs": {"SELECT"},
    "trust_draw_run_lines": {"SELECT"},
    "trust_draw_run_approvals": {"SELECT", "INSERT"},
    # Receive payment and the lease rules (migration 0154): a payment's note and the ends staff
    # give a lease, each an insert; leases gone month to month are written only by
    # trust_roll_over_leases.
    "trust_payment_notes": {"SELECT", "INSERT"},
    "trust_lease_end_notices": {"SELECT", "INSERT"},
    "trust_lease_holdovers": {"SELECT"},
    # Tax IDs and who saw one whole (migration 0155), and what an application collects with the
    # tenant it became, each an insert.
    "trust_tax_ids": {"SELECT", "INSERT"},
    "trust_tax_id_reveals": {"SELECT", "INSERT"},
    "trust_applicant_details": {"SELECT", "INSERT"},
    "trust_application_occupants": {"SELECT", "INSERT"},
    "trust_application_pets": {"SELECT", "INSERT"},
    "trust_application_vehicles": {"SELECT", "INSERT"},
    "trust_emergency_contacts": {"SELECT", "INSERT"},
    "trust_tenant_applicants": {"SELECT", "INSERT"},
    # API keys and taking one back (ADR 0011, migration 0201): an admin's inserts, the secret
    # kept as its SHA-256.
    "trust_api_keys": {"SELECT", "INSERT"},
    "trust_api_key_revocations": {"SELECT", "INSERT"},
    # Drafts (ADR 0011, migration 20261105000300): the AI's role proposes them, the app reads
    # them; a staff member's decision and what the PMS did for an approved one are the app's.
    "trust_drafts": {"SELECT"},
    "trust_draft_decisions": {"SELECT", "INSERT"},
    "trust_draft_actions": {"SELECT", "INSERT"},
    # Events (ADR 0011, migration 20261105000500): written by trust_record_event alone, as the
    # owner; the webhooks an admin adds and takes back, and each attempt to deliver to one.
    "trust_events": {"SELECT"},
    "trust_events_id_seq": set(),
    "trust_event_subscriptions": {"SELECT", "INSERT"},
    "trust_event_subscription_revocations": {"SELECT", "INSERT"},
    "trust_event_deliveries": {"SELECT", "INSERT"},
    "trust_event_deliveries_id_seq": set(),
    "schema_migrations": set(),  # dbmate's record of applied migrations
}
# Tables trust_app updates column by column, and the only columns it may update.
COLUMN_UPDATES = {
    "trust_logins": {"disabled_at"},
    "trust_invites": {"accepted_at"},
    "trust_sessions": {"ended_at"},
    "trust_session_activity": {"last_seen_at"},
    "trust_login_secrets": {
        "password_hash",
        "totp_secret",
        "totp_confirmed_at",
        "totp_last_step",
        "failed_sign_ins",
        "locked_until",
        "updated_at",
    },
}
# trust_app reads these, and trust_ai_agent never does: who can sign in, their sessions and
# their credentials, and rental applicants with their consumer report results, are no business
# of the role behind Occupella's key.
AI_NEVER_READS = {
    # A notice made for a lease, as filled in (migration 0119): like a document's file.
    "trust_notices",
    "trust_screening_criteria",
    "trust_leads",
    "trust_lead_closings",
    "trust_showings",
    "trust_showing_outcomes",
    "trust_vendor_links",
    # A tenant's saved bank account at the payments partner: its references are what charges it.
    "trust_autopay_accounts",
    # Owners' and vendors' bank accounts (ADR 0009, rule 5), what each bank asks in an ACH file
    # (its company id is often the company's EIN), and who took a file holding account numbers.
    "trust_payee_bank_accounts",
    "trust_bank_payout_settings",
    "trust_payout_file_downloads",
    # What staff wrote about a tenant's payment, as notes are (migration 0154).
    "trust_payment_notes",
    # Owners' and vendors' tax IDs, sealed, and who saw one whole (migration 0155).
    "trust_tax_ids",
    "trust_tax_id_reveals",
    # What an application collects (phone, address, landlord, employer, household) and the
    # emergency contacts of tenants and applicants (migration 0155), as an application is.
    "trust_applicant_details",
    "trust_application_occupants",
    "trust_application_pets",
    "trust_application_vehicles",
    "trust_emergency_contacts",
    "trust_tenant_applicants",
    "trust_vendor_link_revocations",
    "trust_logins",
    # Who a host app signs in as each login (docs/adr/0013-sign-in-through-a-host.md): credentials.
    "trust_external_identities",
    # Logins brought back and staff invited again: who can sign in (migration 20261116000500).
    "trust_login_enablings",
    "trust_staff_invite_requests",
    "trust_staff_invite_approvals",
    # The server's backups: the operator's business, maybe in its database's words.
    "trust_backup_runs",
    "trust_invites",
    "trust_sessions",
    "trust_session_activity",
    "trust_login_secrets",
    "trust_application_links",
    "trust_application_link_closings",
    "trust_applications",
    "trust_applicants",
    "trust_screenings",
    "trust_application_decisions",
    "trust_adverse_actions",
    "trust_application_withdrawals",
    "trust_lease_offers",
    "trust_lease_offer_charges",
    "trust_lease_offer_voids",
    "trust_lease_offer_signers",
    "trust_signature_requests",
    "trust_signatures",
    "trust_lease_offer_completions",
    # Signers' links, consents with the address and browser they came from, and signatures.
    "trust_signing_links",
    "trust_signing_events",
    "trust_signature_evidence",
    # Calendar links: whoever holds one reads a person's calendar without a login.
    "trust_calendar_feeds",
    "trust_calendar_feed_revocations",
    # A document's bytes (a W-9 carries a tax ID): the AI may know it exists, never read it.
    "trust_document_files",
    # Emails to owners and their deliveries: people's addresses (ADR 0004).
    "trust_emails",
    "trust_email_deliveries",
    # What failed, told to an admin, maybe in the database's own words (migration 0150).
    "trust_admin_alerts",
    # Payments reports refused: about the company's keys (migration 20261115000400).
    "trust_payment_report_refusals",
    # Tenants', owners' and vendors' emails, phones and mailing addresses (ADR 0005).
    "trust_contacts",
    # What staff write about people and their homes (ADR 0006).
    "trust_notes",
    # What tenants and owners write to their manager and what they are told, and a tenant's
    # notice to move out with its note (the portals, migration 20261103000100).
    "trust_messages",
    "trust_move_out_notices",
    # A tenant's own words on their request, as a message is (fix-list item 12).
    "trust_maintenance_request_notes",
    # A phone and its texting consent, as contact details are (fix-list item 14).
    "trust_text_consents",
    # A company's own Stripe keys, sealed (fix-list item 4).
    "trust_payment_keys",
    # A company's connected Stripe account (ADR 0014): not a secret, but what a charge on the
    # company's account names, so as near a credential as the keys; what Stripe says of it; and
    # which account each payment and autopay was started on.
    "trust_connected_accounts",
    "trust_connected_account_states",
    "trust_connected_payments",
    # A trust account's own number's last four, where a connected account pays out, and which
    # trust account a company's keys pay out to (migration 20261116000600): bank account details,
    # as payees' bank accounts are, and what a charge on the company's account names.
    "trust_bank_last_fours",
    "trust_connected_payout_banks",
    "trust_payment_key_banks",
    "trust_announcements",
    "trust_announcement_removals",
    # The company's mailing address, with the fee terms new properties start with (ADR 0006).
    "trust_company_profiles",
    # How to pay us (migration 20261104000400), like the company's profile.
    "trust_payment_instructions",
    # Who else lives in a home, their pets (an assistance animal speaks to a disability) and
    # vehicles, and the lease's guarantors with their contact details (migration 0080).
    "trust_lease_occupants",
    "trust_lease_pets",
    "trust_lease_vehicles",
    "trust_lease_guarantors",
    "trust_lease_household_removals",
    # A housing-assistance household's income and size, as private as an application's.
    "trust_income_certifications",
    # API keys (ADR 0011): credentials, as logins are. A key's request reads as this role.
    "trust_api_keys",
    "trust_api_key_revocations",
    # What the PMS did for an approved draft: staff's words in it, as the emails and notes they
    # write, which the AI never reads either. It reads each draft's decision, never this.
    "trust_draft_actions",
    # Webhooks: an address and a sealed secret, as an API key is a credential; and what each
    # receiver answered.
    "trust_event_subscriptions",
    "trust_event_subscription_revocations",
    "trust_event_deliveries",
}
# The AI role's one write (ADR 0011): proposing a draft, a plain INSERT, which moves nothing until
# a staff member approves it and the app does it through its own write paths as them.
AI_WRITES = {"trust_drafts": {"INSERT"}}
PRIVILEGES = ["SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"]
RENAMEABLE = [
    "trust_pmcs",
    "trust_bank_accounts",
    "trust_owners",
    "trust_properties",
    "trust_tenants",
    "trust_vendors",
    "trust_units",
    "trust_staff",
    "trust_property_groups",
]

# Who may call each function, besides the role that owns it.
FUNCTIONS = {
    # The write paths: the app role and nobody else.
    "trust_open_ledger_account(uuid,uuid,text,uuid,uuid,uuid)": {"trust_app"},
    "trust_open_deposit_account(uuid,uuid,uuid,text)": {"trust_app"},
    "trust_post_transfers(uuid,text,transfer_request[],timestamptz,jsonb)": {"trust_app"},
    "trust_open_vendor_account(uuid,uuid,uuid)": {"trust_app"},
    "trust_open_lease(uuid,uuid,date,date,numeric,uuid[])": {"trust_app"},
    "trust_end_lease(uuid,uuid,date)": {"trust_app"},
    "trust_apply_payment(uuid,uuid,text,numeric)": {"trust_app"},
    "trust_reverse_payment(uuid,uuid,text,text,numeric)": {"trust_app"},
    "trust_post_management_fee(uuid,text,date,date,timestamptz)": {"trust_app"},
    "trust_post_leasing_fee(uuid,uuid,text,timestamptz)": {"trust_app"},
    "trust_draw_owner(uuid,text,text,numeric,timestamptz)": {"trust_app"},
    "trust_withdraw_pmc_fees(uuid,uuid,text,numeric,timestamptz)": {"trust_app"},
    "trust_take_owner_fee(uuid,text,text,numeric,text,text,timestamptz)": {"trust_app"},
    "trust_take_monthly_management_fees(uuid,date)": {"trust_app"},
    "trust_set_aside_bill(uuid,uuid,timestamptz)": {"trust_app"},
    "trust_pay_bill(uuid,uuid,timestamptz)": {"trust_app"},
    # A payment of a bill or a part of it, once per request key (ADR 0010).
    "trust_pay_bill_part(uuid,uuid,numeric,text,timestamptz)": {"trust_app"},
    "trust_prepare_owner_draws(uuid,date)": {"trust_app"},
    "trust_roll_over_leases(uuid,date)": {"trust_app"},
    "trust_routing_number_ok(text)": {"trust_app"},
    # What each open bill holds of its owner's balance: the app's, for the bills pages.
    "trust_bill_holds(uuid,timestamptz)": {"trust_app"},
    "trust_charge_rent_due(uuid,date)": {"trust_app"},
    "trust_rent_for_month(date,date,numeric,date)": {"trust_app"},
    "trust_rent_on(uuid,date)": {"trust_app"},
    "trust_tenant_records(uuid,uuid)": {"trust_app"},
    "trust_closed_until(uuid)": {"trust_app"},
    "trust_open_charges(uuid,uuid,timestamptz)": {"trust_app"},
    # Late fees count a payment online from the day it was started (migration 20261113000100):
    # read only by trust_assess_late_fees, which runs as the owner.
    "trust_online_started_by(pgledger_transfers,date)": set(),
    "trust_online_on_its_way(uuid,date)": set(),
    # A rent charged after its grace takes its grace from that day (D-083): the run notes its
    # own rents charged late; the grace is read only by the late fee functions, as the owner.
    "trust_note_rents_charged_late(uuid,date,date)": {"trust_app"},
    "trust_late_fee_grace_ends(uuid,date,integer)": set(),
    # A payment dated within grace that reaches the books after its late fee waives what the
    # night would not have charged (D-078, D-079): a trigger, as the owner.
    "trust_waive_late_fee_paid_in_grace()": set(),
    # Where a charge comes in the order money pays them: rent first (migration 0093).
    "trust_pay_rank(trust_charges)": {"trust_app"},
    # The chart of accounts (migrations 20261106000205 to 20261106000220): its fixed lines, each
    # account's code today, the next free code of a range, names and archivals today, and who
    # keeps a charge type's or a charge's money. The app's; the AI role reads the chart through
    # trust_report_chart_of_accounts.
    "trust_chart_lines()": {"trust_app"},
    "trust_reserved_account_code(text)": {"trust_app"},
    "trust_account_codes_of(uuid)": {"trust_app"},
    "trust_next_account_code(uuid,integer,integer)": {"trust_app"},
    "trust_starting_account_code(uuid,uuid,uuid)": {"trust_app"},
    "trust_expense_account_name(uuid)": {"trust_app"},
    "trust_charge_type_name(uuid)": {"trust_app"},
    "trust_expense_account_archived(uuid)": {"trust_app"},
    "trust_charge_type_archived(uuid)": {"trust_app"},
    "trust_charge_type_payee(uuid)": {"trust_app"},
    "trust_charge_payee(trust_charges)": {"trust_app"},
    "trust_check_account_code()": set(),
    "trust_give_account_code()": set(),
    "trust_check_chart_name()": set(),
    "trust_check_chart_archival()": set(),
    "trust_check_chart_choice()": set(),
    "trust_check_charge_type_payee()": set(),
    # Unapplied cash (migration 20261106000240): what is left of a receipt, its checks, and its
    # refund, a payout.
    "trust_unapplied_left(uuid)": {"trust_app"},
    "trust_check_unapplied_receipt()": set(),
    "trust_check_unapplied_use()": set(),
    "trust_refund_unapplied_cash(uuid,uuid,numeric,text,text,text,timestamptz)": {"trust_app"},
    # ... and recorded as an owner's contribution (migration 20261116000210).
    "trust_contribute_unapplied_cash(uuid,uuid,text,numeric,text,timestamptz)": {"trust_app"},
    "trust_check_owner_held_deposit()": set(),
    # The company covers an owner's shortfall when a payment bounces, and the owner pays it back
    # (migration 20261115000100): what a bounce would leave short, what is owed back, the two
    # write paths, the commit check that a cover was the shortfall, and that no charge is paid
    # by one.
    "trust_return_shortfall(uuid,text)": {"trust_app"},
    "trust_company_advance_owed(text)": {"trust_app"},
    "trust_cover_returned_payment(uuid,text,text,timestamptz)": {"trust_app"},
    "trust_repay_company_advance(uuid,text,numeric,text,timestamptz)": {"trust_app"},
    "trust_check_company_advance()": set(),
    # What is owed back of fees the company keeps that a lease end credited, and the write path
    # that gives it back (migration 20261116000220).
    "trust_company_fees_owed_back(uuid,uuid)": {"trust_app"},
    "trust_give_back_company_fees(uuid,uuid,timestamptz)": {"trust_app"},
    "trust_refuse_matching_an_advance()": set(),
    # Refunds (migration 20261116000100): a refund's check (never more than was paid, a signer
    # of the account), and the company's cover of what a refund or a part return leaves short.
    "trust_check_refund()": set(),
    "trust_cover_take_back(uuid,text,text,text[],numeric[],text,timestamptz)": {"trust_app"},
    # Payouts that come back, and checks voided (migration 20261116000400): the two write paths,
    # what is paid of a bill less what came back, a payout's check number today, the next check
    # number, and the helpers and triggers they run as the owner.
    "trust_return_payout(uuid,text,date,text,text)": {"trust_app"},
    "trust_void_check(uuid,text,boolean,date,text,text)": {"trust_app"},
    "trust_bill_paid(uuid)": {"trust_app"},
    "trust_payout_check_number(text)": {"trust_app"},
    "trust_next_check_number(uuid,uuid)": {"trust_app"},
    "trust_payout_of(uuid,text)": set(),
    "trust_put_payout_back(uuid,text,text,date,text,text,uuid)": set(),
    "trust_check_payout_return_signer()": set(),
    "trust_check_check_void_signer()": set(),
    # A statement removed (migration 20261116000410): its checks, and that no line of it is
    # matched.
    "trust_check_bank_statement_removal()": set(),
    "trust_refuse_matching_a_removed_line()": set(),
    "trust_check_owner_held_outcome()": set(),
    # A company's time zone and its day (migration 20261104000900): read from its profile, which
    # the AI role never reads.
    "trust_pmc_time_zone(uuid)": {"trust_app"},
    "trust_pmc_status(uuid)": {"trust_app"},
    "trust_pmc_day(uuid,timestamptz)": {"trust_app"},
    # The migrations applied, for the app to compare with its own (H-041); dbmate's table is
    # read by no role.
    "trust_schema_versions()": {"trust_app"},
    # A property's ownership shares in force on a day, and an amount split by them (0094).
    "trust_ownership_on(uuid,date)": {"trust_app"},
    # A property's use on a day, residential with none on file, and the check that the day a
    # lease's tenants left is of the lease and has come (migration 20261116000300).
    "trust_property_use(uuid,date)": {"trust_app"},
    "trust_check_vacate_day()": set(),
    "trust_split_by_ownership(uuid,date,numeric)": {"trust_app"},
    # A lease's housing assistance on a day, the authority's part of rent, what is open of one of
    # its charges, and the match of its payment to one (migration 0095).
    "trust_assistance_on(uuid,date)": {"trust_app"},
    "trust_assistance_part(numeric,numeric,numeric)": {"trust_app"},
    "trust_assistance_open(uuid)": {"trust_app"},
    "trust_apply_assistance_payment(uuid,uuid,text,numeric)": {"trust_app"},
    "trust_reverse_assistance_payment(uuid,uuid,text,text,numeric)": {"trust_app"},
    "trust_assistance_open_at(uuid,timestamptz)": {"trust_app"},
    "trust_assess_authority_late_fees(uuid,date)": {"trust_app"},
    # Whether a signing link still signs (migration 0097).
    "trust_signing_link_open(uuid)": {"trust_app"},
    # Utility billing (migration 0096): what holds on a day, a bill's shares (a preview writes
    # nothing) and billing it back.
    "trust_unit_area(uuid)": {"trust_app"},
    "trust_utility_plan_on(uuid,text,date)": {"trust_app"},
    "trust_lease_billed(uuid,text,date)": {"trust_app"},
    "trust_lease_people(uuid,date)": {"trust_app"},
    "trust_utility_weights(uuid,uuid,text,date,date,text,jsonb)": {"trust_app"},
    "trust_utility_allocation(uuid,uuid,text,date,date,numeric,numeric,jsonb)": {"trust_app"},
    "trust_bill_back_utility(uuid,uuid,text,date,date,numeric,date,text,numeric,jsonb,uuid)": {
        "trust_app"
    },
    "trust_charge_recurring_due(uuid,date)": {"trust_app"},
    "trust_charge_rent_on_due_days(uuid,date,date)": {"trust_app"},
    "trust_charge_recurring_on_due_days(uuid,date,date)": {"trust_app"},
    "trust_rent_due_day(uuid,date)": {"trust_app"},
    "trust_rent_due_on(uuid,date)": {"trust_app"},
    # The day a lease's money starts in the PMS, which the rent run charges from (M-144).
    "trust_lease_cutover(uuid)": {"trust_app"},
    "trust_assess_late_fees(uuid,date)": {"trust_app"},
    "trust_charge_nsf_fee(uuid,text)": {"trust_app"},
    "trust_post_opening_balances(uuid,uuid,date,jsonb,numeric,text)": {"trust_app"},
    # Analyzes the tables a switch-in import fills, in its transaction (migration 20261103000200).
    "trust_analyze_after_import()": {"trust_app"},
    "trust_record_owner_contribution(uuid,text,text,numeric,timestamptz,text)": {"trust_app"},
    "trust_complete_lease_offer(uuid,uuid,uuid)": {"trust_app"},
    "trust_enter_recurring_bills(uuid,date)": {"trust_app"},
    "trust_open_recurring_work_orders(uuid,date)": {"trust_app"},
    "trust_match_bank_lines(uuid,uuid,uuid[],text[],uuid[],uuid)": {"trust_app"},
    "trust_match_cutover_opening(uuid,uuid,uuid,uuid)": {"trust_app"},
    "trust_unmatch_bank_lines(uuid,uuid,uuid)": {"trust_app"},
    "trust_prepare_bank_reconciliation(uuid,uuid,date)": {"trust_app"},
    "trust_approve_bank_reconciliation(uuid,uuid)": {"trust_app"},
    "trust_return_deposit(uuid,uuid,text,text,timestamptz)": {"trust_app"},
    "trust_remove_lease_tenant(uuid,uuid,uuid,date,uuid)": {"trust_app"},
    "trust_transfer_lease(uuid,uuid,uuid,date,date,numeric,text,date)": {"trust_app"},
    "trust_close_year(uuid,integer)": {"trust_app"},
    "trust_propose_journal_entry(uuid,date,text,transfer_request[],uuid)": {"trust_app"},
    "trust_post_journal_entry(uuid,uuid)": {"trust_app"},
    "trust_decline_journal_entry(uuid,uuid,text)": {"trust_app"},
    # What a lease owes, as the deposit's return counts it: the move-out page reads it.
    "trust_lease_owed(uuid)": {"trust_app"},
    # The leases a lease's tenants moved from: the rent and move-out pages read them.
    "trust_lease_moved_from(uuid)": {"trust_app"},
    "trust_lease_carried_from(uuid)": {"trust_app"},
    # The app approves only month-end preparations, which another staff member made: this one
    # is the owner's, called by trust_approve_bank_reconciliation.
    "trust_approve_reconciliation(uuid,uuid,timestamptz,timestamptz,numeric,text,text)": set(),
    # Whether a staff member holds a role, and the refusal when they don't: the app's, as the
    # role triggers run with its rights when it writes. They read and write nothing else.
    "trust_staff_holds(uuid,uuid,text)": {"trust_app"},
    "trust_require_role(uuid,uuid,text,text)": {"trust_app"},
    # Whether a staff member's custom roles let them change an area: the app asks on every write.
    "trust_staff_may(uuid,uuid,text)": {"trust_app"},
    # Who signs a trust bank account: the app's, as the signer trigger runs with its rights when
    # it records a change. The refusal of a payout runs only inside the owner's write paths.
    "trust_signer_of(uuid,uuid)": {"trust_app"},
    "trust_broker_of(uuid)": {"trust_app"},
    "trust_require_signer(uuid,date)": set(),
    # Helpers the fee, draw and bill functions call as the owner: nobody else.
    "trust_lock_owner_account(uuid,text)": set(),
    "trust_agreement_on(text,date)": set(),
    "trust_management_fee_collected(text,timestamptz,timestamptz)": set(),
    "trust_post_fee(trust_ledger_accounts,numeric,timestamptz,text)": set(),
    "trust_lock_bill(uuid,uuid)": set(),
    "trust_pay_bill_amount(trust_bills,numeric,text,timestamptz)": set(),
    "trust_lock_journal_entry(uuid,uuid)": set(),
    "trust_unpaid_bills(text,date)": set(),
    # Helpers the bank matching functions call as the owner: nobody else.
    "trust_bank_cash_moved(uuid,text)": set(),
    "trust_lock_bank_matches(uuid,uuid)": set(),
    "trust_bank_match_closed(timestamptz,uuid[],text[],uuid[])": set(),
    # Records every write as the owner: no role may call it, or write the log, on its own.
    "trust_audit()": set(),
    # Checks a payment hold as the owner, to take its lease's lock: no role calls it on its own.
    "trust_check_payment_hold()": set(),
    "trust_check_bill_decision()": set(),
    "trust_check_payout_item()": set(),
    "trust_check_bank_deposit_item()": set(),  # a trigger's: no one calls it
    "trust_check_charge_waiver()": set(),
    "trust_check_rent_due_day()": set(),
    "trust_check_online_payment_event()": set(),  # a trigger's: no one calls it
    "trust_check_owner_online_payment()": set(),  # a trigger's: no one calls it
    "trust_check_owner_online_payment_event()": set(),  # a trigger's: no one calls it
    "trust_check_move_out_notice()": set(),  # a trigger's: no one calls it
    "trust_check_request_change()": set(),  # a trigger's: no one calls it
    "trust_check_text_consent()": set(),  # a trigger's: no one calls it
    # Logins brought back and staff invited again (migration 20261116000500): triggers', and
    # whether a login signs in today, which the app asks of an invite.
    "trust_check_login_enabling()": set(),
    "trust_check_login_enabled()": set(),
    "trust_check_staff_invite_request()": set(),
    "trust_check_staff_invite_approval()": set(),
    "trust_login_in_use(uuid)": {"trust_app"},
    "trust_check_payment_keys()": set(),  # a trigger's: no one calls it
    "trust_check_connected_account()": set(),  # a trigger's: no one calls it
    "trust_check_connected_account_state()": set(),  # a trigger's: no one calls it
    "trust_check_connected_payment()": set(),  # a trigger's: no one calls it
    "trust_check_connect_dispute()": set(),  # a trigger's: no one calls it
    "trust_check_connected_payout_bank()": set(),  # a trigger's: no one calls it
    "trust_check_payment_key_bank()": set(),  # a trigger's: no one calls it
    # Where a connected account pays out, against the trust account's own last four: the app
    # asks before a payment starts (migration 20261116000600); the AI role reads neither table.
    "trust_bank_last_four(uuid)": {"trust_app"},
    "trust_connected_payout_last4(uuid,text)": {"trust_app"},
    "trust_connected_payout_ok(uuid,text,uuid)": {"trust_app"},
    "trust_refuse_cancelled_request_order()": set(),  # a trigger's: no one calls it
    "trust_check_autopay()": set(),  # a trigger's: no one calls it
    "trust_check_autopay_run()": set(),  # a trigger's: no one calls it
    "trust_lock_autopay_stop()": set(),  # a trigger's: no one calls it
    "trust_check_bill_reference()": set(),  # a trigger's: no one calls it
    "trust_check_shared_bill()": set(),
    "trust_check_ownership_share_line()": set(),
    "trust_check_ownership_shares()": set(),
    "trust_check_rent_assistance()": set(),
    "trust_split_rent_assistance()": set(),
    "trust_check_assistance_charge()": set(),
    "trust_check_tenant_payment_transfer()": set(),
    "trust_check_work_order_charge()": set(),
    "trust_check_vendor_link_step()": set(),
    "trust_check_signing_link()": set(),
    "trust_check_signing_event()": set(),
    "trust_check_signature_evidence()": set(),
    "trust_record_evidenced_signature()": set(),
    "trust_check_signature_evidenced()": set(),
    "trust_check_lead_open()": set(),
    "trust_check_tenant_link()": set(),
    "trust_check_tenant_login()": set(),
    "trust_check_tenant_unlink()": set(),
    "trust_refuse_closed_year()": set(),
    # A journal entry moves no unapplied cash (migration 20261115000210, M-154).
    "trust_refuse_unapplied_journal_line()": set(),
    "trust_refuse_posting_unapplied_journal_entry()": set(),
    "trust_check_history_line()": set(),
    "trust_check_reserve_event()": set(),
    "trust_check_assistance_record()": set(),
    "trust_check_tax_id_reveal()": set(),
    # Only an admin makes an API key or takes one back (migration 0201).
    "trust_check_api_key_admin()": set(),
    # A draft's key stands and its company is active; its decision and what was done agree.
    "trust_check_draft()": set(),
    "trust_check_draft_action()": set(),
    # Events are written by the database alone; only an admin adds or takes back a webhook.
    "trust_record_event()": set(),
    "trust_check_webhook_admin()": set(),
    "trust_check_tenant_applicant()": set(),
    "trust_check_decision_override()": set(),
    "trust_fill_bill_markup()": set(),
    "trust_check_payment_file_line()": set(),
    "trust_check_payment_file_lines()": set(),
    "trust_check_payment_file_outcome()": set(),
    "trust_check_payment_file_posting()": set(),
    "trust_check_notice_template_version()": set(),
    "trust_lock_notice_templates()": set(),
    "trust_check_deduction_receipt()": set(),
    "trust_check_template_use()": set(),
    # Deposit interest (migration 0122): what it comes to, and paying it, for the app; the AI
    # reads it through the report.
    "trust_deposit_interest_rate(uuid,date)": {"trust_app"},
    "trust_deposit_interest_on(text,uuid,date,date)": {"trust_app"},
    "trust_deposit_interest_from(uuid)": {"trust_app"},
    "trust_deposit_interest_due(uuid,date,date)": {"trust_app"},
    "trust_pay_deposit_interest(uuid,uuid,date,text,text,text,timestamptz)": {"trust_app"},
    # Tax credit limits (migration 0123), for the app; the AI reads them through the report.
    "trust_tax_credit_unit_on(uuid,date)": {"trust_app"},
    "trust_tax_credit_income_limit(uuid,date,integer,integer)": {"trust_app"},
    "trust_tax_credit_rent_limit(uuid,date,integer,integer)": {"trust_app"},
    # Reports read trust records, so only the app and the AI; they run with the caller's own
    # read grants.
    "trust_report_three_way_reconciliation(uuid,uuid)": {"trust_app", "trust_ai_agent"},
    "trust_report_owner_statement(uuid,uuid,timestamptz,timestamptz)": {
        "trust_app",
        "trust_ai_agent",
    },
    "trust_report_rent_roll(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_owner_balances(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_unpaid_bills(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_delinquency(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_tenant_ledger(uuid,uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_trial_balance(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_security_deposits(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_general_ledger(uuid,date,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_audit_log(uuid,date,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_lease_expirations(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_assistance_compliance(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_due_standing(date,date)": {"trust_app"},
    "trust_inspection_standing(text,date,date)": {"trust_app"},
    "trust_property_address(uuid)": {"trust_app"},
    "trust_property_location(uuid)": {"trust_app"},
    "trust_report_vendor_payments(uuid,integer)": {"trust_app", "trust_ai_agent"},
    "trust_report_bank_reconciliation(uuid,uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_cutover(uuid,uuid)": {"trust_app", "trust_ai_agent"},
    "trust_report_deposit_return(uuid,uuid)": {"trust_app", "trust_ai_agent"},
    "trust_report_owner_year_end(uuid,uuid,integer)": {"trust_app", "trust_ai_agent"},
    "trust_report_income_statement(uuid,uuid,date,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_income_statement_accrual(uuid,uuid,date,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_income_statement_all_owners(uuid,date,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_owner_balance_sheet(uuid,uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_balance_sheet(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_budget_vs_actual(uuid,uuid,date,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_vendor_insurance(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_trust_account_signers(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_renters_insurance(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_deposit_interest(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_tax_credit_compliance(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_is_archived(uuid,uuid,uuid,uuid,uuid)": {"trust_app"},
    # A home's name as tenants, owners, vendors and applicants read it (migration 20261104000500).
    "trust_unit_shown(uuid)": {"trust_app"},
    "trust_group_properties(uuid)": {"trust_app"},
    "trust_run_rent(uuid,date,date)": {"trust_app"},
    "trust_report_inspection(uuid,uuid)": {"trust_app", "trust_ai_agent"},
    "trust_report_cash_flow(uuid,date,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_vacancy(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_work_orders(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_tenant_directory(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_owner_directory(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_vendor_directory(uuid,date)": {"trust_app", "trust_ai_agent"},
    "trust_report_chart_of_accounts(uuid)": {"trust_app", "trust_ai_agent"},
    # pgledger's posting functions take no idempotency key, so a retried request could post
    # twice: only the owner calls them (trust_post_transfers does, as the owner).
    "pgledger_create_transfer(text,text,numeric,timestamptz,jsonb)": set(),
    "pgledger_create_transfers(transfer_request[])": set(),
    "pgledger_create_transfers(transfer_request[],timestamptz,jsonb)": set(),
    # Opens a bare pgledger account with no trust kind; only trust_open_ledger_account may.
    "pgledger_create_account(text,text,boolean,boolean,jsonb)": set(),
    # Id helpers and checks that read nothing they are not handed: callable by anyone.
    "parse_ulid(text)": {"PUBLIC"},
    "format_ulid(bytea)": {"PUBLIC"},
    "ulid_to_uuid(text)": {"PUBLIC"},
    "uuid_to_ulid(uuid)": {"PUBLIC"},
    "pgledger_uuidv7()": {"PUBLIC"},
    "pgledger_uuidv7_exists()": {"PUBLIC"},
    "pgledger_uuidv7_microsecond()": {"PUBLIC"},
    "pgledger_generate_id(text)": {"PUBLIC"},
    "pgledger_check_account_balance_constraints(pgledger_accounts)": {"PUBLIC"},
    # Trigger functions: Postgres refuses to call one outside its trigger.
    "trust_refuse_ledger_rewrite()": {"PUBLIC"},
    "trust_refuse_negative_balance()": {"PUBLIC"},
    "trust_check_transfer_scope()": {"PUBLIC"},
    "trust_check_bank_tie_out()": {"PUBLIC"},
    "trust_refuse_posting_into_closed_period()": {"PUBLIC"},
    "trust_refuse_moving_closed_through()": {"PUBLIC"},
    "trust_check_account_bank_kind()": {"PUBLIC"},
    "trust_refuse_changing_bank_kind()": {"PUBLIC"},
    "trust_refuse_overlapping_leases()": {"PUBLIC"},
    "trust_check_agreement_account()": {"PUBLIC"},
    "trust_check_bill_account()": {"PUBLIC"},
    "trust_check_work_order()": {"PUBLIC"},
    "trust_check_work_order_step()": {"PUBLIC"},
    "trust_check_work_order_step_vendor()": {"PUBLIC"},
    "trust_check_hold_release()": {"PUBLIC"},
    "trust_check_hold_allowance()": {"PUBLIC"},
    "trust_check_recurring_bill()": {"PUBLIC"},
    "trust_refuse_moving_opened_at()": {"PUBLIC"},
    "trust_check_request_work_order()": {"PUBLIC"},
    "trust_check_application()": {"PUBLIC"},
    "trust_lock_application_link()": {"PUBLIC"},
    "trust_check_application_decision()": {"PUBLIC"},
    "trust_check_adverse_action()": {"PUBLIC"},
    "trust_check_lease_offer()": {"PUBLIC"},
    "trust_check_bank_statement()": {"PUBLIC"},
    "trust_check_bank_statement_line()": {"PUBLIC"},
    "trust_check_cutover_entry()": {"PUBLIC"},
    "trust_check_bank_statement_total()": {"PUBLIC"},
    "trust_check_staff_role()": {"PUBLIC"},
    "trust_check_staff_invite()": {"PUBLIC"},
    "trust_check_cutover_signer()": {"PUBLIC"},
    "trust_check_staff_role_change()": {"PUBLIC"},
    "trust_name_document_uploader()": {"PUBLIC"},
    "trust_name_document_remover()": {"PUBLIC"},
    "trust_check_document_file()": {"PUBLIC"},
    "trust_check_budget()": {"PUBLIC"},
    "trust_name_custom_role_changer()": {"PUBLIC"},
    "trust_name_recorder()": {"PUBLIC"},
    "trust_check_archival()": {"PUBLIC"},
    "trust_check_group_member()": {"PUBLIC"},
    "trust_check_payout_method()": {"PUBLIC"},
    "trust_check_document_has_file()": {"PUBLIC"},
    "trust_check_recurring_charge_amount()": {"PUBLIC"},
    "trust_check_signer_change()": {"PUBLIC"},
    "trust_check_signers_have_a_broker()": {"PUBLIC"},
    "trust_check_bill_payment_signer()": {"PUBLIC"},
    "trust_check_deposit_return_signer()": {"PUBLIC"},
    "trust_check_draw_signer()": {"PUBLIC"},
    "trust_check_journal_signer()": {"PUBLIC"},
    "trust_check_rent_change()": {"PUBLIC"},
    "trust_check_bill_split()": {"PUBLIC"},
    "trust_check_application_withdrawal()": {"PUBLIC"},
    "trust_check_application_not_withdrawn()": {"PUBLIC"},
    "trust_check_completion_not_withdrawn()": {"PUBLIC"},
    "trust_check_lease_offer_charge()": {"PUBLIC"},
    "trust_check_lease_offer_void()": {"PUBLIC"},
    "trust_check_lease_offer_not_void()": {"PUBLIC"},
    "trust_open_lease_offer_charges()": {"PUBLIC"},
}
MONEY_FUNCTIONS = [signature for signature, callers in FUNCTIONS.items() if "PUBLIC" not in callers]
# Run as the table owner, so trust_app needs no write grant of its own.
SECURITY_DEFINER = {
    "trust_open_ledger_account(uuid,uuid,text,uuid,uuid,uuid)",
    "trust_open_deposit_account(uuid,uuid,uuid,text)",
    "trust_post_transfers(uuid,text,transfer_request[],timestamptz,jsonb)",
    "trust_open_vendor_account(uuid,uuid,uuid)",
    "trust_approve_reconciliation(uuid,uuid,timestamptz,timestamptz,numeric,text,text)",
    "trust_open_lease(uuid,uuid,date,date,numeric,uuid[])",
    "trust_end_lease(uuid,uuid,date)",
    "trust_apply_payment(uuid,uuid,text,numeric)",
    "trust_apply_assistance_payment(uuid,uuid,text,numeric)",  # an authority's payment (0095)
    "trust_reverse_assistance_payment(uuid,uuid,text,text,numeric)",  # and its bounce (0116)
    "trust_bill_back_utility(uuid,uuid,text,date,date,numeric,date,text,numeric,jsonb,uuid)",
    "trust_reverse_payment(uuid,uuid,text,text,numeric)",
    "trust_post_management_fee(uuid,text,date,date,timestamptz)",
    "trust_post_leasing_fee(uuid,uuid,text,timestamptz)",
    "trust_draw_owner(uuid,text,text,numeric,timestamptz)",
    "trust_withdraw_pmc_fees(uuid,uuid,text,numeric,timestamptz)",
    "trust_take_owner_fee(uuid,text,text,numeric,text,text,timestamptz)",
    "trust_set_aside_bill(uuid,uuid,timestamptz)",
    "trust_pay_bill(uuid,uuid,timestamptz)",
    "trust_pay_bill_part(uuid,uuid,numeric,text,timestamptz)",
    "trust_prepare_owner_draws(uuid,date)",
    "trust_roll_over_leases(uuid,date)",
    "trust_pay_bill_amount(trust_bills,numeric,text,timestamptz)",
    "trust_assess_late_fees(uuid,date)",
    "trust_note_rents_charged_late(uuid,date,date)",
    "trust_charge_nsf_fee(uuid,text)",
    "trust_post_opening_balances(uuid,uuid,date,jsonb,numeric,text)",
    "trust_analyze_after_import()",  # ANALYZE needs the tables' owner; it writes no record
    "trust_schema_versions()",  # reads dbmate's schema_migrations, which no role is granted
    "trust_record_owner_contribution(uuid,text,text,numeric,timestamptz,text)",
    "trust_complete_lease_offer(uuid,uuid,uuid)",
    "trust_match_bank_lines(uuid,uuid,uuid[],text[],uuid[],uuid)",
    "trust_match_cutover_opening(uuid,uuid,uuid,uuid)",
    "trust_unmatch_bank_lines(uuid,uuid,uuid)",
    "trust_prepare_bank_reconciliation(uuid,uuid,date)",
    "trust_approve_bank_reconciliation(uuid,uuid)",
    "trust_return_deposit(uuid,uuid,text,text,timestamptz)",
    "trust_pay_deposit_interest(uuid,uuid,date,text,text,text,timestamptz)",
    "trust_remove_lease_tenant(uuid,uuid,uuid,date,uuid)",
    "trust_transfer_lease(uuid,uuid,uuid,date,date,numeric,text,date)",
    "trust_close_year(uuid,integer)",
    "trust_propose_journal_entry(uuid,date,text,transfer_request[],uuid)",
    "trust_post_journal_entry(uuid,uuid)",
    "trust_decline_journal_entry(uuid,uuid,text)",
    "trust_audit()",  # writes the audit log, which no other role may write
    "trust_check_draft()",  # reads the draft's API key, which the AI's role never reads
    "trust_record_event()",  # writes events, which neither the app nor the AI's role may write
    "trust_check_payment_hold()",  # locks the hold's lease, which the app can't
    "trust_check_bill_decision()",  # locks the bill's owner account, which the app can't
    "trust_check_charge_waiver()",  # locks the waived charge, which the app can't
    # Waives a late fee a payment dated within grace shows was never owed (D-078): it writes the
    # waiver credit and locks the fee whichever role the payment came in as.
    "trust_waive_late_fee_paid_in_grace()",
    # Takes a lock on the vendor's reference, and sees a vendor's bills and shared invoices
    # whatever the caller reads.
    "trust_check_bill_reference()",
    "trust_check_shared_bill()",  # checks a shared invoice's parts at commit, as the owner
    "trust_check_ownership_share_line()",  # a share's account is the property's owner's
    "trust_check_ownership_shares()",  # a property's shares come to 100 at commit
    "trust_check_assistance_charge()",  # locks the authority's charge, which the app can't
    "trust_fill_bill_markup()",  # locks the bill's owner account, which the app can't
    # Reads lease offers for the AI role, which never reads them, and returns only each lease's
    # renewal status (founder decision, 2026-10-13).
    "trust_report_lease_expirations(uuid,date)",
    # Reads households' certifications for the AI role, which never reads them, and returns only
    # days and where each stands, never income or household size (migration 0108).
    "trust_report_assistance_compliance(uuid,date)",
    # Works out each lease's deposit interest for the AI role with functions only the app calls
    # (migration 0122).
    "trust_report_deposit_interest(uuid,date)",
    # Reads households' certifications for the AI role, which never reads them, and prints words,
    # limits and rents, never income or household size (migration 0123).
    "trust_report_tax_credit_compliance(uuid,date)",
    # Refunds unapplied cash through the cash, a payout writing the refund only it writes.
    "trust_refund_unapplied_cash(uuid,uuid,numeric,text,text,text,timestamptz)",
    # Records unapplied cash as an owner's contribution, writing the records only it writes
    # (migration 20261116000210).
    "trust_contribute_unapplied_cash(uuid,uuid,text,numeric,text,timestamptz)",
    # Locks the receipt an application or a refund takes from, which the app can't.
    "trust_check_unapplied_use()",
    # The company's cover of a returned payment's shortfall, and its repayment (migration
    # 20261115000100): each posts and writes a record only it writes.
    "trust_cover_returned_payment(uuid,text,text,timestamptz)",
    "trust_repay_company_advance(uuid,text,numeric,text,timestamptz)",
    # The company's cover of what a refund or a part return leaves an owner short (migration
    # 20261116000100), and a refund's check, which reads the signers no app role reads.
    "trust_cover_take_back(uuid,text,text,text[],numeric[],text,timestamptz)",
    "trust_check_refund()",
    # Gives back a fee the company keeps, a lease end's credit of it, as prepaid rent, writing
    # the record only it writes (migration 20261116000220).
    "trust_give_back_company_fees(uuid,uuid,timestamptz)",
    # A payout's money back through the cash, and a check voided (migration 20261116000400):
    # each posts or numbers and writes a record only it writes.
    "trust_return_payout(uuid,text,date,text,text)",
    "trust_void_check(uuid,text,boolean,date,text,text)",
    # Reads the chart of accounts for the AI role through the app's helpers (codes, names today,
    # archivals, payees), returning only the chart (migration 20261106000230).
    "trust_report_chart_of_accounts(uuid)",
}


@pytest.fixture
def nobody(conn):
    conn.execute(
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pms_nobody') "
        "THEN CREATE ROLE pms_nobody NOLOGIN; END IF; END $$"
    )
    return "pms_nobody"


# Everything a migration created in the public schema.
RELATIONS = f"""
    SELECT c.relname FROM pg_class c
    WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
      AND {NOT_FROM_AN_EXTENSION.format(catalog="'pg_class'", oid="c.oid")}
"""
ROUTINES = f"""
    SELECT p.oid::regprocedure::text FROM pg_proc p
    WHERE p.pronamespace = 'public'::regnamespace
      AND {NOT_FROM_AN_EXTENSION.format(catalog="'pg_proc'", oid="p.oid")}
"""


def callers(conn, signature):
    """Roles other than the owner that hold EXECUTE, with PUBLIC spelled out."""
    return {
        row[0]
        for row in conn.execute(
            """
            SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END
            FROM pg_proc p, aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
            WHERE p.oid = %s::regprocedure AND a.privilege_type = 'EXECUTE'
              AND a.grantee <> p.proowner
            """,
            (signature,),
        )
    }


def granted(conn, role, table):
    return {
        privilege
        for privilege in PRIVILEGES
        if conn.execute(
            "SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege)
        ).fetchone()[0]
    }


@pytest.mark.parametrize("table", TABLES)
def test_app_role_table_privileges_are_exact(conn, table):
    assert granted(conn, "trust_app", table) == TABLES[table]


def updatable_columns(conn, table):
    columns = [
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = %s", (table,)
        )
    ]
    return {
        column
        for column in columns
        if conn.execute(
            "SELECT has_column_privilege('trust_app', %s, %s, 'UPDATE')", (table, column)
        ).fetchone()[0]
    }


@pytest.mark.parametrize("table", RENAMEABLE)
def test_app_role_may_update_only_display_names(conn, table):
    assert updatable_columns(conn, table) == {"display_name"}


@pytest.mark.parametrize("table", COLUMN_UPDATES)
def test_app_role_may_update_only_these_columns(conn, table):
    assert updatable_columns(conn, table) == COLUMN_UPDATES[table]


def test_no_other_table_has_a_column_the_app_may_update(conn):
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT c.relname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid,"
            " aclexplode(a.attacl) x WHERE c.relnamespace = 'public'::regnamespace"
            " AND x.grantee = 'trust_app'::regrole AND x.privilege_type = 'UPDATE'"
        )
    }
    assert tables == set(RENAMEABLE) | set(COLUMN_UPDATES)


def test_every_relation_and_function_is_pinned(conn):
    relations = {row[0] for row in conn.execute(RELATIONS)}
    routines = {row[0] for row in conn.execute(ROUTINES)}
    pinned = {
        row[0]
        for row in conn.execute(
            "SELECT s::regprocedure::text FROM unnest(%s::text[]) AS s", (list(FUNCTIONS),)
        )
    }

    assert relations == set(TABLES), "pin every table and view in TABLES, with its grants"
    assert routines == pinned, "pin every function in FUNCTIONS, with who may call it"


@pytest.mark.parametrize("signature", FUNCTIONS)
def test_function_callers_are_exact(conn, signature):
    assert callers(conn, signature) == FUNCTIONS[signature]


@pytest.mark.parametrize("signature", FUNCTIONS)
def test_app_role_function_privileges_are_exact(conn, signature):
    allowed = conn.execute(
        "SELECT has_function_privilege('trust_app', %s, 'EXECUTE')", (signature,)
    ).fetchone()[0]
    assert allowed is bool(FUNCTIONS[signature] & {"trust_app", "PUBLIC"})


def test_no_function_that_runs_as_owner_is_callable_by_public(conn):
    # Independent of the pins above: a SECURITY DEFINER function runs with the owner's rights,
    # so leaving PUBLIC's default EXECUTE on one would let any role on the server use them.
    exposed = [
        signature
        for (signature,) in conn.execute(ROUTINES + " AND p.prosecdef")
        if "PUBLIC" in callers(conn, signature)
    ]
    assert exposed == []


def test_no_role_but_the_owner_may_delete_or_truncate(conn):
    # Ledger history is append-only and the app role never deletes (CLAUDE.md), whatever a
    # migration grants.
    grants = conn.execute(
        """
        SELECT c.relname, CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END,
               a.privilege_type
        FROM pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
        WHERE c.relnamespace = 'public'::regnamespace AND a.grantee <> c.relowner
          AND a.privilege_type IN ('DELETE', 'TRUNCATE')
        """
    ).fetchall()
    assert grants == []


@pytest.mark.parametrize("table", TABLES)
def test_ai_role_reads_only_what_the_app_reads(conn, table):
    expected = set() if table in AI_NEVER_READS else TABLES[table] & {"SELECT"}
    assert granted(conn, "trust_ai_agent", table) == expected | AI_WRITES.get(table, set())


def test_the_ai_roles_one_write_is_proposing_a_draft(conn):
    # Every table the AI role may change, by any grant: exactly the drafts, by INSERT, and the app
    # may not write them (only the AI proposes; staff decide).
    writes = {
        table: privileges
        for table in TABLES
        if (privileges := granted(conn, "trust_ai_agent", table) - {"SELECT"})
    }
    assert writes == AI_WRITES == {"trust_drafts": {"INSERT"}}
    assert "INSERT" not in TABLES["trust_drafts"]


def test_ai_role_holds_no_column_grant(conn):
    # trust_app renames records through column grants; the AI role must hold none, since a
    # column-level UPDATE or INSERT is a write the table-level pins above don't show.
    grants = conn.execute(
        """
        SELECT c.relname, a.attname, x.privilege_type
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid, aclexplode(a.attacl) x
        WHERE c.relnamespace = 'public'::regnamespace
          AND x.grantee = 'trust_ai_agent'::regrole
        """
    ).fetchall()
    assert grants == []


@pytest.mark.parametrize("signature", FUNCTIONS)
def test_ai_role_calls_only_the_reports(conn, signature):
    # PUBLIC's functions are the id helpers, a balance check and trigger functions, none of
    # which writes; everything else it may call is a report.
    allowed = conn.execute(
        "SELECT has_function_privilege('trust_ai_agent', %s, 'EXECUTE')", (signature,)
    ).fetchone()[0]
    assert allowed is (signature.startswith("trust_report_") or "PUBLIC" in FUNCTIONS[signature])


def test_the_function_that_writes_the_ledger_keeps_its_search_path_pinned(conn):
    # pgledger_create_transfers does every ledger write (trust_post_transfers calls it). It runs
    # as its caller since 20261009000007 and keeps the search_path 20261009000002 pinned, so
    # whoever calls it, the tables it writes are the schema's own, never look-alikes earlier on
    # a session's search_path.
    config = conn.execute(
        "SELECT proconfig FROM pg_proc WHERE oid = %s::regprocedure",
        ("pgledger_create_transfers(transfer_request[],timestamptz,jsonb)",),
    ).fetchone()[0]
    assert "search_path=public, pg_temp" in (config or [])


def test_ai_role_has_no_powers_beyond_its_grants(conn):
    attributes = conn.execute(
        "SELECT rolsuper, rolcreaterole, rolcreatedb, rolcanlogin, rolreplication, rolbypassrls"
        " FROM pg_roles WHERE rolname = 'trust_ai_agent'"
    ).fetchone()
    assert attributes == (False,) * 6
    # Not a member of trust_app or any other role whose grants it would inherit.
    memberships = conn.execute(
        "SELECT roleid::regrole::text FROM pg_auth_members WHERE member = 'trust_ai_agent'::regrole"
    ).fetchall()
    assert memberships == []


def test_the_app_may_become_the_ai_role_and_never_holds_its_grants(conn):
    # An API key's request runs as trust_ai_agent (ADR 0011, migration 0201): the app sets the
    # role for the request's transaction (SET LOCAL ROLE) and never inherits it, so its own
    # grants stay its own and the AI's stay the AI's. It can't grant the role on, either.
    memberships = conn.execute(
        "SELECT roleid::regrole::text, inherit_option, set_option, admin_option"
        " FROM pg_auth_members WHERE member = 'trust_app'::regrole"
    ).fetchall()
    assert memberships == [("trust_ai_agent", False, True, False)]
    usage, member, may_set = conn.execute(
        "SELECT pg_has_role('trust_app', 'trust_ai_agent', 'USAGE'),"
        " pg_has_role('trust_app', 'trust_ai_agent', 'MEMBER'),"
        " pg_has_role('trust_app', 'trust_ai_agent', 'SET')"
    ).fetchone()
    assert (usage, member, may_set) == (False, True, True)


def test_the_app_as_the_ai_role_reads_only_what_the_ai_reads(app_conn):
    # Once it becomes the AI's role, the app holds that role's grants and no more: a credential
    # it reads as itself is refused, and nothing that writes is allowed.
    with app_conn.transaction():
        app_conn.execute("SET LOCAL ROLE trust_ai_agent")
        assert app_conn.execute("SELECT current_user").fetchone() == ("trust_ai_agent",)
        refused = [
            table
            for table in ("trust_api_keys", "trust_logins", "trust_contacts")
            if not app_conn.execute(
                "SELECT has_table_privilege(current_user, %s, 'SELECT')", (table,)
            ).fetchone()[0]
        ]
        assert refused == ["trust_api_keys", "trust_logins", "trust_contacts"]
        with pytest.raises(psycopg.errors.InsufficientPrivilege), app_conn.transaction():
            app_conn.execute("SELECT count(*) FROM trust_api_keys")
    assert app_conn.execute("SELECT current_user").fetchone() == ("trust_app",)


@pytest.mark.parametrize("table", TABLES)
def test_other_roles_get_no_table_privileges(conn, nobody, table):
    assert granted(conn, nobody, table) == set()


@pytest.mark.parametrize("signature", MONEY_FUNCTIONS)
def test_other_roles_cannot_call_money_functions(conn, nobody, signature):
    allowed = conn.execute(
        "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (nobody, signature)
    ).fetchone()[0]
    assert allowed is False


@pytest.mark.parametrize("signature", FUNCTIONS)
def test_only_the_write_paths_run_as_owner_with_a_pinned_search_path(conn, signature):
    definer, config = conn.execute(
        "SELECT prosecdef, proconfig FROM pg_proc WHERE oid = %s::regprocedure", (signature,)
    ).fetchone()
    assert definer is (signature in SECURITY_DEFINER)
    if definer:
        assert "search_path=public, pg_temp" in (config or [])


def test_row_level_security_only_hides_the_audit_rows_the_ai_may_not_read(conn):
    """The audit log is the one table with row-level security (migration 20261013000043): the
    app reads all of it, and the AI only the rows of tables it may read. Nobody else may read
    the log, and the policies only ever filter what a grant already allows."""
    secured = conn.execute(
        "SELECT relname, relforcerowsecurity FROM pg_class"
        " WHERE relnamespace = 'public'::regnamespace AND relrowsecurity"
    ).fetchall()
    policies = conn.execute(
        "SELECT policyname, permissive, roles::text[], cmd, qual FROM pg_policies"
        " WHERE schemaname = 'public' ORDER BY policyname"
    ).fetchall()

    assert secured == [("trust_audit_log", False)]
    assert policies == [
        (
            "trust_audit_log_ai",
            "PERMISSIVE",
            ["trust_ai_agent"],
            "SELECT",
            "has_table_privilege((to_regclass(('public.'::text || quote_ident(table_name))))"
            "::oid, 'SELECT'::text)",
        ),
        ("trust_audit_log_app", "PERMISSIVE", ["trust_app"], "SELECT", "true"),
    ]
