-- migrate:up
-- The company gives back an unearned fee it keeps (the founder, 2026-11-15, GitHub issue #1;
-- docs/edge-cases.md M-153). A lease ending mid-month credits each monthly charge for the days
-- after its end (trust_end_lease, migration 0051). A fee the company keeps whose credit finds it
-- unpaid comes off that fee (migration 20261107000100); one the tenant had paid in full could
-- not, so its credit came off the rent: the company kept the whole fee and the owner got that
-- much less rent. Now the company gives that credit back: its unearned part (the same days'
-- share the credit is) moves from the company's fee account, where the fee was paid, to the
-- tenant's prepaid rent in the same trust bank account, so the credit is paid out and the
-- owner's rent stays whole. Move-out then uses that prepaid rent for what is owed, or pays it
-- back (migration 20261115000240, M-072).
--
--   trust_company_fee_givebacks     what the company gave back of a fee it keeps, a lease end
--                                   credited after it was paid: the fee, its lease, the tenant
--                                   whose prepaid rent took it, the fee account it left, the
--                                   transfer, how much; naming who when staff did it.
--   trust_company_fees_owed_back    what is still owed back of each such fee of a lease (or of
--                                   the company's leases): what of its lease end's credits it
--                                   can't take, once what was paid, bounced and given back count,
--                                   and the fee account its payments went to.
--   trust_give_back_company_fees    gives back what is owed of a lease's fees, each from its fee
--                                   account, only while that account holds all of it: one the
--                                   company's fees were taken out of already waits for staff,
--                                   who record the company's own deposit for what it is short
--                                   first (POST /api/rent/leases/<id>/company-fees-back). The
--                                   books record money the bank holds; the company's own money
--                                   comes into trust only once the company deposits it.
--   trust_end_lease                 gives back what its credits leave owed, as it ends a lease.
--
-- What was given back is paid out of the credit, as a bounce puts back a payment: the open
-- charges (trust_open_charges), what a lease owes (trust_lease_owed), the delinquency, owner
-- balance sheet and rent roll reports count it, and the tenant ledger shows it on a line of its
-- own. Append-only, audited; the AI role reads the table and calls none of this.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE trust_company_fee_givebacks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL,
    lease_id uuid NOT NULL,
    -- The fee the company keeps whose lease end's credit this pays out.
    charge_id uuid NOT NULL REFERENCES trust_charges (id),
    tenant_id uuid NOT NULL REFERENCES trust_tenants (id),
    fee_account text NOT NULL REFERENCES trust_ledger_accounts (ledger_account_id),
    prepaid_account text NOT NULL REFERENCES trust_ledger_accounts (ledger_account_id),
    amount numeric NOT NULL CHECK (amount > 0 AND amount = round(amount, 2)),
    transfer_id text NOT NULL UNIQUE REFERENCES pgledger_transfers (id),
    recorded_by uuid,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (pmc_id, lease_id) REFERENCES trust_leases (pmc_id, id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_company_fee_givebacks_charge ON trust_company_fee_givebacks (charge_id);
CREATE INDEX trust_company_fee_givebacks_lease ON trust_company_fee_givebacks (pmc_id, lease_id);
CREATE INDEX trust_company_fee_givebacks_tenant ON trust_company_fee_givebacks (tenant_id);
CREATE INDEX trust_company_fee_givebacks_fee_account
ON trust_company_fee_givebacks (fee_account);
CREATE INDEX trust_company_fee_givebacks_prepaid_account
ON trust_company_fee_givebacks (prepaid_account);
CREATE INDEX trust_company_fee_givebacks_recorded_by
ON trust_company_fee_givebacks (pmc_id, recorded_by);

REVOKE ALL ON trust_company_fee_givebacks FROM PUBLIC;
GRANT SELECT ON trust_company_fee_givebacks TO trust_app, trust_ai_agent;

CREATE TRIGGER trust_recorded_by BEFORE INSERT ON trust_company_fee_givebacks
FOR EACH ROW EXECUTE FUNCTION trust_name_recorder();
CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_company_fee_givebacks
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_company_fee_givebacks
FOR EACH ROW EXECUTE FUNCTION trust_audit();

-- What is owed back of each fee the company keeps that a lease end credited (of one lease, or of
-- every lease of the company): what of those credits the fee can't take once what was paid of
-- it, bounced back and given back already count, as trust_open_charges counts a waiver's spare
-- (a waiver of the fee is taken first), and the company's fee account its payments went to.
CREATE FUNCTION trust_company_fees_owed_back(p_pmc_id uuid, p_lease_id uuid)
RETURNS TABLE (lease_id uuid, charge_id uuid, fee_account text, amount numeric)
LANGUAGE sql
STABLE
SET search_path = public, pg_temp
AS $$
    WITH fees AS (
        SELECT c.id, c.lease_id, sum(a.amount) AS ended,
               coalesce((SELECT sum(k.amount) FROM trust_charge_waivers AS w
                         JOIN trust_charges AS k ON k.id = w.credit_charge_id
                         WHERE w.waived_charge_id = c.id), 0) AS waived,
               c.amount
               - coalesce((SELECT sum(cp.amount) FROM trust_charge_payments AS cp
                           WHERE cp.charge_id = c.id), 0)
               + coalesce((SELECT sum(r.amount) FROM trust_payment_reversals AS r
                           WHERE r.charge_id = c.id), 0)
               + coalesce((SELECT sum(g.amount) FROM trust_company_fee_givebacks AS g
                           WHERE g.charge_id = c.id), 0) AS left_owing
        FROM trust_lease_end_adjustments AS x
        JOIN trust_charges AS a ON a.id = x.adjustment_charge_id AND a.kind = 'credit'
        JOIN trust_charges AS c ON c.id = x.charge_id
        WHERE x.pmc_id = p_pmc_id AND (p_lease_id IS NULL OR c.lease_id = p_lease_id)
          AND c.kind <> 'credit' AND trust_charge_payee(c) = 'company'
        GROUP BY c.id
    ),
    owed AS (
        SELECT f.lease_id, f.id,
               least(f.waived + f.ended - least(greatest(f.left_owing, 0), f.waived + f.ended),
                     f.ended) AS amount
        FROM fees AS f
    )
    SELECT o.lease_id, o.id,
           (SELECT t.to_account_id
            FROM trust_charge_payments AS cp
            JOIN pgledger_transfers AS t ON t.id = cp.transfer_id
            JOIN trust_ledger_accounts AS f
                ON f.ledger_account_id = t.to_account_id AND f.kind = 'pmc_income'
            WHERE cp.charge_id = o.id
            ORDER BY cp.created_at DESC, t.id DESC
            LIMIT 1),
           o.amount
    FROM owed AS o
    WHERE o.amount > 0
    ORDER BY o.lease_id, o.id
$$;
REVOKE ALL ON FUNCTION trust_company_fees_owed_back(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trust_company_fees_owed_back(uuid, uuid) TO trust_app;

-- Gives back what is owed of a lease's fees the company keeps: each from the fee account its
-- payments went to, into the prepaid rent of the tenant who holds what is paid ahead (one staying
-- on the lease first, as the app's payments choose), dated p_event_at, once what it owes is
-- worked out again. A fee account that doesn't hold all a fee is owed back gives none of it: it
-- waits. Returns what it gave.
CREATE FUNCTION trust_give_back_company_fees(
    p_pmc_id uuid, p_lease_id uuid, p_event_at timestamptz
) RETURNS numeric
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_tenant uuid;
    v_owed record;
    v_fee trust_ledger_accounts;
    v_held numeric;
    v_prepaid text;
    v_memo text;
    v_n bigint;
    v_transfer text;
    v_given numeric := 0::numeric;
BEGIN
    -- Two at once of one lease wait for each other, so the second counts what the first gave.
    PERFORM pg_advisory_xact_lock(hashtextextended('company fees given back of ' || p_lease_id, 0));
    SELECT lt.tenant_id INTO v_tenant
    FROM trust_lease_tenants AS lt
    JOIN trust_tenants AS t ON t.id = lt.tenant_id
    WHERE lt.lease_id = p_lease_id AND lt.pmc_id = p_pmc_id
    ORDER BY EXISTS (SELECT 1 FROM trust_lease_departures AS d
                     WHERE d.lease_id = lt.lease_id AND d.tenant_id = lt.tenant_id),
             t.display_name COLLATE "C", t.id
    LIMIT 1;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trust: no lease % in PMC %', p_lease_id, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    FOR v_owed IN
        SELECT o.charge_id, o.fee_account, o.amount
        FROM trust_company_fees_owed_back(p_pmc_id, p_lease_id) AS o
        WHERE o.fee_account IS NOT NULL
        ORDER BY o.charge_id
    LOOP
        SELECT a.* INTO STRICT v_fee
        FROM trust_ledger_accounts AS a WHERE a.ledger_account_id = v_owed.fee_account;
        -- What the fee account holds, locked so a withdrawal of the company's fees waits.
        SELECT l.balance INTO STRICT v_held
        FROM pgledger_accounts AS l WHERE l.id = v_owed.fee_account
        FOR NO KEY UPDATE;
        IF v_held < v_owed.amount THEN
            CONTINUE;  -- its fees were taken out of trust: it waits for the company's deposit
        END IF;
        SELECT a.ledger_account_id INTO v_prepaid
        FROM trust_ledger_accounts AS a
        WHERE a.bank_account_id = v_fee.bank_account_id AND a.kind = 'prepaid_rent'
          AND a.tenant_id = v_tenant;
        IF NOT FOUND THEN
            v_prepaid := trust_open_ledger_account(
                p_pmc_id, v_fee.bank_account_id, 'prepaid_rent', NULL, NULL, v_tenant
            );
        END IF;
        SELECT coalesce(c.memo, 'Fee') INTO STRICT v_memo
        FROM trust_charges AS c WHERE c.id = v_owed.charge_id;
        SELECT count(*) INTO v_n
        FROM trust_company_fee_givebacks AS g WHERE g.charge_id = v_owed.charge_id;
        SELECT p.id INTO v_transfer
        FROM trust_post_transfers(
            p_pmc_id,
            'fee given back/' || v_owed.charge_id || '/' || (v_n + 1),
            ARRAY[(v_owed.fee_account, v_prepaid, v_owed.amount)::transfer_request],
            p_event_at,
            jsonb_build_object(
                'key', 'fee given back/' || v_owed.charge_id || '/' || (v_n + 1),
                'kind', 'company fee given back',
                'lease_id', p_lease_id,
                'charge_id', v_owed.charge_id,
                'memo', v_memo || ': the days after the lease ended, given back as prepaid rent'
            )
        ) AS p;
        INSERT INTO trust_company_fee_givebacks (
            pmc_id, lease_id, charge_id, tenant_id, fee_account, prepaid_account, amount,
            transfer_id
        ) VALUES (
            p_pmc_id, p_lease_id, v_owed.charge_id, v_tenant, v_owed.fee_account, v_prepaid,
            v_owed.amount, v_transfer
        );
        v_given := v_given + v_owed.amount;
    END LOOP;
    RETURN v_given;
END;
$$;
REVOKE ALL ON FUNCTION trust_give_back_company_fees(uuid, uuid, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trust_give_back_company_fees(uuid, uuid, timestamptz) TO trust_app;

CREATE OR REPLACE FUNCTION trust_end_lease(p_pmc_id uuid, p_lease_id uuid, p_ends_on date) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_old trust_leases;
    v_new trust_leases;
    v_charge record;
    v_adjustment uuid;
BEGIN
    -- Wait for a rent run of the PMC under way, so the charges it makes are seen below, and keep
    -- the next one from charging until this commits.
    PERFORM pg_advisory_xact_lock(hashtextextended('lease days of ' || p_pmc_id, 0));
    SELECT l.* INTO v_old FROM trust_leases AS l WHERE l.id = p_lease_id AND l.pmc_id = p_pmc_id;
    UPDATE trust_leases SET ends_on = p_ends_on WHERE id = p_lease_id AND pmc_id = p_pmc_id
    RETURNING * INTO v_new;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trust: no lease % in PMC %', p_lease_id, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    -- The tenant's charges the rent run makes (rent, and a recurring charge's).
    FOR v_charge IN
        SELECT k.id, k.due_on, k.label, k.was, k.now
        FROM (
            SELECT c.id, c.due_on,
                   coalesce(rc.memo, 'Rent') AS label,
                   (CASE WHEN c.kind = 'credit' THEN -c.amount ELSE c.amount END)
                   + coalesce((
                       SELECT sum(CASE WHEN a.kind = 'credit' THEN -a.amount ELSE a.amount END)
                       FROM trust_lease_end_adjustments AS x
                       JOIN trust_charges AS a ON a.id = x.adjustment_charge_id
                       WHERE x.charge_id = c.id
                   ), 0) AS net,
                   (CASE WHEN c.kind = 'credit' THEN -1 ELSE 1 END) * (
                       w.amount - CASE WHEN aid.id IS NULL THEN 0 ELSE
                           trust_assistance_part(w.amount, aid.monthly_rent, aid.monthly_assistance)
                       END
                   ) AS was,
                   (CASE WHEN c.kind = 'credit' THEN -1 ELSE 1 END) * (
                       n.amount - CASE WHEN aid.id IS NULL THEN 0 ELSE
                           trust_assistance_part(n.amount, aid.monthly_rent, aid.monthly_assistance)
                       END
                   ) AS now
            FROM trust_charges AS c
            LEFT JOIN trust_recurring_charges AS rc ON rc.id = c.recurring_charge_id
            -- The authority's part of the same month's rent, if it pays part of it.
            LEFT JOIN trust_assistance_charges AS aid
                ON c.kind = 'rent' AND aid.lease_id = c.lease_id AND aid.source = 'rent'
                AND date_trunc('month', aid.due_on::timestamp)
                    = date_trunc('month', c.due_on::timestamp)
            CROSS JOIN LATERAL (
                SELECT greatest((
                    SELECT r.amount FROM trust_rent_for_month(
                        v_old.starts_on, v_old.ends_on,
                        coalesce(rc.amount, trust_rent_on(p_lease_id, c.due_on)), c.due_on
                    ) AS r
                ), 0) AS amount
            ) AS w
            CROSS JOIN LATERAL (
                SELECT greatest((
                    SELECT r.amount FROM trust_rent_for_month(
                        v_new.starts_on, v_new.ends_on,
                        coalesce(rc.amount, trust_rent_on(p_lease_id, c.due_on)), c.due_on
                    ) AS r
                ), 0) AS amount
            ) AS n
            WHERE c.lease_id = p_lease_id
              AND (c.kind = 'rent' OR c.recurring_charge_id IS NOT NULL)
        ) AS k
        WHERE k.net = k.was AND k.now <> k.was
        ORDER BY k.due_on, k.id
    LOOP
        INSERT INTO trust_charges (pmc_id, lease_id, due_on, kind, amount, memo)
        VALUES (
            p_pmc_id, p_lease_id, v_charge.due_on,
            CASE WHEN v_charge.now < v_charge.was THEN 'credit' ELSE 'fee' END,
            abs(v_charge.now - v_charge.was),
            v_charge.label || ' due ' || to_char(v_charge.due_on, 'YYYY-MM-DD') || CASE
                WHEN abs(v_charge.now) < abs(v_charge.was)
                    THEN ': the days after the lease ends ' || to_char(p_ends_on, 'YYYY-MM-DD')
                WHEN p_ends_on IS NULL THEN ': the days back, the lease no longer ends'
                ELSE ': the days back, the lease now ends ' || to_char(p_ends_on, 'YYYY-MM-DD')
            END
        )
        RETURNING id INTO v_adjustment;
        INSERT INTO trust_lease_end_adjustments (adjustment_charge_id, pmc_id, charge_id, ends_on)
        VALUES (v_adjustment, p_pmc_id, v_charge.id, p_ends_on);
    END LOOP;

    -- The authority's part of each month's rent, the same way: one that, with the lease ends'
    -- adjustments of it, stands at its part of the month's days under the old end.
    FOR v_charge IN
        SELECT k.id, k.due_on, k.housing_authority_id, k.was, k.now
        FROM (
            SELECT a.id, a.due_on, a.housing_authority_id,
                   a.amount + coalesce((
                       SELECT sum(CASE x.kind WHEN 'credit' THEN -x.amount ELSE x.amount END)
                       FROM trust_assistance_charges AS x
                       WHERE x.adjusts_id = a.id AND x.source = 'lease end'
                   ), 0) AS net,
                   trust_assistance_part(greatest((
                       SELECT r.amount FROM trust_rent_for_month(
                           v_old.starts_on, v_old.ends_on, trust_rent_on(p_lease_id, a.due_on),
                           a.due_on
                       ) AS r
                   ), 0), a.monthly_rent, a.monthly_assistance) AS was,
                   trust_assistance_part(greatest((
                       SELECT r.amount FROM trust_rent_for_month(
                           v_new.starts_on, v_new.ends_on, trust_rent_on(p_lease_id, a.due_on),
                           a.due_on
                       ) AS r
                   ), 0), a.monthly_rent, a.monthly_assistance) AS now
            FROM trust_assistance_charges AS a
            WHERE a.lease_id = p_lease_id AND a.source = 'rent'
        ) AS k
        WHERE k.net = k.was AND k.now <> k.was
        ORDER BY k.due_on, k.id
    LOOP
        INSERT INTO trust_assistance_charges (
            pmc_id, lease_id, housing_authority_id, due_on, kind, amount, memo, source, adjusts_id
        ) VALUES (
            p_pmc_id, p_lease_id, v_charge.housing_authority_id, v_charge.due_on,
            CASE WHEN v_charge.now < v_charge.was THEN 'credit' ELSE 'charge' END,
            abs(v_charge.now - v_charge.was),
            'Rent due ' || to_char(v_charge.due_on, 'YYYY-MM-DD') || CASE
                WHEN v_charge.now < v_charge.was
                    THEN ': the days after the lease ends ' || to_char(p_ends_on, 'YYYY-MM-DD')
                WHEN p_ends_on IS NULL THEN ': the days back, the lease no longer ends'
                ELSE ': the days back, the lease now ends ' || to_char(p_ends_on, 'YYYY-MM-DD')
            END,
            'lease end', v_charge.id
        );
    END LOOP;

    -- What it credited of a monthly fee the company keeps and was paid already in full can't
    -- come off that fee: the company gives it back as the tenant's prepaid rent, from its fee
    -- account, on the company's day, never off the owner's rent (migration 20261116000220,
    -- docs/edge-cases.md M-153). One its fee account can't cover waits for staff.
    PERFORM trust_give_back_company_fees(
        p_pmc_id, p_lease_id, trust_pmc_day(p_pmc_id)::timestamp AT TIME ZONE 'UTC'
    );
END;
$$;

CREATE OR REPLACE FUNCTION trust_open_charges(p_pmc_id uuid, p_lease_id uuid, p_at timestamp with time zone) RETURNS TABLE(lease_id uuid, charge_id uuid, open numeric)
    LANGUAGE sql STABLE ROWS 20
    SET search_path TO 'public', 'pg_temp'
    SET jit TO 'off'
    AS $$
    WITH mine AS (
        -- One lease's charges by its index, or, given no lease, every charge of the PMC: each
        -- branch runs only when its parameter says so.
        SELECT c.id, c.lease_id, c.kind, c.amount, c.due_on, c.created_at,
               trust_pay_rank(c) AS pay_rank
        FROM trust_charges AS c
        WHERE p_lease_id IS NOT NULL AND c.lease_id = p_lease_id AND c.pmc_id = p_pmc_id
        UNION ALL
        SELECT c.id, c.lease_id, c.kind, c.amount, c.due_on, c.created_at, trust_pay_rank(c)
        FROM trust_charges AS c
        WHERE p_lease_id IS NULL AND c.pmc_id = p_pmc_id
    ),
    charged AS (
        SELECT c.id, c.lease_id, c.kind, c.amount, c.due_on, c.created_at, c.pay_rank,
               c.amount
               - coalesce((
                   SELECT sum(cp.amount)
                   FROM trust_charge_payments AS cp
                   JOIN pgledger_transfers AS t ON t.id = cp.transfer_id
                   WHERE cp.charge_id = c.id AND t.event_at < p_at
               ), 0)
               + coalesce((
                   SELECT sum(r.amount)
                   FROM trust_payment_reversals AS r
                   JOIN pgledger_transfers AS t ON t.id = r.reversal_id
                   WHERE r.charge_id = c.id AND t.event_at < p_at
               ), 0)
               -- What the company gave back of a fee it keeps that a lease end credited once it
               -- was paid (migration 20261116000220): that credit is paid out, so it takes
               -- nothing more off the rent.
               + coalesce((
                   SELECT sum(g.amount)
                   FROM trust_company_fee_givebacks AS g
                   JOIN pgledger_transfers AS t ON t.id = g.transfer_id
                   WHERE g.charge_id = c.id AND t.event_at < p_at
               ), 0) AS left_owing,
               EXISTS (SELECT 1 FROM trust_charge_waivers AS w
                       WHERE w.credit_charge_id = c.id) AS waiver,
               -- A lease end's credit for a fee the company keeps (migration 20261107000100).
               c.kind = 'credit' AND EXISTS (
                   SELECT 1 FROM trust_lease_end_adjustments AS x
                   JOIN trust_charges AS o ON o.id = x.charge_id
                   WHERE x.adjustment_charge_id = c.id AND trust_charge_payee(o) = 'company'
               ) AS company_end
        FROM mine AS c
    ),
    -- What waivers due before the moment's day take off the charge each one names, and so do a
    -- lease end's credits for fees the company keeps: the company's, never the owner's rent
    -- (migration 20261107000100).
    waived AS (
        SELECT x.id, sum(x.amount) AS amount
        FROM (
            SELECT w.waived_charge_id AS id, k.amount
            FROM charged AS k
            JOIN trust_charge_waivers AS w ON w.credit_charge_id = k.id
            WHERE k.due_on < (p_at AT TIME ZONE 'UTC')::date
            UNION ALL
            SELECT a.charge_id, k.amount
            FROM charged AS k
            JOIN trust_lease_end_adjustments AS a ON a.adjustment_charge_id = k.id
            WHERE k.company_end AND k.due_on < (p_at AT TIME ZONE 'UTC')::date
        ) AS x
        GROUP BY x.id
    ),
    -- Each charge after its own waivers, and what of them it could not take.
    settled AS (
        SELECT k.lease_id, k.id, k.due_on, k.created_at, k.pay_rank,
               k.left_owing - least(greatest(k.left_owing, 0), coalesce(w.amount, 0)) AS left_owing,
               coalesce(w.amount, 0) - least(greatest(k.left_owing, 0), coalesce(w.amount, 0))
                   AS spare
        FROM charged AS k
        LEFT JOIN waived AS w ON w.id = k.id
        WHERE k.kind <> 'credit'
    ),
    -- The rest come off the open charges rent first (migration 0093): credits that waive nothing,
    -- and what a waiver could not take off its own charge.
    credits AS (
        SELECT x.lease_id, sum(x.amount) AS amount
        FROM (
            SELECT k.lease_id, k.amount FROM charged AS k
            WHERE k.kind = 'credit' AND NOT k.waiver AND NOT k.company_end
              AND k.due_on < (p_at AT TIME ZONE 'UTC')::date
            UNION ALL
            SELECT s.lease_id, s.spare FROM settled AS s WHERE s.spare > 0
        ) AS x
        GROUP BY x.lease_id
    ),
    owing AS (
        SELECT s.lease_id, s.id, s.left_owing,
               coalesce(sum(s.left_owing) OVER (
                   PARTITION BY s.lease_id
                   ORDER BY s.pay_rank = 2, s.due_on, s.pay_rank, s.created_at, s.id
                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
               ), 0) AS owing_before
        FROM settled AS s
    )
    SELECT o.lease_id, o.id,
           o.left_owing
           - least(o.left_owing, greatest(coalesce(cr.amount, 0) - o.owing_before, 0))
    FROM owing AS o
    LEFT JOIN credits AS cr ON cr.lease_id = o.lease_id
$$;

CREATE OR REPLACE FUNCTION trust_lease_owed(p_lease_id uuid) RETURNS numeric
    LANGUAGE sql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
    SELECT greatest(
        coalesce((SELECT sum(CASE WHEN c.kind = 'credit' THEN -c.amount ELSE c.amount END)
                  FROM trust_charges AS c WHERE c.lease_id = p_lease_id), 0)
        - coalesce((SELECT sum(p.amount) FROM trust_charge_payments AS p
                    JOIN trust_charges AS c ON c.id = p.charge_id
                    WHERE c.lease_id = p_lease_id), 0)
        + coalesce((SELECT sum(r.amount) FROM trust_payment_reversals AS r
                    JOIN trust_charges AS c ON c.id = r.charge_id
                    WHERE c.lease_id = p_lease_id), 0)
        -- A lease end's credit of a fee the company keeps that it gave back as prepaid rent
        -- (migration 20261116000220) is paid out.
        + coalesce((SELECT sum(g.amount) FROM trust_company_fee_givebacks AS g
                    WHERE g.lease_id = p_lease_id), 0),
        0
    )
$$;

CREATE OR REPLACE FUNCTION trust_report_delinquency(p_pmc_id uuid, p_as_of date) RETURNS TABLE(line integer, item text, property text, unit text, tenants text, current_due numeric, days_1_30 numeric, days_31_60 numeric, days_61_90 numeric, over_90 numeric, total numeric)
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
#variable_conflict use_column
DECLARE
    v_cutoff timestamptz := (p_as_of + 1)::timestamp AT TIME ZONE 'UTC';
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION 'trust: delinquency is as of a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (SELECT pmc.pmc_id FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id) THEN
        RAISE EXCEPTION 'trust: no PMC %', p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    RETURN QUERY
    WITH paid AS (
        -- What of each charge was paid by the end of the day, net of bounces by then.
        SELECT c.id,
               coalesce((
                   SELECT sum(cp.amount)
                   FROM trust_charge_payments AS cp
                   JOIN pgledger_transfers AS tr ON tr.id = cp.transfer_id
                   WHERE cp.charge_id = c.id AND tr.event_at < v_cutoff
               ), 0) - coalesce((
                   SELECT sum(r.amount)
                   FROM trust_payment_reversals AS r
                   JOIN pgledger_transfers AS tr ON tr.id = r.reversal_id
                   WHERE r.charge_id = c.id AND tr.event_at < v_cutoff
               ), 0) - coalesce((
                   -- ... and of what the company gave back of a fee it keeps, a lease end's
                   -- credit of it paid out as prepaid rent (migration 20261116000220).
                   SELECT sum(g.amount)
                   FROM trust_company_fee_givebacks AS g
                   JOIN pgledger_transfers AS tr ON tr.id = g.transfer_id
                   WHERE g.charge_id = c.id AND tr.event_at < v_cutoff
               ), 0) AS amount
        FROM trust_charges AS c
        WHERE c.pmc_id = p_pmc_id
    ),
    waived AS (
        -- What waivers due by the day take off the charge each one names (migration 0079), and
        -- so do a lease end's credits for fees the company keeps: the company's, never the
        -- owner's rent (migration 20261107000100; who keeps a fee is its type's payee when it
        -- was charged, as trust_charge_payee has it, written out: the AI role runs this report).
        SELECT g.id, sum(g.amount) AS amount
        FROM (
            SELECT w.waived_charge_id AS id, k.amount
            FROM trust_charge_waivers AS w
            JOIN trust_charges AS k ON k.id = w.credit_charge_id
            WHERE w.pmc_id = p_pmc_id AND k.due_on <= p_as_of
            UNION ALL
            SELECT a.charge_id, k.amount
            FROM trust_lease_end_adjustments AS a
            JOIN trust_charges AS k ON k.id = a.adjustment_charge_id
            JOIN trust_charges AS src ON src.id = a.charge_id
            LEFT JOIN trust_recurring_charges AS rc ON rc.id = src.recurring_charge_id
            WHERE k.pmc_id = p_pmc_id AND k.kind = 'credit' AND k.due_on <= p_as_of
              AND coalesce((
                  SELECT py.payee FROM trust_charge_type_payees AS py
                  WHERE py.charge_type_id = coalesce(src.charge_type_id, rc.charge_type_id)
                    AND py.created_at <= src.created_at
                  ORDER BY py.id DESC
                  LIMIT 1
              ), 'owner') = 'company'
        ) AS g
        GROUP BY g.id
    ),
    settled AS (
        -- Each charge less what was paid of it and what its own waivers take (up to what was
        -- left), and what of its waivers it could not take.
        -- Each charge's place, as trust_pay_rank gives it (written out here: the AI role runs
        -- this report and calls no function but the reports).
        SELECT c.id, c.lease_id, c.due_on, c.kind, c.created_at,
               CASE
                   WHEN c.kind = 'rent' THEN 0
                   WHEN c.kind = 'fee' AND (
                       c.recurring_charge_id IS NOT NULL
                       OR EXISTS (
                           SELECT 1 FROM trust_lease_end_adjustments AS x
                           JOIN trust_charges AS o ON o.id = x.charge_id
                           WHERE x.adjustment_charge_id = c.id
                             AND (o.kind = 'rent' OR o.recurring_charge_id IS NOT NULL)
                       )
                   ) THEN 1
                   ELSE 2
               END AS pay_rank,
               c.amount - p.amount
               - least(greatest(c.amount - p.amount, 0), coalesce(w.amount, 0)) AS left_owing,
               coalesce(w.amount, 0)
               - least(greatest(c.amount - p.amount, 0), coalesce(w.amount, 0)) AS spare
        FROM trust_charges AS c
        JOIN paid AS p ON p.id = c.id
        LEFT JOIN waived AS w ON w.id = c.id
        WHERE c.pmc_id = p_pmc_id AND c.kind <> 'credit'
    ),
    open_charges AS (
        -- Each charge due by the day with what is left of it, rent first (migration 0093).
        SELECT s.lease_id, s.due_on, s.left_owing,
               sum(s.left_owing) OVER (
                   PARTITION BY s.lease_id
                   ORDER BY s.pay_rank = 2, s.due_on, s.pay_rank, s.created_at, s.id
                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
               ) AS owing_before
        FROM settled AS s
        WHERE s.due_on <= p_as_of
    ),
    offsets AS (
        -- Per lease, what comes off the oldest charges: credits due by the day that waive
        -- nothing, what a waiver could not take off its own charge, and payments by then toward
        -- charges not yet due.
        SELECT c.lease_id,
               sum(CASE WHEN c.kind = 'credit' AND c.due_on <= p_as_of
                         AND NOT EXISTS (SELECT 1 FROM trust_charge_waivers AS w
                                         WHERE w.credit_charge_id = c.id)
                         -- nor a lease end's credit for a fee the company keeps (above)
                         AND NOT EXISTS (
                             SELECT 1 FROM trust_lease_end_adjustments AS x
                             JOIN trust_charges AS src ON src.id = x.charge_id
                             LEFT JOIN trust_recurring_charges AS rc
                                 ON rc.id = src.recurring_charge_id
                             WHERE x.adjustment_charge_id = c.id
                               AND coalesce((
                                   SELECT py.payee FROM trust_charge_type_payees AS py
                                   WHERE py.charge_type_id
                                         = coalesce(src.charge_type_id, rc.charge_type_id)
                                     AND py.created_at <= src.created_at
                                   ORDER BY py.id DESC
                                   LIMIT 1
                               ), 'owner') = 'company'
                         )
                        THEN c.amount ELSE 0 END)
               + sum(CASE WHEN c.kind <> 'credit' AND c.due_on > p_as_of THEN p.amount ELSE 0 END)
               + coalesce(sum(s.spare), 0)
                   AS amount
        FROM trust_charges AS c
        JOIN paid AS p ON p.id = c.id
        LEFT JOIN settled AS s ON s.id = c.id
        WHERE c.pmc_id = p_pmc_id
        GROUP BY c.lease_id
    ),
    aged AS (
        -- What is still owed of each charge once the offsets are used up on the ones before it.
        SELECT o.lease_id, p_as_of - o.due_on AS late,
               o.left_owing - least(
                   o.left_owing,
                   greatest(coalesce(f.amount, 0) - coalesce(o.owing_before, 0), 0)
               ) AS owed
        FROM open_charges AS o
        LEFT JOIN offsets AS f ON f.lease_id = o.lease_id
    ),
    by_lease AS (
        SELECT a.lease_id,
               sum(a.owed) FILTER (WHERE a.late = 0) AS b0,
               sum(a.owed) FILTER (WHERE a.late BETWEEN 1 AND 30) AS b1,
               sum(a.owed) FILTER (WHERE a.late BETWEEN 31 AND 60) AS b2,
               sum(a.owed) FILTER (WHERE a.late BETWEEN 61 AND 90) AS b3,
               sum(a.owed) FILTER (WHERE a.late > 90) AS b4,
               sum(a.owed) AS owed
        FROM aged AS a
        GROUP BY a.lease_id
        HAVING sum(a.owed) > 0
    ),
    lines AS (
        SELECT 0 AS section, NULL::text AS property_name, NULL::text AS unit_name,
               NULL::date AS starts_on, 1 AS step, 'PMC' AS item, pmc.display_name AS names,
               NULL::numeric AS b0, NULL::numeric AS b1, NULL::numeric AS b2,
               NULL::numeric AS b3, NULL::numeric AS b4, NULL::numeric AS owed
        FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id
        UNION ALL
        SELECT 0, NULL, NULL, NULL, 2, 'as of',
               to_char(p_as_of, 'YYYY-MM-DD') || ', end of day UTC',
               NULL, NULL, NULL, NULL, NULL, NULL
        UNION ALL
        SELECT 1, pr.display_name, u.display_name, l.starts_on, 0, 'lease',
               (SELECT string_agg(tn.display_name, ', ' ORDER BY tn.display_name COLLATE "C",
                                  tn.id)
                FROM trust_lease_tenants AS lt
                JOIN trust_tenants AS tn ON tn.id = lt.tenant_id
                WHERE lt.lease_id = l.id),
               coalesce(b.b0, 0), coalesce(b.b1, 0), coalesce(b.b2, 0), coalesce(b.b3, 0),
               coalesce(b.b4, 0), b.owed
        FROM by_lease AS b
        JOIN trust_leases AS l ON l.id = b.lease_id
        JOIN trust_units AS u ON u.id = l.unit_id
        JOIN trust_properties AS pr ON pr.id = u.property_id
        UNION ALL
        SELECT 2, NULL, NULL, NULL, 0, 'total', NULL,
               coalesce(sum(b.b0), 0), coalesce(sum(b.b1), 0), coalesce(sum(b.b2), 0),
               coalesce(sum(b.b3), 0), coalesce(sum(b.b4), 0), coalesce(sum(b.owed), 0)
        FROM by_lease AS b
    )
    SELECT row_number() OVER (
               ORDER BY l.section, l.property_name COLLATE "C", l.unit_name COLLATE "C",
                        l.starts_on, l.step
           )::integer,
           l.item,
           l.property_name,
           l.unit_name,
           -- The PMC's name and the day sit in the tenants column of the first two lines.
           l.names,
           round(l.b0, 2), round(l.b1, 2), round(l.b2, 2), round(l.b3, 2), round(l.b4, 2),
           round(l.owed, 2)
    FROM lines AS l
    ORDER BY 1;
END;
$$;

CREATE OR REPLACE FUNCTION trust_report_owner_balance_sheet(p_pmc_id uuid, p_owner_id uuid, p_as_of date) RETURNS TABLE(line integer, property text, item text, amount numeric)
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
#variable_conflict use_column
DECLARE
    v_cutoff timestamptz;
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION 'trust: an owner''s balance sheet is as of a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (
        SELECT o.id FROM trust_owners AS o WHERE o.id = p_owner_id AND o.pmc_id = p_pmc_id
    ) THEN
        RAISE EXCEPTION 'trust: no owner % in PMC %', p_owner_id, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    v_cutoff := (p_as_of + 1)::timestamp AT TIME ZONE 'UTC';

    RETURN QUERY
    WITH accounts AS (
        SELECT t.ledger_account_id AS account, pr.display_name AS name, t.property_id
        FROM trust_ledger_accounts AS t
        JOIN trust_properties AS pr ON pr.id = t.property_id
        WHERE t.pmc_id = p_pmc_id AND t.owner_id = p_owner_id AND t.kind = 'owner_property'
    ),
    -- What each account holds in trust at the day's end.
    cash AS (
        SELECT a.account,
               coalesce((SELECT sum(e.amount)
                         FROM pgledger_entries AS e
                         JOIN pgledger_transfers AS tr ON tr.id = e.transfer_id
                         WHERE e.account_id = a.account AND tr.event_at < v_cutoff), 0) AS amount
        FROM accounts AS a
    ),
    -- Owed at the day's end of what was due by it: by tenants, what is still owed of each charge
    -- as the delinquency report counts it (written out as it is there, since the AI role calls
    -- no function but the reports), and by housing authorities, what is open of their part of
    -- the rent and its adjustments (migration 0095).
    paid AS (
        -- What of each charge was paid by the end of the day, net of bounces by then.
        SELECT c.id,
               coalesce((
                   SELECT sum(cp.amount)
                   FROM trust_charge_payments AS cp
                   JOIN pgledger_transfers AS tr ON tr.id = cp.transfer_id
                   WHERE cp.charge_id = c.id AND tr.event_at < v_cutoff
               ), 0) - coalesce((
                   SELECT sum(r.amount)
                   FROM trust_payment_reversals AS r
                   JOIN pgledger_transfers AS tr ON tr.id = r.reversal_id
                   WHERE r.charge_id = c.id AND tr.event_at < v_cutoff
               ), 0) - coalesce((
                   -- ... and of what the company gave back of a fee it keeps, a lease end's
                   -- credit of it paid out as prepaid rent (migration 20261116000220).
                   SELECT sum(g.amount)
                   FROM trust_company_fee_givebacks AS g
                   JOIN pgledger_transfers AS tr ON tr.id = g.transfer_id
                   WHERE g.charge_id = c.id AND tr.event_at < v_cutoff
               ), 0) AS amount
        FROM trust_charges AS c
        WHERE c.pmc_id = p_pmc_id
    ),
    waived AS (
        -- What waivers due by the day take off the charge each one names (migration 0079), and
        -- so do a lease end's credits for fees the company keeps: the company's, never the
        -- owner's rent (migration 20261107000100; who keeps a fee is its type's payee when it
        -- was charged, as trust_charge_payee has it, written out: the AI role runs this report).
        SELECT g.id, sum(g.amount) AS amount
        FROM (
            SELECT w.waived_charge_id AS id, k.amount
            FROM trust_charge_waivers AS w
            JOIN trust_charges AS k ON k.id = w.credit_charge_id
            WHERE w.pmc_id = p_pmc_id AND k.due_on <= p_as_of
            UNION ALL
            SELECT a.charge_id, k.amount
            FROM trust_lease_end_adjustments AS a
            JOIN trust_charges AS k ON k.id = a.adjustment_charge_id
            JOIN trust_charges AS src ON src.id = a.charge_id
            LEFT JOIN trust_recurring_charges AS rc ON rc.id = src.recurring_charge_id
            WHERE k.pmc_id = p_pmc_id AND k.kind = 'credit' AND k.due_on <= p_as_of
              AND coalesce((
                  SELECT py.payee FROM trust_charge_type_payees AS py
                  WHERE py.charge_type_id = coalesce(src.charge_type_id, rc.charge_type_id)
                    AND py.created_at <= src.created_at
                  ORDER BY py.id DESC
                  LIMIT 1
              ), 'owner') = 'company'
        ) AS g
        GROUP BY g.id
    ),
    settled AS (
        -- Each charge less what was paid of it and what its own waivers take (up to what was
        -- left), and what of its waivers it could not take.
        -- Each charge's place, as trust_pay_rank gives it (written out here: the AI role runs
        -- this report and calls no function but the reports).
        SELECT c.id, c.lease_id, c.due_on, c.kind, c.created_at,
               CASE
                   WHEN c.kind = 'rent' THEN 0
                   WHEN c.kind = 'fee' AND (
                       c.recurring_charge_id IS NOT NULL
                       OR EXISTS (
                           SELECT 1 FROM trust_lease_end_adjustments AS x
                           JOIN trust_charges AS o ON o.id = x.charge_id
                           WHERE x.adjustment_charge_id = c.id
                             AND (o.kind = 'rent' OR o.recurring_charge_id IS NOT NULL)
                       )
                   ) THEN 1
                   ELSE 2
               END AS pay_rank,
               c.amount - p.amount
               - least(greatest(c.amount - p.amount, 0), coalesce(w.amount, 0)) AS left_owing,
               coalesce(w.amount, 0)
               - least(greatest(c.amount - p.amount, 0), coalesce(w.amount, 0)) AS spare
        FROM trust_charges AS c
        JOIN paid AS p ON p.id = c.id
        LEFT JOIN waived AS w ON w.id = c.id
        WHERE c.pmc_id = p_pmc_id AND c.kind <> 'credit'
    ),
    open_charges AS (
        -- Each charge due by the day with what is left of it, rent first (migration 0093).
        SELECT s.id, s.lease_id, s.due_on, s.left_owing,
               sum(s.left_owing) OVER (
                   PARTITION BY s.lease_id
                   ORDER BY s.pay_rank = 2, s.due_on, s.pay_rank, s.created_at, s.id
                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
               ) AS owing_before
        FROM settled AS s
        WHERE s.due_on <= p_as_of
    ),
    offsets AS (
        -- Per lease, what comes off the oldest charges: credits due by the day that waive
        -- nothing, what a waiver could not take off its own charge, and payments by then toward
        -- charges not yet due.
        SELECT c.lease_id,
               sum(CASE WHEN c.kind = 'credit' AND c.due_on <= p_as_of
                         AND NOT EXISTS (SELECT 1 FROM trust_charge_waivers AS w
                                         WHERE w.credit_charge_id = c.id)
                         -- nor a lease end's credit for a fee the company keeps (above)
                         AND NOT EXISTS (
                             SELECT 1 FROM trust_lease_end_adjustments AS x
                             JOIN trust_charges AS src ON src.id = x.charge_id
                             LEFT JOIN trust_recurring_charges AS rc
                                 ON rc.id = src.recurring_charge_id
                             WHERE x.adjustment_charge_id = c.id
                               AND coalesce((
                                   SELECT py.payee FROM trust_charge_type_payees AS py
                                   WHERE py.charge_type_id
                                         = coalesce(src.charge_type_id, rc.charge_type_id)
                                     AND py.created_at <= src.created_at
                                   ORDER BY py.id DESC
                                   LIMIT 1
                               ), 'owner') = 'company'
                         )
                        THEN c.amount ELSE 0 END)
               + sum(CASE WHEN c.kind <> 'credit' AND c.due_on > p_as_of THEN p.amount ELSE 0 END)
               + coalesce(sum(s.spare), 0)
                   AS amount
        FROM trust_charges AS c
        JOIN paid AS p ON p.id = c.id
        LEFT JOIN settled AS s ON s.id = c.id
        WHERE c.pmc_id = p_pmc_id
        GROUP BY c.lease_id
    ),
    aged AS (
        -- What is still owed of each charge once the offsets are used up on the ones before it.
        SELECT o.id, o.lease_id, o.due_on,
               o.left_owing - least(
                   o.left_owing,
                   greatest(coalesce(f.amount, 0) - coalesce(o.owing_before, 0), 0)
               ) AS owed
        FROM open_charges AS o
        LEFT JOIN offsets AS f ON f.lease_id = o.lease_id
    ),

    owed AS (
        SELECT u.property_id, g.due_on, g.owed AS amount, 1 AS ord
        FROM aged AS g
        JOIN trust_leases AS l ON l.id = g.lease_id
        JOIN trust_units AS u ON u.id = l.unit_id
        WHERE u.property_id IN (SELECT a.property_id FROM accounts AS a)
          -- A fee the company keeps is owed to the company, never the owner (migration
          -- 20261107000100): who keeps it is its type's payee when it was charged, as
          -- trust_charge_payee has it (written out here: the AI role runs this report and calls
          -- no function but the reports).
          AND coalesce((
              SELECT py.payee
              FROM trust_charges AS src
              LEFT JOIN trust_recurring_charges AS rc ON rc.id = src.recurring_charge_id
              JOIN trust_charge_type_payees AS py
                  ON py.charge_type_id = coalesce(src.charge_type_id, rc.charge_type_id)
                 AND py.created_at <= src.created_at
              WHERE src.id = coalesce(
                  (SELECT x.charge_id FROM trust_lease_end_adjustments AS x
                   WHERE x.adjustment_charge_id = g.id),
                  g.id
              )
              ORDER BY py.id DESC
              LIMIT 1
          ), 'owner') = 'owner'
        UNION ALL
        SELECT u.property_id, ac.due_on,
               ac.amount
               + coalesce((SELECT sum(CASE x.kind WHEN 'credit' THEN -x.amount ELSE x.amount END)
                           FROM trust_assistance_charges AS x
                           WHERE x.adjusts_id = ac.id AND x.due_on <= p_as_of), 0)
               - coalesce((SELECT sum(p.amount)
                           FROM trust_assistance_payments AS p
                           JOIN pgledger_transfers AS tr ON tr.id = p.transfer_id
                           WHERE p.assistance_charge_id = ac.id AND tr.event_at < v_cutoff), 0),
               2
        FROM trust_assistance_charges AS ac
        JOIN trust_leases AS l ON l.id = ac.lease_id
        JOIN trust_units AS u ON u.id = l.unit_id
        WHERE ac.pmc_id = p_pmc_id AND ac.kind = 'charge' AND ac.adjusts_id IS NULL
          AND ac.due_on <= p_as_of
          AND u.property_id IN (SELECT a.property_id FROM accounts AS a)
    ),
    -- Each account's part of what is owed: its share of its property on the due day
    -- (migration 0090; all of it when the property has no shares), to the cent.
    receivable AS (
        SELECT a.account, x.ord,
               round(x.amount * CASE
                   WHEN EXISTS (SELECT 1 FROM trust_ownership_shares AS sh
                                WHERE sh.property_id = a.property_id AND sh.starts_on <= x.due_on)
                   THEN coalesce((
                       SELECT sl.percent FROM trust_ownership_share_lines AS sl
                       WHERE sl.ledger_account_id = a.account AND sl.share_id = (
                           SELECT sh.id FROM trust_ownership_shares AS sh
                           WHERE sh.property_id = a.property_id AND sh.starts_on <= x.due_on
                           ORDER BY sh.starts_on DESC, sh.created_at DESC, sh.id DESC LIMIT 1
                       )
                   ), 0) / 100
                   ELSE 1
               END, 2) AS amount
        FROM owed AS x
        JOIN accounts AS a ON a.property_id = x.property_id
        WHERE x.amount > 0
    ),
    -- The account's bills dated by the day and not yet set aside by its end, with any markup
    -- added to them (migration 0083), but those the owner declined by then (migration 0041).
    payable AS (
        SELECT b.ledger_account_id AS account,
               b.amount + coalesce((SELECT m.amount FROM trust_bill_markups AS m
                                    WHERE m.bill_id = b.id), 0) AS amount
        FROM trust_bills AS b
        JOIN accounts AS a ON a.account = b.ledger_account_id
        WHERE b.pmc_id = p_pmc_id AND b.bill_date <= p_as_of
          AND NOT EXISTS (SELECT 1 FROM trust_bill_declines AS d
                          WHERE d.bill_id = b.id AND d.declined_on <= p_as_of)
          AND NOT EXISTS (SELECT 1 FROM trust_bill_payments AS bp
                          JOIN pgledger_transfers AS tr ON tr.id = bp.transfer_id
                          WHERE bp.bill_id = b.id AND bp.step = 'set_aside'
                            AND tr.event_at < v_cutoff)
    ),
    -- Each account's lines, in order: what it holds, what is owed to it, what it owes, and
    -- what is the owner's.
    items AS (
        SELECT c.account, 1 AS ord, 'cash held in trust' AS item, c.amount AS total FROM cash AS c
        UNION ALL
        SELECT a.account, 1 + k.ord, k.item,
               coalesce((SELECT sum(r.amount) FROM receivable AS r
                         WHERE r.account = a.account AND r.ord = k.ord), 0)
        FROM accounts AS a
        CROSS JOIN (VALUES (1, 'owed by tenants'), (2, 'owed by housing authorities'))
            AS k (ord, item)
        UNION ALL
        SELECT a.account, 4, 'bills not yet set aside',
               -coalesce((SELECT sum(p.amount) FROM payable AS p WHERE p.account = a.account), 0)
        FROM accounts AS a
    ),
    rows AS (
        SELECT i.account, i.ord, i.item, i.total FROM items AS i
        UNION ALL
        SELECT i.account, 5, 'owner''s equity', sum(i.total) FROM items AS i GROUP BY i.account
    ),
    lines AS (
        -- (section, property, account, order) orders the sheet; names sort by byte
        -- (COLLATE "C"), the same on every server.
        SELECT 0 AS section, NULL::text AS name, NULL::text AS account, 1 AS ord, 'PMC' AS item,
               pmc.display_name AS label, NULL::numeric AS total
        FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id
        UNION ALL
        SELECT 0, NULL, NULL, 2, 'owner', o.display_name, NULL
        FROM trust_owners AS o WHERE o.id = p_owner_id
        UNION ALL
        SELECT 0, NULL, NULL, 3, 'as of',
               p_as_of::text || ', end of day UTC, accrual basis', NULL
        UNION ALL
        SELECT 1, a.name, r.account, r.ord, r.item, a.name, r.total
        FROM rows AS r
        JOIN accounts AS a ON a.account = r.account
        UNION ALL
        SELECT 2, NULL, NULL, r.ord, 'all properties: ' || r.item, NULL, sum(r.total)
        FROM rows AS r
        GROUP BY r.ord, r.item
    )
    SELECT row_number() OVER (
               ORDER BY l.section, l.name COLLATE "C", l.account COLLATE "C", l.ord
           )::integer,
           -- The PMC's, owner's and day's names sit in the property column of the first lines.
           l.label,
           l.item,
           round(l.total, 2)
    FROM lines AS l
    ORDER BY 1;
END;
$$;

CREATE OR REPLACE FUNCTION trust_report_rent_roll(p_pmc_id uuid, p_as_of date) RETURNS TABLE(line integer, item text, property text, unit text, tenants text, detail text, monthly_rent numeric, deposits numeric, prepaid numeric, charged numeric, paid numeric, balance_due numeric)
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
#variable_conflict use_column
DECLARE
    -- The end of the day, UTC: the first moment that is not on the roll.
    v_cutoff timestamptz := (p_as_of + 1)::timestamp AT TIME ZONE 'UTC';
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION 'trust: a rent roll is as of a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (SELECT pmc.pmc_id FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id) THEN
        RAISE EXCEPTION 'trust: no PMC %', p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    RETURN QUERY
    WITH held AS (
        -- Each tenant's deposits and prepaid rent at the end of the day.
        SELECT t.tenant_id,
               coalesce(sum(e.amount) FILTER (WHERE t.kind = 'tenant_deposit'), 0.00) AS deposits,
               coalesce(sum(e.amount) FILTER (WHERE t.kind = 'prepaid_rent'), 0.00) AS prepaid
        FROM trust_ledger_accounts AS t
        JOIN pgledger_entries AS e ON e.account_id = t.ledger_account_id
        JOIN pgledger_transfers AS tr ON tr.id = e.transfer_id
        WHERE t.pmc_id = p_pmc_id AND t.kind IN ('tenant_deposit', 'prepaid_rent')
          AND tr.event_at < v_cutoff
        GROUP BY t.tenant_id
    ),
    leases AS (
        SELECT l.id, l.unit_id, l.starts_on, l.ends_on,
               -- The rent in force on the day (migration 0061).
               coalesce((SELECT rc.monthly_rent FROM trust_rent_changes AS rc
                                WHERE rc.lease_id = l.id AND rc.effective_on <= p_as_of
                                ORDER BY rc.effective_on DESC LIMIT 1), l.monthly_rent) AS monthly_rent,
               l.starts_on <= p_as_of AND p_as_of <= coalesce(l.ends_on, 'infinity'::date)
                   AS is_current,
               coalesce((
                   SELECT sum(CASE c.kind WHEN 'credit' THEN -c.amount ELSE c.amount END)
                   FROM trust_charges AS c
                   WHERE c.lease_id = l.id AND c.due_on <= p_as_of
               ), 0.00) AS charged,
               coalesce((
                   SELECT sum(cp.amount)
                   FROM trust_charges AS c
                   JOIN trust_charge_payments AS cp ON cp.charge_id = c.id
                   JOIN pgledger_transfers AS tr ON tr.id = cp.transfer_id
                   WHERE c.lease_id = l.id AND tr.event_at < v_cutoff
               ), 0.00) - coalesce((
                   SELECT sum(r.amount)
                   FROM trust_charges AS c
                   JOIN trust_payment_reversals AS r ON r.charge_id = c.id
                   JOIN pgledger_transfers AS tr ON tr.id = r.reversal_id
                   WHERE c.lease_id = l.id AND tr.event_at < v_cutoff
               ), 0.00) - coalesce((
                   -- What the company gave back of a fee it keeps (migration 20261116000220).
                   SELECT sum(g.amount)
                   FROM trust_company_fee_givebacks AS g
                   JOIN pgledger_transfers AS tr ON tr.id = g.transfer_id
                   WHERE g.lease_id = l.id AND tr.event_at < v_cutoff
               ), 0.00) AS paid
        FROM trust_leases AS l
        WHERE l.pmc_id = p_pmc_id
    ),
    on_lease AS (
        SELECT lt.lease_id,
               string_agg(tn.display_name, ', ' ORDER BY tn.display_name COLLATE "C", tn.id)
                   AS names,
               sum(coalesce(h.deposits, 0.00)) AS deposits,
               sum(coalesce(h.prepaid, 0.00)) AS prepaid
        FROM trust_lease_tenants AS lt
        JOIN trust_tenants AS tn ON tn.id = lt.tenant_id
        LEFT JOIN held AS h ON h.tenant_id = lt.tenant_id
        WHERE lt.pmc_id = p_pmc_id
        GROUP BY lt.lease_id
    ),
    current_tenants AS (
        SELECT DISTINCT lt.tenant_id
        FROM trust_lease_tenants AS lt
        JOIN leases AS l ON l.id = lt.lease_id
        WHERE l.is_current
    ),
    units AS (
        SELECT u.id, pr.display_name AS property_name, u.display_name AS unit_name,
               l.id AS lease_id
        FROM trust_units AS u
        JOIN trust_properties AS pr ON pr.id = u.property_id
        LEFT JOIN leases AS l ON l.unit_id = u.id AND l.is_current
        WHERE u.pmc_id = p_pmc_id
    ),
    lines AS (
        -- (section, property, unit, unit id, step) orders the roll.
        SELECT 0 AS section, NULL::text AS property_name, NULL::text AS unit_name,
               NULL::uuid AS unit_id, 1 AS step, 'PMC' AS item, NULL::text AS names,
               pmc.display_name AS detail, NULL::numeric AS rent, NULL::numeric AS deposits,
               NULL::numeric AS prepaid, NULL::numeric AS charged, NULL::numeric AS paid
        FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id
        UNION ALL
        SELECT 0, NULL, NULL, NULL, 2, 'as of', NULL,
               to_char(p_as_of, 'YYYY-MM-DD') || ', end of day UTC', NULL, NULL, NULL, NULL, NULL
        UNION ALL
        SELECT 1, u.property_name, u.unit_name, u.id, 0, 'unit', o.names,
               CASE
                   WHEN l.id IS NULL THEN 'vacant'
                   WHEN l.ends_on IS NULL
                       THEN to_char(l.starts_on, 'YYYY-MM-DD') || ', month to month'
                   ELSE to_char(l.starts_on, 'YYYY-MM-DD') || ' to '
                        || to_char(l.ends_on, 'YYYY-MM-DD')
               END,
               l.monthly_rent, o.deposits, o.prepaid, l.charged, l.paid
        FROM units AS u
        LEFT JOIN leases AS l ON l.id = u.lease_id
        LEFT JOIN on_lease AS o ON o.lease_id = u.lease_id
        UNION ALL
        -- g.on_current: true for current leases, false for the rest, NULL for all of them.
        SELECT 2, NULL, NULL, NULL, g.step, g.item, NULL,
               CASE WHEN g.on_current THEN (
                   SELECT count(u.lease_id) || ' of ' || count(*) || ' units leased'
                   FROM units AS u
               ) END,
               CASE WHEN g.on_current THEN coalesce((
                   SELECT sum(l.monthly_rent) FROM leases AS l WHERE l.is_current
               ), 0.00) END,
               coalesce((
                   SELECT sum(h.deposits) FROM held AS h
                   WHERE g.on_current IS NULL OR g.on_current = EXISTS (
                       SELECT ct.tenant_id FROM current_tenants AS ct
                       WHERE ct.tenant_id = h.tenant_id
                   )
               ), 0.00),
               coalesce((
                   SELECT sum(h.prepaid) FROM held AS h
                   WHERE g.on_current IS NULL OR g.on_current = EXISTS (
                       SELECT ct.tenant_id FROM current_tenants AS ct
                       WHERE ct.tenant_id = h.tenant_id
                   )
               ), 0.00),
               coalesce((
                   SELECT sum(l.charged) FROM leases AS l
                   WHERE g.on_current IS NULL OR g.on_current = l.is_current
               ), 0.00),
               coalesce((
                   SELECT sum(l.paid) FROM leases AS l
                   WHERE g.on_current IS NULL OR g.on_current = l.is_current
               ), 0.00)
        FROM (VALUES
            (0, 'total: current leases', true),
            (1, 'not on a current lease', false),
            (2, 'total: all tenants', NULL)
        ) AS g (step, item, on_current)
    )
    SELECT row_number() OVER (
               ORDER BY l.section, l.property_name COLLATE "C", l.unit_name COLLATE "C",
                        l.unit_id, l.step
           )::integer,
           l.item,
           l.property_name,
           l.unit_name,
           l.names,
           l.detail,
           l.rent,
           l.deposits,
           l.prepaid,
           l.charged,
           l.paid,
           l.charged - l.paid
    FROM lines AS l
    ORDER BY 1;
END;
$$;

CREATE OR REPLACE FUNCTION trust_report_tenant_ledger(p_pmc_id uuid, p_lease_id uuid, p_as_of date) RETURNS TABLE(line integer, on_date date, item text, detail text, charged numeric, paid numeric, balance numeric)
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
#variable_conflict use_column
DECLARE
    v_cutoff timestamptz := (p_as_of + 1)::timestamp AT TIME ZONE 'UTC';
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION 'trust: a tenant ledger is through a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (
        SELECT l.id FROM trust_leases AS l WHERE l.id = p_lease_id AND l.pmc_id = p_pmc_id
    ) THEN
        RAISE EXCEPTION 'trust: no lease % in PMC %', p_lease_id, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    RETURN QUERY
    WITH entries AS (
        SELECT c.due_on AS on_date, 1 AS step, c.created_at AS at, c.id::text AS id, c.kind AS item,
               c.memo AS detail,
               CASE c.kind WHEN 'credit' THEN -c.amount ELSE c.amount END AS charged,
               0::numeric AS paid
        FROM trust_charges AS c
        WHERE c.lease_id = p_lease_id AND c.due_on <= p_as_of
        UNION ALL
        SELECT (tr.event_at AT TIME ZONE 'UTC')::date, 2, tr.event_at, tr.id, 'payment',
               tr.metadata ->> 'memo', 0, sum(cp.amount)
        FROM trust_charge_payments AS cp
        JOIN trust_charges AS c ON c.id = cp.charge_id
        JOIN pgledger_transfers AS tr ON tr.id = cp.transfer_id
        WHERE c.lease_id = p_lease_id AND tr.event_at < v_cutoff
        GROUP BY tr.id, tr.event_at, tr.metadata
        UNION ALL
        -- What a payment gave back of the charges it paid: a bounce, or a refund (migration
        -- 20261116000100), the money back to the tenant.
        SELECT (tr.event_at AT TIME ZONE 'UTC')::date, 3, tr.event_at, tr.id,
               CASE WHEN coalesce(tr.metadata ->> 'back_of', tr.metadata ->> 'kind')
                         = 'payment refunded' THEN 'refund' ELSE 'bounced payment' END,
               tr.metadata ->> 'memo', 0, -sum(r.amount)
        FROM trust_payment_reversals AS r
        JOIN trust_charges AS c ON c.id = r.charge_id
        JOIN pgledger_transfers AS tr ON tr.id = r.reversal_id
        WHERE c.lease_id = p_lease_id AND tr.event_at < v_cutoff
        GROUP BY tr.id, tr.event_at, tr.metadata
        UNION ALL
        -- A fee the company keeps, paid in full, that a lease end credited: the company gave the
        -- credit back as the tenant's prepaid rent (migration 20261116000220), so the credit no
        -- longer stands on the balance; the prepaid rent pays what is owed, or goes back.
        SELECT (tr.event_at AT TIME ZONE 'UTC')::date, 6, tr.event_at, tr.id, 'fee given back',
               tr.metadata ->> 'memo', 0, -g.amount
        FROM trust_company_fee_givebacks AS g
        JOIN pgledger_transfers AS tr ON tr.id = g.transfer_id
        WHERE g.lease_id = p_lease_id AND tr.event_at < v_cutoff
    ),
    lines AS (
        SELECT 0 AS section, NULL::date AS on_date, 0 AS step, NULL::timestamptz AS at,
               NULL::text AS id, 'lease' AS item,
               u.display_name || ', ' || to_char(l.starts_on, 'YYYY-MM-DD')
               || CASE WHEN l.ends_on IS NULL THEN ', month to month'
                       ELSE ' to ' || to_char(l.ends_on, 'YYYY-MM-DD') END AS detail,
               NULL::numeric AS charged, NULL::numeric AS paid
        FROM trust_leases AS l JOIN trust_units AS u ON u.id = l.unit_id
        WHERE l.id = p_lease_id
        UNION ALL
        SELECT 1, e.on_date, e.step, e.at, e.id, e.item, e.detail, e.charged, e.paid
        FROM entries AS e
        UNION ALL
        -- A deposit the owner holds, never in trust (migration 20261106000241): a memo line that
        -- changes no balance; and what the owner returned and kept of it at move-out.
        SELECT 1, h.held_since, 4, h.created_at, h.id::text, 'owner-held deposit',
               t.display_name || '''s ' || h.deposit_kind
               || ' deposit, held by the owner (not in trust): '
               || to_char(h.amount, 'FM999,999,990.00'),
               NULL::numeric, NULL::numeric
        FROM trust_owner_held_deposits AS h
        JOIN trust_tenants AS t ON t.id = h.tenant_id
        WHERE h.lease_id = p_lease_id AND h.held_since <= p_as_of
        UNION ALL
        SELECT 1, o.on_day, 5, o.created_at, h.id::text, 'owner-held deposit settled',
               t.display_name || '''s ' || h.deposit_kind || ' deposit the owner held: '
               || to_char(o.returned, 'FM999,999,990.00') || ' returned, '
               || to_char(o.kept, 'FM999,999,990.00') || ' kept',
               NULL::numeric, NULL::numeric
        FROM trust_owner_held_deposit_outcomes AS o
        JOIN trust_owner_held_deposits AS h ON h.id = o.held_id
        JOIN trust_tenants AS t ON t.id = h.tenant_id
        WHERE h.lease_id = p_lease_id AND o.on_day <= p_as_of
        UNION ALL
        SELECT 2, p_as_of, 0, NULL, NULL, 'balance', 'end of day UTC',
               coalesce((SELECT sum(e.charged) FROM entries AS e), 0),
               coalesce((SELECT sum(e.paid) FROM entries AS e), 0)
    )
    SELECT row_number() OVER w::integer,
           l.on_date,
           l.item,
           l.detail,
           round(l.charged, 2),
           round(l.paid, 2),
           CASE WHEN l.section > 0 THEN round(coalesce(sum(
               coalesce(l.charged, 0) - coalesce(l.paid, 0)
           ) FILTER (WHERE l.section = 1) OVER w, 0), 2) END
    FROM lines AS l
    WINDOW w AS (ORDER BY l.section, l.on_date, l.step, l.at, l.id
                 ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
    ORDER BY 1;
END;
$$;

-- migrate:down
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION trust_report_tenant_ledger(p_pmc_id uuid, p_lease_id uuid, p_as_of date) RETURNS TABLE(line integer, on_date date, item text, detail text, charged numeric, paid numeric, balance numeric)
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
#variable_conflict use_column
DECLARE
    v_cutoff timestamptz := (p_as_of + 1)::timestamp AT TIME ZONE 'UTC';
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION 'trust: a tenant ledger is through a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (
        SELECT l.id FROM trust_leases AS l WHERE l.id = p_lease_id AND l.pmc_id = p_pmc_id
    ) THEN
        RAISE EXCEPTION 'trust: no lease % in PMC %', p_lease_id, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    RETURN QUERY
    WITH entries AS (
        SELECT c.due_on AS on_date, 1 AS step, c.created_at AS at, c.id::text AS id, c.kind AS item,
               c.memo AS detail,
               CASE c.kind WHEN 'credit' THEN -c.amount ELSE c.amount END AS charged,
               0::numeric AS paid
        FROM trust_charges AS c
        WHERE c.lease_id = p_lease_id AND c.due_on <= p_as_of
        UNION ALL
        SELECT (tr.event_at AT TIME ZONE 'UTC')::date, 2, tr.event_at, tr.id, 'payment',
               tr.metadata ->> 'memo', 0, sum(cp.amount)
        FROM trust_charge_payments AS cp
        JOIN trust_charges AS c ON c.id = cp.charge_id
        JOIN pgledger_transfers AS tr ON tr.id = cp.transfer_id
        WHERE c.lease_id = p_lease_id AND tr.event_at < v_cutoff
        GROUP BY tr.id, tr.event_at, tr.metadata
        UNION ALL
        -- What a payment gave back of the charges it paid: a bounce, or a refund (migration
        -- 20261116000100), the money back to the tenant.
        SELECT (tr.event_at AT TIME ZONE 'UTC')::date, 3, tr.event_at, tr.id,
               CASE WHEN coalesce(tr.metadata ->> 'back_of', tr.metadata ->> 'kind')
                         = 'payment refunded' THEN 'refund' ELSE 'bounced payment' END,
               tr.metadata ->> 'memo', 0, -sum(r.amount)
        FROM trust_payment_reversals AS r
        JOIN trust_charges AS c ON c.id = r.charge_id
        JOIN pgledger_transfers AS tr ON tr.id = r.reversal_id
        WHERE c.lease_id = p_lease_id AND tr.event_at < v_cutoff
        GROUP BY tr.id, tr.event_at, tr.metadata
    ),
    lines AS (
        SELECT 0 AS section, NULL::date AS on_date, 0 AS step, NULL::timestamptz AS at,
               NULL::text AS id, 'lease' AS item,
               u.display_name || ', ' || to_char(l.starts_on, 'YYYY-MM-DD')
               || CASE WHEN l.ends_on IS NULL THEN ', month to month'
                       ELSE ' to ' || to_char(l.ends_on, 'YYYY-MM-DD') END AS detail,
               NULL::numeric AS charged, NULL::numeric AS paid
        FROM trust_leases AS l JOIN trust_units AS u ON u.id = l.unit_id
        WHERE l.id = p_lease_id
        UNION ALL
        SELECT 1, e.on_date, e.step, e.at, e.id, e.item, e.detail, e.charged, e.paid
        FROM entries AS e
        UNION ALL
        -- A deposit the owner holds, never in trust (migration 20261106000241): a memo line that
        -- changes no balance; and what the owner returned and kept of it at move-out.
        SELECT 1, h.held_since, 4, h.created_at, h.id::text, 'owner-held deposit',
               t.display_name || '''s ' || h.deposit_kind
               || ' deposit, held by the owner (not in trust): '
               || to_char(h.amount, 'FM999,999,990.00'),
               NULL::numeric, NULL::numeric
        FROM trust_owner_held_deposits AS h
        JOIN trust_tenants AS t ON t.id = h.tenant_id
        WHERE h.lease_id = p_lease_id AND h.held_since <= p_as_of
        UNION ALL
        SELECT 1, o.on_day, 5, o.created_at, h.id::text, 'owner-held deposit settled',
               t.display_name || '''s ' || h.deposit_kind || ' deposit the owner held: '
               || to_char(o.returned, 'FM999,999,990.00') || ' returned, '
               || to_char(o.kept, 'FM999,999,990.00') || ' kept',
               NULL::numeric, NULL::numeric
        FROM trust_owner_held_deposit_outcomes AS o
        JOIN trust_owner_held_deposits AS h ON h.id = o.held_id
        JOIN trust_tenants AS t ON t.id = h.tenant_id
        WHERE h.lease_id = p_lease_id AND o.on_day <= p_as_of
        UNION ALL
        SELECT 2, p_as_of, 0, NULL, NULL, 'balance', 'end of day UTC',
               coalesce((SELECT sum(e.charged) FROM entries AS e), 0),
               coalesce((SELECT sum(e.paid) FROM entries AS e), 0)
    )
    SELECT row_number() OVER w::integer,
           l.on_date,
           l.item,
           l.detail,
           round(l.charged, 2),
           round(l.paid, 2),
           CASE WHEN l.section > 0 THEN round(coalesce(sum(
               coalesce(l.charged, 0) - coalesce(l.paid, 0)
           ) FILTER (WHERE l.section = 1) OVER w, 0), 2) END
    FROM lines AS l
    WINDOW w AS (ORDER BY l.section, l.on_date, l.step, l.at, l.id
                 ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
    ORDER BY 1;
END;
$$;

CREATE OR REPLACE FUNCTION trust_report_rent_roll(p_pmc_id uuid, p_as_of date) RETURNS TABLE(line integer, item text, property text, unit text, tenants text, detail text, monthly_rent numeric, deposits numeric, prepaid numeric, charged numeric, paid numeric, balance_due numeric)
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
#variable_conflict use_column
DECLARE
    -- The end of the day, UTC: the first moment that is not on the roll.
    v_cutoff timestamptz := (p_as_of + 1)::timestamp AT TIME ZONE 'UTC';
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION 'trust: a rent roll is as of a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (SELECT pmc.pmc_id FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id) THEN
        RAISE EXCEPTION 'trust: no PMC %', p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    RETURN QUERY
    WITH held AS (
        -- Each tenant's deposits and prepaid rent at the end of the day.
        SELECT t.tenant_id,
               coalesce(sum(e.amount) FILTER (WHERE t.kind = 'tenant_deposit'), 0.00) AS deposits,
               coalesce(sum(e.amount) FILTER (WHERE t.kind = 'prepaid_rent'), 0.00) AS prepaid
        FROM trust_ledger_accounts AS t
        JOIN pgledger_entries AS e ON e.account_id = t.ledger_account_id
        JOIN pgledger_transfers AS tr ON tr.id = e.transfer_id
        WHERE t.pmc_id = p_pmc_id AND t.kind IN ('tenant_deposit', 'prepaid_rent')
          AND tr.event_at < v_cutoff
        GROUP BY t.tenant_id
    ),
    leases AS (
        SELECT l.id, l.unit_id, l.starts_on, l.ends_on,
               -- The rent in force on the day (migration 0061).
               coalesce((SELECT rc.monthly_rent FROM trust_rent_changes AS rc
                                WHERE rc.lease_id = l.id AND rc.effective_on <= p_as_of
                                ORDER BY rc.effective_on DESC LIMIT 1), l.monthly_rent) AS monthly_rent,
               l.starts_on <= p_as_of AND p_as_of <= coalesce(l.ends_on, 'infinity'::date)
                   AS is_current,
               coalesce((
                   SELECT sum(CASE c.kind WHEN 'credit' THEN -c.amount ELSE c.amount END)
                   FROM trust_charges AS c
                   WHERE c.lease_id = l.id AND c.due_on <= p_as_of
               ), 0.00) AS charged,
               coalesce((
                   SELECT sum(cp.amount)
                   FROM trust_charges AS c
                   JOIN trust_charge_payments AS cp ON cp.charge_id = c.id
                   JOIN pgledger_transfers AS tr ON tr.id = cp.transfer_id
                   WHERE c.lease_id = l.id AND tr.event_at < v_cutoff
               ), 0.00) - coalesce((
                   SELECT sum(r.amount)
                   FROM trust_charges AS c
                   JOIN trust_payment_reversals AS r ON r.charge_id = c.id
                   JOIN pgledger_transfers AS tr ON tr.id = r.reversal_id
                   WHERE c.lease_id = l.id AND tr.event_at < v_cutoff
               ), 0.00) AS paid
        FROM trust_leases AS l
        WHERE l.pmc_id = p_pmc_id
    ),
    on_lease AS (
        SELECT lt.lease_id,
               string_agg(tn.display_name, ', ' ORDER BY tn.display_name COLLATE "C", tn.id)
                   AS names,
               sum(coalesce(h.deposits, 0.00)) AS deposits,
               sum(coalesce(h.prepaid, 0.00)) AS prepaid
        FROM trust_lease_tenants AS lt
        JOIN trust_tenants AS tn ON tn.id = lt.tenant_id
        LEFT JOIN held AS h ON h.tenant_id = lt.tenant_id
        WHERE lt.pmc_id = p_pmc_id
        GROUP BY lt.lease_id
    ),
    current_tenants AS (
        SELECT DISTINCT lt.tenant_id
        FROM trust_lease_tenants AS lt
        JOIN leases AS l ON l.id = lt.lease_id
        WHERE l.is_current
    ),
    units AS (
        SELECT u.id, pr.display_name AS property_name, u.display_name AS unit_name,
               l.id AS lease_id
        FROM trust_units AS u
        JOIN trust_properties AS pr ON pr.id = u.property_id
        LEFT JOIN leases AS l ON l.unit_id = u.id AND l.is_current
        WHERE u.pmc_id = p_pmc_id
    ),
    lines AS (
        -- (section, property, unit, unit id, step) orders the roll.
        SELECT 0 AS section, NULL::text AS property_name, NULL::text AS unit_name,
               NULL::uuid AS unit_id, 1 AS step, 'PMC' AS item, NULL::text AS names,
               pmc.display_name AS detail, NULL::numeric AS rent, NULL::numeric AS deposits,
               NULL::numeric AS prepaid, NULL::numeric AS charged, NULL::numeric AS paid
        FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id
        UNION ALL
        SELECT 0, NULL, NULL, NULL, 2, 'as of', NULL,
               to_char(p_as_of, 'YYYY-MM-DD') || ', end of day UTC', NULL, NULL, NULL, NULL, NULL
        UNION ALL
        SELECT 1, u.property_name, u.unit_name, u.id, 0, 'unit', o.names,
               CASE
                   WHEN l.id IS NULL THEN 'vacant'
                   WHEN l.ends_on IS NULL
                       THEN to_char(l.starts_on, 'YYYY-MM-DD') || ', month to month'
                   ELSE to_char(l.starts_on, 'YYYY-MM-DD') || ' to '
                        || to_char(l.ends_on, 'YYYY-MM-DD')
               END,
               l.monthly_rent, o.deposits, o.prepaid, l.charged, l.paid
        FROM units AS u
        LEFT JOIN leases AS l ON l.id = u.lease_id
        LEFT JOIN on_lease AS o ON o.lease_id = u.lease_id
        UNION ALL
        -- g.on_current: true for current leases, false for the rest, NULL for all of them.
        SELECT 2, NULL, NULL, NULL, g.step, g.item, NULL,
               CASE WHEN g.on_current THEN (
                   SELECT count(u.lease_id) || ' of ' || count(*) || ' units leased'
                   FROM units AS u
               ) END,
               CASE WHEN g.on_current THEN coalesce((
                   SELECT sum(l.monthly_rent) FROM leases AS l WHERE l.is_current
               ), 0.00) END,
               coalesce((
                   SELECT sum(h.deposits) FROM held AS h
                   WHERE g.on_current IS NULL OR g.on_current = EXISTS (
                       SELECT ct.tenant_id FROM current_tenants AS ct
                       WHERE ct.tenant_id = h.tenant_id
                   )
               ), 0.00),
               coalesce((
                   SELECT sum(h.prepaid) FROM held AS h
                   WHERE g.on_current IS NULL OR g.on_current = EXISTS (
                       SELECT ct.tenant_id FROM current_tenants AS ct
                       WHERE ct.tenant_id = h.tenant_id
                   )
               ), 0.00),
               coalesce((
                   SELECT sum(l.charged) FROM leases AS l
                   WHERE g.on_current IS NULL OR g.on_current = l.is_current
               ), 0.00),
               coalesce((
                   SELECT sum(l.paid) FROM leases AS l
                   WHERE g.on_current IS NULL OR g.on_current = l.is_current
               ), 0.00)
        FROM (VALUES
            (0, 'total: current leases', true),
            (1, 'not on a current lease', false),
            (2, 'total: all tenants', NULL)
        ) AS g (step, item, on_current)
    )
    SELECT row_number() OVER (
               ORDER BY l.section, l.property_name COLLATE "C", l.unit_name COLLATE "C",
                        l.unit_id, l.step
           )::integer,
           l.item,
           l.property_name,
           l.unit_name,
           l.names,
           l.detail,
           l.rent,
           l.deposits,
           l.prepaid,
           l.charged,
           l.paid,
           l.charged - l.paid
    FROM lines AS l
    ORDER BY 1;
END;
$$;

CREATE OR REPLACE FUNCTION trust_report_owner_balance_sheet(p_pmc_id uuid, p_owner_id uuid, p_as_of date) RETURNS TABLE(line integer, property text, item text, amount numeric)
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
#variable_conflict use_column
DECLARE
    v_cutoff timestamptz;
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION 'trust: an owner''s balance sheet is as of a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (
        SELECT o.id FROM trust_owners AS o WHERE o.id = p_owner_id AND o.pmc_id = p_pmc_id
    ) THEN
        RAISE EXCEPTION 'trust: no owner % in PMC %', p_owner_id, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    v_cutoff := (p_as_of + 1)::timestamp AT TIME ZONE 'UTC';

    RETURN QUERY
    WITH accounts AS (
        SELECT t.ledger_account_id AS account, pr.display_name AS name, t.property_id
        FROM trust_ledger_accounts AS t
        JOIN trust_properties AS pr ON pr.id = t.property_id
        WHERE t.pmc_id = p_pmc_id AND t.owner_id = p_owner_id AND t.kind = 'owner_property'
    ),
    -- What each account holds in trust at the day's end.
    cash AS (
        SELECT a.account,
               coalesce((SELECT sum(e.amount)
                         FROM pgledger_entries AS e
                         JOIN pgledger_transfers AS tr ON tr.id = e.transfer_id
                         WHERE e.account_id = a.account AND tr.event_at < v_cutoff), 0) AS amount
        FROM accounts AS a
    ),
    -- Owed at the day's end of what was due by it: by tenants, what is still owed of each charge
    -- as the delinquency report counts it (written out as it is there, since the AI role calls
    -- no function but the reports), and by housing authorities, what is open of their part of
    -- the rent and its adjustments (migration 0095).
    paid AS (
        -- What of each charge was paid by the end of the day, net of bounces by then.
        SELECT c.id,
               coalesce((
                   SELECT sum(cp.amount)
                   FROM trust_charge_payments AS cp
                   JOIN pgledger_transfers AS tr ON tr.id = cp.transfer_id
                   WHERE cp.charge_id = c.id AND tr.event_at < v_cutoff
               ), 0) - coalesce((
                   SELECT sum(r.amount)
                   FROM trust_payment_reversals AS r
                   JOIN pgledger_transfers AS tr ON tr.id = r.reversal_id
                   WHERE r.charge_id = c.id AND tr.event_at < v_cutoff
               ), 0) AS amount
        FROM trust_charges AS c
        WHERE c.pmc_id = p_pmc_id
    ),
    waived AS (
        -- What waivers due by the day take off the charge each one names (migration 0079), and
        -- so do a lease end's credits for fees the company keeps: the company's, never the
        -- owner's rent (migration 20261107000100; who keeps a fee is its type's payee when it
        -- was charged, as trust_charge_payee has it, written out: the AI role runs this report).
        SELECT g.id, sum(g.amount) AS amount
        FROM (
            SELECT w.waived_charge_id AS id, k.amount
            FROM trust_charge_waivers AS w
            JOIN trust_charges AS k ON k.id = w.credit_charge_id
            WHERE w.pmc_id = p_pmc_id AND k.due_on <= p_as_of
            UNION ALL
            SELECT a.charge_id, k.amount
            FROM trust_lease_end_adjustments AS a
            JOIN trust_charges AS k ON k.id = a.adjustment_charge_id
            JOIN trust_charges AS src ON src.id = a.charge_id
            LEFT JOIN trust_recurring_charges AS rc ON rc.id = src.recurring_charge_id
            WHERE k.pmc_id = p_pmc_id AND k.kind = 'credit' AND k.due_on <= p_as_of
              AND coalesce((
                  SELECT py.payee FROM trust_charge_type_payees AS py
                  WHERE py.charge_type_id = coalesce(src.charge_type_id, rc.charge_type_id)
                    AND py.created_at <= src.created_at
                  ORDER BY py.id DESC
                  LIMIT 1
              ), 'owner') = 'company'
        ) AS g
        GROUP BY g.id
    ),
    settled AS (
        -- Each charge less what was paid of it and what its own waivers take (up to what was
        -- left), and what of its waivers it could not take.
        -- Each charge's place, as trust_pay_rank gives it (written out here: the AI role runs
        -- this report and calls no function but the reports).
        SELECT c.id, c.lease_id, c.due_on, c.kind, c.created_at,
               CASE
                   WHEN c.kind = 'rent' THEN 0
                   WHEN c.kind = 'fee' AND (
                       c.recurring_charge_id IS NOT NULL
                       OR EXISTS (
                           SELECT 1 FROM trust_lease_end_adjustments AS x
                           JOIN trust_charges AS o ON o.id = x.charge_id
                           WHERE x.adjustment_charge_id = c.id
                             AND (o.kind = 'rent' OR o.recurring_charge_id IS NOT NULL)
                       )
                   ) THEN 1
                   ELSE 2
               END AS pay_rank,
               c.amount - p.amount
               - least(greatest(c.amount - p.amount, 0), coalesce(w.amount, 0)) AS left_owing,
               coalesce(w.amount, 0)
               - least(greatest(c.amount - p.amount, 0), coalesce(w.amount, 0)) AS spare
        FROM trust_charges AS c
        JOIN paid AS p ON p.id = c.id
        LEFT JOIN waived AS w ON w.id = c.id
        WHERE c.pmc_id = p_pmc_id AND c.kind <> 'credit'
    ),
    open_charges AS (
        -- Each charge due by the day with what is left of it, rent first (migration 0093).
        SELECT s.id, s.lease_id, s.due_on, s.left_owing,
               sum(s.left_owing) OVER (
                   PARTITION BY s.lease_id
                   ORDER BY s.pay_rank = 2, s.due_on, s.pay_rank, s.created_at, s.id
                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
               ) AS owing_before
        FROM settled AS s
        WHERE s.due_on <= p_as_of
    ),
    offsets AS (
        -- Per lease, what comes off the oldest charges: credits due by the day that waive
        -- nothing, what a waiver could not take off its own charge, and payments by then toward
        -- charges not yet due.
        SELECT c.lease_id,
               sum(CASE WHEN c.kind = 'credit' AND c.due_on <= p_as_of
                         AND NOT EXISTS (SELECT 1 FROM trust_charge_waivers AS w
                                         WHERE w.credit_charge_id = c.id)
                         -- nor a lease end's credit for a fee the company keeps (above)
                         AND NOT EXISTS (
                             SELECT 1 FROM trust_lease_end_adjustments AS x
                             JOIN trust_charges AS src ON src.id = x.charge_id
                             LEFT JOIN trust_recurring_charges AS rc
                                 ON rc.id = src.recurring_charge_id
                             WHERE x.adjustment_charge_id = c.id
                               AND coalesce((
                                   SELECT py.payee FROM trust_charge_type_payees AS py
                                   WHERE py.charge_type_id
                                         = coalesce(src.charge_type_id, rc.charge_type_id)
                                     AND py.created_at <= src.created_at
                                   ORDER BY py.id DESC
                                   LIMIT 1
                               ), 'owner') = 'company'
                         )
                        THEN c.amount ELSE 0 END)
               + sum(CASE WHEN c.kind <> 'credit' AND c.due_on > p_as_of THEN p.amount ELSE 0 END)
               + coalesce(sum(s.spare), 0)
                   AS amount
        FROM trust_charges AS c
        JOIN paid AS p ON p.id = c.id
        LEFT JOIN settled AS s ON s.id = c.id
        WHERE c.pmc_id = p_pmc_id
        GROUP BY c.lease_id
    ),
    aged AS (
        -- What is still owed of each charge once the offsets are used up on the ones before it.
        SELECT o.id, o.lease_id, o.due_on,
               o.left_owing - least(
                   o.left_owing,
                   greatest(coalesce(f.amount, 0) - coalesce(o.owing_before, 0), 0)
               ) AS owed
        FROM open_charges AS o
        LEFT JOIN offsets AS f ON f.lease_id = o.lease_id
    ),

    owed AS (
        SELECT u.property_id, g.due_on, g.owed AS amount, 1 AS ord
        FROM aged AS g
        JOIN trust_leases AS l ON l.id = g.lease_id
        JOIN trust_units AS u ON u.id = l.unit_id
        WHERE u.property_id IN (SELECT a.property_id FROM accounts AS a)
          -- A fee the company keeps is owed to the company, never the owner (migration
          -- 20261107000100): who keeps it is its type's payee when it was charged, as
          -- trust_charge_payee has it (written out here: the AI role runs this report and calls
          -- no function but the reports).
          AND coalesce((
              SELECT py.payee
              FROM trust_charges AS src
              LEFT JOIN trust_recurring_charges AS rc ON rc.id = src.recurring_charge_id
              JOIN trust_charge_type_payees AS py
                  ON py.charge_type_id = coalesce(src.charge_type_id, rc.charge_type_id)
                 AND py.created_at <= src.created_at
              WHERE src.id = coalesce(
                  (SELECT x.charge_id FROM trust_lease_end_adjustments AS x
                   WHERE x.adjustment_charge_id = g.id),
                  g.id
              )
              ORDER BY py.id DESC
              LIMIT 1
          ), 'owner') = 'owner'
        UNION ALL
        SELECT u.property_id, ac.due_on,
               ac.amount
               + coalesce((SELECT sum(CASE x.kind WHEN 'credit' THEN -x.amount ELSE x.amount END)
                           FROM trust_assistance_charges AS x
                           WHERE x.adjusts_id = ac.id AND x.due_on <= p_as_of), 0)
               - coalesce((SELECT sum(p.amount)
                           FROM trust_assistance_payments AS p
                           JOIN pgledger_transfers AS tr ON tr.id = p.transfer_id
                           WHERE p.assistance_charge_id = ac.id AND tr.event_at < v_cutoff), 0),
               2
        FROM trust_assistance_charges AS ac
        JOIN trust_leases AS l ON l.id = ac.lease_id
        JOIN trust_units AS u ON u.id = l.unit_id
        WHERE ac.pmc_id = p_pmc_id AND ac.kind = 'charge' AND ac.adjusts_id IS NULL
          AND ac.due_on <= p_as_of
          AND u.property_id IN (SELECT a.property_id FROM accounts AS a)
    ),
    -- Each account's part of what is owed: its share of its property on the due day
    -- (migration 0090; all of it when the property has no shares), to the cent.
    receivable AS (
        SELECT a.account, x.ord,
               round(x.amount * CASE
                   WHEN EXISTS (SELECT 1 FROM trust_ownership_shares AS sh
                                WHERE sh.property_id = a.property_id AND sh.starts_on <= x.due_on)
                   THEN coalesce((
                       SELECT sl.percent FROM trust_ownership_share_lines AS sl
                       WHERE sl.ledger_account_id = a.account AND sl.share_id = (
                           SELECT sh.id FROM trust_ownership_shares AS sh
                           WHERE sh.property_id = a.property_id AND sh.starts_on <= x.due_on
                           ORDER BY sh.starts_on DESC, sh.created_at DESC, sh.id DESC LIMIT 1
                       )
                   ), 0) / 100
                   ELSE 1
               END, 2) AS amount
        FROM owed AS x
        JOIN accounts AS a ON a.property_id = x.property_id
        WHERE x.amount > 0
    ),
    -- The account's bills dated by the day and not yet set aside by its end, with any markup
    -- added to them (migration 0083), but those the owner declined by then (migration 0041).
    payable AS (
        SELECT b.ledger_account_id AS account,
               b.amount + coalesce((SELECT m.amount FROM trust_bill_markups AS m
                                    WHERE m.bill_id = b.id), 0) AS amount
        FROM trust_bills AS b
        JOIN accounts AS a ON a.account = b.ledger_account_id
        WHERE b.pmc_id = p_pmc_id AND b.bill_date <= p_as_of
          AND NOT EXISTS (SELECT 1 FROM trust_bill_declines AS d
                          WHERE d.bill_id = b.id AND d.declined_on <= p_as_of)
          AND NOT EXISTS (SELECT 1 FROM trust_bill_payments AS bp
                          JOIN pgledger_transfers AS tr ON tr.id = bp.transfer_id
                          WHERE bp.bill_id = b.id AND bp.step = 'set_aside'
                            AND tr.event_at < v_cutoff)
    ),
    -- Each account's lines, in order: what it holds, what is owed to it, what it owes, and
    -- what is the owner's.
    items AS (
        SELECT c.account, 1 AS ord, 'cash held in trust' AS item, c.amount AS total FROM cash AS c
        UNION ALL
        SELECT a.account, 1 + k.ord, k.item,
               coalesce((SELECT sum(r.amount) FROM receivable AS r
                         WHERE r.account = a.account AND r.ord = k.ord), 0)
        FROM accounts AS a
        CROSS JOIN (VALUES (1, 'owed by tenants'), (2, 'owed by housing authorities'))
            AS k (ord, item)
        UNION ALL
        SELECT a.account, 4, 'bills not yet set aside',
               -coalesce((SELECT sum(p.amount) FROM payable AS p WHERE p.account = a.account), 0)
        FROM accounts AS a
    ),
    rows AS (
        SELECT i.account, i.ord, i.item, i.total FROM items AS i
        UNION ALL
        SELECT i.account, 5, 'owner''s equity', sum(i.total) FROM items AS i GROUP BY i.account
    ),
    lines AS (
        -- (section, property, account, order) orders the sheet; names sort by byte
        -- (COLLATE "C"), the same on every server.
        SELECT 0 AS section, NULL::text AS name, NULL::text AS account, 1 AS ord, 'PMC' AS item,
               pmc.display_name AS label, NULL::numeric AS total
        FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id
        UNION ALL
        SELECT 0, NULL, NULL, 2, 'owner', o.display_name, NULL
        FROM trust_owners AS o WHERE o.id = p_owner_id
        UNION ALL
        SELECT 0, NULL, NULL, 3, 'as of',
               p_as_of::text || ', end of day UTC, accrual basis', NULL
        UNION ALL
        SELECT 1, a.name, r.account, r.ord, r.item, a.name, r.total
        FROM rows AS r
        JOIN accounts AS a ON a.account = r.account
        UNION ALL
        SELECT 2, NULL, NULL, r.ord, 'all properties: ' || r.item, NULL, sum(r.total)
        FROM rows AS r
        GROUP BY r.ord, r.item
    )
    SELECT row_number() OVER (
               ORDER BY l.section, l.name COLLATE "C", l.account COLLATE "C", l.ord
           )::integer,
           -- The PMC's, owner's and day's names sit in the property column of the first lines.
           l.label,
           l.item,
           round(l.total, 2)
    FROM lines AS l
    ORDER BY 1;
END;
$$;

CREATE OR REPLACE FUNCTION trust_report_delinquency(p_pmc_id uuid, p_as_of date) RETURNS TABLE(line integer, item text, property text, unit text, tenants text, current_due numeric, days_1_30 numeric, days_31_60 numeric, days_61_90 numeric, over_90 numeric, total numeric)
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
#variable_conflict use_column
DECLARE
    v_cutoff timestamptz := (p_as_of + 1)::timestamp AT TIME ZONE 'UTC';
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION 'trust: delinquency is as of a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (SELECT pmc.pmc_id FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id) THEN
        RAISE EXCEPTION 'trust: no PMC %', p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    RETURN QUERY
    WITH paid AS (
        -- What of each charge was paid by the end of the day, net of bounces by then.
        SELECT c.id,
               coalesce((
                   SELECT sum(cp.amount)
                   FROM trust_charge_payments AS cp
                   JOIN pgledger_transfers AS tr ON tr.id = cp.transfer_id
                   WHERE cp.charge_id = c.id AND tr.event_at < v_cutoff
               ), 0) - coalesce((
                   SELECT sum(r.amount)
                   FROM trust_payment_reversals AS r
                   JOIN pgledger_transfers AS tr ON tr.id = r.reversal_id
                   WHERE r.charge_id = c.id AND tr.event_at < v_cutoff
               ), 0) AS amount
        FROM trust_charges AS c
        WHERE c.pmc_id = p_pmc_id
    ),
    waived AS (
        -- What waivers due by the day take off the charge each one names (migration 0079), and
        -- so do a lease end's credits for fees the company keeps: the company's, never the
        -- owner's rent (migration 20261107000100; who keeps a fee is its type's payee when it
        -- was charged, as trust_charge_payee has it, written out: the AI role runs this report).
        SELECT g.id, sum(g.amount) AS amount
        FROM (
            SELECT w.waived_charge_id AS id, k.amount
            FROM trust_charge_waivers AS w
            JOIN trust_charges AS k ON k.id = w.credit_charge_id
            WHERE w.pmc_id = p_pmc_id AND k.due_on <= p_as_of
            UNION ALL
            SELECT a.charge_id, k.amount
            FROM trust_lease_end_adjustments AS a
            JOIN trust_charges AS k ON k.id = a.adjustment_charge_id
            JOIN trust_charges AS src ON src.id = a.charge_id
            LEFT JOIN trust_recurring_charges AS rc ON rc.id = src.recurring_charge_id
            WHERE k.pmc_id = p_pmc_id AND k.kind = 'credit' AND k.due_on <= p_as_of
              AND coalesce((
                  SELECT py.payee FROM trust_charge_type_payees AS py
                  WHERE py.charge_type_id = coalesce(src.charge_type_id, rc.charge_type_id)
                    AND py.created_at <= src.created_at
                  ORDER BY py.id DESC
                  LIMIT 1
              ), 'owner') = 'company'
        ) AS g
        GROUP BY g.id
    ),
    settled AS (
        -- Each charge less what was paid of it and what its own waivers take (up to what was
        -- left), and what of its waivers it could not take.
        -- Each charge's place, as trust_pay_rank gives it (written out here: the AI role runs
        -- this report and calls no function but the reports).
        SELECT c.id, c.lease_id, c.due_on, c.kind, c.created_at,
               CASE
                   WHEN c.kind = 'rent' THEN 0
                   WHEN c.kind = 'fee' AND (
                       c.recurring_charge_id IS NOT NULL
                       OR EXISTS (
                           SELECT 1 FROM trust_lease_end_adjustments AS x
                           JOIN trust_charges AS o ON o.id = x.charge_id
                           WHERE x.adjustment_charge_id = c.id
                             AND (o.kind = 'rent' OR o.recurring_charge_id IS NOT NULL)
                       )
                   ) THEN 1
                   ELSE 2
               END AS pay_rank,
               c.amount - p.amount
               - least(greatest(c.amount - p.amount, 0), coalesce(w.amount, 0)) AS left_owing,
               coalesce(w.amount, 0)
               - least(greatest(c.amount - p.amount, 0), coalesce(w.amount, 0)) AS spare
        FROM trust_charges AS c
        JOIN paid AS p ON p.id = c.id
        LEFT JOIN waived AS w ON w.id = c.id
        WHERE c.pmc_id = p_pmc_id AND c.kind <> 'credit'
    ),
    open_charges AS (
        -- Each charge due by the day with what is left of it, rent first (migration 0093).
        SELECT s.lease_id, s.due_on, s.left_owing,
               sum(s.left_owing) OVER (
                   PARTITION BY s.lease_id
                   ORDER BY s.pay_rank = 2, s.due_on, s.pay_rank, s.created_at, s.id
                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
               ) AS owing_before
        FROM settled AS s
        WHERE s.due_on <= p_as_of
    ),
    offsets AS (
        -- Per lease, what comes off the oldest charges: credits due by the day that waive
        -- nothing, what a waiver could not take off its own charge, and payments by then toward
        -- charges not yet due.
        SELECT c.lease_id,
               sum(CASE WHEN c.kind = 'credit' AND c.due_on <= p_as_of
                         AND NOT EXISTS (SELECT 1 FROM trust_charge_waivers AS w
                                         WHERE w.credit_charge_id = c.id)
                         -- nor a lease end's credit for a fee the company keeps (above)
                         AND NOT EXISTS (
                             SELECT 1 FROM trust_lease_end_adjustments AS x
                             JOIN trust_charges AS src ON src.id = x.charge_id
                             LEFT JOIN trust_recurring_charges AS rc
                                 ON rc.id = src.recurring_charge_id
                             WHERE x.adjustment_charge_id = c.id
                               AND coalesce((
                                   SELECT py.payee FROM trust_charge_type_payees AS py
                                   WHERE py.charge_type_id
                                         = coalesce(src.charge_type_id, rc.charge_type_id)
                                     AND py.created_at <= src.created_at
                                   ORDER BY py.id DESC
                                   LIMIT 1
                               ), 'owner') = 'company'
                         )
                        THEN c.amount ELSE 0 END)
               + sum(CASE WHEN c.kind <> 'credit' AND c.due_on > p_as_of THEN p.amount ELSE 0 END)
               + coalesce(sum(s.spare), 0)
                   AS amount
        FROM trust_charges AS c
        JOIN paid AS p ON p.id = c.id
        LEFT JOIN settled AS s ON s.id = c.id
        WHERE c.pmc_id = p_pmc_id
        GROUP BY c.lease_id
    ),
    aged AS (
        -- What is still owed of each charge once the offsets are used up on the ones before it.
        SELECT o.lease_id, p_as_of - o.due_on AS late,
               o.left_owing - least(
                   o.left_owing,
                   greatest(coalesce(f.amount, 0) - coalesce(o.owing_before, 0), 0)
               ) AS owed
        FROM open_charges AS o
        LEFT JOIN offsets AS f ON f.lease_id = o.lease_id
    ),
    by_lease AS (
        SELECT a.lease_id,
               sum(a.owed) FILTER (WHERE a.late = 0) AS b0,
               sum(a.owed) FILTER (WHERE a.late BETWEEN 1 AND 30) AS b1,
               sum(a.owed) FILTER (WHERE a.late BETWEEN 31 AND 60) AS b2,
               sum(a.owed) FILTER (WHERE a.late BETWEEN 61 AND 90) AS b3,
               sum(a.owed) FILTER (WHERE a.late > 90) AS b4,
               sum(a.owed) AS owed
        FROM aged AS a
        GROUP BY a.lease_id
        HAVING sum(a.owed) > 0
    ),
    lines AS (
        SELECT 0 AS section, NULL::text AS property_name, NULL::text AS unit_name,
               NULL::date AS starts_on, 1 AS step, 'PMC' AS item, pmc.display_name AS names,
               NULL::numeric AS b0, NULL::numeric AS b1, NULL::numeric AS b2,
               NULL::numeric AS b3, NULL::numeric AS b4, NULL::numeric AS owed
        FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id
        UNION ALL
        SELECT 0, NULL, NULL, NULL, 2, 'as of',
               to_char(p_as_of, 'YYYY-MM-DD') || ', end of day UTC',
               NULL, NULL, NULL, NULL, NULL, NULL
        UNION ALL
        SELECT 1, pr.display_name, u.display_name, l.starts_on, 0, 'lease',
               (SELECT string_agg(tn.display_name, ', ' ORDER BY tn.display_name COLLATE "C",
                                  tn.id)
                FROM trust_lease_tenants AS lt
                JOIN trust_tenants AS tn ON tn.id = lt.tenant_id
                WHERE lt.lease_id = l.id),
               coalesce(b.b0, 0), coalesce(b.b1, 0), coalesce(b.b2, 0), coalesce(b.b3, 0),
               coalesce(b.b4, 0), b.owed
        FROM by_lease AS b
        JOIN trust_leases AS l ON l.id = b.lease_id
        JOIN trust_units AS u ON u.id = l.unit_id
        JOIN trust_properties AS pr ON pr.id = u.property_id
        UNION ALL
        SELECT 2, NULL, NULL, NULL, 0, 'total', NULL,
               coalesce(sum(b.b0), 0), coalesce(sum(b.b1), 0), coalesce(sum(b.b2), 0),
               coalesce(sum(b.b3), 0), coalesce(sum(b.b4), 0), coalesce(sum(b.owed), 0)
        FROM by_lease AS b
    )
    SELECT row_number() OVER (
               ORDER BY l.section, l.property_name COLLATE "C", l.unit_name COLLATE "C",
                        l.starts_on, l.step
           )::integer,
           l.item,
           l.property_name,
           l.unit_name,
           -- The PMC's name and the day sit in the tenants column of the first two lines.
           l.names,
           round(l.b0, 2), round(l.b1, 2), round(l.b2, 2), round(l.b3, 2), round(l.b4, 2),
           round(l.owed, 2)
    FROM lines AS l
    ORDER BY 1;
END;
$$;

CREATE OR REPLACE FUNCTION trust_lease_owed(p_lease_id uuid) RETURNS numeric
    LANGUAGE sql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
    SELECT greatest(
        coalesce((SELECT sum(CASE WHEN c.kind = 'credit' THEN -c.amount ELSE c.amount END)
                  FROM trust_charges AS c WHERE c.lease_id = p_lease_id), 0)
        - coalesce((SELECT sum(p.amount) FROM trust_charge_payments AS p
                    JOIN trust_charges AS c ON c.id = p.charge_id
                    WHERE c.lease_id = p_lease_id), 0)
        + coalesce((SELECT sum(r.amount) FROM trust_payment_reversals AS r
                    JOIN trust_charges AS c ON c.id = r.charge_id
                    WHERE c.lease_id = p_lease_id), 0),
        0
    )
$$;

CREATE OR REPLACE FUNCTION trust_open_charges(p_pmc_id uuid, p_lease_id uuid, p_at timestamp with time zone) RETURNS TABLE(lease_id uuid, charge_id uuid, open numeric)
    LANGUAGE sql STABLE ROWS 20
    SET search_path TO 'public', 'pg_temp'
    SET jit TO 'off'
    AS $$
    WITH mine AS (
        -- One lease's charges by its index, or, given no lease, every charge of the PMC: each
        -- branch runs only when its parameter says so.
        SELECT c.id, c.lease_id, c.kind, c.amount, c.due_on, c.created_at,
               trust_pay_rank(c) AS pay_rank
        FROM trust_charges AS c
        WHERE p_lease_id IS NOT NULL AND c.lease_id = p_lease_id AND c.pmc_id = p_pmc_id
        UNION ALL
        SELECT c.id, c.lease_id, c.kind, c.amount, c.due_on, c.created_at, trust_pay_rank(c)
        FROM trust_charges AS c
        WHERE p_lease_id IS NULL AND c.pmc_id = p_pmc_id
    ),
    charged AS (
        SELECT c.id, c.lease_id, c.kind, c.amount, c.due_on, c.created_at, c.pay_rank,
               c.amount
               - coalesce((
                   SELECT sum(cp.amount)
                   FROM trust_charge_payments AS cp
                   JOIN pgledger_transfers AS t ON t.id = cp.transfer_id
                   WHERE cp.charge_id = c.id AND t.event_at < p_at
               ), 0)
               + coalesce((
                   SELECT sum(r.amount)
                   FROM trust_payment_reversals AS r
                   JOIN pgledger_transfers AS t ON t.id = r.reversal_id
                   WHERE r.charge_id = c.id AND t.event_at < p_at
               ), 0) AS left_owing,
               EXISTS (SELECT 1 FROM trust_charge_waivers AS w
                       WHERE w.credit_charge_id = c.id) AS waiver,
               -- A lease end's credit for a fee the company keeps (migration 20261107000100).
               c.kind = 'credit' AND EXISTS (
                   SELECT 1 FROM trust_lease_end_adjustments AS x
                   JOIN trust_charges AS o ON o.id = x.charge_id
                   WHERE x.adjustment_charge_id = c.id AND trust_charge_payee(o) = 'company'
               ) AS company_end
        FROM mine AS c
    ),
    -- What waivers due before the moment's day take off the charge each one names, and so do a
    -- lease end's credits for fees the company keeps: the company's, never the owner's rent
    -- (migration 20261107000100).
    waived AS (
        SELECT x.id, sum(x.amount) AS amount
        FROM (
            SELECT w.waived_charge_id AS id, k.amount
            FROM charged AS k
            JOIN trust_charge_waivers AS w ON w.credit_charge_id = k.id
            WHERE k.due_on < (p_at AT TIME ZONE 'UTC')::date
            UNION ALL
            SELECT a.charge_id, k.amount
            FROM charged AS k
            JOIN trust_lease_end_adjustments AS a ON a.adjustment_charge_id = k.id
            WHERE k.company_end AND k.due_on < (p_at AT TIME ZONE 'UTC')::date
        ) AS x
        GROUP BY x.id
    ),
    -- Each charge after its own waivers, and what of them it could not take.
    settled AS (
        SELECT k.lease_id, k.id, k.due_on, k.created_at, k.pay_rank,
               k.left_owing - least(greatest(k.left_owing, 0), coalesce(w.amount, 0)) AS left_owing,
               coalesce(w.amount, 0) - least(greatest(k.left_owing, 0), coalesce(w.amount, 0))
                   AS spare
        FROM charged AS k
        LEFT JOIN waived AS w ON w.id = k.id
        WHERE k.kind <> 'credit'
    ),
    -- The rest come off the open charges rent first (migration 0093): credits that waive nothing,
    -- and what a waiver could not take off its own charge.
    credits AS (
        SELECT x.lease_id, sum(x.amount) AS amount
        FROM (
            SELECT k.lease_id, k.amount FROM charged AS k
            WHERE k.kind = 'credit' AND NOT k.waiver AND NOT k.company_end
              AND k.due_on < (p_at AT TIME ZONE 'UTC')::date
            UNION ALL
            SELECT s.lease_id, s.spare FROM settled AS s WHERE s.spare > 0
        ) AS x
        GROUP BY x.lease_id
    ),
    owing AS (
        SELECT s.lease_id, s.id, s.left_owing,
               coalesce(sum(s.left_owing) OVER (
                   PARTITION BY s.lease_id
                   ORDER BY s.pay_rank = 2, s.due_on, s.pay_rank, s.created_at, s.id
                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
               ), 0) AS owing_before
        FROM settled AS s
    )
    SELECT o.lease_id, o.id,
           o.left_owing
           - least(o.left_owing, greatest(coalesce(cr.amount, 0) - o.owing_before, 0))
    FROM owing AS o
    LEFT JOIN credits AS cr ON cr.lease_id = o.lease_id
$$;

CREATE OR REPLACE FUNCTION trust_end_lease(p_pmc_id uuid, p_lease_id uuid, p_ends_on date) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_old trust_leases;
    v_new trust_leases;
    v_charge record;
    v_adjustment uuid;
BEGIN
    -- Wait for a rent run of the PMC under way, so the charges it makes are seen below, and keep
    -- the next one from charging until this commits.
    PERFORM pg_advisory_xact_lock(hashtextextended('lease days of ' || p_pmc_id, 0));
    SELECT l.* INTO v_old FROM trust_leases AS l WHERE l.id = p_lease_id AND l.pmc_id = p_pmc_id;
    UPDATE trust_leases SET ends_on = p_ends_on WHERE id = p_lease_id AND pmc_id = p_pmc_id
    RETURNING * INTO v_new;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trust: no lease % in PMC %', p_lease_id, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    -- The tenant's charges the rent run makes (rent, and a recurring charge's).
    FOR v_charge IN
        SELECT k.id, k.due_on, k.label, k.was, k.now
        FROM (
            SELECT c.id, c.due_on,
                   coalesce(rc.memo, 'Rent') AS label,
                   (CASE WHEN c.kind = 'credit' THEN -c.amount ELSE c.amount END)
                   + coalesce((
                       SELECT sum(CASE WHEN a.kind = 'credit' THEN -a.amount ELSE a.amount END)
                       FROM trust_lease_end_adjustments AS x
                       JOIN trust_charges AS a ON a.id = x.adjustment_charge_id
                       WHERE x.charge_id = c.id
                   ), 0) AS net,
                   (CASE WHEN c.kind = 'credit' THEN -1 ELSE 1 END) * (
                       w.amount - CASE WHEN aid.id IS NULL THEN 0 ELSE
                           trust_assistance_part(w.amount, aid.monthly_rent, aid.monthly_assistance)
                       END
                   ) AS was,
                   (CASE WHEN c.kind = 'credit' THEN -1 ELSE 1 END) * (
                       n.amount - CASE WHEN aid.id IS NULL THEN 0 ELSE
                           trust_assistance_part(n.amount, aid.monthly_rent, aid.monthly_assistance)
                       END
                   ) AS now
            FROM trust_charges AS c
            LEFT JOIN trust_recurring_charges AS rc ON rc.id = c.recurring_charge_id
            -- The authority's part of the same month's rent, if it pays part of it.
            LEFT JOIN trust_assistance_charges AS aid
                ON c.kind = 'rent' AND aid.lease_id = c.lease_id AND aid.source = 'rent'
                AND date_trunc('month', aid.due_on::timestamp)
                    = date_trunc('month', c.due_on::timestamp)
            CROSS JOIN LATERAL (
                SELECT greatest((
                    SELECT r.amount FROM trust_rent_for_month(
                        v_old.starts_on, v_old.ends_on,
                        coalesce(rc.amount, trust_rent_on(p_lease_id, c.due_on)), c.due_on
                    ) AS r
                ), 0) AS amount
            ) AS w
            CROSS JOIN LATERAL (
                SELECT greatest((
                    SELECT r.amount FROM trust_rent_for_month(
                        v_new.starts_on, v_new.ends_on,
                        coalesce(rc.amount, trust_rent_on(p_lease_id, c.due_on)), c.due_on
                    ) AS r
                ), 0) AS amount
            ) AS n
            WHERE c.lease_id = p_lease_id
              AND (c.kind = 'rent' OR c.recurring_charge_id IS NOT NULL)
        ) AS k
        WHERE k.net = k.was AND k.now <> k.was
        ORDER BY k.due_on, k.id
    LOOP
        INSERT INTO trust_charges (pmc_id, lease_id, due_on, kind, amount, memo)
        VALUES (
            p_pmc_id, p_lease_id, v_charge.due_on,
            CASE WHEN v_charge.now < v_charge.was THEN 'credit' ELSE 'fee' END,
            abs(v_charge.now - v_charge.was),
            v_charge.label || ' due ' || to_char(v_charge.due_on, 'YYYY-MM-DD') || CASE
                WHEN abs(v_charge.now) < abs(v_charge.was)
                    THEN ': the days after the lease ends ' || to_char(p_ends_on, 'YYYY-MM-DD')
                WHEN p_ends_on IS NULL THEN ': the days back, the lease no longer ends'
                ELSE ': the days back, the lease now ends ' || to_char(p_ends_on, 'YYYY-MM-DD')
            END
        )
        RETURNING id INTO v_adjustment;
        INSERT INTO trust_lease_end_adjustments (adjustment_charge_id, pmc_id, charge_id, ends_on)
        VALUES (v_adjustment, p_pmc_id, v_charge.id, p_ends_on);
    END LOOP;

    -- The authority's part of each month's rent, the same way: one that, with the lease ends'
    -- adjustments of it, stands at its part of the month's days under the old end.
    FOR v_charge IN
        SELECT k.id, k.due_on, k.housing_authority_id, k.was, k.now
        FROM (
            SELECT a.id, a.due_on, a.housing_authority_id,
                   a.amount + coalesce((
                       SELECT sum(CASE x.kind WHEN 'credit' THEN -x.amount ELSE x.amount END)
                       FROM trust_assistance_charges AS x
                       WHERE x.adjusts_id = a.id AND x.source = 'lease end'
                   ), 0) AS net,
                   trust_assistance_part(greatest((
                       SELECT r.amount FROM trust_rent_for_month(
                           v_old.starts_on, v_old.ends_on, trust_rent_on(p_lease_id, a.due_on),
                           a.due_on
                       ) AS r
                   ), 0), a.monthly_rent, a.monthly_assistance) AS was,
                   trust_assistance_part(greatest((
                       SELECT r.amount FROM trust_rent_for_month(
                           v_new.starts_on, v_new.ends_on, trust_rent_on(p_lease_id, a.due_on),
                           a.due_on
                       ) AS r
                   ), 0), a.monthly_rent, a.monthly_assistance) AS now
            FROM trust_assistance_charges AS a
            WHERE a.lease_id = p_lease_id AND a.source = 'rent'
        ) AS k
        WHERE k.net = k.was AND k.now <> k.was
        ORDER BY k.due_on, k.id
    LOOP
        INSERT INTO trust_assistance_charges (
            pmc_id, lease_id, housing_authority_id, due_on, kind, amount, memo, source, adjusts_id
        ) VALUES (
            p_pmc_id, p_lease_id, v_charge.housing_authority_id, v_charge.due_on,
            CASE WHEN v_charge.now < v_charge.was THEN 'credit' ELSE 'charge' END,
            abs(v_charge.now - v_charge.was),
            'Rent due ' || to_char(v_charge.due_on, 'YYYY-MM-DD') || CASE
                WHEN v_charge.now < v_charge.was
                    THEN ': the days after the lease ends ' || to_char(p_ends_on, 'YYYY-MM-DD')
                WHEN p_ends_on IS NULL THEN ': the days back, the lease no longer ends'
                ELSE ': the days back, the lease now ends ' || to_char(p_ends_on, 'YYYY-MM-DD')
            END,
            'lease end', v_charge.id
        );
    END LOOP;
END;
$$;

-- squawk-ignore ban-drop-function
DROP FUNCTION trust_give_back_company_fees(uuid, uuid, timestamptz);
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_company_fees_owed_back(uuid, uuid);
-- squawk-ignore ban-drop-table
DROP TABLE trust_company_fee_givebacks;
