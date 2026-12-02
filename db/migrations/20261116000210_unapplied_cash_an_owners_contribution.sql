-- migrate:up
-- Unapplied cash that turns out to be an owner's money (the founder, 2026-11-15, GitHub issue
-- #21). A check that came into an operating trust bank account with nothing to match it to was
-- held as unapplied cash (migration 20261106000240) until staff applied it to a lease or refunded
-- it. When it was an owner's money all along (an owner sending money to cover a bill, say), staff
-- could only refund it and have the owner send it again. Now they record all or part of it as the
-- owner's contribution to one of their property accounts in the same trust bank account.
--
--   trust_unapplied_contributions     what of a receipt became an owner's contribution: the
--                                     owner's property account, the transfer, how much, under a
--                                     request key, naming who.
--   trust_contribute_unapplied_cash   records one, once per request key (the same key again
--                                     returns it): the money moves from the unapplied cash
--                                     account into the owner's account, an owner contribution of
--                                     its own kind (trust_owner_contributions), never past what is
--                                     left of the receipt. No money leaves trust and no tenant is
--                                     paid, so it takes no disburse role and no signer.
--   trust_unapplied_left              takes it off what is left, as an application or a refund.
--
-- The receipt's lock is the one applying and refunding take (trust_check_unapplied_use, and the
-- app's unapplied.lock_receipt first), so the three wait for each other. Append-only, audited;
-- the AI role reads the table, as it reads the other two, and calls none of this.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE trust_unapplied_contributions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL,
    receipt_id uuid NOT NULL,
    -- Its contribution's request key is 'unapplied-contribution/' and this, 200 at most.
    request_key text NOT NULL CHECK (length(request_key) BETWEEN 1 AND 170),
    -- The owner's property account it went into, and its transfer from the unapplied cash.
    ledger_account_id text NOT NULL REFERENCES trust_ledger_accounts (ledger_account_id),
    transfer_id text NOT NULL UNIQUE REFERENCES pgledger_transfers (id),
    amount numeric NOT NULL CHECK (amount > 0 AND amount = round(amount, 2)),
    recorded_by uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (pmc_id, request_key),
    FOREIGN KEY (pmc_id, receipt_id) REFERENCES trust_unapplied_receipts (pmc_id, id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_unapplied_contributions_receipt ON trust_unapplied_contributions (receipt_id);
CREATE INDEX trust_unapplied_contributions_account
ON trust_unapplied_contributions (ledger_account_id);
CREATE INDEX trust_unapplied_contributions_recorded_by
ON trust_unapplied_contributions (pmc_id, recorded_by);

-- What is left of a receipt to apply, refund or record as an owner's.
CREATE OR REPLACE FUNCTION trust_unapplied_left(p_receipt_id uuid) RETURNS numeric
LANGUAGE sql
STABLE
SET search_path = public, pg_temp
AS $$
    SELECT r.amount
           - coalesce((SELECT sum(a.amount) FROM trust_unapplied_applications AS a
                       WHERE a.receipt_id = r.id), 0)
           - coalesce((SELECT sum(f.amount) FROM trust_unapplied_refunds AS f
                       WHERE f.receipt_id = r.id), 0)
           - coalesce((SELECT sum(c.amount) FROM trust_unapplied_contributions AS c
                       WHERE c.receipt_id = r.id), 0)
    FROM trust_unapplied_receipts AS r
    WHERE r.id = p_receipt_id
$$;

CREATE FUNCTION trust_contribute_unapplied_cash(
    p_pmc_id uuid, p_receipt_id uuid, p_account text, p_amount numeric, p_request_key text,
    p_event_at timestamptz
) RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_receipt trust_unapplied_receipts;
    v_done trust_unapplied_contributions;
    v_account trust_ledger_accounts;
    v_transfer text;
BEGIN
    IF coalesce(p_request_key, '') = '' OR length(p_request_key) > 170 OR p_amount IS NULL
       OR p_amount <= 0 OR p_amount <> round(p_amount, 2) THEN
        RAISE EXCEPTION 'trust: unapplied cash recorded as an owner''s takes a request key of 170 '
            'characters at most and a positive amount in cents'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    -- Applications, refunds and these of one receipt wait for each other on its row, as
    -- trust_check_unapplied_use takes it (READ COMMITTED: the owner's account is locked below).
    SELECT r.* INTO v_receipt FROM trust_unapplied_receipts AS r
    WHERE r.id = p_receipt_id AND r.pmc_id = p_pmc_id
    FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trust: no unapplied cash % in PMC %', p_receipt_id, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT c.* INTO v_done FROM trust_unapplied_contributions AS c
    WHERE c.pmc_id = p_pmc_id AND c.request_key = p_request_key;
    IF FOUND THEN
        IF (v_done.receipt_id, v_done.ledger_account_id, v_done.amount)
           IS DISTINCT FROM (p_receipt_id, p_account, p_amount) THEN
            RAISE EXCEPTION 'trust: request key % recorded other unapplied cash as an owner''s '
                'already', p_request_key
                USING ERRCODE = 'unique_violation',
                      HINT = 'Use a new key for a new contribution; resend a key only to retry.';
        END IF;
        RETURN v_done.transfer_id;  -- a retry: the contribution made then
    END IF;
    -- The owner's property account, locked as every move of an owner's money locks it.
    v_account := trust_lock_owner_account(p_pmc_id, p_account);
    IF v_account.bank_account_id <> v_receipt.bank_account_id THEN
        RAISE EXCEPTION 'trust: the owner''s account % is in another trust bank account than this '
            'unapplied cash', p_account
            USING ERRCODE = 'check_violation';
    END IF;
    IF p_amount > trust_unapplied_left(p_receipt_id) THEN
        RAISE EXCEPTION 'trust: only % of this unapplied cash is left; % is more',
            to_char(trust_unapplied_left(p_receipt_id), 'FM$999,999,990.00'),
            to_char(p_amount, 'FM$999,999,990.00')
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT t.id INTO v_transfer
    FROM pgledger_create_transfers(
        ARRAY[(v_receipt.ledger_account_id, p_account, p_amount)::transfer_request],
        p_event_at,
        jsonb_build_object(
            'key', 'unapplied-contribution/' || p_request_key,
            'kind', 'owner contribution',
            'unapplied_id', v_receipt.id,
            'memo', 'Owner contribution: unapplied cash from ' || v_receipt.payer
        )
    ) AS t;
    -- An owner's contribution of its own kind: never matched to a tenant's charge, counted with
    -- the contributions on the owner's statement and year-end.
    INSERT INTO trust_owner_contributions (
        pmc_id, request_key, ledger_account_id, amount, transfer_id
    ) VALUES (p_pmc_id, 'unapplied-contribution/' || p_request_key, p_account, p_amount, v_transfer);
    INSERT INTO trust_unapplied_contributions (
        pmc_id, receipt_id, request_key, ledger_account_id, transfer_id, amount
    ) VALUES (p_pmc_id, p_receipt_id, p_request_key, p_account, v_transfer, p_amount);
    RETURN v_transfer;
END;
$$;
REVOKE ALL ON FUNCTION
trust_contribute_unapplied_cash(uuid, uuid, text, numeric, text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
trust_contribute_unapplied_cash(uuid, uuid, text, numeric, text, timestamptz) TO trust_app;

CREATE TRIGGER trust_recorded_by BEFORE INSERT ON trust_unapplied_contributions
FOR EACH ROW EXECUTE FUNCTION trust_name_recorder();
CREATE TRIGGER trust_unapplied_use BEFORE INSERT ON trust_unapplied_contributions
FOR EACH ROW EXECUTE FUNCTION trust_check_unapplied_use();
CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_unapplied_contributions
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_unapplied_contributions
FOR EACH ROW EXECUTE FUNCTION trust_audit();

REVOKE ALL ON trust_unapplied_contributions FROM PUBLIC;
GRANT SELECT ON trust_unapplied_contributions TO trust_app;
GRANT SELECT ON trust_unapplied_contributions TO trust_ai_agent;

-- migrate:down
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION trust_unapplied_left(p_receipt_id uuid) RETURNS numeric
    LANGUAGE sql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
    SELECT r.amount
           - coalesce((SELECT sum(a.amount) FROM trust_unapplied_applications AS a
                       WHERE a.receipt_id = r.id), 0)
           - coalesce((SELECT sum(f.amount) FROM trust_unapplied_refunds AS f
                       WHERE f.receipt_id = r.id), 0)
    FROM trust_unapplied_receipts AS r
    WHERE r.id = p_receipt_id
$$;
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_contribute_unapplied_cash(uuid, uuid, text, numeric, text, timestamptz);
-- squawk-ignore ban-drop-table
DROP TABLE trust_unapplied_contributions;
