-- migrate:up
-- Removing a wrongly imported bank statement (docs/edge-cases.md P-130; the founder, 2026-11-15).
-- Staff who imported the wrong file (another account's, the wrong month) remove it and import the
-- right one. A statement is never deleted: its removal is a row.
--
--   trust_bank_statement_removals  a statement removed, once, with why and naming who. Only the
--                                  latest statement of its trust bank account not removed, while
--                                  none of its lines is in a match not undone and no approved
--                                  reconciliation covers any of its days (the trigger, under the
--                                  account's matches' and statements' locks).
--
-- Everything that reads statements leaves a removed one out: the next statement follows the last
-- one kept, a file may go in again once the statement it brought was removed (the two unique
-- constraints become the statement trigger's checks), no line of a removed statement is matched,
-- and the reconciliation worksheet, its preparation and its approval count only the statements
-- kept. Append-only and audited; the AI role reads it, as it reads the statements.

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE trust_bank_statement_removals (
    statement_id uuid PRIMARY KEY,
    pmc_id uuid NOT NULL REFERENCES trust_pmcs (pmc_id),
    reason text NOT NULL CHECK (reason ~ '\S' AND char_length(reason) <= 500),
    recorded_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (pmc_id, statement_id) REFERENCES trust_bank_statements (pmc_id, id),
    FOREIGN KEY (pmc_id, recorded_by) REFERENCES trust_staff (pmc_id, id)
);
CREATE INDEX trust_bank_statement_removals_recorded_by
ON trust_bank_statement_removals (pmc_id, recorded_by);

REVOKE ALL ON trust_bank_statement_removals FROM PUBLIC;
GRANT SELECT, INSERT ON trust_bank_statement_removals TO trust_app;
GRANT SELECT ON trust_bank_statement_removals TO trust_ai_agent;

CREATE TRIGGER trust_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON trust_bank_statement_removals
FOR EACH STATEMENT EXECUTE FUNCTION trust_refuse_ledger_rewrite();
CREATE TRIGGER trust_audit AFTER INSERT OR UPDATE OR DELETE ON trust_bank_statement_removals
FOR EACH ROW EXECUTE FUNCTION trust_audit();
CREATE TRIGGER trust_recorded_by BEFORE INSERT ON trust_bank_statement_removals
FOR EACH ROW EXECUTE FUNCTION trust_name_recorder();

-- Only the latest statement kept of its trust bank account, none of its lines matched, none of
-- its days in a period an approved reconciliation closed.
CREATE FUNCTION trust_check_bank_statement_removal() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_statement trust_bank_statements;
    v_later date;
    v_closed timestamptz;
BEGIN
    SELECT s.* INTO STRICT v_statement FROM trust_bank_statements AS s
    WHERE s.id = NEW.statement_id AND s.pmc_id = NEW.pmc_id;
    -- Matches, then statements, as an approval takes them: a match, an import or an approval of
    -- the account waits for this, and this for them.
    PERFORM pg_advisory_xact_lock(
        hashtextextended('bank matches of ' || v_statement.bank_account_id, 0)
    );
    PERFORM pg_advisory_xact_lock(
        hashtextextended('bank statements of ' || v_statement.bank_account_id, 0)
    );
    SELECT max(s.first_day) INTO v_later FROM trust_bank_statements AS s
    WHERE s.bank_account_id = v_statement.bank_account_id
      AND s.first_day > v_statement.first_day
      AND NOT EXISTS (SELECT r.statement_id FROM trust_bank_statement_removals AS r
                      WHERE r.statement_id = s.id);
    IF v_later IS NOT NULL THEN
        RAISE EXCEPTION 'trust: only the latest statement of a trust bank account is removed; '
            'remove the one from % first', v_later
            USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (
        SELECT ml.line_id FROM trust_bank_match_lines AS ml
        JOIN trust_bank_statement_lines AS l ON l.id = ml.line_id
        WHERE l.statement_id = v_statement.id
          AND NOT EXISTS (SELECT u.match_id FROM trust_bank_unmatches AS u
                          WHERE u.match_id = ml.match_id)
    ) THEN
        RAISE EXCEPTION 'trust: a line of the statement from % to % is matched to the books; '
            'undo its matches first', v_statement.first_day, v_statement.last_day
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT b.closed_through INTO v_closed FROM trust_bank_accounts AS b
    WHERE b.id = v_statement.bank_account_id;
    IF v_statement.first_day < (v_closed AT TIME ZONE 'UTC')::date THEN
        RAISE EXCEPTION 'trust: a reconciliation approved through % covers the statement from %',
            (v_closed AT TIME ZONE 'UTC')::date - 1, v_statement.first_day
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_check_bank_statement_removal() FROM PUBLIC;
CREATE TRIGGER trust_bank_statement_removal BEFORE INSERT ON trust_bank_statement_removals
FOR EACH ROW EXECUTE FUNCTION trust_check_bank_statement_removal();

-- A removed statement's lines are matched to nothing.
CREATE FUNCTION trust_refuse_matching_a_removed_line() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
BEGIN
    IF EXISTS (
        SELECT r.statement_id FROM trust_bank_statement_lines AS l
        JOIN trust_bank_statement_removals AS r ON r.statement_id = l.statement_id
        WHERE l.id = NEW.line_id
    ) THEN
        RAISE EXCEPTION 'trust: line % is on a statement that was removed', NEW.line_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION trust_refuse_matching_a_removed_line() FROM PUBLIC;
CREATE TRIGGER trust_not_removed BEFORE INSERT ON trust_bank_match_lines
FOR EACH ROW EXECUTE FUNCTION trust_refuse_matching_a_removed_line();

-- A day's statement and a file are each once among the statements kept, which the statement
-- trigger checks under the account's lock; plain indexes keep finding them quick.
ALTER TABLE trust_bank_statements
-- squawk-ignore ban-drop-constraint
DROP CONSTRAINT trust_bank_statements_bank_account_id_file_sha256_key;
ALTER TABLE trust_bank_statements
-- squawk-ignore ban-drop-constraint
DROP CONSTRAINT trust_bank_statements_bank_account_id_first_day_key;
-- squawk-ignore require-concurrent-index-creation
CREATE INDEX trust_bank_statements_account_day
ON trust_bank_statements (bank_account_id, first_day);
-- squawk-ignore require-concurrent-index-creation
CREATE INDEX trust_bank_statements_account_file
ON trust_bank_statements (bank_account_id, file_sha256);

CREATE OR REPLACE FUNCTION trust_check_bank_statement() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_last trust_bank_statements;
    v_bank trust_bank_accounts;
BEGIN
    -- Statements of one bank account wait for each other.
    PERFORM pg_advisory_xact_lock(hashtextextended('bank statements of ' || NEW.bank_account_id, 0));
    -- A statement removed (migration 20261116000410) is as if it never came in.
    SELECT s.* INTO v_last FROM trust_bank_statements AS s
    WHERE s.bank_account_id = NEW.bank_account_id
      AND NOT EXISTS (SELECT r.statement_id FROM trust_bank_statement_removals AS r
                      WHERE r.statement_id = s.id)
    ORDER BY s.last_day DESC LIMIT 1;
    IF FOUND THEN
        IF NEW.first_day <> v_last.last_day + 1 THEN
            RAISE EXCEPTION 'trust: the next statement of trust bank account % starts on %, '
                'the day after the last one ends', NEW.bank_account_id, v_last.last_day + 1
                USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.opening_balance <> v_last.closing_balance THEN
            RAISE EXCEPTION 'trust: the next statement of trust bank account % opens at %, '
                'where the last one closed, not %', NEW.bank_account_id, v_last.closing_balance,
                NEW.opening_balance
                USING ERRCODE = 'check_violation';
        END IF;
    ELSIF NEW.opening_balance <> 0 THEN
        RAISE EXCEPTION 'trust: the first statement of trust bank account % opens at 0, not %',
            NEW.bank_account_id, NEW.opening_balance
            USING ERRCODE = 'check_violation',
                  HINT = 'Bring its opening balance in as its first line.';
    END IF;
    SELECT b.* INTO v_bank FROM trust_bank_accounts AS b WHERE b.id = NEW.bank_account_id;
    IF NEW.first_day < (v_bank.closed_through AT TIME ZONE 'UTC')::date THEN
        RAISE EXCEPTION 'trust: trust bank account % is closed through %; a statement starts '
            'no earlier', NEW.bank_account_id, v_bank.closed_through
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.first_day < (v_bank.opened_at AT TIME ZONE 'UTC')::date THEN
        RAISE EXCEPTION 'trust: trust bank account % opened on %; a statement starts no earlier',
            NEW.bank_account_id, (v_bank.opened_at AT TIME ZONE 'UTC')::date
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.last_day > (now() AT TIME ZONE 'UTC')::date THEN
        RAISE EXCEPTION 'trust: a statement covers days that have come, not %', NEW.last_day
            USING ERRCODE = 'check_violation';
    END IF;
    -- A file goes in once, unless the statement it brought was removed: checked last, as the
    -- unique constraint it replaces was.
    IF EXISTS (
        SELECT s.id FROM trust_bank_statements AS s
        WHERE s.bank_account_id = NEW.bank_account_id AND s.file_sha256 = NEW.file_sha256
          AND NOT EXISTS (SELECT r.statement_id FROM trust_bank_statement_removals AS r
                          WHERE r.statement_id = s.id)
    ) THEN
        RAISE EXCEPTION 'trust: this file is imported for trust bank account % already',
            NEW.bank_account_id
            USING ERRCODE = 'unique_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION trust_report_bank_reconciliation(
    p_pmc_id uuid,
    p_bank_account_id uuid,
    p_through date
) RETURNS TABLE (line integer, item text, detail text, amount numeric)
LANGUAGE plpgsql STABLE
SET search_path = public, pg_temp
AS $$
DECLARE
    v_end timestamptz := (p_through + 1)::timestamp AT TIME ZONE 'UTC';
BEGIN
    IF NOT EXISTS (
        SELECT b.id FROM trust_bank_accounts AS b
        WHERE b.id = p_bank_account_id AND b.pmc_id = p_pmc_id
    ) THEN
        RAISE EXCEPTION 'trust: no trust bank account % in PMC %', p_bank_account_id, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (
        SELECT s.id FROM trust_bank_statements AS s
        WHERE s.bank_account_id = p_bank_account_id
          AND p_through BETWEEN s.first_day AND s.last_day
          AND NOT EXISTS (SELECT r.statement_id FROM trust_bank_statement_removals AS r
                          WHERE r.statement_id = s.id)
    ) THEN
        RAISE EXCEPTION 'trust: no statement of trust bank account % covers %',
            p_bank_account_id, p_through
            USING ERRCODE = 'invalid_parameter_value',
                  HINT = 'Import the statement first.';
    END IF;

    RETURN QUERY
    WITH moved AS (
        SELECT tr.id, tr.event_at, tr.metadata ->> 'memo' AS memo, -sum(e.amount) AS cash
        FROM trust_ledger_accounts AS t
        JOIN pgledger_entries AS e ON e.account_id = t.ledger_account_id
        JOIN pgledger_transfers AS tr ON tr.id = e.transfer_id
        WHERE t.bank_account_id = p_bank_account_id AND t.kind = 'bank_cash'
          AND tr.event_at < v_end
        GROUP BY tr.id
        HAVING sum(e.amount) <> 0
    ),
    lines AS (
        SELECT l.id, l.posted_on, l.amount, l.description, l.bank_reference, l.line_no,
               s.first_day
        FROM trust_bank_statement_lines AS l
        JOIN trust_bank_statements AS s ON s.id = l.statement_id
        WHERE s.bank_account_id = p_bank_account_id AND l.posted_on <= p_through
          AND NOT EXISTS (SELECT r.statement_id FROM trust_bank_statement_removals AS r
                          WHERE r.statement_id = s.id)
    ),
    cleared AS (
        SELECT m.id FROM trust_bank_matches AS m
        WHERE m.bank_account_id = p_bank_account_id
          AND NOT EXISTS (SELECT u.match_id FROM trust_bank_unmatches AS u
                          WHERE u.match_id = m.id)
          AND NOT EXISTS (
              SELECT ml.line_id FROM trust_bank_match_lines AS ml
              JOIN trust_bank_statement_lines AS l ON l.id = ml.line_id
              WHERE ml.match_id = m.id AND l.posted_on > p_through
          )
          AND NOT EXISTS (
              SELECT mt.transfer_id FROM trust_bank_match_transfers AS mt
              JOIN pgledger_transfers AS tr ON tr.id = mt.transfer_id
              WHERE mt.match_id = m.id AND tr.event_at >= v_end
          )
    ),
    -- Items carried over that a cleared opening match carries and no cleared match clears.
    carried AS (
        SELECT i.id, i.issued_on, i.amount, i.description, i.reference
        FROM trust_cutover_items AS i
        WHERE i.bank_account_id = p_bank_account_id
          AND EXISTS (SELECT mi.item_id FROM trust_bank_match_cutover_items AS mi
                      JOIN cleared AS c ON c.id = mi.match_id
                      WHERE mi.item_id = i.id AND mi.side = 'carried')
          AND NOT EXISTS (SELECT mi.item_id FROM trust_bank_match_cutover_items AS mi
                          JOIN cleared AS c ON c.id = mi.match_id
                          WHERE mi.item_id = i.id AND mi.side = 'cleared')
    ),
    outstanding AS (
        SELECT mv.* FROM moved AS mv
        WHERE NOT EXISTS (
            SELECT mt.transfer_id FROM trust_bank_match_transfers AS mt
            JOIN cleared AS c ON c.id = mt.match_id
            WHERE mt.transfer_id = mv.id
        )
    ),
    missing AS (
        SELECT ln.* FROM lines AS ln
        WHERE NOT EXISTS (
            SELECT ml.line_id FROM trust_bank_match_lines AS ml
            JOIN cleared AS c ON c.id = ml.match_id
            WHERE ml.line_id = ln.id
        )
    ),
    uncleared AS (
        SELECT o.cash AS amount FROM outstanding AS o
        UNION ALL
        SELECT ci.amount FROM carried AS ci
    ),
    totals AS (
        SELECT (SELECT coalesce(sum(ln.amount), 0) FROM lines AS ln) AS bank,
               (SELECT coalesce(sum(u.amount), 0) FROM uncleared AS u WHERE u.amount > 0)
                   AS in_transit,
               (SELECT coalesce(sum(u.amount), 0) FROM uncleared AS u WHERE u.amount < 0)
                   AS outstanding,
               (SELECT coalesce(sum(mv.cash), 0) FROM moved AS mv) AS book
    ),
    heads AS (
        SELECT 1 AS n, 'PMC' AS item, p.display_name AS detail, NULL::numeric AS amount
        FROM trust_pmcs AS p WHERE p.pmc_id = p_pmc_id
        UNION ALL
        SELECT 2, 'trust bank account', b.display_name || ' (' || b.kind || ')', NULL
        FROM trust_bank_accounts AS b WHERE b.id = p_bank_account_id
        UNION ALL
        SELECT 3, 'at the end of', to_char(p_through, 'YYYY-MM-DD') || ' (UTC)', NULL
        UNION ALL
        SELECT 4, 'bank balance (statements)', NULL, t.bank FROM totals AS t
        UNION ALL
        SELECT 5, 'deposits in transit', NULL, t.in_transit FROM totals AS t
        UNION ALL
        SELECT 6, 'outstanding withdrawals', NULL, t.outstanding FROM totals AS t
        UNION ALL
        SELECT 7, 'adjusted bank balance', NULL, t.bank + t.in_transit + t.outstanding
        FROM totals AS t
        UNION ALL
        SELECT 8, 'trust journal (book cash)', NULL, t.book FROM totals AS t
        UNION ALL
        SELECT 9, 'difference: adjusted bank balance - trust journal', NULL,
               t.bank + t.in_transit + t.outstanding - t.book
        FROM totals AS t
    ),
    items AS (
        SELECT CASE WHEN o.cash > 0 THEN 1 ELSE 2 END AS section,
               CASE WHEN o.cash > 0 THEN 'deposit in transit' ELSE 'outstanding withdrawal' END
                   AS item,
               to_char(o.event_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') || ' '
                   || coalesce(o.memo, '') AS detail,
               o.cash AS amount, o.event_at::text AS happened, o.id::text AS id
        FROM outstanding AS o
        UNION ALL
        SELECT CASE WHEN ci.amount > 0 THEN 1 ELSE 2 END,
               CASE WHEN ci.amount > 0 THEN 'deposit in transit' ELSE 'outstanding withdrawal'
               END,
               to_char(ci.issued_on, 'YYYY-MM-DD') || ' ' || ci.description
                   || coalesce(' (' || ci.reference || ')', '') || ', from before the cutover',
               ci.amount, ci.issued_on::text, ci.id::text
        FROM carried AS ci
        UNION ALL
        SELECT 3, 'bank line not in the books',
               to_char(ms.posted_on, 'YYYY-MM-DD') || ' ' || ms.description
                   || coalesce(' (' || ms.bank_reference || ')', ''),
               ms.amount, ms.posted_on::text, ms.first_day::text || lpad(ms.line_no::text, 6, '0')
        FROM missing AS ms
    )
    SELECT h.n, h.item, h.detail, h.amount FROM heads AS h
    UNION ALL
    SELECT 9 + row_number() OVER (
               ORDER BY i.section, i.happened COLLATE "C", i.detail COLLATE "C", i.id COLLATE "C"
           )::integer,
           i.item, i.detail, i.amount
    FROM items AS i
    ORDER BY 1;
END;
$$;

CREATE OR REPLACE FUNCTION trust_prepare_bank_reconciliation(
    p_pmc_id uuid,
    p_bank_account_id uuid,
    p_through date
) RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_staff uuid := nullif(current_setting('trust.staff_id', true), '')::uuid;
    v_start timestamptz;
    v_figures numeric[];
    v_id uuid;
BEGIN
    IF v_staff IS NULL THEN
        RAISE EXCEPTION 'trust: name the staff member who prepares the reconciliation'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT coalesce(b.closed_through, b.opened_at, (
               SELECT min(s.first_day)::timestamp AT TIME ZONE 'UTC'
               FROM trust_bank_statements AS s WHERE s.bank_account_id = b.id
                 AND NOT EXISTS (SELECT r.statement_id FROM trust_bank_statement_removals AS r
                                 WHERE r.statement_id = s.id)
           ))
    INTO v_start
    FROM trust_bank_accounts AS b WHERE b.id = p_bank_account_id AND b.pmc_id = p_pmc_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trust: no trust bank account % in PMC %', p_bank_account_id, p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF (p_through + 1)::timestamp AT TIME ZONE 'UTC' <= v_start THEN
        RAISE EXCEPTION 'trust: the next period of trust bank account % starts at %',
            p_bank_account_id, v_start
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF (p_through + 1)::timestamp AT TIME ZONE 'UTC' > now() THEN
        RAISE EXCEPTION 'trust: % has not ended yet', p_through
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    -- The bank balance, the book cash and the difference.
    SELECT array_agg(r.amount ORDER BY r.line) INTO v_figures
    FROM trust_report_bank_reconciliation(p_pmc_id, p_bank_account_id, p_through) AS r
    WHERE r.line IN (4, 8, 9);
    IF v_figures[3] <> 0 THEN
        RAISE EXCEPTION 'trust: lines of trust bank account % come to % that the books lack '
            'by the end of %', p_bank_account_id, v_figures[3], p_through
            USING ERRCODE = 'check_violation',
                  HINT = 'Record them in the books and match them first.';
    END IF;
    INSERT INTO trust_reconciliation_preparations (
        pmc_id, bank_account_id, through, bank_balance, book_cash, prepared_by
    ) VALUES (p_pmc_id, p_bank_account_id, p_through, v_figures[1], v_figures[2], v_staff)
    RETURNING id INTO v_id;
    RETURN v_id;
END;
$$;

CREATE OR REPLACE FUNCTION trust_approve_bank_reconciliation(p_pmc_id uuid, p_preparation_id uuid) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_staff uuid := nullif(current_setting('trust.staff_id', true), '')::uuid;
    v_prepared trust_reconciliation_preparations;
    v_bank trust_bank_accounts;
    v_start timestamptz;
    v_figures numeric[];
BEGIN
    SELECT p.* INTO v_prepared FROM trust_reconciliation_preparations AS p
    WHERE p.id = p_preparation_id AND p.pmc_id = p_pmc_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trust: no reconciliation prepared as % in PMC %', p_preparation_id,
            p_pmc_id
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF v_staff IS NULL THEN
        RAISE EXCEPTION 'trust: name the staff member who approves the reconciliation'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF v_staff = v_prepared.prepared_by THEN
        RAISE EXCEPTION 'trust: the staff member who prepared a reconciliation does not approve it'
            USING ERRCODE = 'insufficient_privilege',
                  HINT = 'Another staff member who holds the approve role approves it.';
    END IF;
    v_bank := trust_lock_bank_matches(p_pmc_id, v_prepared.bank_account_id);
    -- Matches and statements of the account wait for this (trust_approve_reconciliation then
    -- holds postings off).
    PERFORM pg_advisory_xact_lock(hashtextextended('bank statements of ' || v_bank.id, 0));
    IF EXISTS (
        SELECT p.id FROM trust_reconciliation_preparations AS p
        WHERE p.bank_account_id = v_bank.id AND p.created_at > v_prepared.created_at
    ) THEN
        RAISE EXCEPTION 'trust: trust bank account % was prepared again since; approve the '
            'latest', v_bank.id
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT coalesce(b.closed_through, b.opened_at, (
               SELECT min(s.first_day)::timestamp AT TIME ZONE 'UTC'
               FROM trust_bank_statements AS s WHERE s.bank_account_id = b.id
                 AND NOT EXISTS (SELECT r.statement_id FROM trust_bank_statement_removals AS r
                                 WHERE r.statement_id = s.id)
           ))
    INTO v_start
    FROM trust_bank_accounts AS b WHERE b.id = v_bank.id;
    IF v_start >= (v_prepared.through + 1)::timestamp AT TIME ZONE 'UTC' THEN
        RAISE EXCEPTION 'trust: trust bank account % is approved through % already', v_bank.id,
            v_prepared.through
            USING ERRCODE = 'check_violation';
    END IF;
    -- Money received that is no one's yet can't stand in a month that is signed off: apply it
    -- to a lease or refund it first (migration 20261106000240).
    IF EXISTS (
        SELECT 1 FROM trust_ledger_accounts AS t
        JOIN pgledger_accounts AS a ON a.id = t.ledger_account_id
        WHERE t.bank_account_id = v_bank.id AND t.kind = 'unapplied_cash' AND a.balance <> 0
    ) THEN
        RAISE EXCEPTION 'trust: % of unapplied cash is held in this trust bank account: apply it '
            'to a lease or refund it before approving',
            (SELECT to_char(sum(a.balance), 'FM$999,999,990.00')
             FROM trust_ledger_accounts AS t
             JOIN pgledger_accounts AS a ON a.id = t.ledger_account_id
             WHERE t.bank_account_id = v_bank.id AND t.kind = 'unapplied_cash')
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT array_agg(r.amount ORDER BY r.line) INTO v_figures
    FROM trust_report_bank_reconciliation(p_pmc_id, v_bank.id, v_prepared.through) AS r
    WHERE r.line IN (4, 8, 9);
    -- (The bank balance through the day can't have changed: its statements are whole and
    -- append-only.)
    IF v_figures[2] <> v_prepared.book_cash THEN
        RAISE EXCEPTION 'trust: the books through % changed since they were prepared: % '
            '(prepared %)', v_prepared.through, v_figures[2], v_prepared.book_cash
            USING ERRCODE = 'check_violation',
                  HINT = 'Prepare it again.';
    END IF;
    IF v_figures[3] <> 0 THEN
        RAISE EXCEPTION 'trust: lines of trust bank account % come to % that the books lack '
            'by the end of %', v_bank.id, v_figures[3], v_prepared.through
            USING ERRCODE = 'check_violation',
                  HINT = 'Record them in the books and match them first.';
    END IF;
    RETURN trust_approve_reconciliation(
        p_pmc_id, v_bank.id, v_start,
        (v_prepared.through + 1)::timestamp AT TIME ZONE 'UTC', v_figures[1],
        (SELECT s.display_name FROM trust_staff AS s WHERE s.id = v_prepared.prepared_by),
        (SELECT s.display_name FROM trust_staff AS s WHERE s.id = v_staff)
    );
END;
$$;


-- migrate:down
DO $$
BEGIN
    RAISE EXCEPTION 'statement_removals cannot be rolled back: removed statements are records';
END;
$$;
