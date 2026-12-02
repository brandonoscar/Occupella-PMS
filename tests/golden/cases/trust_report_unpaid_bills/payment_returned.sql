-- Unpaid bills at the end of April 30, 2026, after a payment came back (migration
-- 20261116000400, docs/edge-cases.md P-116). Worked by hand:
--   Vendor 1  INV-R1  Property 1  due Apr 15  15 days  1-30  300.00  set aside 300.00
--             (paid by ACH Apr 10, returned by the bank Apr 20: owed again, its money held
--             for the vendor)
--             INV-R2  paid by ACH Apr 12, not returned: not listed.
--   Total 300.00, set aside 300.00.
INSERT INTO trust_pmcs (pmc_id, display_name)
VALUES ('00000000-0000-4000-8000-000000000001', 'Golden PMC');

INSERT INTO trust_bank_accounts (id, pmc_id, kind, display_name) VALUES
('00000000-0000-4000-8000-000000000011', '00000000-0000-4000-8000-000000000001', 'operating',
 'Golden operating trust account');

INSERT INTO trust_owners (id, pmc_id, display_name) VALUES
('00000000-0000-4000-8000-000000000021', '00000000-0000-4000-8000-000000000001', 'Owner 1');

INSERT INTO trust_properties (id, pmc_id, display_name) VALUES
('00000000-0000-4000-8000-000000000031', '00000000-0000-4000-8000-000000000001', 'Property 1');

INSERT INTO trust_vendors (id, pmc_id, display_name) VALUES
('00000000-0000-4000-8000-000000000051', '00000000-0000-4000-8000-000000000001', 'Vendor 1');

INSERT INTO trust_staff (id, pmc_id, display_name) VALUES
('00000000-0000-4000-8000-000000000061', '00000000-0000-4000-8000-000000000001',
 'Golden Manager');

-- The company's first admin, who then gives themself disburse.
INSERT INTO trust_staff_roles (pmc_id, staff_id, role, granted) VALUES
('00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000061', 'admin', true);
SELECT set_config('trust.staff_id', '00000000-0000-4000-8000-000000000061', false);
INSERT INTO trust_staff_roles (pmc_id, staff_id, role, granted) VALUES
('00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000061', 'disburse',
 true);

SELECT trust_open_ledger_account(
    '00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000011',
    a.kind, a.owner, a.property, NULL
)
FROM (VALUES
    (1, 'bank_cash', NULL::uuid, NULL::uuid),
    (2, 'owner_property', '00000000-0000-4000-8000-000000000021'::uuid,
     '00000000-0000-4000-8000-000000000031'::uuid)
) AS a (n, kind, owner, property)
ORDER BY a.n;

SELECT trust_open_vendor_account(
    '00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000011',
    '00000000-0000-4000-8000-000000000051'
);

CREATE TEMP VIEW golden_account AS
SELECT t.ledger_account_id AS id, coalesce(pr.display_name, t.kind) AS name
FROM trust_ledger_accounts AS t
LEFT JOIN trust_properties AS pr ON pr.id = t.property_id
WHERE t.pmc_id = '00000000-0000-4000-8000-000000000001' AND t.kind <> 'vendor_payable';

INSERT INTO trust_management_agreements (pmc_id, ledger_account_id, starts_on, approval_limit)
SELECT '00000000-0000-4000-8000-000000000001', a.id, '2025-01-01', 10000.00
FROM golden_account AS a WHERE a.name = 'Property 1';

SELECT pgledger_create_transfer(
    (SELECT id FROM golden_account WHERE name = 'bank_cash'),
    (SELECT id FROM golden_account WHERE name = 'Property 1'),
    1000.00, '2026-04-01 15:00:00+00', jsonb_build_object('memo', 'Golden owner contribution')
);

INSERT INTO trust_bills (
    id, pmc_id, vendor_id, ledger_account_id, reference, bill_date, due_on, amount, memo
)
SELECT b.id, '00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000051',
       a.id, b.reference, '2026-04-01', b.due_on, b.amount, 'Golden repair'
FROM (VALUES
    ('00000000-0000-4000-8000-000000000101'::uuid, 'INV-R1', '2026-04-15'::date, 300.00),
    ('00000000-0000-4000-8000-000000000102', 'INV-R2', '2026-04-15', 120.00)
) AS b (id, reference, due_on, amount)
JOIN golden_account AS a ON a.name = 'Property 1';

-- Both paid by ACH; the first came back on April 20, recorded by the manager.
SELECT set_config('trust.staff_id', '00000000-0000-4000-8000-000000000061', false);

INSERT INTO trust_payout_methods (pmc_id, transfer_id, method)
SELECT '00000000-0000-4000-8000-000000000001', trust_pay_bill(
    '00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000101',
    '2026-04-10 10:00:00+00'
), 'EFT';

INSERT INTO trust_payout_methods (pmc_id, transfer_id, method)
SELECT '00000000-0000-4000-8000-000000000001', trust_pay_bill(
    '00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000102',
    '2026-04-12 10:00:00+00'
), 'EFT';

SELECT trust_return_payout(
    '00000000-0000-4000-8000-000000000001',
    (SELECT p.transfer_id FROM trust_bill_payments AS p
     WHERE p.bill_id = '00000000-0000-4000-8000-000000000101' AND p.step = 'paid'),
    '2026-04-20', 'Account closed', 'golden-return'
);

SELECT * FROM trust_report_unpaid_bills('00000000-0000-4000-8000-000000000001', '2026-04-30');
