-- migrate:up
-- Commercial leases and the day a deposit's return deadline counts from (the founder, 11/15,
-- for commercial real estate companies; docs/edge-cases.md D-129; docs/law.md).
--
-- A property's use, residential or commercial, from a day (`trust_property_uses`: append-only,
-- the latest from a day not after it holding, naming who; residential with none on file,
-- `trust_property_use`). A lease is commercial when its property is on the lease's last day.
--
-- A commercial lease sets its own terms: residential deposit statutes don't reach it in most
-- states (NOT VERIFIED per state). Its deposit return days are its own
-- (`trust_lease_deposit_return_days`: append-only, the latest holding, naming who), counted from
-- its last day.
--
-- A residential lease keeps the strictest rule found (14 days, 10 while it owes nothing), counted
-- from the day its tenants actually left, as New York counts: the earliest of its last day, the
-- day staff record they vacated at Move-out's end (`trust_lease_vacate_days`: append-only, the
-- latest holding, naming who; within the lease and not after the company's day) and the last day
-- of the latest notice to move out once it has passed. src/pms/api/moveout.py works the deadline
-- out from these rows; nothing here moves money. The AI role reads all three tables.

-- On a live database, give up rather than queue behind a long transaction while holding locks.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE trust_property_uses (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    property_id uuid NOT NULL,
    use text NOT NULL CHECK (use IN ('residential', 'commercial')),
    starts_on date NOT NULL,
    recorded_by uuid,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (pmc_id, property_id) REFERENCES trust_properties (pmc_id, id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_property_uses_property
ON trust_property_uses (pmc_id, property_id, starts_on, created_at);
CREATE INDEX trust_property_uses_recorded_by ON trust_property_uses (pmc_id, recorded_by);

CREATE TRIGGER trust_recorded_by BEFORE INSERT ON trust_property_uses
FOR EACH ROW EXECUTE FUNCTION trust_name_recorder();
CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_property_uses
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_property_uses
FOR EACH ROW EXECUTE FUNCTION trust_audit();

REVOKE ALL ON trust_property_uses FROM PUBLIC;
GRANT SELECT, INSERT ON trust_property_uses TO trust_app;
GRANT SELECT ON trust_property_uses TO trust_ai_agent;

-- A property's use on a day: the latest row from a day not after it, residential with none.
CREATE FUNCTION trust_property_use(p_property_id uuid, p_day date)
RETURNS text
LANGUAGE sql STABLE
SET search_path = public, pg_temp
AS $$
    SELECT coalesce(
        (SELECT u.use FROM trust_property_uses AS u
         WHERE u.property_id = p_property_id AND u.starts_on <= p_day
         ORDER BY u.starts_on DESC, u.created_at DESC, u.id DESC
         LIMIT 1),
        'residential'
    );
$$;
REVOKE ALL ON FUNCTION trust_property_use(uuid, date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trust_property_use(uuid, date) TO trust_app;

CREATE TABLE trust_lease_deposit_return_days (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    lease_id uuid NOT NULL,
    return_days bigint NOT NULL CHECK (return_days BETWEEN 0 AND 365),
    recorded_by uuid,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (pmc_id, lease_id) REFERENCES trust_leases (pmc_id, id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_lease_deposit_return_days_lease
ON trust_lease_deposit_return_days (pmc_id, lease_id, created_at);
CREATE INDEX trust_lease_deposit_return_days_recorded_by
ON trust_lease_deposit_return_days (pmc_id, recorded_by);

CREATE TRIGGER trust_recorded_by BEFORE INSERT ON trust_lease_deposit_return_days
FOR EACH ROW EXECUTE FUNCTION trust_name_recorder();
CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_lease_deposit_return_days
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_lease_deposit_return_days
FOR EACH ROW EXECUTE FUNCTION trust_audit();

REVOKE ALL ON trust_lease_deposit_return_days FROM PUBLIC;
GRANT SELECT, INSERT ON trust_lease_deposit_return_days TO trust_app;
GRANT SELECT ON trust_lease_deposit_return_days TO trust_ai_agent;

CREATE TABLE trust_lease_vacate_days (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    lease_id uuid NOT NULL,
    vacated_on date NOT NULL,
    recorded_by uuid,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (pmc_id, lease_id) REFERENCES trust_leases (pmc_id, id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_lease_vacate_days_lease
ON trust_lease_vacate_days (pmc_id, lease_id, created_at);
CREATE INDEX trust_lease_vacate_days_recorded_by ON trust_lease_vacate_days (pmc_id, recorded_by);

-- The day the tenants left is a day of the lease that has come: on or after its first day and
-- not after the company's day.
CREATE FUNCTION trust_check_vacate_day()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_starts date;
BEGIN
    SELECT l.starts_on INTO v_starts FROM trust_leases AS l WHERE l.id = NEW.lease_id;
    IF NEW.vacated_on < v_starts THEN
        RAISE EXCEPTION 'trust: the tenants left on or after the lease''s first day'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.vacated_on > trust_pmc_day(NEW.pmc_id) THEN
        RAISE EXCEPTION 'trust: the day the tenants left has come, not a later one'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_vacate_day() FROM PUBLIC;

CREATE TRIGGER trust_check_vacate_day BEFORE INSERT ON trust_lease_vacate_days
FOR EACH ROW EXECUTE FUNCTION trust_check_vacate_day();
CREATE TRIGGER trust_recorded_by BEFORE INSERT ON trust_lease_vacate_days
FOR EACH ROW EXECUTE FUNCTION trust_name_recorder();
CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_lease_vacate_days
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_lease_vacate_days
FOR EACH ROW EXECUTE FUNCTION trust_audit();

REVOKE ALL ON trust_lease_vacate_days FROM PUBLIC;
GRANT SELECT, INSERT ON trust_lease_vacate_days TO trust_app;
GRANT SELECT ON trust_lease_vacate_days TO trust_ai_agent;

-- migrate:down
-- squawk-ignore ban-drop-table
DROP TABLE trust_lease_vacate_days;
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_check_vacate_day();
-- squawk-ignore ban-drop-table
DROP TABLE trust_lease_deposit_return_days;
-- squawk-ignore ban-drop-function
DROP FUNCTION trust_property_use(uuid, date);
-- squawk-ignore ban-drop-table
DROP TABLE trust_property_uses;
