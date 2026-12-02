-- migrate:up
-- Backups that fail reach the admins (docs/edge-cases.md H-031; the founder, 11/15).
--
--   trust_backup_runs   each daily backup's result, one row per company the database holds:
--                       whether its dump was made and read back, and in words what failed. The
--                       self-host install's backup service writes it (scripts/backup-daily.sh, as
--                       the database's owner it dumps with, over psql), so the app reads what it
--                       could never see from its own container. Append-only, audited.
--
-- A company with rows and none good in the last 26 hours is shown so to its admins on the
-- Dashboard, and while the server sends email each admin is emailed once a day ('backup_failing',
-- a new kind of admin alert; the nightly run). A server with no backup service (hosted, whose
-- backups are its database host's, or one not set up) has no rows and says nothing. trust_app
-- only reads it; the AI role never does.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE trust_backup_runs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    ok boolean NOT NULL,
    detail text NOT NULL CHECK (length(detail) BETWEEN 1 AND 1000),
    finished_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX trust_backup_runs_pmc ON trust_backup_runs (pmc_id, finished_at);

REVOKE ALL ON trust_backup_runs FROM PUBLIC;
GRANT SELECT ON trust_backup_runs TO trust_app;

CREATE TRIGGER trust_append_only BEFORE DELETE OR UPDATE OR TRUNCATE ON trust_backup_runs
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR DELETE OR UPDATE ON trust_backup_runs
FOR EACH ROW EXECUTE FUNCTION trust_audit();

-- Every alert already there is one of the kinds before, so the constraint is added without
-- reading the table, as migration 20261115000400 added its kind.
-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_admin_alerts DROP CONSTRAINT trust_admin_alerts_kind_check;
ALTER TABLE trust_admin_alerts ADD CONSTRAINT trust_admin_alerts_kind_check CHECK (
    kind IN ('nightly_failed', 'deliveries_failing', 'payment_reports_refused', 'backup_failing')
) NOT VALID;

-- migrate:down
SET LOCAL lock_timeout = '5s';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM trust_admin_alerts WHERE kind = 'backup_failing') THEN
        RAISE EXCEPTION 'refusing to undo backup alerts: admins were told of failed backups';
    END IF;
END;
$$;
-- squawk-ignore ban-drop-constraint
ALTER TABLE trust_admin_alerts DROP CONSTRAINT trust_admin_alerts_kind_check;
ALTER TABLE trust_admin_alerts ADD CONSTRAINT trust_admin_alerts_kind_check CHECK (
    kind IN ('nightly_failed', 'deliveries_failing', 'payment_reports_refused')
) NOT VALID;

-- squawk-ignore ban-drop-table
DROP TABLE trust_backup_runs;
