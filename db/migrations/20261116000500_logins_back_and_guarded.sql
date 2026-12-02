-- migrate:up
-- Logins, as the founder decided on 11/15 for commercial customers (docs/edge-cases.md U-010,
-- U-014, U-015):
--
--   trust_login_enablings            an admin bringing a disabled login back, with why: append-only,
--                                    audited, naming the admin. Its sessions stay ended, an invite
--                                    made before it never opens, and its old password signs in no
--                                    more: it signs in again once a new invite is accepted.
--   trust_login_in_use(login)        whether a login signs in today: a password set since it was
--                                    last brought back, or a host app's link (pms.external). An
--                                    invite to such a login could take it over, so the API only
--                                    emails one, never shows its link.
--   trust_staff_invite_requests      an admin asking to invite again a staff member who signs in
--                                    already (a lost authenticator), and
--   trust_staff_invite_approvals     another admin approving it, once, within seven days. An
--                                    invite to a staff login in use, made by a named staff member,
--                                    names the approval it comes of (trust_invites.approval_id),
--                                    the approver's own, used once; the server's command line
--                                    names nobody and is held to none of it, as for every role.
--   several logins for one tenant    a tenant record that is a company (its accounts payable and
--                                    its facilities people) signs in with several logins, each its
--                                    own email and invite, each seeing the tenant's leases. Owners
--                                    and staff keep one login each.
--   'password_changed'               an email to a person whose login had a password (or a host's
--                                    link) when an invite to it is accepted: their password was
--                                    changed.
--
-- The AI role reads none of it, as it reads no login.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- --- bringing a disabled login back --------------------------------------------------------------

CREATE TABLE trust_login_enablings (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    login_id uuid NOT NULL,
    enabled_by uuid NOT NULL,
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 500),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (pmc_id, login_id) REFERENCES trust_logins (pmc_id, id),
    FOREIGN KEY (pmc_id, enabled_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_login_enablings_login ON trust_login_enablings (login_id, created_at);

REVOKE ALL ON trust_login_enablings FROM PUBLIC;
GRANT SELECT, INSERT ON trust_login_enablings TO trust_app;

CREATE TRIGGER trust_append_only BEFORE DELETE OR UPDATE OR TRUNCATE ON trust_login_enablings
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR DELETE OR UPDATE ON trust_login_enablings
FOR EACH ROW EXECUTE FUNCTION trust_audit();

-- An admin brings back a login that is disabled now, under its lock, so two at once make one.
CREATE FUNCTION trust_check_login_enabling() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_disabled timestamptz;
BEGIN
    NEW.created_at := now();
    SELECT l.disabled_at INTO v_disabled FROM trust_logins AS l
    WHERE l.pmc_id = NEW.pmc_id AND l.id = NEW.login_id
    FOR UPDATE;
    IF v_disabled IS NULL THEN
        RAISE EXCEPTION 'trust: this login is not disabled'
            USING ERRCODE = 'check_violation';
    END IF;
    PERFORM trust_require_role(NEW.pmc_id, NEW.enabled_by, 'admin', 'enable a login');
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_login_enabling() FROM PUBLIC;
CREATE TRIGGER trust_check_login_enabling BEFORE INSERT ON trust_login_enablings
FOR EACH ROW EXECUTE FUNCTION trust_check_login_enabling();

-- A disabled login comes back only in the transaction of an admin's enabling of it.
CREATE FUNCTION trust_check_login_enabled() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF NEW.disabled_at IS NOT NULL OR NOT EXISTS (
        SELECT 1 FROM trust_login_enablings AS n
        WHERE n.login_id = NEW.id AND n.created_at = now()
    ) THEN
        RAISE EXCEPTION 'trust: a disabled login comes back only as an admin enables it'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_login_enabled() FROM PUBLIC;
CREATE TRIGGER trust_check_login_enabled BEFORE UPDATE OF disabled_at ON trust_logins
FOR EACH ROW WHEN (OLD.disabled_at IS NOT NULL)
EXECUTE FUNCTION trust_check_login_enabled();

-- Whether a login signs in today: a host's link, or a password accepted since it was last brought
-- back (an enabling with no invite accepted after it leaves the old password dead).
CREATE FUNCTION trust_login_in_use(p_login_id uuid) RETURNS boolean
LANGUAGE sql STABLE
SET search_path = public, pg_temp
AS $$
    SELECT EXISTS (SELECT 1 FROM trust_external_identities AS e WHERE e.login_id = p_login_id)
        OR (
            EXISTS (SELECT 1 FROM trust_login_secrets AS s WHERE s.login_id = p_login_id)
            AND NOT EXISTS (
                SELECT 1 FROM trust_login_enablings AS n
                WHERE n.login_id = p_login_id
                  AND NOT EXISTS (SELECT 1 FROM trust_invites AS i
                                  WHERE i.login_id = p_login_id AND i.accepted_at > n.created_at)
            )
        );
$$;
REVOKE ALL ON FUNCTION trust_login_in_use(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trust_login_in_use(uuid) TO trust_app;

-- --- inviting a staff member who signs in already: two admins ------------------------------------

CREATE TABLE trust_staff_invite_requests (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    login_id uuid NOT NULL,
    asked_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (pmc_id, id),
    FOREIGN KEY (pmc_id, login_id) REFERENCES trust_logins (pmc_id, id),
    FOREIGN KEY (pmc_id, asked_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_staff_invite_requests_pmc ON trust_staff_invite_requests (pmc_id, created_at);

CREATE TABLE trust_staff_invite_approvals (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    request_id uuid NOT NULL UNIQUE,
    approved_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (pmc_id, id),
    FOREIGN KEY (pmc_id, request_id) REFERENCES trust_staff_invite_requests (pmc_id, id),
    FOREIGN KEY (pmc_id, approved_by) REFERENCES trust_staff (pmc_id, id)
);

REVOKE ALL ON trust_staff_invite_requests, trust_staff_invite_approvals FROM PUBLIC;
GRANT SELECT, INSERT ON trust_staff_invite_requests, trust_staff_invite_approvals TO trust_app;

CREATE TRIGGER trust_append_only
BEFORE DELETE OR UPDATE OR TRUNCATE ON trust_staff_invite_requests
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR DELETE OR UPDATE ON trust_staff_invite_requests
FOR EACH ROW EXECUTE FUNCTION trust_audit();
CREATE TRIGGER trust_append_only
BEFORE DELETE OR UPDATE OR TRUNCATE ON trust_staff_invite_approvals
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR DELETE OR UPDATE ON trust_staff_invite_approvals
FOR EACH ROW EXECUTE FUNCTION trust_audit();

-- The admin signed in asks, for a staff login that signs in today and isn't disabled.
CREATE FUNCTION trust_check_staff_invite_request() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    NEW.created_at := now();
    IF NEW.asked_by IS DISTINCT FROM nullif(current_setting('trust.staff_id', true), '')::uuid THEN
        RAISE EXCEPTION 'trust: a request to invite a staff member again is the signed-in admin''s'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM trust_require_role(NEW.pmc_id, NEW.asked_by, 'admin', 'invite a staff member');
    IF NOT EXISTS (
        SELECT 1 FROM trust_logins AS l
        WHERE l.pmc_id = NEW.pmc_id AND l.id = NEW.login_id AND l.kind = 'staff'
          AND l.disabled_at IS NULL AND trust_login_in_use(l.id)
    ) THEN
        RAISE EXCEPTION 'trust: only a staff login that signs in already waits for a second admin'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_staff_invite_request() FROM PUBLIC;
CREATE TRIGGER trust_check_staff_invite_request BEFORE INSERT ON trust_staff_invite_requests
FOR EACH ROW EXECUTE FUNCTION trust_check_staff_invite_request();

-- Another admin, signed in, approves it within seven days.
CREATE FUNCTION trust_check_staff_invite_approval() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_asked_by uuid;
    v_asked_at timestamptz;
BEGIN
    NEW.created_at := now();
    IF NEW.approved_by IS DISTINCT FROM nullif(current_setting('trust.staff_id', true), '')::uuid
    THEN
        RAISE EXCEPTION 'trust: an approval is the signed-in admin''s'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM trust_require_role(
        NEW.pmc_id, NEW.approved_by, 'admin', 'approve inviting a staff member again'
    );
    SELECT r.asked_by, r.created_at INTO v_asked_by, v_asked_at
    FROM trust_staff_invite_requests AS r WHERE r.id = NEW.request_id;
    IF v_asked_by = NEW.approved_by THEN
        RAISE EXCEPTION 'trust: another admin approves it, not the one who asked'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF v_asked_at < now() - interval '7 days' THEN
        RAISE EXCEPTION 'trust: this request is more than 7 days old: ask again'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_staff_invite_approval() FROM PUBLIC;
CREATE TRIGGER trust_check_staff_invite_approval BEFORE INSERT ON trust_staff_invite_approvals
FOR EACH ROW EXECUTE FUNCTION trust_check_staff_invite_approval();

ALTER TABLE trust_invites ADD COLUMN approval_id uuid;
ALTER TABLE trust_invites ADD CONSTRAINT trust_invites_approval_fkey
FOREIGN KEY (pmc_id, approval_id) REFERENCES trust_staff_invite_approvals (pmc_id, id) NOT VALID;
-- squawk-ignore require-concurrent-index-creation
CREATE UNIQUE INDEX trust_invites_one_per_approval ON trust_invites (approval_id)
WHERE approval_id IS NOT NULL;

-- An invite to a staff login sets its password: only an admin sends one, and one to a staff login
-- that signs in already comes of another admin's approval, the inviting admin's own.
CREATE OR REPLACE FUNCTION trust_check_staff_invite() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_named uuid := nullif(current_setting('trust.staff_id', true), '')::uuid;
BEGIN
    IF (SELECT l.kind FROM trust_logins AS l WHERE l.id = NEW.login_id) = 'staff' THEN
        PERFORM trust_require_role(NEW.pmc_id, v_named, 'admin', 'invite a staff member');
        IF v_named IS NOT NULL AND trust_login_in_use(NEW.login_id) AND NOT EXISTS (
            SELECT 1 FROM trust_staff_invite_approvals AS a
            JOIN trust_staff_invite_requests AS r ON r.id = a.request_id
            WHERE a.id = NEW.approval_id AND a.approved_by = v_named
              AND r.login_id = NEW.login_id
        ) THEN
            RAISE EXCEPTION 'trust: this staff member signs in already: inviting them again takes'
                ' a second admin''s approval'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

-- --- several logins for one tenant ---------------------------------------------------------------

-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_logins DROP CONSTRAINT trust_logins_pmc_id_tenant_id_key;
-- squawk-ignore require-concurrent-index-creation
CREATE INDEX trust_logins_by_tenant ON trust_logins (pmc_id, tenant_id)
WHERE tenant_id IS NOT NULL;

-- --- "your password was changed" ---------------------------------------------------------------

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
        SELECT 'password_changed', 1000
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
        WHEN 'password_changed' THEN num_nonnulls(tenant_id, owner_id, staff_id) = 1
            AND vendor_id IS NULL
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

-- migrate:down
SET LOCAL lock_timeout = '5s';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM trust_emails WHERE kind = 'password_changed')
        OR EXISTS (SELECT 1 FROM trust_logins WHERE tenant_id IS NOT NULL
                   GROUP BY pmc_id, tenant_id HAVING count(*) > 1)
        OR EXISTS (SELECT 1 FROM trust_login_enablings)
        OR EXISTS (SELECT 1 FROM trust_staff_invite_requests)
    THEN
        RAISE EXCEPTION 'refusing to undo logins brought back, guarded or shared by a tenant: some exist';
    END IF;
END;
$$;

-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_emails DROP CONSTRAINT trust_emails_recipient_check;
DO $$
DECLARE
    v_kinds text;
BEGIN
    SELECT string_agg(quote_literal(m[1]), ', ' ORDER BY n) INTO v_kinds
    FROM pg_constraint AS c,
         regexp_matches(pg_get_constraintdef(c.oid), '''([a-z_]+)''::text', 'g')
             WITH ORDINALITY AS r (m, n)
    WHERE c.conrelid = 'trust_emails'::regclass AND c.conname = 'trust_emails_kind_check'
      AND m[1] <> 'password_changed';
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

-- squawk-ignore require-concurrent-index-deletion
DROP INDEX trust_logins_by_tenant;
-- squawk-ignore disallowed-unique-constraint,constraint-missing-not-valid
ALTER TABLE trust_logins ADD CONSTRAINT trust_logins_pmc_id_tenant_id_key UNIQUE (pmc_id, tenant_id);

CREATE OR REPLACE FUNCTION trust_check_staff_invite() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF (SELECT l.kind FROM trust_logins AS l WHERE l.id = NEW.login_id) = 'staff' THEN
        PERFORM trust_require_role(
            NEW.pmc_id, nullif(current_setting('trust.staff_id', true), '')::uuid,
            'admin', 'invite a staff member'
        );
    END IF;
    RETURN NEW;
END;
$$;

-- squawk-ignore require-concurrent-index-deletion
DROP INDEX trust_invites_one_per_approval;
-- squawk-ignore ban-drop-column
ALTER TABLE trust_invites DROP COLUMN approval_id;
-- squawk-ignore ban-drop-table
DROP TABLE trust_staff_invite_approvals;
-- squawk-ignore ban-drop-table
DROP TABLE trust_staff_invite_requests;
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_check_staff_invite_approval();
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_check_staff_invite_request();
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_login_in_use(uuid);
DROP TRIGGER trust_check_login_enabled ON trust_logins;
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_check_login_enabled();
-- squawk-ignore ban-drop-table
DROP TABLE trust_login_enablings;
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_check_login_enabling();
