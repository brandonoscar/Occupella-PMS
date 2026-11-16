-- Unit 1's tenant ledger through January 31, 2026, with a refund and a bounce (migration
-- 20261116000100: a refund's line reads 'refund'). Worked by hand:
--   Jan 1 rent 1500.00 -> 1500.00; Jan 3 payment online 1500.00 -> 0.00;
--   Jan 5 fee 100.00 -> 100.00; Jan 6 Check 104 100.00 -> 0.00;
--   Jan 10 refund of 200.00 of the payment online (owed again) -> 200.00;
--   Jan 12 Check 104 bounced -> 300.00.
--   Closing: charged 1600.00, paid 1300.00, balance 300.00.
INSERT INTO trust_pmcs (pmc_id, display_name)
VALUES ('00000000-0000-4000-8000-000000000001', 'Golden PMC');

INSERT INTO trust_bank_accounts (id, pmc_id, kind, display_name) VALUES
('00000000-0000-4000-8000-000000000011', '00000000-0000-4000-8000-000000000001', 'operating',
 'Golden operating trust account');

INSERT INTO trust_owners (id, pmc_id, display_name) VALUES
('00000000-0000-4000-8000-000000000021', '00000000-0000-4000-8000-000000000001', 'Owner 1');

INSERT INTO trust_properties (id, pmc_id, display_name) VALUES
('00000000-0000-4000-8000-000000000031', '00000000-0000-4000-8000-000000000001', 'Property 1');

INSERT INTO trust_units (id, pmc_id, property_id, display_name) VALUES
('00000000-0000-4000-8000-000000000041', '00000000-0000-4000-8000-000000000001',
 '00000000-0000-4000-8000-000000000031', 'Unit 1');

INSERT INTO trust_tenants (id, pmc_id, property_id, display_name) VALUES
('00000000-0000-4000-8000-000000000061', '00000000-0000-4000-8000-000000000001',
 '00000000-0000-4000-8000-000000000031', 'Tenant 1');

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

CREATE TEMP VIEW golden_account AS
SELECT t.ledger_account_id AS id, t.kind AS name
FROM trust_ledger_accounts AS t
WHERE t.pmc_id = '00000000-0000-4000-8000-000000000001';

SELECT trust_open_lease(
    '00000000-0000-4000-8000-000000000001', '00000000-0000-4000-8000-000000000041',
    '2026-01-01', NULL, 1500.00, ARRAY['00000000-0000-4000-8000-000000000061']::uuid[]
);

INSERT INTO trust_charges (id, pmc_id, lease_id, due_on, kind, amount, memo)
SELECT c.id, l.pmc_id, l.id, c.due_on, c.kind, c.amount, c.memo
FROM (VALUES
    ('00000000-0000-4000-8000-000000000101'::uuid, '2026-01-01'::date, 'rent', 1500.00,
     'January rent'),
    ('00000000-0000-4000-8000-000000000102', '2026-01-05', 'fee', 100.00, 'Parking')
) AS c (id, due_on, kind, amount, memo)
JOIN trust_leases AS l ON l.unit_id = '00000000-0000-4000-8000-000000000041';

-- Payments: (n, charge, amount, date, memo), each its own transfer into the owner's account.
CREATE TEMP TABLE golden_paid AS
SELECT p.n, p.charge_id, p.amount,
       (pgledger_create_transfer(
           (SELECT id FROM golden_account WHERE name = 'bank_cash'),
           (SELECT id FROM golden_account WHERE name = 'owner_property'),
           p.amount, p.event_at, jsonb_build_object('memo', p.memo)
       )).id AS transfer_id
FROM (VALUES
    (1, '00000000-0000-4000-8000-000000000101'::uuid, 1500.00,
     '2026-01-03 15:00:00+00'::timestamptz, 'Paid online (bank)'),
    (2, '00000000-0000-4000-8000-000000000102', 100.00, '2026-01-06 15:00:00+00', 'Check 104')
) AS p (n, charge_id, amount, event_at, memo)
ORDER BY p.n;

SELECT trust_apply_payment('00000000-0000-4000-8000-000000000001', g.charge_id, g.transfer_id,
                           g.amount)
FROM golden_paid AS g ORDER BY g.n;

-- What each gave back, to the cash: (n, the payment, amount, date, kind, memo).
SELECT trust_reverse_payment(
    '00000000-0000-4000-8000-000000000001', g.charge_id, g.transfer_id,
    (pgledger_create_transfer(
        (SELECT id FROM golden_account WHERE name = 'owner_property'),
        (SELECT id FROM golden_account WHERE name = 'bank_cash'),
        b.amount, b.event_at, jsonb_build_object('kind', b.kind, 'memo', b.memo)
    )).id,
    b.amount
)
FROM (VALUES
    (1, 1, 200.00, '2026-01-10 15:00:00+00'::timestamptz, 'payment refunded',
     'Refund of a payment online'),
    (2, 2, 100.00, '2026-01-12 15:00:00+00', 'bounced payment', 'Returned payment')
) AS b (n, paid, amount, event_at, kind, memo)
JOIN golden_paid AS g ON g.n = b.paid
ORDER BY b.n;

SELECT * FROM trust_report_tenant_ledger(
    '00000000-0000-4000-8000-000000000001',
    (SELECT id FROM trust_leases WHERE unit_id = '00000000-0000-4000-8000-000000000041'),
    '2026-01-31'
);
