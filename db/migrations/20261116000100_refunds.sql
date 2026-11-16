-- migrate:up
-- Refunds happen in Occupella, never in Stripe's dashboard (the founder, 2026-11-15, for
-- commercial-real-estate customers; docs/edge-cases.md P-028, P-061, P-167). Staff refund a
-- payment that came in online, all or part, and the PMS asks the payments partner to refund it
-- through the keys or connected account the payment used; the books move only once the partner
-- says the refund succeeded, exactly once per refund. A refund someone still makes in Stripe's
-- dashboard is booked the same way when Stripe reports it. And a card dispute for part of a
-- payment takes back only the disputed part.
--
--   trust_refunds                  each refund of a payment online, a tenant's or an owner's: its
--                                  amount, the partner's id of it, and, when staff asked for it,
--                                  their request id, the charges they chose to undo first and
--                                  whether the company covers an owner's shortfall; once per
--                                  partner refund and per request id. Never more, with the
--                                  payment's other refunds not failed and what came back of it,
--                                  than was paid; asking for one takes the disburse role and the
--                                  trust bank account's signers, as any payout does.
--   trust_refund_outcomes          what the partner said became of it: succeeded or failed, once.
--   trust_online_payment_events.returned_amount, trust_owner_online_payment_events.returned_amount
--                                  a return of part of a payment (a dispute for part of it): only
--                                  that much comes back; NULL, all of it.
--   trust_cover_take_back          the company's own money into each owner's account a refund or a
--                                  part return would take below zero, exactly what it is short, as
--                                  trust_cover_returned_payment does for a whole bounce (M-060).
--   trust_emails 'payment_refund'  the tenant told a refund of their payment is on its way.
--   trust_report_tenant_ledger     a refund's line reads 'refund', not 'bounced payment'.
--
-- The money a refund takes back leaves trust through the cash of the trust bank account that
-- received it (src/pms/api/refunds.py): first the prepaid rent the payment held, then what it
-- paid of the lease's charges, the most recent first unless staff chose which (so those charges
-- are owed again), each from the account it went to (an owner's, or the company's fee account
-- for a fee the company keeps), then prepaid rent of the payment used since. No NSF fee. All
-- append-only and audited; the AI role reads the refunds and their outcomes and calls none of it.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE trust_refunds (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    -- A tenant's payment online, or an owner's.
    online_payment_id uuid,
    owner_payment_id uuid,
    amount numeric NOT NULL CHECK (amount > 0 AND amount <= 101000 AND amount = round(amount, 2)),
    -- The partner's own id of the refund (Stripe's re_...).
    partner_refund text NOT NULL CHECK (length(partner_refund) BETWEEN 1 AND 200),
    -- Staff's page's request id; none for a refund made at the partner (Stripe's dashboard).
    request_id uuid,
    -- The charges staff chose to undo first, in that order.
    charges uuid [] NOT NULL DEFAULT '{}' CHECK (cardinality(charges) <= 50),
    -- Staff had the company cover what an owner's account is short when it is booked (M-060).
    cover_shortfall boolean NOT NULL DEFAULT false,
    recorded_by uuid,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (num_nonnulls(online_payment_id, owner_payment_id) = 1),
    -- An owner's own money is never covered by the company, and has no charges.
    CHECK (owner_payment_id IS NULL OR (cardinality(charges) = 0 AND NOT cover_shortfall)),
    -- Only staff's request chooses charges or a cover.
    CHECK (request_id IS NOT NULL OR (cardinality(charges) = 0 AND NOT cover_shortfall)),
    UNIQUE (pmc_id, partner_refund),
    UNIQUE (pmc_id, request_id),
    UNIQUE (pmc_id, id),
    FOREIGN KEY (pmc_id, online_payment_id) REFERENCES trust_online_payments (pmc_id, id),
    FOREIGN KEY (pmc_id, owner_payment_id) REFERENCES trust_owner_online_payments (pmc_id, id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_refunds_online_payment ON trust_refunds (online_payment_id);
CREATE INDEX trust_refunds_owner_payment ON trust_refunds (owner_payment_id);
CREATE INDEX trust_refunds_recorded_by ON trust_refunds (pmc_id, recorded_by);

CREATE TABLE trust_refund_outcomes (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL,
    refund_id uuid NOT NULL UNIQUE,
    outcome text NOT NULL CHECK (outcome IN ('succeeded', 'failed')),
    partner_event text NOT NULL CHECK (length(partner_event) BETWEEN 1 AND 200),
    happened_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (pmc_id, refund_id) REFERENCES trust_refunds (pmc_id, id)
);

REVOKE ALL ON trust_refunds FROM PUBLIC;
REVOKE ALL ON trust_refund_outcomes FROM PUBLIC;
GRANT SELECT, INSERT ON trust_refunds TO trust_app;
GRANT SELECT, INSERT ON trust_refund_outcomes TO trust_app;
GRANT SELECT ON trust_refunds TO trust_ai_agent;
GRANT SELECT ON trust_refund_outcomes TO trust_ai_agent;

CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_refunds
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_refunds
FOR EACH ROW EXECUTE FUNCTION trust_audit();
CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_refund_outcomes
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_refund_outcomes
FOR EACH ROW EXECUTE FUNCTION trust_audit();
CREATE TRIGGER trust_recorded_by BEFORE INSERT ON trust_refunds
FOR EACH ROW EXECUTE FUNCTION trust_name_recorder();
-- Money leaving trust: a named staff member who asks for it holds disburse (the partner's own
-- report of a refund made at it names nobody).
CREATE TRIGGER trust_disburse BEFORE INSERT ON trust_refunds
FOR EACH ROW EXECUTE FUNCTION trust_check_staff_role('disburse', 'refund a payment');

-- A part of a payment that came back (a dispute for part of it, P-167); NULL: all of it.
ALTER TABLE trust_online_payment_events ADD COLUMN returned_amount numeric;
ALTER TABLE trust_online_payment_events ADD CONSTRAINT trust_online_payment_events_part
CHECK (
    returned_amount IS NULL
    OR (kind = 'returned' AND returned_amount > 0 AND returned_amount = round(returned_amount, 2))
) NOT VALID;
ALTER TABLE trust_owner_online_payment_events ADD COLUMN returned_amount numeric;
ALTER TABLE trust_owner_online_payment_events ADD CONSTRAINT trust_owner_online_payment_events_part
CHECK (
    returned_amount IS NULL
    OR (kind = 'returned' AND returned_amount > 0 AND returned_amount = round(returned_amount, 2))
) NOT VALID;

-- A refund is of a payment the partner said the bank paid, and never more, with the payment's
-- other refunds not failed and what came back of it, than its payer paid (a tenant's fee
-- included). Refunds of one payment wait for each other. A staff member who asks for one is a
-- signer of the trust bank account its money is in, once its broker is on file.
CREATE FUNCTION trust_check_refund() RETURNS trigger
LANGUAGE plpgsql
-- As the owner: the signers it checks are read by no app role.
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_payment uuid := coalesce(NEW.online_payment_id, NEW.owner_payment_id);
    v_paid numeric;
    v_back numeric;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('trust_refunds'), hashtext(v_payment::text));
    -- What its payer paid, once the partner said the bank paid it; and what came back already:
    -- a return (all of it, or a dispute's part) and its refunds not failed.
    SELECT s.paid, s.returned INTO v_paid, v_back
    FROM (
        SELECT p.amount + p.tenant_fee AS paid,
               (SELECT coalesce(sum(coalesce(e.returned_amount, p.amount + p.tenant_fee)), 0)
                FROM trust_online_payment_events AS e
                WHERE e.payment_id = p.id AND e.kind = 'returned') AS returned
        FROM trust_online_payments AS p
        WHERE p.id = NEW.online_payment_id
          AND EXISTS (SELECT 1 FROM trust_online_payment_events AS e
                      WHERE e.payment_id = p.id AND e.kind = 'paid')
        UNION ALL
        SELECT p.amount,
               (SELECT coalesce(sum(coalesce(e.returned_amount, p.amount)), 0)
                FROM trust_owner_online_payment_events AS e
                WHERE e.payment_id = p.id AND e.kind = 'returned')
        FROM trust_owner_online_payments AS p
        WHERE p.id = NEW.owner_payment_id
          AND EXISTS (SELECT 1 FROM trust_owner_online_payment_events AS e
                      WHERE e.payment_id = p.id AND e.kind = 'paid')
    ) AS s;
    IF v_paid IS NULL THEN
        RAISE EXCEPTION 'trust: payment % is not paid, so nothing of it is refunded', v_payment
            USING ERRCODE = 'check_violation';
    END IF;
    v_back := v_back + coalesce((
        SELECT sum(r.amount) FROM trust_refunds AS r
        LEFT JOIN trust_refund_outcomes AS o ON o.refund_id = r.id
        WHERE v_payment IN (r.online_payment_id, r.owner_payment_id)
          AND o.outcome IS DISTINCT FROM 'failed'
    ), 0);
    IF v_back + NEW.amount > v_paid THEN
        RAISE EXCEPTION 'trust: only % of payment % is left to refund; % is more',
            to_char(greatest(v_paid - v_back, 0), 'FM$999,999,990.00'), v_payment,
            to_char(NEW.amount, 'FM$999,999,990.00')
            USING ERRCODE = 'check_violation';
    END IF;
    -- The trust bank account its money went into (none while it isn't in the books).
    PERFORM trust_require_signer(b.bank_account_id, trust_pmc_day(NEW.pmc_id, clock_timestamp()))
    FROM (
        SELECT a.bank_account_id
        FROM pgledger_transfers AS t
        JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id
        WHERE t.metadata ->> 'key' = 'payment/' || NEW.online_payment_id::text
        UNION
        SELECT a.bank_account_id
        FROM trust_owner_online_payments AS p
        JOIN trust_ledger_accounts AS a ON a.ledger_account_id = p.ledger_account_id
        WHERE p.id = NEW.owner_payment_id
    ) AS b;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_refund() FROM PUBLIC;
CREATE TRIGGER trust_check_refund BEFORE INSERT ON trust_refunds
FOR EACH ROW EXECUTE FUNCTION trust_check_refund();

-- --- the company covers what a refund or a part return leaves an owner short (M-060) ----------

-- The company's own money from the cash into each owner's property account a payment paid into,
-- for exactly what the posting `p_covered` (the payment's return, 'bounce/<its key>', or one of
-- its refunds, 'refund/<its id>') takes from it beyond what it holds: `p_amounts` are what that
-- posting takes from each account in `p_accounts`. Once per covered posting and request key, by
-- a named staff member whose roles allow rent work, as trust_cover_returned_payment covers a
-- whole bounce; at commit trust_check_company_advance finds the posting took each account to
-- exactly zero at its lowest. An advance of a refund is kept under its refund's key.
CREATE FUNCTION trust_cover_take_back(
    p_pmc_id uuid,
    p_payment text,
    p_covered text,
    p_accounts text [],
    p_amounts numeric [],
    p_request_key text,
    p_event_at timestamptz
) RETURNS numeric
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_staff uuid := nullif(current_setting('trust.staff_id', true), '')::uuid;
    v_payment pgledger_transfers;
    v_key text;
    v_kept text;
    v_first text;
    v_earlier text;
    v_n integer;
    v_account trust_ledger_accounts;
    v_held numeric;
    v_short numeric;
    v_requests transfer_request[] := ARRAY[]::transfer_request[];
    v_total numeric := 0::numeric;
BEGIN
    IF v_staff IS NULL THEN
        RAISE EXCEPTION 'trust: name the staff member who covers an owner''s shortfall'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT trust_staff_may(p_pmc_id, v_staff, 'rent') THEN
        RAISE EXCEPTION 'trust: staff member % may not record rent work, so not a cover', v_staff
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF coalesce(p_request_key, '') = '' OR length(p_request_key) > 200 THEN
        RAISE EXCEPTION 'trust: a cover needs a request key, so a retry can''t cover twice'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT t.* INTO v_payment
    FROM pgledger_transfers AS t
    JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id
    WHERE t.id = p_payment AND a.pmc_id = p_pmc_id AND t.metadata ->> 'kind' = 'tenant payment';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trust: % is not a tenant''s payment in PMC %', p_payment, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    v_key := v_payment.metadata ->> 'key';
    IF p_covered IS DISTINCT FROM 'bounce/' || v_key AND NOT EXISTS (
        SELECT 1 FROM trust_refunds AS r
        WHERE r.pmc_id = p_pmc_id AND 'refund/' || r.id::text = p_covered
          AND 'payment/' || r.online_payment_id::text = v_key
    ) OR cardinality(p_accounts) IS DISTINCT FROM cardinality(p_amounts) THEN
        RAISE EXCEPTION 'trust: % is not the return or a refund of payment %', p_covered, p_payment
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    -- A return's advance is kept under the payment's key, as trust_cover_returned_payment's.
    v_kept := CASE WHEN p_covered LIKE 'refund/%' THEN p_covered ELSE v_key END;
    PERFORM pg_advisory_xact_lock(hashtextextended('company cover of ' || v_kept, 0));
    SELECT t.id INTO v_first FROM pgledger_transfers AS t
    WHERE t.metadata ->> 'key' = v_key ORDER BY t.created_at, t.id LIMIT 1;

    -- A retry: the same request key returns what it advanced; another posting's is refused.
    SELECT min(v.payment_key) INTO v_earlier FROM trust_company_advances AS v
    WHERE v.pmc_id = p_pmc_id AND v.request_key = p_request_key;
    IF v_earlier IS NOT NULL THEN
        IF v_earlier <> v_kept THEN
            RAISE EXCEPTION 'trust: request key % already covered another posting', p_request_key
                USING ERRCODE = 'unique_violation';
        END IF;
        RETURN (SELECT sum(v.amount) FROM trust_company_advances AS v
                WHERE v.pmc_id = p_pmc_id AND v.request_key = p_request_key);
    END IF;
    IF EXISTS (SELECT 1 FROM trust_company_advances AS v
               WHERE v.pmc_id = p_pmc_id AND v.payment_key = v_kept)
       OR EXISTS (SELECT 1 FROM trust_idempotency_keys AS k
                  WHERE k.pmc_id = p_pmc_id AND k.idempotency_key = p_covered) THEN
        RAISE EXCEPTION 'trust: % is covered or in the books already', p_covered
            USING ERRCODE = 'unique_violation';
    END IF;

    FOR v_n IN 1 .. coalesce(cardinality(p_accounts), 0) LOOP
        v_account := trust_lock_owner_account(p_pmc_id, p_accounts[v_n]);
        SELECT l.balance INTO v_held FROM pgledger_accounts AS l
        WHERE l.id = v_account.ledger_account_id FOR NO KEY UPDATE;
        v_short := greatest(p_amounts[v_n] - v_held, 0::numeric);
        -- An account the covered posting doesn't take to exactly zero fails the check at commit.
        CONTINUE WHEN v_short = 0::numeric;
        v_requests := v_requests || (
            (SELECT c.ledger_account_id FROM trust_ledger_accounts AS c
             WHERE c.bank_account_id = v_account.bank_account_id AND c.kind = 'bank_cash'),
            v_account.ledger_account_id, v_short
        )::transfer_request;
        v_total := v_total + v_short;
    END LOOP;
    IF cardinality(v_requests) = 0 THEN
        RETURN 0::numeric;  -- nothing is short: the posting goes in as it is
    END IF;
    INSERT INTO trust_company_advances (
        pmc_id, request_key, payment_key, payment_transfer_id, ledger_account_id, amount,
        transfer_id, recorded_by
    )
    SELECT p_pmc_id, p_request_key, v_kept, v_first, p.to_account_id, p.amount, p.id, v_staff
    FROM trust_post_transfers(
        p_pmc_id,
        'advance/' || p_covered,
        v_requests,
        p_event_at,
        jsonb_build_object(
            'key', 'advance/' || p_covered,
            'kind', 'company advance',
            'payment_key', v_key,
            'request_key', p_request_key,
            'memo', 'Covered by the company for money a payment gave back (owed back to the company)'
        )
    ) AS p;
    RETURN v_total;
END;
$$;
REVOKE ALL ON FUNCTION trust_cover_take_back(uuid, text, text, text [], numeric [], text, timestamptz)
FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trust_cover_take_back(uuid, text, text, text [], numeric [], text, timestamptz)
TO trust_app;

-- At commit: an advance's posting (its payment's bounce, or the refund it is kept under) took the
-- account to exactly zero at its lowest.
CREATE OR REPLACE FUNCTION trust_check_company_advance() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_low numeric;
BEGIN
    SELECT min(e.account_current_balance) INTO v_low
    FROM pgledger_transfers AS t
    JOIN pgledger_entries AS e ON e.transfer_id = t.id
    WHERE t.metadata ->> 'key' = CASE WHEN NEW.payment_key LIKE 'refund/%' THEN NEW.payment_key
                                      ELSE 'bounce/' || NEW.payment_key END
      AND e.account_id = NEW.ledger_account_id;
    IF v_low IS NULL THEN
        RAISE EXCEPTION 'trust: the company covers a returned payment only as it bounces: % '
            'did not bounce', NEW.payment_transfer_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF v_low <> 0 THEN
        RAISE EXCEPTION 'trust: the company''s cover of % into % is not what its bounce needed '
            '(the account held % at its lowest)', NEW.amount, NEW.ledger_account_id, v_low
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$;

-- --- the tenant's email: a refund on its way ---------------------------------------------------

ALTER TABLE trust_emails ADD COLUMN refund_id uuid;
ALTER TABLE trust_emails ADD CONSTRAINT trust_emails_refund
FOREIGN KEY (pmc_id, refund_id) REFERENCES trust_refunds (pmc_id, id) NOT VALID;
-- The kinds allowed so far are read from the check itself, as migration 0151 does.
DO $$
DECLARE
    v_kinds text;
BEGIN
    SELECT string_agg(quote_literal(k.kind), ', ' ORDER BY k.n) INTO v_kinds
    FROM (
        SELECT m[1] AS kind, n
        FROM pg_constraint AS c,
             regexp_matches(pg_get_constraintdef(c.oid), '''([a-z_]+)''::text', 'g')
                 WITH ORDINALITY AS r (m, n)
        WHERE c.conrelid = 'trust_emails'::regclass AND c.conname = 'trust_emails_kind_check'
        UNION ALL
        SELECT 'payment_refund', 1000
    ) AS k;
    ALTER TABLE trust_emails DROP CONSTRAINT trust_emails_kind_check;
    EXECUTE format(
        'ALTER TABLE trust_emails ADD CONSTRAINT trust_emails_kind_check'
        ' CHECK (kind IN (%s)) NOT VALID', v_kinds
    );
END;
$$;
-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_emails DROP CONSTRAINT trust_emails_recipient_check;
-- Whom each kind goes to, and what an automatic one is about; nothing else is named.
ALTER TABLE trust_emails ADD CONSTRAINT trust_emails_recipient_check CHECK (
    CASE kind
        WHEN 'invite' THEN num_nonnulls(tenant_id, owner_id, staff_id) = 1 AND vendor_id IS NULL
        WHEN 'password_reset' THEN num_nonnulls(tenant_id, owner_id) = 1
            AND vendor_id IS NULL AND staff_id IS NULL
        WHEN 'message' THEN num_nonnulls(tenant_id, owner_id, vendor_id) = 1 AND staff_id IS NULL
        WHEN 'rent_reminder' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND period IS NOT NULL AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'late_notice' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND charge_id IS NOT NULL AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'owner_statement' THEN owner_id IS NOT NULL AND period IS NOT NULL
            AND num_nonnulls(tenant_id, vendor_id, staff_id) = 0
        WHEN 'work_order' THEN vendor_id IS NOT NULL AND work_order_step_id IS NOT NULL
            AND num_nonnulls(tenant_id, owner_id, staff_id) = 0
        WHEN 'adverse_action' THEN applicant_id IS NOT NULL AND application_id IS NOT NULL
            AND num_nonnulls(tenant_id, owner_id, vendor_id, staff_id) = 0
        WHEN 'emergency_request' THEN staff_id IS NOT NULL AND request_id IS NOT NULL
            AND num_nonnulls(tenant_id, owner_id, vendor_id) = 0
        WHEN 'signing_request' THEN offer_id IS NOT NULL AND signer_position IS NOT NULL
            AND num_nonnulls(tenant_id, owner_id, vendor_id, staff_id) = 0
        WHEN 'payment_receipt' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND transfer_id IS NOT NULL AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'deposit_statement' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'autopay_payment' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND autopay_id IS NOT NULL AND period IS NOT NULL
            AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'autopay_not_sent' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND autopay_id IS NOT NULL AND period IS NOT NULL
            AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'autopay_stopped' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND autopay_id IS NOT NULL AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'payment_refund' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND refund_id IS NOT NULL AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        ELSE tenant_id IS NULL AND vendor_id IS NULL AND staff_id IS NULL
    END
    AND (kind = 'message') = (sent_by IS NOT NULL)
    AND (kind IN ('invite', 'password_reset', 'signing_request')) = needs_link
    AND (kind IN (
        'rent_reminder', 'late_notice', 'payment_receipt', 'deposit_statement', 'autopay_payment',
        'autopay_stopped', 'autopay_not_sent', 'payment_refund'
    )) = (lease_id IS NOT NULL)
    AND (kind = 'late_notice') = (charge_id IS NOT NULL)
    AND (kind IN ('rent_reminder', 'owner_statement', 'autopay_payment', 'autopay_not_sent'))
        = (period IS NOT NULL)
    AND (kind = 'owner_statement') <= (period = date_trunc('month', period)::date)
    AND (kind = 'work_order') = (work_order_step_id IS NOT NULL)
    AND (kind = 'adverse_action') = (application_id IS NOT NULL AND applicant_id IS NOT NULL)
    AND (kind = 'emergency_request') = (request_id IS NOT NULL)
    AND (kind = 'signing_request') = (offer_id IS NOT NULL OR signer_position IS NOT NULL)
    AND (kind = 'payment_receipt') = (transfer_id IS NOT NULL)
    AND (kind IN ('autopay_payment', 'autopay_stopped', 'autopay_not_sent'))
        = (autopay_id IS NOT NULL)
    AND (kind = 'payment_refund') = (refund_id IS NOT NULL)
) NOT VALID;
-- Once per tenant and refund.
-- squawk-ignore require-concurrent-index-creation
CREATE UNIQUE INDEX trust_emails_one_payment_refund ON trust_emails (tenant_id, refund_id)
WHERE kind = 'payment_refund';

-- --- the tenant ledger: a refund's line --------------------------------------------------------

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

-- migrate:down
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- A refund is money that left trust: undoing the tables would leave its postings unexplained.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM trust_refunds) THEN
        RAISE EXCEPTION 'trust: payments were refunded; this migration is not rolled back';
    END IF;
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
        SELECT (tr.event_at AT TIME ZONE 'UTC')::date, 3, tr.event_at, tr.id, 'bounced payment',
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

-- squawk-ignore require-concurrent-index-deletion
DROP INDEX trust_emails_one_payment_refund;
-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_emails DROP CONSTRAINT trust_emails_recipient_check;
-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_emails DROP CONSTRAINT trust_emails_refund;
-- squawk-ignore ban-drop-column
ALTER TABLE trust_emails DROP COLUMN refund_id;
DO $$
DECLARE
    v_kinds text;
BEGIN
    SELECT string_agg(quote_literal(m[1]), ', ' ORDER BY n) INTO v_kinds
    FROM pg_constraint AS c,
         regexp_matches(pg_get_constraintdef(c.oid), '''([a-z_]+)''::text', 'g')
             WITH ORDINALITY AS r (m, n)
    WHERE c.conrelid = 'trust_emails'::regclass AND c.conname = 'trust_emails_kind_check'
      AND m[1] <> 'payment_refund';
    ALTER TABLE trust_emails DROP CONSTRAINT trust_emails_kind_check;
    EXECUTE format(
        'ALTER TABLE trust_emails ADD CONSTRAINT trust_emails_kind_check'
        ' CHECK (kind IN (%s)) NOT VALID', v_kinds
    );
END;
$$;
ALTER TABLE trust_emails ADD CONSTRAINT trust_emails_recipient_check CHECK (
    CASE kind
        WHEN 'invite' THEN num_nonnulls(tenant_id, owner_id, staff_id) = 1 AND vendor_id IS NULL
        WHEN 'password_reset' THEN num_nonnulls(tenant_id, owner_id) = 1
            AND vendor_id IS NULL AND staff_id IS NULL
        WHEN 'message' THEN num_nonnulls(tenant_id, owner_id, vendor_id) = 1 AND staff_id IS NULL
        WHEN 'rent_reminder' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND period IS NOT NULL AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'late_notice' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND charge_id IS NOT NULL AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'owner_statement' THEN owner_id IS NOT NULL AND period IS NOT NULL
            AND num_nonnulls(tenant_id, vendor_id, staff_id) = 0
        WHEN 'work_order' THEN vendor_id IS NOT NULL AND work_order_step_id IS NOT NULL
            AND num_nonnulls(tenant_id, owner_id, staff_id) = 0
        WHEN 'adverse_action' THEN applicant_id IS NOT NULL AND application_id IS NOT NULL
            AND num_nonnulls(tenant_id, owner_id, vendor_id, staff_id) = 0
        WHEN 'emergency_request' THEN staff_id IS NOT NULL AND request_id IS NOT NULL
            AND num_nonnulls(tenant_id, owner_id, vendor_id) = 0
        WHEN 'signing_request' THEN offer_id IS NOT NULL AND signer_position IS NOT NULL
            AND num_nonnulls(tenant_id, owner_id, vendor_id, staff_id) = 0
        WHEN 'payment_receipt' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND transfer_id IS NOT NULL AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'deposit_statement' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'autopay_payment' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND autopay_id IS NOT NULL AND period IS NOT NULL
            AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'autopay_not_sent' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND autopay_id IS NOT NULL AND period IS NOT NULL
            AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        WHEN 'autopay_stopped' THEN tenant_id IS NOT NULL AND lease_id IS NOT NULL
            AND autopay_id IS NOT NULL AND num_nonnulls(owner_id, vendor_id, staff_id) = 0
        ELSE tenant_id IS NULL AND vendor_id IS NULL AND staff_id IS NULL
    END
    AND (kind = 'message') = (sent_by IS NOT NULL)
    AND (kind IN ('invite', 'password_reset', 'signing_request')) = needs_link
    AND (kind IN (
        'rent_reminder', 'late_notice', 'payment_receipt', 'deposit_statement', 'autopay_payment',
        'autopay_stopped', 'autopay_not_sent'
    )) = (lease_id IS NOT NULL)
    AND (kind = 'late_notice') = (charge_id IS NOT NULL)
    AND (kind IN ('rent_reminder', 'owner_statement', 'autopay_payment', 'autopay_not_sent'))
        = (period IS NOT NULL)
    AND (kind = 'owner_statement') <= (period = date_trunc('month', period)::date)
    AND (kind = 'work_order') = (work_order_step_id IS NOT NULL)
    AND (kind = 'adverse_action') = (application_id IS NOT NULL AND applicant_id IS NOT NULL)
    AND (kind = 'emergency_request') = (request_id IS NOT NULL)
    AND (kind = 'signing_request') = (offer_id IS NOT NULL OR signer_position IS NOT NULL)
    AND (kind = 'payment_receipt') = (transfer_id IS NOT NULL)
    AND (kind IN ('autopay_payment', 'autopay_stopped', 'autopay_not_sent'))
        = (autopay_id IS NOT NULL)
) NOT VALID;

CREATE OR REPLACE FUNCTION trust_check_company_advance() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_low numeric;
BEGIN
    SELECT min(e.account_current_balance) INTO v_low
    FROM pgledger_transfers AS t
    JOIN pgledger_entries AS e ON e.transfer_id = t.id
    WHERE t.metadata ->> 'key' = 'bounce/' || NEW.payment_key
      AND e.account_id = NEW.ledger_account_id;
    IF v_low IS NULL THEN
        RAISE EXCEPTION 'trust: the company covers a returned payment only as it bounces: % '
            'did not bounce', NEW.payment_transfer_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF v_low <> 0 THEN
        RAISE EXCEPTION 'trust: the company''s cover of % into % is not what its bounce needed '
            '(the account held % at its lowest)', NEW.amount, NEW.ledger_account_id, v_low
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$;
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_cover_take_back(uuid, text, text, text [], numeric [], text, timestamptz);
-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_owner_online_payment_events DROP CONSTRAINT trust_owner_online_payment_events_part;
-- squawk-ignore ban-drop-column
ALTER TABLE trust_owner_online_payment_events DROP COLUMN returned_amount;
-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_online_payment_events DROP CONSTRAINT trust_online_payment_events_part;
-- squawk-ignore ban-drop-column
ALTER TABLE trust_online_payment_events DROP COLUMN returned_amount;
-- squawk-ignore ban-drop-table
DROP TABLE trust_refund_outcomes;
-- squawk-ignore ban-drop-table
DROP TABLE trust_refunds;
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_check_refund();
