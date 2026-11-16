-- migrate:up
-- Payouts that come back, and checks voided (docs/edge-cases.md P-115, P-116, P-121; the
-- founder, 2026-11-15). The PMS records what the bank did; it moves no money itself.
--
--   trust_payout_returns   an owner's draw or a bill's payment whose money came back into trust:
--                          sent by ACH and returned by the bank (an account closed, no such
--                          account), or paid by a check voided and not reissued. Once per
--                          payout, dated the day it came back, with why and naming who. Its
--                          money goes from the trust bank account's cash back where it left
--                          from: a draw to the owner's property account, a bill's payment to the
--                          vendor's account the bill was set aside in, so the bill is owed again
--                          by that part (trust_bill_paid leaves a returned payment out).
--   trust_check_voids      a printed check voided, naming who and why: each payout the check
--                          paid (one check pays a payee's payouts of a run), with the number
--                          voided and, reissued, the next number from the trust bank account's
--                          sequence (trust_next_check_number). Reissued, the same payout stands
--                          and no money moves; not reissued, its money comes back as above.
--   trust_return_payout    records an ACH payout the bank returned, once per payout and request
--                          key.
--   trust_void_check       voids a payout's check, all the payouts on it, reissued or not, once
--                          per request key.
--   trust_payout_check_number  the number a payout's check carries today: its last reissue's,
--                          else the one it was paid with (none once voided and not reissued).
--   trust_bill_paid        what is paid of a bill: its payments, less those that came back.
--
-- Money coming back into an owner's or vendor's account through the cash is a payout undone, so
-- it takes the disburse role and the account's signers, as the payout did. All append-only and
-- audited; the AI role reads both tables and calls none of the write paths.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE trust_payout_returns (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    request_key text NOT NULL CHECK (request_key ~ '\S' AND length(request_key) <= 150),
    -- The payout: an owner's draw or a bill's payment.
    transfer_id text NOT NULL UNIQUE REFERENCES pgledger_transfers (id),
    cause text NOT NULL CHECK (cause IN ('bank return', 'check void')),
    returned_on date NOT NULL,
    reason text NOT NULL CHECK (reason ~ '\S' AND char_length(reason) <= 500),
    -- The money back: from the cash to where the payout took it from.
    return_transfer_id text NOT NULL UNIQUE REFERENCES pgledger_transfers (id),
    recorded_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (pmc_id, request_key, transfer_id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_payout_returns_recorded_by ON trust_payout_returns (pmc_id, recorded_by);

CREATE TABLE trust_check_voids (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    request_key text NOT NULL CHECK (request_key ~ '\S' AND length(request_key) <= 150),
    -- A payout the check paid, and the trust bank account it was drawn on.
    transfer_id text NOT NULL REFERENCES pgledger_transfers (id),
    bank_account_id uuid NOT NULL,
    -- The number voided (none when the check was recorded without one), and the next number it
    -- was reissued as (none: not reissued, the money came back).
    check_number text CHECK (check_number ~ '^[0-9]{1,15}$'),
    reissued_as text CHECK (reissued_as ~ '^[0-9]{1,15}$'),
    voided_on date NOT NULL,
    reason text NOT NULL CHECK (reason ~ '\S' AND char_length(reason) <= 500),
    recorded_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (transfer_id, check_number),
    UNIQUE (pmc_id, request_key, transfer_id),
    FOREIGN KEY (pmc_id, bank_account_id) REFERENCES trust_bank_accounts (pmc_id, id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_check_voids_bank ON trust_check_voids (pmc_id, bank_account_id);
CREATE INDEX trust_check_voids_recorded_by ON trust_check_voids (pmc_id, recorded_by);

REVOKE ALL ON trust_payout_returns FROM PUBLIC;
REVOKE ALL ON trust_check_voids FROM PUBLIC;
GRANT SELECT ON trust_payout_returns TO trust_app, trust_ai_agent;
GRANT SELECT ON trust_check_voids TO trust_app, trust_ai_agent;

CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_payout_returns
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_payout_returns
FOR EACH ROW EXECUTE FUNCTION trust_audit();
CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_check_voids
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_check_voids
FOR EACH ROW EXECUTE FUNCTION trust_audit();

-- Undoing a payout, or voiding its check, is the payout's work: the disburse role, and the trust
-- bank account's broker or signers once it has a broker.
CREATE TRIGGER trust_disburse BEFORE INSERT ON trust_payout_returns
FOR EACH ROW EXECUTE FUNCTION trust_check_staff_role('disburse', 'put a payout back in trust');
CREATE TRIGGER trust_disburse BEFORE INSERT ON trust_check_voids
FOR EACH ROW EXECUTE FUNCTION trust_check_staff_role('disburse', 'void a check');

CREATE FUNCTION trust_check_payout_return_signer() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    PERFORM trust_require_signer(a.bank_account_id, NEW.returned_on)
    FROM pgledger_transfers AS t
    JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.from_account_id
    WHERE t.id = NEW.return_transfer_id;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_payout_return_signer() FROM PUBLIC;
CREATE TRIGGER trust_signer BEFORE INSERT ON trust_payout_returns
FOR EACH ROW EXECUTE FUNCTION trust_check_payout_return_signer();

CREATE FUNCTION trust_check_check_void_signer() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    PERFORM trust_require_signer(NEW.bank_account_id, NEW.voided_on);
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_check_void_signer() FROM PUBLIC;
CREATE TRIGGER trust_signer BEFORE INSERT ON trust_check_voids
FOR EACH ROW EXECUTE FUNCTION trust_check_check_void_signer();

-- What is paid of a bill: its payments, less those whose money came back.
CREATE FUNCTION trust_bill_paid(p_bill_id uuid) RETURNS numeric
LANGUAGE sql
STABLE
SET search_path = public, pg_temp
AS $$
    SELECT coalesce(sum(t.amount), 0)
    FROM trust_bill_payments AS p
    JOIN pgledger_transfers AS t ON t.id = p.transfer_id
    WHERE p.bill_id = p_bill_id AND p.step = 'paid'
      AND NOT EXISTS (SELECT 1 FROM trust_payout_returns AS r WHERE r.transfer_id = p.transfer_id)
$$;
REVOKE ALL ON FUNCTION trust_bill_paid(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trust_bill_paid(uuid) TO trust_app;

-- The number a payout's check carries today: its last void's reissue (none when that void was not
-- reissued), else the number it was paid with.
CREATE FUNCTION trust_payout_check_number(p_transfer_id text) RETURNS text
LANGUAGE sql
STABLE
SET search_path = public, pg_temp
AS $$
    SELECT CASE WHEN v.id IS NULL THEN m.check_number ELSE v.reissued_as END
    FROM trust_payout_methods AS m
    LEFT JOIN LATERAL (
        SELECT x.id, x.reissued_as FROM trust_check_voids AS x
        WHERE x.transfer_id = m.transfer_id
        ORDER BY x.created_at DESC, x.id DESC
        LIMIT 1
    ) AS v ON true
    WHERE m.transfer_id = p_transfer_id
$$;
REVOKE ALL ON FUNCTION trust_payout_check_number(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trust_payout_check_number(text) TO trust_app;

-- The next check's number of a trust bank account: one past the highest it paid with or reissued
-- as, and no lower than the first number its settings give (1 without one).
CREATE FUNCTION trust_next_check_number(p_pmc_id uuid, p_bank_account_id uuid) RETURNS bigint
LANGUAGE sql
STABLE
SET search_path = public, pg_temp
AS $$
    SELECT greatest(
        coalesce((SELECT s.first_check_number FROM trust_bank_payout_settings AS s
                  WHERE s.pmc_id = p_pmc_id AND s.bank_account_id = p_bank_account_id
                  ORDER BY s.created_at DESC, s.id DESC LIMIT 1), 1),
        coalesce((SELECT max(m.check_number::bigint) + 1 FROM trust_payout_methods AS m
                  JOIN pgledger_transfers AS t ON t.id = m.transfer_id
                  JOIN trust_ledger_accounts AS a ON a.ledger_account_id = t.to_account_id
                  WHERE m.pmc_id = p_pmc_id AND a.kind = 'bank_cash'
                    AND a.bank_account_id = p_bank_account_id
                    AND m.check_number IS NOT NULL), 1),
        coalesce((SELECT max(v.reissued_as::bigint) + 1 FROM trust_check_voids AS v
                  WHERE v.pmc_id = p_pmc_id AND v.bank_account_id = p_bank_account_id
                    AND v.reissued_as IS NOT NULL), 1)
    )
$$;
REVOKE ALL ON FUNCTION trust_next_check_number(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trust_next_check_number(uuid, uuid) TO trust_app;

-- A payout of the PMC: an owner's draw or a bill's payment, paid out through a trust bank
-- account's cash. Where its money goes back to (the owner's property account, or the vendor's
-- account the bill was set aside in), its trust bank account, amount, day, how it was sent, and
-- its bill if it paid one. None for any other transfer.
CREATE FUNCTION trust_payout_of(p_pmc_id uuid, p_transfer_id text)
RETURNS TABLE (
    back_to text, bank_account_id uuid, amount numeric, paid_on date, method text, bill_id uuid
)
LANGUAGE sql
STABLE
SET search_path = public, pg_temp
AS $$
    SELECT t.from_account_id, c.bank_account_id, t.amount, (t.event_at AT TIME ZONE 'UTC')::date,
           m.method, p.bill_id
    FROM pgledger_transfers AS t
    JOIN trust_ledger_accounts AS c
        ON c.ledger_account_id = t.to_account_id AND c.kind = 'bank_cash'
       AND c.pmc_id = p_pmc_id
    LEFT JOIN trust_owner_draws AS d ON d.transfer_id = t.id
    LEFT JOIN trust_bill_payments AS p ON p.transfer_id = t.id AND p.step = 'paid'
    LEFT JOIN trust_payout_methods AS m ON m.transfer_id = t.id
    WHERE t.id = p_transfer_id AND (d.transfer_id IS NOT NULL OR p.transfer_id IS NOT NULL)
$$;
REVOKE ALL ON FUNCTION trust_payout_of(uuid, text) FROM PUBLIC;

-- Puts a payout's money back where it left from, through the cash, dated the day it came back,
-- and records why. The caller has checked the payout and may put it back.
CREATE FUNCTION trust_put_payout_back(
    p_pmc_id uuid,
    p_transfer_id text,
    p_cause text,
    p_on date,
    p_reason text,
    p_request_key text,
    p_staff uuid
) RETURNS text
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_payout record;
    v_cash text;
    v_back text;
BEGIN
    -- Payments of the bill, and draws and fees of the owner's account, wait for this.
    PERFORM pg_advisory_xact_lock(hashtextextended('payout back ' || p_transfer_id, 0));
    SELECT o.* INTO STRICT v_payout FROM trust_payout_of(p_pmc_id, p_transfer_id) AS o;
    IF v_payout.bill_id IS NULL THEN
        PERFORM trust_lock_owner_account(p_pmc_id, v_payout.back_to);
    ELSE
        PERFORM trust_lock_bill(p_pmc_id, v_payout.bill_id);
    END IF;
    SELECT t.to_account_id INTO v_cash FROM pgledger_transfers AS t WHERE t.id = p_transfer_id;
    SELECT p.id INTO v_back
    FROM trust_post_transfers(
        p_pmc_id,
        'payout back/' || p_transfer_id,
        ARRAY[(v_cash, v_payout.back_to, v_payout.amount)::transfer_request],
        p_on::timestamp AT TIME ZONE 'UTC',
        jsonb_build_object(
            'key', 'payout back/' || p_transfer_id,
            'kind', 'payout returned',
            'payout', p_transfer_id,
            'memo', CASE p_cause
                WHEN 'bank return' THEN 'Returned by the bank: ' || p_reason
                ELSE 'Check voided: ' || p_reason END
        )
    ) AS p;
    INSERT INTO trust_payout_returns (
        pmc_id, request_key, transfer_id, cause, returned_on, reason, return_transfer_id,
        recorded_by
    ) VALUES (
        p_pmc_id, p_request_key, p_transfer_id, p_cause, p_on, p_reason, v_back, p_staff
    );
    RETURN v_back;
END;
$$;
REVOKE ALL ON FUNCTION trust_put_payout_back(uuid, text, text, date, text, text, uuid) FROM PUBLIC;

-- An owner's draw or a bill's payment sent by ACH that the bank returned (an account closed, no
-- such account): its money comes back from the cash to where it left from, dated the day the
-- bank returned it, once per payout. The same request key again returns the money's transfer.
CREATE FUNCTION trust_return_payout(
    p_pmc_id uuid,
    p_transfer_id text,
    p_returned_on date,
    p_reason text,
    p_request_key text
) RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_staff uuid := nullif(current_setting('trust.staff_id', true), '')::uuid;
    v_payout record;
    v_done trust_payout_returns;
BEGIN
    IF v_staff IS NULL THEN
        RAISE EXCEPTION 'trust: name the staff member who records a payout the bank returned'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF coalesce(p_request_key, '') = '' OR length(p_request_key) > 150 THEN
        RAISE EXCEPTION 'trust: a returned payout needs a request key, so a retry can''t put '
            'it back twice'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT o.* INTO v_payout FROM trust_payout_of(p_pmc_id, p_transfer_id) AS o;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trust: % is not an owner draw or a bill paid of PMC %', p_transfer_id,
            p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('payout back ' || p_transfer_id, 0));

    SELECT r.* INTO v_done FROM trust_payout_returns AS r
    WHERE r.pmc_id = p_pmc_id AND r.request_key = p_request_key;
    IF FOUND THEN
        IF v_done.transfer_id <> p_transfer_id THEN
            RAISE EXCEPTION 'trust: request key % already put another payout back', p_request_key
                USING ERRCODE = 'unique_violation',
                      HINT = 'Use a new key for a new return; resend a key only to retry.';
        END IF;
        RETURN v_done.return_transfer_id;  -- a retry: the money already came back
    END IF;
    IF EXISTS (SELECT 1 FROM trust_payout_returns AS r WHERE r.transfer_id = p_transfer_id) THEN
        RAISE EXCEPTION 'trust: the payout % came back already', p_transfer_id
            USING ERRCODE = 'unique_violation';
    END IF;
    IF v_payout.method IS DISTINCT FROM 'EFT' THEN
        RAISE EXCEPTION 'trust: the payout % was not sent by ACH: void its check instead',
            p_transfer_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF p_returned_on IS NULL OR p_returned_on < v_payout.paid_on
       OR p_returned_on > trust_pmc_day(p_pmc_id) THEN
        RAISE EXCEPTION 'trust: the payout % was paid on %; the bank returned it on a day since, '
            'by today, not %', p_transfer_id, v_payout.paid_on, p_returned_on
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    RETURN trust_put_payout_back(
        p_pmc_id, p_transfer_id, 'bank return', p_returned_on, p_reason, p_request_key, v_staff
    );
END;
$$;
REVOKE ALL ON FUNCTION trust_return_payout(uuid, text, date, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trust_return_payout(uuid, text, date, text, text) TO trust_app;

-- Voids the check a payout was paid by, and with it every payout on that check (one check pays a
-- payee's payouts of a run). Reissued, each takes the trust bank account's next check number and
-- stands, and no money moves; not reissued, each payout's money comes back from the cash to where
-- it left from. Returns the new number (none when not reissued). The same request key again
-- returns what it did.
CREATE FUNCTION trust_void_check(
    p_pmc_id uuid,
    p_transfer_id text,
    p_reissue boolean,
    p_voided_on date,
    p_reason text,
    p_request_key text
) RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_staff uuid := nullif(current_setting('trust.staff_id', true), '')::uuid;
    v_payout record;
    v_done trust_check_voids;
    v_number text;
    v_new text;
    v_payouts text[];
BEGIN
    IF v_staff IS NULL THEN
        RAISE EXCEPTION 'trust: name the staff member who voids a check'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF coalesce(p_request_key, '') = '' OR length(p_request_key) > 150 OR p_reissue IS NULL THEN
        RAISE EXCEPTION 'trust: a void needs a request key, so a retry can''t void twice, and '
            'whether the check is reissued'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT o.* INTO v_payout FROM trust_payout_of(p_pmc_id, p_transfer_id) AS o;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trust: % is not an owner draw or a bill paid of PMC %', p_transfer_id,
            p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    -- Voids and checks printed from one trust bank account wait for each other, so a number is
    -- issued once (src/pms/api/payouts.py takes the same lock).
    PERFORM pg_advisory_xact_lock(hashtextextended('checks:' || v_payout.bank_account_id, 0));

    SELECT v.* INTO v_done FROM trust_check_voids AS v
    WHERE v.pmc_id = p_pmc_id AND v.request_key = p_request_key
    ORDER BY v.created_at, v.id
    LIMIT 1;
    IF FOUND THEN
        IF NOT EXISTS (SELECT 1 FROM trust_check_voids AS v
                       WHERE v.pmc_id = p_pmc_id AND v.request_key = p_request_key
                         AND v.transfer_id = p_transfer_id) THEN
            RAISE EXCEPTION 'trust: request key % already voided another check', p_request_key
                USING ERRCODE = 'unique_violation',
                      HINT = 'Use a new key for a new void; resend a key only to retry.';
        END IF;
        RETURN v_done.reissued_as;  -- a retry: voided already
    END IF;
    IF v_payout.method IS DISTINCT FROM 'check' THEN
        RAISE EXCEPTION 'trust: the payout % was not paid by check: the bank returns an ACH '
            'payout', p_transfer_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM trust_payout_returns AS r WHERE r.transfer_id = p_transfer_id) THEN
        RAISE EXCEPTION 'trust: the payout % came back already: its check is void',
            p_transfer_id
            USING ERRCODE = 'unique_violation';
    END IF;
    IF p_voided_on IS NULL OR p_voided_on < v_payout.paid_on
       OR p_voided_on > trust_pmc_day(p_pmc_id) THEN
        RAISE EXCEPTION 'trust: the payout % was paid on %; its check is voided on a day since, '
            'by today, not %', p_transfer_id, v_payout.paid_on, p_voided_on
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    v_number := trust_payout_check_number(p_transfer_id);
    IF v_number IS NULL THEN
        v_payouts := ARRAY[p_transfer_id];
    ELSE
        -- Every payout on the same check: drawn on the same account, carrying its number today,
        -- and not come back.
        SELECT array_agg(m.transfer_id ORDER BY m.transfer_id) INTO v_payouts
        FROM trust_payout_methods AS m
        JOIN pgledger_transfers AS t ON t.id = m.transfer_id
        JOIN trust_ledger_accounts AS c
            ON c.ledger_account_id = t.to_account_id AND c.kind = 'bank_cash'
        WHERE m.pmc_id = p_pmc_id AND m.method = 'check'
          AND c.bank_account_id = v_payout.bank_account_id
          AND trust_payout_check_number(m.transfer_id) = v_number
          AND NOT EXISTS (SELECT 1 FROM trust_payout_returns AS r
                          WHERE r.transfer_id = m.transfer_id);
    END IF;
    IF p_reissue THEN
        v_new := trust_next_check_number(p_pmc_id, v_payout.bank_account_id)::text;
    END IF;
    INSERT INTO trust_check_voids (
        pmc_id, request_key, transfer_id, bank_account_id, check_number, reissued_as, voided_on,
        reason, recorded_by
    )
    SELECT p_pmc_id, p_request_key, x, v_payout.bank_account_id, v_number, v_new, p_voided_on,
           p_reason, v_staff
    FROM unnest(v_payouts) AS x;
    IF NOT p_reissue THEN
        PERFORM trust_put_payout_back(
            p_pmc_id, x, 'check void', p_voided_on, p_reason, p_request_key, v_staff
        )
        FROM unnest(v_payouts) AS x;
    END IF;
    RETURN v_new;
END;
$$;
REVOKE ALL ON FUNCTION trust_void_check(uuid, text, boolean, date, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trust_void_check(uuid, text, boolean, date, text, text) TO trust_app;

-- A bill is owed again by a payment that came back: paying it counts what is paid without it.
CREATE OR REPLACE FUNCTION trust_pay_bill(
    p_pmc_id uuid, p_bill_id uuid, p_event_at timestamptz
) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = public, pg_temp
AS $$
DECLARE
    v_bill trust_bills := trust_lock_bill(p_pmc_id, p_bill_id);
    v_paid numeric;
    v_transfer_id text;
BEGIN
    v_paid := trust_bill_paid(p_bill_id);
    IF v_paid >= v_bill.amount THEN
        SELECT p.transfer_id INTO v_transfer_id
        FROM trust_bill_payments AS p
        WHERE p.bill_id = p_bill_id AND p.step = 'paid'
        ORDER BY p.part DESC LIMIT 1;
        RETURN v_transfer_id;  -- a retry: the bill is paid already
    END IF;
    RETURN trust_pay_bill_amount(v_bill, v_bill.amount - v_paid, NULL, p_event_at);
END;
$$;

CREATE OR REPLACE FUNCTION trust_pay_bill_amount(
    p_bill trust_bills, p_amount numeric, p_request_key text, p_event_at timestamptz
) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = public, pg_temp
AS $$
DECLARE
    v_bank uuid;
    v_set_aside pgledger_transfers;
    v_paid numeric;
    v_left numeric;
    v_part integer;
    v_cash text;
    v_transfer_id text;
BEGIN
    IF p_amount IS NULL OR p_amount <= 0 OR p_amount <> round(p_amount, 2) THEN
        RAISE EXCEPTION 'trust: a bill payment is a positive amount in cents, not %', p_amount
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT o.bank_account_id INTO v_bank
    FROM trust_ledger_accounts AS o WHERE o.ledger_account_id = p_bill.ledger_account_id;
    IF NOT EXISTS (
        SELECT 1 FROM trust_ledger_accounts AS t
        WHERE t.bank_account_id = v_bank AND t.kind = 'vendor_payable'
          AND t.vendor_id = p_bill.vendor_id
    ) THEN
        PERFORM trust_open_vendor_account(p_bill.pmc_id, v_bank, p_bill.vendor_id);
    END IF;
    -- A first payment posts twice (the owner's account to the vendor's, then the vendor's to the
    -- cash). pgledger locks the accounts of one posting in id order; locking every account this
    -- payment may move here, in that same order, keeps a payment from deadlocking with a rent
    -- payment or a draw that locks some of them in one posting of its own.
    PERFORM 1
    FROM pgledger_accounts AS a
    WHERE a.id IN (
        SELECT l.ledger_account_id
        FROM trust_ledger_accounts AS l
        WHERE l.bank_account_id = v_bank
          AND (l.ledger_account_id = p_bill.ledger_account_id
               OR l.kind IN ('bank_cash', 'pmc_income')
               OR (l.kind = 'vendor_payable' AND l.vendor_id = p_bill.vendor_id))
    )
    ORDER BY a.id
    FOR UPDATE;
    PERFORM trust_set_aside_bill(p_bill.pmc_id, p_bill.id, p_event_at);

    SELECT t.* INTO v_set_aside
    FROM trust_bill_payments AS p
    JOIN pgledger_transfers AS t ON t.id = p.transfer_id
    WHERE p.bill_id = p_bill.id AND p.step = 'set_aside';
    -- pgledger dates a transfer with no date now.
    IF coalesce(p_event_at, now()) < v_set_aside.event_at THEN
        RAISE EXCEPTION 'trust: money was taken for bill % at %; it can''t be paid before that',
            p_bill.reference, v_set_aside.event_at
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    -- What is paid leaves out a payment that came back (its money is the vendor's account's
    -- again); the parts count every payment.
    v_paid := trust_bill_paid(p_bill.id);
    SELECT coalesce(max(p.part), 0) INTO v_part
    FROM trust_bill_payments AS p
    WHERE p.bill_id = p_bill.id AND p.step = 'paid';
    v_left := p_bill.amount - v_paid;
    IF v_left = 0 THEN
        RAISE EXCEPTION 'trust: bill % is paid in full already', p_bill.reference
            USING ERRCODE = 'check_violation';
    END IF;
    IF p_amount > v_left THEN
        RAISE EXCEPTION 'trust: bill % has % left to pay; % is more than that',
            p_bill.reference, v_left, p_amount
            USING ERRCODE = 'check_violation';
    END IF;

    SELECT c.ledger_account_id INTO v_cash
    FROM trust_ledger_accounts AS c
    WHERE c.bank_account_id = v_bank AND c.kind = 'bank_cash';
    SELECT t.id INTO v_transfer_id
    FROM pgledger_create_transfers(
        ARRAY[(v_set_aside.to_account_id, v_cash, p_amount)::transfer_request],
        p_event_at,
        jsonb_build_object('memo', CASE WHEN p_amount = v_left
            THEN format('Bill %s paid', p_bill.reference)
            ELSE format('Bill %s paid in part', p_bill.reference) END)
    ) AS t;
    INSERT INTO trust_bill_payments (bill_id, step, part, pmc_id, transfer_id, request_key)
    VALUES (p_bill.id, 'paid', v_part + 1, p_bill.pmc_id, v_transfer_id, p_request_key);
    RETURN v_transfer_id;
END;
$$;

-- A bill a payment of came back is not paid: it holds its vendor, owner, property and expense
-- account from archiving as any bill not paid does.
CREATE OR REPLACE FUNCTION trust_check_archival() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_today date := (now() AT TIME ZONE 'UTC')::date;
    v_name text;
BEGIN
    IF trust_is_archived(
        NEW.property_id, NEW.unit_id, NEW.tenant_id, NEW.owner_id, NEW.vendor_id
    ) = NEW.archived THEN
        RAISE EXCEPTION 'trust: it is % already', CASE WHEN NEW.archived THEN 'archived' ELSE 'not archived' END
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT NEW.archived THEN
        RETURN NEW;
    END IF;
    IF NEW.vendor_id IS NOT NULL THEN
        SELECT v.display_name INTO v_name FROM trust_vendors AS v WHERE v.id = NEW.vendor_id;
        IF EXISTS (SELECT 1 FROM trust_bills AS bill
                   WHERE bill.vendor_id = NEW.vendor_id
                     -- Not paid in full (a bill may be paid in parts, migration 0152).
                     AND trust_bill_paid(bill.id) < bill.amount
                     AND NOT EXISTS (SELECT 1 FROM trust_bill_declines AS d
                                     WHERE d.bill_id = bill.id))
        THEN
            RAISE EXCEPTION 'trust: % has a bill not paid; pay or decline it before archiving',
                v_name USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (SELECT 1 FROM trust_ledger_accounts AS a
                   JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id
                   WHERE a.kind = 'vendor_payable' AND a.vendor_id = NEW.vendor_id
                     AND b.balance <> 0)
        THEN
            RAISE EXCEPTION 'trust: % has money set aside for them; pay it before archiving',
                v_name USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (SELECT 1 FROM trust_work_orders AS w
                   WHERE w.pmc_id = NEW.pmc_id
                     AND NOT EXISTS (SELECT 1 FROM trust_work_order_steps AS c
                                     WHERE c.work_order_id = w.id
                                       AND c.step IN ('completed', 'cancelled'))
                     AND (SELECT s.vendor_id FROM trust_work_order_steps AS s
                          WHERE s.work_order_id = w.id AND s.step = 'assigned'
                          ORDER BY s.taken_at DESC, s.created_at DESC, s.id DESC
                          LIMIT 1) = NEW.vendor_id)
        THEN
            RAISE EXCEPTION 'trust: % has a work order open; complete, cancel or reassign it before archiving',
                v_name USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (SELECT 1 FROM trust_recurring_bills AS r
                   WHERE r.vendor_id = NEW.vendor_id
                     AND NOT EXISTS (SELECT 1 FROM trust_recurring_bill_ends AS e
                                     WHERE e.recurring_bill_id = r.id AND e.ends_on < v_today))
           OR EXISTS (SELECT 1 FROM trust_recurring_work_orders AS r
                      WHERE r.vendor_id = NEW.vendor_id
                        AND NOT EXISTS (SELECT 1 FROM trust_recurring_work_order_ends AS e
                                        WHERE e.recurring_work_order_id = r.id
                                          AND e.ends_on < v_today))
        THEN
            RAISE EXCEPTION 'trust: % has a recurring bill or job still running; stop it before archiving',
                v_name USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.tenant_id IS NOT NULL THEN
        SELECT t.display_name INTO v_name FROM trust_tenants AS t WHERE t.id = NEW.tenant_id;
        IF EXISTS (SELECT 1 FROM trust_lease_tenants AS lt JOIN trust_leases AS l ON l.id = lt.lease_id
                   WHERE lt.tenant_id = NEW.tenant_id AND (l.ends_on IS NULL OR l.ends_on >= v_today))
        THEN
            RAISE EXCEPTION 'trust: % is on a lease in effect or to come; end it before archiving',
                v_name USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (SELECT 1 FROM trust_ledger_accounts AS a
                   JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id
                   WHERE a.tenant_id = NEW.tenant_id AND b.balance <> 0)
        THEN
            RAISE EXCEPTION 'trust: % has prepaid rent or a deposit held; return it before archiving',
                v_name USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.unit_id IS NOT NULL THEN
        SELECT u.display_name INTO v_name FROM trust_units AS u WHERE u.id = NEW.unit_id;
        IF EXISTS (SELECT 1 FROM trust_leases AS l
                   WHERE l.unit_id = NEW.unit_id AND (l.ends_on IS NULL OR l.ends_on >= v_today))
        THEN
            RAISE EXCEPTION 'trust: % has a lease in effect or to come; end it before archiving',
                v_name USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.property_id IS NOT NULL THEN
        SELECT p.display_name INTO v_name FROM trust_properties AS p WHERE p.id = NEW.property_id;
        IF EXISTS (SELECT 1 FROM trust_leases AS l JOIN trust_units AS u ON u.id = l.unit_id
                   WHERE u.property_id = NEW.property_id
                     AND (l.ends_on IS NULL OR l.ends_on >= v_today))
        THEN
            RAISE EXCEPTION 'trust: % has a lease in effect or to come; end it before archiving',
                v_name USING ERRCODE = 'check_violation';
        END IF;
    ELSE
        SELECT o.display_name INTO v_name FROM trust_owners AS o WHERE o.id = NEW.owner_id;
    END IF;
    -- A property's owners' accounts, or an owner's accounts: no money held, no bill left open.
    IF EXISTS (SELECT 1 FROM trust_ledger_accounts AS a
               JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id
               WHERE a.kind = 'owner_property' AND b.balance <> 0
                 AND (a.property_id = NEW.property_id OR a.owner_id = NEW.owner_id))
    THEN
        RAISE EXCEPTION 'trust: % holds % money; draw it before archiving', v_name,
            CASE WHEN NEW.owner_id IS NULL THEN 'its owners''' ELSE 'their' END
            USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM trust_bills AS bill
               JOIN trust_ledger_accounts AS a ON a.ledger_account_id = bill.ledger_account_id
               WHERE (a.property_id = NEW.property_id OR a.owner_id = NEW.owner_id)
                 AND trust_bill_paid(bill.id) < bill.amount
                 AND NOT EXISTS (SELECT 1 FROM trust_bill_declines AS d
                                 WHERE d.bill_id = bill.id))
    THEN
        RAISE EXCEPTION 'trust: % has a bill not paid; pay or decline it before archiving', v_name
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION trust_check_chart_archival() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_today date := (now() AT TIME ZONE 'UTC')::date;
    v_expense boolean := TG_TABLE_NAME = 'trust_expense_account_archivals';
    v_id uuid;
    v_name text;
BEGIN
    -- Each table names the account by a column the other lacks, so the row is read as JSON.
    IF v_expense THEN
        v_id := (to_jsonb(NEW) ->> 'expense_account_id')::uuid;
        v_name := trust_expense_account_name(v_id);
    ELSE
        v_id := (to_jsonb(NEW) ->> 'charge_type_id')::uuid;
        v_name := trust_charge_type_name(v_id);
    END IF;
    -- Waits for bills, splits and charges being put in it (trust_check_chart_choice).
    PERFORM pg_advisory_xact_lock(hashtextextended('chart account ' || v_id::text, 0));
    IF NEW.archived = (CASE WHEN v_expense THEN trust_expense_account_archived(v_id)
                            ELSE trust_charge_type_archived(v_id) END)
    THEN
        RAISE EXCEPTION 'trust: % is % already', v_name,
            CASE WHEN NEW.archived THEN 'archived' ELSE 'not archived' END
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT NEW.archived THEN
        RETURN NEW;
    END IF;
    IF v_expense THEN
        IF EXISTS (
            SELECT 1
            FROM trust_bills AS bill
            CROSS JOIN LATERAL (
                SELECT x.id, x.expense_account_id FROM trust_bill_expense_accounts AS x
                WHERE x.bill_id = bill.id ORDER BY x.id DESC LIMIT 1
            ) AS latest
            WHERE bill.pmc_id = NEW.pmc_id
              AND (latest.expense_account_id = v_id OR EXISTS (
                  SELECT 1 FROM trust_bill_splits AS sp
                  WHERE sp.categorized_id = latest.id AND sp.expense_account_id = v_id
              ))
              -- Not paid in full (a bill may be paid in parts, migration 0152), nor declined.
              AND trust_bill_paid(bill.id) < bill.amount
              AND NOT EXISTS (SELECT 1 FROM trust_bill_declines AS d WHERE d.bill_id = bill.id)
        ) THEN
            RAISE EXCEPTION 'trust: % has a bill not paid in it; pay or void the bill, or put it '
                'in another expense account, before archiving', v_name
                USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (
            SELECT 1
            FROM trust_recurring_bills AS r
            CROSS JOIN LATERAL (
                SELECT y.expense_account_id FROM trust_recurring_bill_expense_accounts AS y
                WHERE y.recurring_bill_id = r.id ORDER BY y.id DESC LIMIT 1
            ) AS latest
            WHERE r.pmc_id = NEW.pmc_id AND latest.expense_account_id = v_id
              AND NOT EXISTS (SELECT 1 FROM trust_recurring_bill_ends AS e
                              WHERE e.recurring_bill_id = r.id AND e.ends_on < v_today)
        ) THEN
            RAISE EXCEPTION 'trust: % has a recurring bill still running in it; stop it or put '
                'it in another expense account before archiving', v_name
                USING ERRCODE = 'check_violation';
        END IF;
    ELSIF EXISTS (
        SELECT 1 FROM trust_recurring_charges AS r
        WHERE r.charge_type_id = v_id
          AND NOT EXISTS (SELECT 1 FROM trust_recurring_charge_ends AS e
                          WHERE e.recurring_charge_id = r.id AND e.ends_on <= v_today)
    ) THEN
        RAISE EXCEPTION 'trust: % has a monthly charge still running; stop it before archiving',
            v_name
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

-- The reports leave out a bill's payment whose money came back: the bill is unpaid by it, and the
-- vendor was not paid it.
CREATE OR REPLACE FUNCTION trust_report_unpaid_bills(p_pmc_id uuid, p_as_of date) RETURNS TABLE(line integer, item text, vendor text, reference text, property text, bill_date date, due_on date, days_past_due integer, bucket text, amount numeric, set_aside numeric)
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
#variable_conflict use_column
DECLARE
    v_cutoff timestamptz := (p_as_of + 1)::timestamp AT TIME ZONE 'UTC';
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION 'trust: unpaid bills are as of a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (SELECT pmc.pmc_id FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id) THEN
        RAISE EXCEPTION 'trust: no PMC %', p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    RETURN QUERY
    WITH steps AS (
        SELECT p.bill_id, p.step, t.amount
        FROM trust_bill_payments AS p
        JOIN pgledger_transfers AS t ON t.id = p.transfer_id
        WHERE p.pmc_id = p_pmc_id AND t.event_at < v_cutoff
          -- A payment whose money came back by the day's end paid nothing (migration
          -- 20261116000400).
          AND NOT EXISTS (
              SELECT r.transfer_id FROM trust_payout_returns AS r
              JOIN pgledger_transfers AS rt ON rt.id = r.return_transfer_id
              WHERE r.transfer_id = p.transfer_id AND rt.event_at < v_cutoff
          )
    ),
    -- What was paid of each bill by the day's end: a bill may be paid in parts (migration 0152).
    paid AS (
        SELECT s.bill_id, sum(s.amount) AS amount FROM steps AS s
        WHERE s.step = 'paid' GROUP BY s.bill_id
    ),
    unpaid AS (
        SELECT v.display_name AS vendor_name, b.reference AS ref, pr.display_name AS place,
               b.bill_date AS billed, b.due_on AS due, greatest(p_as_of - b.due_on, 0) AS late,
               b.amount - coalesce(pd.amount, 0) AS owed,
               CASE WHEN EXISTS (
                   SELECT s.bill_id FROM steps AS s
                   WHERE s.bill_id = b.id AND s.step = 'set_aside'
               ) THEN b.amount - coalesce(pd.amount, 0) ELSE 0.00 END AS held
        FROM trust_bills AS b
        JOIN trust_vendors AS v ON v.id = b.vendor_id
        JOIN trust_ledger_accounts AS t ON t.ledger_account_id = b.ledger_account_id
        JOIN trust_properties AS pr ON pr.id = t.property_id
        LEFT JOIN paid AS pd ON pd.bill_id = b.id
        WHERE b.pmc_id = p_pmc_id AND b.bill_date <= p_as_of
          AND coalesce(pd.amount, 0) < b.amount
          -- Not a bill its owner declined by the day: it won't be paid.
          AND NOT EXISTS (
              SELECT d.bill_id FROM trust_bill_declines AS d
              WHERE d.bill_id = b.id AND d.declined_on <= p_as_of
          )
    ),
    lines AS (
        SELECT 0 AS section, NULL::text AS vendor_name, 1 AS step, NULL::date AS due,
               NULL::text AS ref, 'PMC' AS item, pmc.display_name AS place, NULL::date AS billed,
               NULL::integer AS late, NULL::numeric AS owed, NULL::numeric AS held
        FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id
        UNION ALL
        SELECT 0, NULL, 2, NULL, NULL, 'as of',
               to_char(p_as_of, 'YYYY-MM-DD') || ', end of day UTC', NULL, NULL, NULL, NULL
        UNION ALL
        SELECT 1, u.vendor_name, 0, u.due, u.ref, 'bill', u.place, u.billed, u.late, u.owed,
               u.held
        FROM unpaid AS u
        UNION ALL
        SELECT 1, u.vendor_name, 1, NULL, NULL, 'vendor total', NULL, NULL, NULL,
               sum(u.owed), sum(u.held)
        FROM unpaid AS u GROUP BY u.vendor_name
        UNION ALL
        SELECT 2, NULL, 0, NULL, NULL, 'total', NULL, NULL, NULL,
               coalesce(sum(u.owed), 0.00), coalesce(sum(u.held), 0.00)
        FROM unpaid AS u
    )
    SELECT row_number() OVER (
               ORDER BY l.section, l.vendor_name COLLATE "C", l.step, l.due,
                        l.ref COLLATE "C"
           )::integer,
           l.item,
           l.vendor_name,
           l.ref,
           -- The PMC's name and the day sit in the property column of the first two lines.
           l.place,
           l.billed,
           l.due,
           l.late,
           CASE
               WHEN l.late IS NULL THEN NULL
               WHEN l.late = 0 THEN 'current'
               WHEN l.late <= 30 THEN '1-30'
               WHEN l.late <= 60 THEN '31-60'
               WHEN l.late <= 90 THEN '61-90'
               ELSE 'over 90'
           END,
           round(l.owed, 2),
           round(l.held, 2)
    FROM lines AS l
    ORDER BY 1;
END;
$$;

CREATE OR REPLACE FUNCTION trust_report_vendor_directory(p_pmc_id uuid, p_as_of date) RETURNS TABLE(line integer, item text, vendor text, w9_on_file text, open_work_orders integer, unpaid_bills integer, unpaid numeric, paid_this_year numeric, last_paid_on date)
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
#variable_conflict use_column
DECLARE
    v_cutoff timestamptz := (p_as_of + 1)::timestamp AT TIME ZONE 'UTC';
    v_year_start timestamptz := date_trunc('year', p_as_of::timestamp) AT TIME ZONE 'UTC';
BEGIN
    IF p_as_of IS NULL THEN
        RAISE EXCEPTION 'trust: a vendor directory is as of a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (SELECT pmc.pmc_id FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id) THEN
        RAISE EXCEPTION 'trust: no PMC %', p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    RETURN QUERY
    WITH paid AS (
        -- Each payment of a bill by the end of the day (a bill may be paid in parts), and when
        -- the bank paid it.
        SELECT b.vendor_id, b.id AS bill_id, tr.amount, tr.event_at
        FROM trust_bills AS b
        JOIN trust_bill_payments AS p ON p.bill_id = b.id AND p.step = 'paid'
        JOIN pgledger_transfers AS tr ON tr.id = p.transfer_id
        WHERE b.pmc_id = p_pmc_id AND tr.event_at < v_cutoff
          -- Not one whose money came back by the day's end (migration 20261116000400).
          AND NOT EXISTS (
              SELECT r.transfer_id FROM trust_payout_returns AS r
              JOIN pgledger_transfers AS rt ON rt.id = r.return_transfer_id
              WHERE r.transfer_id = p.transfer_id AND rt.event_at < v_cutoff
          )
    ),
    unpaid AS (
        -- Entered by the day, not paid in full by its end and not declined by then: what is left
        -- of each.
        SELECT x.vendor_id, x.amount
        FROM (
            SELECT b.vendor_id, b.amount - coalesce((
                SELECT sum(p.amount) FROM paid AS p WHERE p.bill_id = b.id
            ), 0) AS amount
            FROM trust_bills AS b
            WHERE b.pmc_id = p_pmc_id AND b.bill_date <= p_as_of
              AND NOT EXISTS (
                  SELECT d.bill_id FROM trust_bill_declines AS d
                  WHERE d.bill_id = b.id AND d.declined_on <= p_as_of
              )
        ) AS x
        WHERE x.amount > 0
    ),
    assigned AS (
        -- Each work order open at the day's end, and the vendor it was last assigned to.
        SELECT (SELECT s.vendor_id FROM trust_work_order_steps AS s
                WHERE s.work_order_id = w.id AND s.step = 'assigned' AND s.taken_at < v_cutoff
                ORDER BY s.taken_at DESC, s.created_at DESC, s.id DESC
                LIMIT 1) AS vendor_id
        FROM trust_work_orders AS w
        WHERE w.pmc_id = p_pmc_id AND w.opened_at < v_cutoff
          AND NOT EXISTS (
              SELECT s.work_order_id FROM trust_work_order_steps AS s
              WHERE s.work_order_id = w.id AND s.step IN ('completed', 'cancelled')
                AND s.taken_at < v_cutoff
          )
    ),
    lines AS (
        SELECT 0 AS part, NULL::text AS who, NULL::uuid AS vendor_id, 'PMC' AS what,
               pmc.display_name AS label, NULL::text AS w9, NULL::integer AS orders,
               NULL::integer AS bills, NULL::numeric AS owed, NULL::numeric AS year_paid,
               NULL::date AS last_paid
        FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id
        UNION ALL
        SELECT 0, NULL, NULL, 'as of', to_char(p_as_of, 'YYYY-MM-DD') || ', end of day UTC',
               NULL, NULL, NULL, NULL, NULL, NULL
        UNION ALL
        SELECT 1, v.display_name, v.id, 'vendor', v.display_name,
               -- A W-9 kept by the day's end and not removed by then.
               CASE WHEN EXISTS (
                   SELECT d.id FROM trust_documents AS d
                   WHERE d.vendor_id = v.id AND d.kind = 'w9' AND d.created_at < v_cutoff
                     AND NOT EXISTS (
                         SELECT r.document_id FROM trust_document_removals AS r
                         WHERE r.document_id = d.id AND r.created_at < v_cutoff
                     )
               ) THEN 'yes' ELSE 'no' END,
               (SELECT count(*) FROM assigned AS a WHERE a.vendor_id = v.id)::integer,
               (SELECT count(*) FROM unpaid AS u WHERE u.vendor_id = v.id)::integer,
               coalesce((SELECT sum(u.amount) FROM unpaid AS u WHERE u.vendor_id = v.id), 0.00),
               coalesce((SELECT sum(p.amount) FROM paid AS p
                         WHERE p.vendor_id = v.id AND p.event_at >= v_year_start), 0.00),
               (SELECT max((p.event_at AT TIME ZONE 'UTC')::date) FROM paid AS p
                WHERE p.vendor_id = v.id)
        FROM trust_vendors AS v
        WHERE v.pmc_id = p_pmc_id
    )
    SELECT (row_number() OVER (ORDER BY l.part, l.who COLLATE "C", l.vendor_id))::integer,
           l.what, l.label, l.w9, l.orders, l.bills, l.owed, l.year_paid, l.last_paid
    FROM lines AS l
    ORDER BY 1;
END;
$$;

CREATE OR REPLACE FUNCTION trust_report_vendor_payments(
    p_pmc_id uuid,
    p_year integer
) RETURNS TABLE (
    line integer,
    item text,
    vendor text,
    payments bigint,
    paid numeric
)
LANGUAGE plpgsql
STABLE
SET search_path = public, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    v_start timestamptz;
    v_end timestamptz;
    v_threshold numeric;
    v_why text;
BEGIN
    IF p_year IS NULL OR p_year NOT BETWEEN 1900 AND 9998 THEN
        RAISE EXCEPTION 'trust: vendor payments are for a calendar year, not %', p_year
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (SELECT pmc.pmc_id FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id) THEN
        RAISE EXCEPTION 'trust: no PMC %', p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    v_start := make_date(p_year, 1, 1)::timestamp AT TIME ZONE 'UTC';
    v_end := make_date(p_year + 1, 1, 1)::timestamp AT TIME ZONE 'UTC';
    -- The IRS's threshold for a 1099-NEC or 1099-MISC in the year.
    IF p_year <= 2025 THEN
        v_threshold := 600.00;
        v_why := 'a 1099 for a vendor marked for one and paid this much or more'
            || ' (IRS, payments through 2025)';
    ELSIF p_year = 2026 THEN
        v_threshold := 2000.00;
        v_why := 'a 1099 for a vendor marked for one and paid this much or more'
            || ' (IRS, payments from 2026)';
    ELSE
        v_threshold := 2000.00;
        v_why := 'a 1099 for a vendor marked for one and paid this much or more'
            || ' (IRS, payments from 2026; its adjustment for inflation from 2027 is not known'
            || ' here)';
    END IF;

    RETURN QUERY
    WITH here AS (
        SELECT b.vendor_id, count(*) AS payments, sum(tr.amount) AS total
        FROM trust_bill_payments AS p
        JOIN trust_bills AS b ON b.id = p.bill_id
        JOIN pgledger_transfers AS tr ON tr.id = p.transfer_id
        WHERE p.pmc_id = p_pmc_id AND p.step = 'paid'
          AND tr.event_at >= v_start AND tr.event_at < v_end
          -- A payment whose money came back paid the vendor nothing (migration 20261116000400).
          AND NOT EXISTS (SELECT r.transfer_id FROM trust_payout_returns AS r
                          WHERE r.transfer_id = p.transfer_id)
        GROUP BY b.vendor_id
    ),
    before AS (
        SELECT c.vendor_id, c.paid_before, c.amount
        FROM trust_vendor_payments_carried_over AS c
        WHERE c.pmc_id = p_pmc_id AND c.year = p_year
    ),
    -- Each vendor's latest profile: whether they get a 1099.
    profiles AS (
        SELECT DISTINCT ON (pr.vendor_id) pr.vendor_id, pr.gets_1099
        FROM trust_vendor_profiles AS pr
        WHERE pr.pmc_id = p_pmc_id
        ORDER BY pr.vendor_id, pr.created_at DESC, pr.id DESC
    ),
    totals AS (
        SELECT v.id AS vendor_id, v.display_name, coalesce(h.payments, 0) AS payments,
               coalesce(h.total, 0) + coalesce(c.amount, 0) AS total,
               c.paid_before, c.amount AS carried, pf.gets_1099
        FROM trust_vendors AS v
        LEFT JOIN here AS h ON h.vendor_id = v.id
        LEFT JOIN before AS c ON c.vendor_id = v.id
        LEFT JOIN profiles AS pf ON pf.vendor_id = v.id
        WHERE v.pmc_id = p_pmc_id AND (h.vendor_id IS NOT NULL OR c.vendor_id IS NOT NULL)
    ),
    -- Where each one goes: 1 a 1099 vendor at or over the threshold, 3 under it, 4 no 1099
    -- setting, 5 marked for none.
    paid AS (
        SELECT t.*,
               CASE
                   WHEN t.gets_1099 IS NULL THEN 4
                   WHEN NOT t.gets_1099 THEN 5
                   WHEN t.total >= v_threshold THEN 1
                   ELSE 3
               END AS section
        FROM totals AS t
    ),
    lines AS (
        SELECT 0 AS section, NULL::text AS name, NULL::uuid AS id, 0 AS part, 'PMC' AS item,
               pmc.display_name AS label, NULL::bigint AS payments, NULL::numeric AS total
        FROM trust_pmcs AS pmc WHERE pmc.pmc_id = p_pmc_id
        UNION ALL
        SELECT 0, NULL, NULL, 1, 'year', p_year::text || ', paid January 1 to December 31 UTC',
               NULL, NULL
        UNION ALL
        SELECT 0, NULL, NULL, 2, 'threshold', v_why, NULL, v_threshold
        UNION ALL
        SELECT p.section, p.display_name, p.vendor_id, 0,
               CASE p.section
                   WHEN 1 THEN 'vendor' WHEN 3 THEN 'under the threshold'
                   ELSE 'no 1099 setting'
               END,
               p.display_name, p.payments, p.total
        FROM paid AS p WHERE p.section <> 5
        UNION ALL
        -- What of the vendor's total the old system paid, under the vendor's line.
        SELECT p.section, p.display_name, p.vendor_id, 1, 'carried over',
               'paid in the old system before ' || to_char(p.paid_before, 'YYYY-MM-DD'),
               NULL, p.carried
        FROM paid AS p WHERE p.carried IS NOT NULL AND p.section <> 5
        UNION ALL
        -- The 1099 vendors' total, right after them.
        SELECT 2, NULL, NULL, 0, 'total', NULL,
               coalesce(sum(p.payments) FILTER (WHERE p.section = 1), 0)::bigint,
               coalesce(sum(p.total) FILTER (WHERE p.section = 1), 0)
        FROM paid AS p
        UNION ALL
        SELECT 5, NULL, NULL, 0, 'not marked for a 1099',
               count(*)::text || CASE count(*) WHEN 1 THEN ' vendor' ELSE ' vendors' END,
               coalesce(sum(p.payments), 0)::bigint, coalesce(sum(p.total), 0)
        FROM paid AS p WHERE p.section = 5
    )
    SELECT row_number() OVER (
               ORDER BY l.section, l.name COLLATE "C", l.id, l.part
           )::integer,
           l.item,
           -- The PMC's name, the year and the threshold sit in the vendor column of the first
           -- three lines.
           l.label,
           l.payments,
           round(l.total, 2)
    FROM lines AS l
    ORDER BY 1;
END;
$$;

-- migrate:down
DO $$
BEGIN
    RAISE EXCEPTION 'payouts_come_back cannot be rolled back: returned payouts and voided checks '
        'are records';
END;
$$;
