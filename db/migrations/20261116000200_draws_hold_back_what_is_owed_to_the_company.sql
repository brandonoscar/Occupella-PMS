-- migrate:up
-- Draws hold back what an owner owes the company (the founder, 2026-11-15, GitHub issue #20;
-- docs/edge-cases.md M-060). When a payment bounced after the owner's money went out, the company
-- covered the owner's shortfall with its own money (trust_company_advances, migration
-- 20261115000100), and the owner owes it back (trust_company_advance_owed). Draws didn't hold it
-- back: the next rent in paid the owner out again and the company waited. Now what an account
-- owes the company back is kept in it, as its unpaid bills are, until staff take the repayment
-- (trust_repay_company_advance, which stays as it was).
--
--   trust_draw_owner           draws only the balance less the reserve, the unpaid bills and
--                              what is owed back to the company; its refusal names that too.
--   trust_prepare_owner_draws  the draw day's available counts it the same way.
--
-- The owners page, Pay owners and the Dashboard read it as these do (src/pms/api/payables.py).

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE OR REPLACE FUNCTION trust_draw_owner(
    p_pmc_id uuid,
    p_account text,
    p_request_key text,
    p_amount numeric,
    p_event_at timestamptz
) RETURNS numeric
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_account trust_ledger_accounts := trust_lock_owner_account(p_pmc_id, p_account);
    -- pgledger dates a transfer with no date now; the reserve and bills are that day's.
    v_day date := (coalesce(p_event_at, now()) AT TIME ZONE 'UTC')::date;
    v_taken trust_owner_draws;
    v_reserve numeric;
    v_bills numeric;
    v_owed numeric;
    v_available numeric;
    v_cash text;
    v_transfer_id text;
BEGIN
    IF coalesce(p_request_key, '') = '' THEN
        RAISE EXCEPTION 'trust: an owner draw needs a request key, so a retry can''t pay twice'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_amount <= 0 THEN
        RAISE EXCEPTION 'trust: a draw pays a positive amount, not %', p_amount
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    SELECT d.* INTO v_taken
    FROM trust_owner_draws AS d
    WHERE d.pmc_id = p_pmc_id AND d.request_key = p_request_key;
    IF FOUND THEN
        IF v_taken.ledger_account_id <> p_account
            OR v_taken.amount <> coalesce(p_amount, v_taken.amount) THEN
            RAISE EXCEPTION 'trust: request key % already paid % from %',
                p_request_key, v_taken.amount, v_taken.ledger_account_id
                USING ERRCODE = 'unique_violation',
                      HINT = 'Use a new key for a new draw; resend a key only to retry.';
        END IF;
        RETURN v_taken.amount;  -- a retry: the original draw
    END IF;

    v_reserve := coalesce((trust_agreement_on(p_account, v_day)).reserve, 0);
    v_bills := trust_unpaid_bills(p_account, v_day);
    -- What the company covered of the account's shortfall when a payment bounced and is not yet
    -- paid back stays in it (the account is locked above, so a repayment waits for this).
    v_owed := trust_company_advance_owed(p_account);
    SELECT a.balance - v_reserve - v_bills - v_owed INTO v_available
    FROM pgledger_accounts AS a WHERE a.id = p_account;
    IF coalesce(p_amount, v_available) > v_available OR v_available <= 0 THEN
        RAISE EXCEPTION 'trust: % is available to draw from % (its balance less a reserve of % '
            'and unpaid bills of %); % is too much', greatest(v_available, 0), p_account,
            v_reserve,
            v_bills::text
            || CASE WHEN v_owed > 0 THEN '; ' || round(v_owed, 2) || ' owed back to the company'
                    ELSE '' END,
            coalesce(p_amount, v_available)
            USING ERRCODE = 'check_violation';
    END IF;

    -- Money reaches an owner's account only through its trust bank account's cash, so a
    -- balance to draw means that cash account exists.
    SELECT t.ledger_account_id INTO v_cash
    FROM trust_ledger_accounts AS t
    WHERE t.bank_account_id = v_account.bank_account_id AND t.kind = 'bank_cash';
    SELECT t.id INTO v_transfer_id
    FROM pgledger_create_transfers(
        ARRAY[(p_account, v_cash, coalesce(p_amount, v_available))::transfer_request],
        p_event_at,
        jsonb_build_object('memo', 'Owner draw')
    ) AS t;

    INSERT INTO trust_owner_draws (pmc_id, request_key, ledger_account_id, amount, transfer_id)
    VALUES (p_pmc_id, p_request_key, p_account, coalesce(p_amount, v_available), v_transfer_id);
    RETURN coalesce(p_amount, v_available);
END;
$$;

CREATE OR REPLACE FUNCTION trust_prepare_owner_draws(p_pmc_id uuid, p_day date) RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_draw_day integer;
    v_month date := date_trunc('month', p_day::timestamp)::date;
    v_run uuid;
BEGIN
    IF p_day IS NULL THEN
        RAISE EXCEPTION 'trust: draws are prepared on a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT s.draw_day INTO v_draw_day
    FROM trust_owner_draw_settings AS s
    WHERE s.pmc_id = p_pmc_id
    ORDER BY s.created_at DESC, s.id DESC
    LIMIT 1;
    IF v_draw_day IS NULL OR extract(day FROM p_day) < v_draw_day THEN
        RETURN NULL;
    END IF;
    -- Two nights at once prepare one run: the second waits, then finds the first's.
    PERFORM pg_advisory_xact_lock(hashtextextended('trust_draw_runs:' || p_pmc_id::text, 0));
    IF EXISTS (SELECT 1 FROM trust_draw_runs AS r
               WHERE r.pmc_id = p_pmc_id AND r.month = v_month) THEN
        RETURN NULL;
    END IF;

    INSERT INTO trust_draw_runs (pmc_id, month, prepared_on)
    VALUES (p_pmc_id, v_month, p_day)
    RETURNING id INTO v_run;
    -- Each account's available as a draw counts it: the balance less the reserve, the unpaid
    -- bills and what it owes the company back.
    INSERT INTO trust_draw_run_lines (run_id, pmc_id, ledger_account_id, amount, method)
    SELECT v_run, p_pmc_id, x.ledger_account_id, x.available, x.method
    FROM (
        SELECT a.ledger_account_id,
               round(b.balance - coalesce((trust_agreement_on(a.ledger_account_id, p_day)).reserve,
                                          0)
                     - trust_unpaid_bills(a.ledger_account_id, p_day)
                     - trust_company_advance_owed(a.ledger_account_id), 2) AS available,
               coalesce((SELECT m.method FROM trust_owner_payout_methods AS m
                         WHERE m.pmc_id = p_pmc_id AND m.owner_id = a.owner_id
                         ORDER BY m.created_at DESC, m.id DESC LIMIT 1), 'check') AS method
        FROM trust_ledger_accounts AS a
        JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id
        WHERE a.pmc_id = p_pmc_id AND a.kind = 'owner_property'
    ) AS x
    WHERE x.available > 0;
    RETURN v_run;
END;
$$;

-- migrate:down
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION trust_draw_owner(p_pmc_id uuid, p_account text, p_request_key text, p_amount numeric, p_event_at timestamp with time zone) RETURNS numeric
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_account trust_ledger_accounts := trust_lock_owner_account(p_pmc_id, p_account);
    -- pgledger dates a transfer with no date now; the reserve and bills are that day's.
    v_day date := (coalesce(p_event_at, now()) AT TIME ZONE 'UTC')::date;
    v_taken trust_owner_draws;
    v_reserve numeric;
    v_bills numeric;
    v_available numeric;
    v_cash text;
    v_transfer_id text;
BEGIN
    IF coalesce(p_request_key, '') = '' THEN
        RAISE EXCEPTION 'trust: an owner draw needs a request key, so a retry can''t pay twice'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_amount <= 0 THEN
        RAISE EXCEPTION 'trust: a draw pays a positive amount, not %', p_amount
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    SELECT d.* INTO v_taken
    FROM trust_owner_draws AS d
    WHERE d.pmc_id = p_pmc_id AND d.request_key = p_request_key;
    IF FOUND THEN
        IF v_taken.ledger_account_id <> p_account
            OR v_taken.amount <> coalesce(p_amount, v_taken.amount) THEN
            RAISE EXCEPTION 'trust: request key % already paid % from %',
                p_request_key, v_taken.amount, v_taken.ledger_account_id
                USING ERRCODE = 'unique_violation',
                      HINT = 'Use a new key for a new draw; resend a key only to retry.';
        END IF;
        RETURN v_taken.amount;  -- a retry: the original draw
    END IF;

    v_reserve := coalesce((trust_agreement_on(p_account, v_day)).reserve, 0);
    v_bills := trust_unpaid_bills(p_account, v_day);
    SELECT a.balance - v_reserve - v_bills INTO v_available
    FROM pgledger_accounts AS a WHERE a.id = p_account;
    IF coalesce(p_amount, v_available) > v_available OR v_available <= 0 THEN
        RAISE EXCEPTION 'trust: % is available to draw from % (its balance less a reserve of % '
            'and unpaid bills of %); % is too much', greatest(v_available, 0), p_account,
            v_reserve, v_bills, coalesce(p_amount, v_available)
            USING ERRCODE = 'check_violation';
    END IF;

    -- Money reaches an owner's account only through its trust bank account's cash, so a
    -- balance to draw means that cash account exists.
    SELECT t.ledger_account_id INTO v_cash
    FROM trust_ledger_accounts AS t
    WHERE t.bank_account_id = v_account.bank_account_id AND t.kind = 'bank_cash';
    SELECT t.id INTO v_transfer_id
    FROM pgledger_create_transfers(
        ARRAY[(p_account, v_cash, coalesce(p_amount, v_available))::transfer_request],
        p_event_at,
        jsonb_build_object('memo', 'Owner draw')
    ) AS t;

    INSERT INTO trust_owner_draws (pmc_id, request_key, ledger_account_id, amount, transfer_id)
    VALUES (p_pmc_id, p_request_key, p_account, coalesce(p_amount, v_available), v_transfer_id);
    RETURN coalesce(p_amount, v_available);
END;
$$;

CREATE OR REPLACE FUNCTION trust_prepare_owner_draws(p_pmc_id uuid, p_day date) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_draw_day integer;
    v_month date := date_trunc('month', p_day::timestamp)::date;
    v_run uuid;
BEGIN
    IF p_day IS NULL THEN
        RAISE EXCEPTION 'trust: draws are prepared on a day; none was given'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT s.draw_day INTO v_draw_day
    FROM trust_owner_draw_settings AS s
    WHERE s.pmc_id = p_pmc_id
    ORDER BY s.created_at DESC, s.id DESC
    LIMIT 1;
    IF v_draw_day IS NULL OR extract(day FROM p_day) < v_draw_day THEN
        RETURN NULL;
    END IF;
    -- Two nights at once prepare one run: the second waits, then finds the first's.
    PERFORM pg_advisory_xact_lock(hashtextextended('trust_draw_runs:' || p_pmc_id::text, 0));
    IF EXISTS (SELECT 1 FROM trust_draw_runs AS r
               WHERE r.pmc_id = p_pmc_id AND r.month = v_month) THEN
        RETURN NULL;
    END IF;

    INSERT INTO trust_draw_runs (pmc_id, month, prepared_on)
    VALUES (p_pmc_id, v_month, p_day)
    RETURNING id INTO v_run;
    INSERT INTO trust_draw_run_lines (run_id, pmc_id, ledger_account_id, amount, method)
    SELECT v_run, p_pmc_id, x.ledger_account_id, x.available, x.method
    FROM (
        SELECT a.ledger_account_id,
               round(b.balance - coalesce((trust_agreement_on(a.ledger_account_id, p_day)).reserve,
                                          0)
                     - trust_unpaid_bills(a.ledger_account_id, p_day), 2) AS available,
               coalesce((SELECT m.method FROM trust_owner_payout_methods AS m
                         WHERE m.pmc_id = p_pmc_id AND m.owner_id = a.owner_id
                         ORDER BY m.created_at DESC, m.id DESC LIMIT 1), 'check') AS method
        FROM trust_ledger_accounts AS a
        JOIN pgledger_accounts AS b ON b.id = a.ledger_account_id
        WHERE a.pmc_id = p_pmc_id AND a.kind = 'owner_property'
    ) AS x
    WHERE x.available > 0;
    RETURN v_run;
END;
$$;

