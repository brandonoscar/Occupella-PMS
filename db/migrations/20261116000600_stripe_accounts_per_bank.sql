-- migrate:up
-- One Stripe account per trust bank account, and none taking payments while Stripe pays out to
-- another bank (the founder, 2026-11-15, for commercial-real-estate customers whose every property
-- LLC banks on its own; docs/edge-cases.md P-034, P-169; docs/adr/0014-stripe-connect.md, "One
-- Stripe account per trust bank account").
--
--   trust_connected_accounts.bank_account_id
--                                  the operating trust bank account a connected Stripe account is
--                                  for: the latest row of each bank account holds, a row with no
--                                  account disconnecting it. A Stripe account is one bank
--                                  account's, ever, as it is one company's.
--   trust_connected_payments.bank_account_id
--                                  the trust bank account a payment's money goes to: the one
--                                  holding its lease's property's owners' money, or the owner's
--                                  account's for an owner's payment. A payment starts only on the
--                                  account connected for that bank account now, and only while
--                                  Stripe pays out to it.
--   trust_bank_last_fours          a trust bank account's own account number, its last four only
--                                  (nothing more is kept), the latest holding, naming who.
--   trust_connected_payout_banks   the last four of the bank account a connected Stripe account
--                                  pays out to: as Stripe said it (none: Stripe says it has none),
--                                  or, where Stripe never showed it, as an admin typed it from the
--                                  Stripe dashboard. Stripe's word, once it gave one, holds.
--   trust_payment_key_banks        the trust bank account a company's own Stripe keys pay out to,
--                                  which an admin chooses when the company has several operating
--                                  accounts: only that account's payments go through the keys.
--
-- What was there: each company's connected account becomes its oldest operating trust bank
-- account's (a company with several gets the oldest, docs/adr/0014-stripe-connect.md says so);
-- a company with none keeps its rows unattached, and its admin connects again from a bank
-- account's page. Each payment started on it is that bank account's.
--
-- trust_connected_payout_ok says whether a connected account's payout bank and its trust bank
-- account's own number end alike; unknown either side is no. All append-only and audited; the AI
-- role reads none of it (bank account details, and which account a payment used).

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- --- a connected account is a trust bank account's ------------------------------------------

ALTER TABLE trust_connected_accounts ADD COLUMN bank_account_id uuid;
-- New rows are checked; the rows attached below are each a bank account of their company.
ALTER TABLE trust_connected_accounts ADD CONSTRAINT trust_connected_accounts_bank_fkey
FOREIGN KEY (pmc_id, bank_account_id) REFERENCES trust_bank_accounts (pmc_id, id) NOT VALID;
-- squawk-ignore require-concurrent-index-creation
CREATE INDEX trust_connected_accounts_bank
ON trust_connected_accounts (pmc_id, bank_account_id, created_at);

ALTER TABLE trust_connected_payments ADD COLUMN bank_account_id uuid;
-- New rows are checked; the rows attached below are each a bank account of their company.
ALTER TABLE trust_connected_payments ADD CONSTRAINT trust_connected_payments_bank_fkey
FOREIGN KEY (pmc_id, bank_account_id) REFERENCES trust_bank_accounts (pmc_id, id) NOT VALID;
-- squawk-ignore require-concurrent-index-creation
CREATE INDEX trust_connected_payments_bank
ON trust_connected_payments (pmc_id, bank_account_id);

-- What was there, attached once: the rows are append-only, so their trigger stands aside for this
-- one statement each (the audit log keeps each row before and after).
ALTER TABLE trust_connected_accounts DISABLE TRIGGER trust_append_only;
UPDATE trust_connected_accounts AS c SET bank_account_id = (
    SELECT b.id FROM trust_bank_accounts AS b
    WHERE b.pmc_id = c.pmc_id AND b.kind = 'operating'
    ORDER BY b.created_at, b.id
    LIMIT 1
);
ALTER TABLE trust_connected_accounts ENABLE TRIGGER trust_append_only;

ALTER TABLE trust_connected_payments DISABLE TRIGGER trust_append_only;
UPDATE trust_connected_payments AS p SET bank_account_id = (
    SELECT c.bank_account_id FROM trust_connected_accounts AS c
    WHERE c.pmc_id = p.pmc_id AND c.account_id = p.account_id
    ORDER BY c.created_at, c.id
    LIMIT 1
);
ALTER TABLE trust_connected_payments ENABLE TRIGGER trust_append_only;

-- Only an admin connects or disconnects a Stripe account, for an operating trust bank account of
-- the company, and an account is one company's and one bank account's: never connected to
-- another. Takes the account's lock, so two connecting one account at once wait for each other.
CREATE OR REPLACE FUNCTION trust_check_connected_account() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    PERFORM trust_require_role(
        NEW.pmc_id, NEW.recorded_by, 'admin', 'connect the company''s Stripe account'
    );
    IF NOT EXISTS (
        SELECT 1 FROM trust_bank_accounts AS b
        WHERE b.id = NEW.bank_account_id AND b.pmc_id = NEW.pmc_id AND b.kind = 'operating'
    ) THEN
        RAISE EXCEPTION 'trust: a Stripe account is connected for one of the company''s'
            ' operating trust bank accounts'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.account_id IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock(
            hashtext('trust_connected_accounts'), hashtext(NEW.account_id)
        );
        IF EXISTS (
            SELECT 1 FROM trust_connected_accounts AS c
            WHERE c.account_id = NEW.account_id AND c.pmc_id <> NEW.pmc_id
        ) THEN
            RAISE EXCEPTION 'trust: that Stripe account is another company''s'
                USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (
            SELECT 1 FROM trust_connected_accounts AS c
            WHERE c.account_id = NEW.account_id
              AND c.bank_account_id IS DISTINCT FROM NEW.bank_account_id
        ) THEN
            RAISE EXCEPTION 'trust: that Stripe account is another trust bank account''s'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

-- --- the bank accounts' own last four, and where Stripe pays out ------------------------------

CREATE TABLE trust_bank_last_fours (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    bank_account_id uuid NOT NULL,
    last4 text NOT NULL CHECK (last4 ~ '^[0-9]{4}$'),
    recorded_by uuid,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (pmc_id, bank_account_id) REFERENCES trust_bank_accounts (pmc_id, id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_bank_last_fours_bank
ON trust_bank_last_fours (bank_account_id, created_at);
CREATE INDEX trust_bank_last_fours_recorded_by ON trust_bank_last_fours (pmc_id, recorded_by);

CREATE TRIGGER trust_recorded_by BEFORE INSERT ON trust_bank_last_fours
FOR EACH ROW EXECUTE FUNCTION trust_name_recorder();

CREATE TABLE trust_connected_payout_banks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    account_id text NOT NULL CHECK (length(account_id) BETWEEN 1 AND 100),
    -- Stripe's answer (asked, or in its report), or an admin's typing from Stripe's dashboard.
    source text NOT NULL CHECK (source IN ('stripe', 'typed')),
    -- None from Stripe: it says the account has no bank account to pay out to.
    last4 text CHECK (last4 ~ '^[0-9]{4}$'),
    recorded_by uuid,
    -- When Stripe said so, or the admin typed it: the latest said holds.
    reported_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (source = 'stripe' OR last4 IS NOT NULL),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_connected_payout_banks_account
ON trust_connected_payout_banks (pmc_id, account_id, reported_at);
CREATE INDEX trust_connected_payout_banks_recorded_by
ON trust_connected_payout_banks (pmc_id, recorded_by);

-- Of an account the company connected; typed only by a named admin (confirming it once).
CREATE FUNCTION trust_check_connected_payout_bank() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM trust_connected_accounts AS c
        WHERE c.pmc_id = NEW.pmc_id AND c.account_id = NEW.account_id
    ) THEN
        RAISE EXCEPTION 'trust: that Stripe account isn''t one this company connected'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.source = 'typed' THEN
        IF NEW.recorded_by IS NULL THEN
            RAISE EXCEPTION 'trust: an admin types the bank account Stripe pays out to'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        PERFORM trust_require_role(
            NEW.pmc_id, NEW.recorded_by, 'admin', 'confirm the bank account Stripe pays out to'
        );
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_connected_payout_bank() FROM PUBLIC;

CREATE TRIGGER trust_recorded_by BEFORE INSERT ON trust_connected_payout_banks
FOR EACH ROW EXECUTE FUNCTION trust_name_recorder();
CREATE TRIGGER trust_set_by_admin BEFORE INSERT ON trust_connected_payout_banks
FOR EACH ROW EXECUTE FUNCTION trust_check_connected_payout_bank();

-- The last four of a trust bank account's own number, the latest kept; none without one.
CREATE FUNCTION trust_bank_last_four(p_bank_account_id uuid) RETURNS text
LANGUAGE sql STABLE
SET search_path = public, pg_temp
AS $$
    SELECT f.last4 FROM trust_bank_last_fours AS f
    WHERE f.bank_account_id = p_bank_account_id
    ORDER BY f.created_at DESC, f.id DESC
    LIMIT 1
$$;
REVOKE ALL ON FUNCTION trust_bank_last_four(uuid) FROM PUBLIC;

-- The last four of the bank a connected account pays out to, and who said it: Stripe's latest
-- word once Stripe gave one (none: no payout bank), else the latest an admin typed; no row while
-- neither has.
CREATE FUNCTION trust_connected_payout_last4(p_pmc_id uuid, p_account text)
RETURNS TABLE (last4 text, source text, reported_at timestamptz)
LANGUAGE sql STABLE
SET search_path = public, pg_temp
AS $$
    SELECT r.last4, r.source, r.reported_at FROM trust_connected_payout_banks AS r
    WHERE r.pmc_id = p_pmc_id AND r.account_id = p_account
      AND (
          r.source = 'stripe'
          OR NOT EXISTS (
              SELECT 1 FROM trust_connected_payout_banks AS s
              WHERE s.pmc_id = p_pmc_id AND s.account_id = p_account AND s.source = 'stripe'
          )
      )
    ORDER BY r.reported_at DESC, r.created_at DESC, r.id DESC
    LIMIT 1
$$;
REVOKE ALL ON FUNCTION trust_connected_payout_last4(uuid, text) FROM PUBLIC;

-- Whether a connected account pays out to the trust bank account: both last fours known, alike.
CREATE FUNCTION trust_connected_payout_ok(p_pmc_id uuid, p_account text, p_bank_account_id uuid)
RETURNS boolean
LANGUAGE sql STABLE
SET search_path = public, pg_temp
AS $$
    SELECT coalesce(
        (SELECT p.last4 FROM trust_connected_payout_last4(p_pmc_id, p_account) AS p)
        = trust_bank_last_four(p_bank_account_id),
        false
    )
$$;
REVOKE ALL ON FUNCTION trust_connected_payout_ok(uuid, text, uuid) FROM PUBLIC;

-- A payment is started on the account connected for the trust bank account its money goes to
-- (the bank account of an owner's account at its lease's property, or the owner's account's), on
-- an account its company connected, through a Connect partner, and while Stripe pays out to that
-- trust bank account (docs/edge-cases.md P-034, P-169).
CREATE OR REPLACE FUNCTION trust_check_connected_payment() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_partner text;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM trust_connected_accounts AS c
        WHERE c.pmc_id = NEW.pmc_id AND c.account_id = NEW.account_id
    ) THEN
        RAISE EXCEPTION 'trust: that Stripe account isn''t one this company connected'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT coalesce(
        (SELECT p.partner FROM trust_online_payments AS p WHERE p.id = NEW.online_payment_id),
        (SELECT p.partner FROM trust_owner_online_payments AS p WHERE p.id = NEW.owner_payment_id),
        (SELECT a.partner FROM trust_autopay AS a WHERE a.id = NEW.autopay_id)
    ) INTO v_partner;
    IF v_partner IS DISTINCT FROM 'stripe_connect' AND v_partner IS DISTINCT FROM 'fake_connect'
    THEN
        RAISE EXCEPTION 'trust: only a payment through Connect is started on a connected account'
            USING ERRCODE = 'check_violation';
    END IF;
    IF (
        SELECT c.account_id FROM trust_connected_accounts AS c
        WHERE c.pmc_id = NEW.pmc_id AND c.bank_account_id = NEW.bank_account_id
        ORDER BY c.created_at DESC, c.id DESC
        LIMIT 1
    ) IS DISTINCT FROM NEW.account_id THEN
        RAISE EXCEPTION 'trust: a payment starts on the Stripe account connected for its trust'
            ' bank account now'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM trust_owner_online_payments AS p
        JOIN trust_ledger_accounts AS a ON a.ledger_account_id = p.ledger_account_id
        WHERE p.id = NEW.owner_payment_id AND a.bank_account_id = NEW.bank_account_id
        UNION ALL
        SELECT 1 FROM trust_leases AS l
        JOIN trust_units AS u ON u.id = l.unit_id
        JOIN trust_ledger_accounts AS a
          ON a.property_id = u.property_id AND a.kind = 'owner_property'
        WHERE l.id IN (
            SELECT p.lease_id FROM trust_online_payments AS p WHERE p.id = NEW.online_payment_id
            UNION ALL
            SELECT x.lease_id FROM trust_autopay AS x WHERE x.id = NEW.autopay_id
        ) AND a.bank_account_id = NEW.bank_account_id
    ) THEN
        RAISE EXCEPTION 'trust: that payment''s money goes to another trust bank account'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT trust_connected_payout_ok(NEW.pmc_id, NEW.account_id, NEW.bank_account_id) THEN
        RAISE EXCEPTION 'trust: that Stripe account doesn''t pay out to its trust bank account'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

-- --- which trust bank account a company's own Stripe keys pay out to --------------------------

CREATE TABLE trust_payment_key_banks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    bank_account_id uuid NOT NULL,
    recorded_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (pmc_id, bank_account_id) REFERENCES trust_bank_accounts (pmc_id, id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_payment_key_banks_pmc ON trust_payment_key_banks (pmc_id, created_at);
CREATE INDEX trust_payment_key_banks_bank ON trust_payment_key_banks (pmc_id, bank_account_id);
CREATE INDEX trust_payment_key_banks_recorded_by ON trust_payment_key_banks (pmc_id, recorded_by);

-- An admin's choice, of an operating trust bank account.
CREATE FUNCTION trust_check_payment_key_bank() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    PERFORM trust_require_role(
        NEW.pmc_id, NEW.recorded_by, 'admin', 'choose where the Stripe keys pay out'
    );
    IF NOT EXISTS (
        SELECT 1 FROM trust_bank_accounts AS b
        WHERE b.id = NEW.bank_account_id AND b.kind = 'operating'
    ) THEN
        RAISE EXCEPTION 'trust: Stripe keys pay out to an operating trust bank account'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_payment_key_bank() FROM PUBLIC;

CREATE TRIGGER trust_recorded_by BEFORE INSERT ON trust_payment_key_banks
FOR EACH ROW EXECUTE FUNCTION trust_name_recorder();
CREATE TRIGGER trust_set_by_admin BEFORE INSERT ON trust_payment_key_banks
FOR EACH ROW EXECUTE FUNCTION trust_check_payment_key_bank();

-- --- every new table: append-only, audited, the app's alone to write -------------------------

CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_bank_last_fours
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_connected_payout_banks
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_payment_key_banks
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();

CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_bank_last_fours
FOR EACH ROW EXECUTE FUNCTION trust_audit();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_connected_payout_banks
FOR EACH ROW EXECUTE FUNCTION trust_audit();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_payment_key_banks
FOR EACH ROW EXECUTE FUNCTION trust_audit();

REVOKE ALL ON trust_bank_last_fours FROM PUBLIC;
REVOKE ALL ON trust_connected_payout_banks FROM PUBLIC;
REVOKE ALL ON trust_payment_key_banks FROM PUBLIC;
GRANT SELECT, INSERT ON trust_bank_last_fours TO trust_app;
GRANT SELECT, INSERT ON trust_connected_payout_banks TO trust_app;
GRANT SELECT, INSERT ON trust_payment_key_banks TO trust_app;
GRANT EXECUTE ON FUNCTION trust_bank_last_four(uuid) TO trust_app;
GRANT EXECUTE ON FUNCTION trust_connected_payout_last4(uuid, text) TO trust_app;
GRANT EXECUTE ON FUNCTION trust_connected_payout_ok(uuid, text, uuid) TO trust_app;

-- migrate:down
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- A Stripe account connected for a bank account other than the company's oldest, or anything
-- kept of a bank account's number, a payout bank or where keys pay out, is where money goes:
-- undoing it would send payments to the wrong trust account.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM trust_bank_last_fours)
        OR EXISTS (SELECT 1 FROM trust_connected_payout_banks)
        OR EXISTS (SELECT 1 FROM trust_payment_key_banks)
        OR EXISTS (
            SELECT 1 FROM trust_connected_accounts
            GROUP BY pmc_id HAVING count(DISTINCT bank_account_id) > 1
        )
    THEN
        RAISE EXCEPTION 'trust: a company keeps a Stripe account per trust bank account; this'
            ' migration is not rolled back'
            USING ERRCODE = 'object_in_use';
    END IF;
END;
$$;
-- squawk-ignore ban-drop-table
DROP TABLE trust_payment_key_banks;
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_check_payment_key_bank();

CREATE OR REPLACE FUNCTION trust_check_connected_payment() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_partner text;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM trust_connected_accounts AS c
        WHERE c.pmc_id = NEW.pmc_id AND c.account_id = NEW.account_id
    ) THEN
        RAISE EXCEPTION 'trust: that Stripe account isn''t one this company connected'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT coalesce(
        (SELECT p.partner FROM trust_online_payments AS p WHERE p.id = NEW.online_payment_id),
        (SELECT p.partner FROM trust_owner_online_payments AS p WHERE p.id = NEW.owner_payment_id),
        (SELECT a.partner FROM trust_autopay AS a WHERE a.id = NEW.autopay_id)
    ) INTO v_partner;
    IF v_partner IS DISTINCT FROM 'stripe_connect' AND v_partner IS DISTINCT FROM 'fake_connect'
    THEN
        RAISE EXCEPTION 'trust: only a payment through Connect is started on a connected account'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

-- squawk-ignore ban-drop-function
DROP FUNCTION trust_connected_payout_ok(uuid, text, uuid);
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_connected_payout_last4(uuid, text);
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_bank_last_four(uuid);
-- squawk-ignore ban-drop-table
DROP TABLE trust_connected_payout_banks;
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_check_connected_payout_bank();
-- squawk-ignore ban-drop-table
DROP TABLE trust_bank_last_fours;

CREATE OR REPLACE FUNCTION trust_check_connected_account() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    PERFORM trust_require_role(
        NEW.pmc_id, NEW.recorded_by, 'admin', 'connect the company''s Stripe account'
    );
    IF NEW.account_id IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock(
            hashtext('trust_connected_accounts'), hashtext(NEW.account_id)
        );
        IF EXISTS (
            SELECT 1 FROM trust_connected_accounts AS c
            WHERE c.account_id = NEW.account_id AND c.pmc_id <> NEW.pmc_id
        ) THEN
            RAISE EXCEPTION 'trust: that Stripe account is another company''s'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

-- squawk-ignore require-concurrent-index-deletion
DROP INDEX trust_connected_payments_bank;
-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_connected_payments DROP CONSTRAINT trust_connected_payments_bank_fkey;
-- squawk-ignore ban-drop-column
ALTER TABLE trust_connected_payments DROP COLUMN bank_account_id;
-- squawk-ignore require-concurrent-index-deletion
DROP INDEX trust_connected_accounts_bank;
-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_connected_accounts DROP CONSTRAINT trust_connected_accounts_bank_fkey;
-- squawk-ignore ban-drop-column
ALTER TABLE trust_connected_accounts DROP COLUMN bank_account_id;
