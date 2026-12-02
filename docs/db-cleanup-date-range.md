# Date-range cleanup for `apt_qli`

Deletes all entries created within a given date range, across these 12 tables only:
`distro_table, lava_job, lava_suite, lava_test_case, pull_request, qt_job_log_status, qt_testcase_log, sync_log, sync_progress, target, test_result, workflow_run`.

Anchors:
- PR/workflow branch (`workflow_run`, `distro_table`, `test_result`, `pull_request`) is anchored on `workflow_run.created_at`.
- LAVA branch (`lava_job`, `lava_suite`, `lava_test_case`, `qt_job_log_status`, `qt_testcase_log`) is anchored on `lava_job.created_at`. The `qt_*` tables have no FK to `lava_job`, so they're cascaded by matching `job_id` against jobs being deleted — not by their own `fetched_at` — so no orphan logs are left behind for a deleted job.
- `sync_log` / `sync_progress` use their own `started_at` (real `TIMESTAMP` columns, independent bookkeeping window).
- `target` has no timestamp column at all. It's cleaned as a pure orphan check (no referencing `test_result` left), not date-scoped — the table only has ~25 rows, so this is low risk, but note it can also remove orphans unrelated to this run's range.

Only `@start_date` / `@end_date` need to change between runs. Range is half-open: `>= start AND < end`.

**FK note:** `premerge_axiom_result.run_id → workflow_run.run_id` and `test_analysis.job_id → lava_job.job_id` are real foreign keys, even though those two tables aren't in the 12-table cleanup list. MySQL refuses to delete a `workflow_run`/`lava_job` row while a child row still references it (`Error 1451`). The delete block removes the matching rows from these two tables first — not because they're in scope, but because the FK forces it.

**Why snapshot tables.** `lava_suite`/`lava_test_case`/`test_result`/`qt_job_log_status`/`qt_testcase_log` have no timestamp of their own — they're only ever reachable by joining to their parent (`lava_job`/`workflow_run`/`distro_table`). Once that parent row is deleted, you can no longer re-derive "which ids were in range" to check leftovers — a plain `LEFT JOIN parent ... WHERE parent.id IS NULL` after the fact just finds *every* pre-existing orphan (there are many, e.g. `qt_job_log_status` has 143k rows against only ~10k `lava_job` rows historically), not ones caused by this run. So step 0 snapshots the exact ids being targeted into small real tables *before* anything is deleted, and steps 1–3 all reference those same snapshots — dry run, delete, and leftover check are guaranteed to agree on the same row set.

Run steps 0 → 1 → 2 → 3 in the same database session/connection (same tab in your SQL client) without disconnecting, since steps 1–3 depend on the snapshot tables and session variables created in step 0.

## Complete script (copy-paste as-is, run all at once)

```sql
USE apt_qli;

-- ═══ 0. SNAPSHOT ═══

SET @start_date = '2026-11-29 19:00:00';  -- IST, inclusive
SET @end_date   = '2026-12-01 19:00:00';  -- IST, exclusive

SET @start_iso = CONCAT(REPLACE(@start_date, ' ', 'T'), '+05:30');
SET @end_iso   = CONCAT(REPLACE(@end_date,   ' ', 'T'), '+05:30');

DROP TABLE IF EXISTS _cleanup_run_ids;
DROP TABLE IF EXISTS _cleanup_job_ids;
DROP TABLE IF EXISTS _cleanup_distro_ids;
DROP TABLE IF EXISTS _cleanup_suite_ids;

CREATE TABLE _cleanup_run_ids (run_id BIGINT PRIMARY KEY);
INSERT INTO _cleanup_run_ids
SELECT run_id FROM apt_qli.workflow_run
WHERE created_at >= @start_iso AND created_at < @end_iso;

CREATE TABLE _cleanup_job_ids (job_id BIGINT PRIMARY KEY);
INSERT INTO _cleanup_job_ids
SELECT job_id FROM apt_qli.lava_job
WHERE created_at >= @start_iso AND created_at < @end_iso;

CREATE TABLE _cleanup_distro_ids (id INT PRIMARY KEY);
INSERT INTO _cleanup_distro_ids
SELECT id FROM apt_qli.distro_table
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids);

CREATE TABLE _cleanup_suite_ids (id INT PRIMARY KEY);
INSERT INTO _cleanup_suite_ids
SELECT id FROM apt_qli.lava_suite
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

SELECT 'runs' AS snapshot, COUNT(*) FROM _cleanup_run_ids
UNION ALL SELECT 'jobs', COUNT(*) FROM _cleanup_job_ids
UNION ALL SELECT 'distro_rows', COUNT(*) FROM _cleanup_distro_ids
UNION ALL SELECT 'suite_rows', COUNT(*) FROM _cleanup_suite_ids;

-- ═══ 1. DRY RUN (counts only) ═══

SELECT 'test_result' AS tbl, COUNT(*) AS would_delete
FROM apt_qli.test_result
WHERE distro_table_id IN (SELECT id FROM _cleanup_distro_ids)

UNION ALL
SELECT 'distro_table', COUNT(*)
FROM apt_qli.distro_table
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids)

UNION ALL
SELECT 'premerge_axiom_result (FK, not in scope)', COUNT(*)
FROM apt_qli.premerge_axiom_result
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids)

UNION ALL
SELECT 'workflow_run', COUNT(*)
FROM apt_qli.workflow_run
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids)

UNION ALL
SELECT 'pull_request', COUNT(*)
FROM apt_qli.pull_request pr
LEFT JOIN apt_qli.workflow_run wr ON wr.pr_number = pr.pr_number
WHERE pr.created_at >= @start_iso AND pr.created_at < @end_iso
  AND wr.run_id IS NULL

UNION ALL
SELECT 'lava_test_case', COUNT(*)
FROM apt_qli.lava_test_case
WHERE suite_id IN (SELECT id FROM _cleanup_suite_ids)

UNION ALL
SELECT 'lava_suite', COUNT(*)
FROM apt_qli.lava_suite
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'qt_testcase_log', COUNT(*)
FROM apt_qli.qt_testcase_log
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'qt_job_log_status', COUNT(*)
FROM apt_qli.qt_job_log_status
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'test_analysis (FK, not in scope)', COUNT(*)
FROM apt_qli.test_analysis
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'lava_job', COUNT(*)
FROM apt_qli.lava_job
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'target (orphans)', COUNT(*)
FROM apt_qli.target t
LEFT JOIN apt_qli.test_result tr ON tr.target_id = t.id
WHERE tr.id IS NULL

UNION ALL
SELECT 'sync_log', COUNT(*)
FROM apt_qli.sync_log
WHERE started_at >= @start_date AND started_at < @end_date

UNION ALL
SELECT 'sync_progress', COUNT(*)
FROM apt_qli.sync_progress
WHERE started_at >= @start_date AND started_at < @end_date;

-- ═══ 2. DELETE ═══
-- Check the dry-run counts above before letting this part run.

SET SQL_SAFE_UPDATES = 0;

START TRANSACTION;

DELETE FROM apt_qli.test_result
WHERE distro_table_id IN (SELECT id FROM _cleanup_distro_ids);

DELETE FROM apt_qli.distro_table
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids);

DELETE FROM apt_qli.premerge_axiom_result
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids);

DELETE FROM apt_qli.workflow_run
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids);

DELETE pr FROM apt_qli.pull_request pr
LEFT JOIN apt_qli.workflow_run wr ON wr.pr_number = pr.pr_number
WHERE pr.created_at >= @start_iso AND pr.created_at < @end_iso
  AND wr.run_id IS NULL;

DELETE FROM apt_qli.lava_test_case
WHERE suite_id IN (SELECT id FROM _cleanup_suite_ids);

DELETE FROM apt_qli.lava_suite
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

DELETE FROM apt_qli.qt_testcase_log
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

DELETE FROM apt_qli.qt_job_log_status
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

DELETE FROM apt_qli.test_analysis
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

DELETE FROM apt_qli.lava_job
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

DELETE t FROM apt_qli.target t
LEFT JOIN apt_qli.test_result tr ON tr.target_id = t.id
WHERE tr.id IS NULL;

DELETE FROM apt_qli.sync_log
WHERE started_at >= @start_date AND started_at < @end_date;

DELETE FROM apt_qli.sync_progress
WHERE started_at >= @start_date AND started_at < @end_date;

COMMIT;

SET SQL_SAFE_UPDATES = 1;

-- ═══ 3. LEFTOVER CHECK (every row should be 0) ═══

SELECT 'workflow_run' AS tbl, COUNT(*) AS leftover
FROM apt_qli.workflow_run
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids)

UNION ALL
SELECT 'premerge_axiom_result', COUNT(*)
FROM apt_qli.premerge_axiom_result
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids)

UNION ALL
SELECT 'distro_table', COUNT(*)
FROM apt_qli.distro_table
WHERE id IN (SELECT id FROM _cleanup_distro_ids)

UNION ALL
SELECT 'test_result', COUNT(*)
FROM apt_qli.test_result
WHERE distro_table_id IN (SELECT id FROM _cleanup_distro_ids)

UNION ALL
SELECT 'pull_request', COUNT(*)
FROM apt_qli.pull_request pr
LEFT JOIN apt_qli.workflow_run wr ON wr.pr_number = pr.pr_number
WHERE pr.created_at >= @start_iso AND pr.created_at < @end_iso
  AND wr.run_id IS NULL

UNION ALL
SELECT 'lava_job', COUNT(*)
FROM apt_qli.lava_job
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'test_analysis', COUNT(*)
FROM apt_qli.test_analysis
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'lava_suite', COUNT(*)
FROM apt_qli.lava_suite
WHERE id IN (SELECT id FROM _cleanup_suite_ids)

UNION ALL
SELECT 'lava_test_case', COUNT(*)
FROM apt_qli.lava_test_case
WHERE suite_id IN (SELECT id FROM _cleanup_suite_ids)

UNION ALL
SELECT 'qt_job_log_status', COUNT(*)
FROM apt_qli.qt_job_log_status
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'qt_testcase_log', COUNT(*)
FROM apt_qli.qt_testcase_log
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'target (orphans)', COUNT(*)
FROM apt_qli.target t
LEFT JOIN apt_qli.test_result tr ON tr.target_id = t.id
WHERE tr.id IS NULL

UNION ALL
SELECT 'sync_log', COUNT(*)
FROM apt_qli.sync_log
WHERE started_at >= @start_date AND started_at < @end_date

UNION ALL
SELECT 'sync_progress', COUNT(*)
FROM apt_qli.sync_progress
WHERE started_at >= @start_date AND started_at < @end_date;

-- ═══ 4. CLEANUP ═══
-- Only run this after confirming every row above reads 0.

DROP TABLE IF EXISTS _cleanup_run_ids;
DROP TABLE IF EXISTS _cleanup_job_ids;
DROP TABLE IF EXISTS _cleanup_distro_ids;
DROP TABLE IF EXISTS _cleanup_suite_ids;
```

The step-by-step breakdown below is the same script split into pieces, kept for reference/troubleshooting.

## 0. Snapshot the target ids (run once per cleanup)

```sql
USE apt_qli;

SET @start_date = '2026-09-29 19:00:00';  -- IST, inclusive  <-- only line to edit
SET @end_date   = '2026-10-05 00:00:00';  -- IST, exclusive  <-- only line to edit

SET @start_iso = CONCAT(REPLACE(@start_date, ' ', 'T'), '+05:30');
SET @end_iso   = CONCAT(REPLACE(@end_date,   ' ', 'T'), '+05:30');

DROP TABLE IF EXISTS _cleanup_run_ids;
DROP TABLE IF EXISTS _cleanup_job_ids;
DROP TABLE IF EXISTS _cleanup_distro_ids;
DROP TABLE IF EXISTS _cleanup_suite_ids;

CREATE TABLE _cleanup_run_ids (run_id BIGINT PRIMARY KEY);
INSERT INTO _cleanup_run_ids
SELECT run_id FROM apt_qli.workflow_run
WHERE created_at >= @start_iso AND created_at < @end_iso;

CREATE TABLE _cleanup_job_ids (job_id BIGINT PRIMARY KEY);
INSERT INTO _cleanup_job_ids
SELECT job_id FROM apt_qli.lava_job
WHERE created_at >= @start_iso AND created_at < @end_iso;

CREATE TABLE _cleanup_distro_ids (id INT PRIMARY KEY);
INSERT INTO _cleanup_distro_ids
SELECT id FROM apt_qli.distro_table
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids);

CREATE TABLE _cleanup_suite_ids (id INT PRIMARY KEY);
INSERT INTO _cleanup_suite_ids
SELECT id FROM apt_qli.lava_suite
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

SELECT 'runs' AS snapshot, COUNT(*) FROM _cleanup_run_ids
UNION ALL SELECT 'jobs', COUNT(*) FROM _cleanup_job_ids
UNION ALL SELECT 'distro_rows', COUNT(*) FROM _cleanup_distro_ids
UNION ALL SELECT 'suite_rows', COUNT(*) FROM _cleanup_suite_ids;
```

## 1. Dry run (counts only — run this before deleting)

```sql
-- A. PR / workflow branch
SELECT 'test_result' AS tbl, COUNT(*) AS would_delete
FROM apt_qli.test_result
WHERE distro_table_id IN (SELECT id FROM _cleanup_distro_ids)

UNION ALL
SELECT 'distro_table', COUNT(*)
FROM apt_qli.distro_table
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids)

UNION ALL
SELECT 'premerge_axiom_result (FK, not in scope)', COUNT(*)
FROM apt_qli.premerge_axiom_result
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids)

UNION ALL
SELECT 'workflow_run', COUNT(*)
FROM apt_qli.workflow_run
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids)

UNION ALL
SELECT 'pull_request', COUNT(*)
FROM apt_qli.pull_request pr
LEFT JOIN apt_qli.workflow_run wr ON wr.pr_number = pr.pr_number
WHERE pr.created_at >= @start_iso AND pr.created_at < @end_iso
  AND wr.run_id IS NULL

-- B. LAVA branch
UNION ALL
SELECT 'lava_test_case', COUNT(*)
FROM apt_qli.lava_test_case
WHERE suite_id IN (SELECT id FROM _cleanup_suite_ids)

UNION ALL
SELECT 'lava_suite', COUNT(*)
FROM apt_qli.lava_suite
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'qt_testcase_log', COUNT(*)
FROM apt_qli.qt_testcase_log
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'qt_job_log_status', COUNT(*)
FROM apt_qli.qt_job_log_status
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'test_analysis (FK, not in scope)', COUNT(*)
FROM apt_qli.test_analysis
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'lava_job', COUNT(*)
FROM apt_qli.lava_job
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

-- C. lookup table
UNION ALL
SELECT 'target (orphans)', COUNT(*)
FROM apt_qli.target t
LEFT JOIN apt_qli.test_result tr ON tr.target_id = t.id
WHERE tr.id IS NULL

-- D. scheduler audit logs
UNION ALL
SELECT 'sync_log', COUNT(*)
FROM apt_qli.sync_log
WHERE started_at >= @start_date AND started_at < @end_date

UNION ALL
SELECT 'sync_progress', COUNT(*)
FROM apt_qli.sync_progress
WHERE started_at >= @start_date AND started_at < @end_date;
```

Compare these counts against what you expect before running the real deletes.

## 2. Delete

```sql
SET SQL_SAFE_UPDATES = 0;

START TRANSACTION;

-- ═════════════ A. PR / WORKFLOW BRANCH ═════════════

DELETE FROM apt_qli.test_result
WHERE distro_table_id IN (SELECT id FROM _cleanup_distro_ids);

DELETE FROM apt_qli.distro_table
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids);

-- required by FK premerge_axiom_result.run_id -> workflow_run.run_id (not in the 12-table scope)
DELETE FROM apt_qli.premerge_axiom_result
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids);

DELETE FROM apt_qli.workflow_run
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids);

-- only PRs with NO remaining workflow_run child
DELETE pr FROM apt_qli.pull_request pr
LEFT JOIN apt_qli.workflow_run wr ON wr.pr_number = pr.pr_number
WHERE pr.created_at >= @start_iso AND pr.created_at < @end_iso
  AND wr.run_id IS NULL;

-- ═════════════ B. LAVA BRANCH ═════════════

DELETE FROM apt_qli.lava_test_case
WHERE suite_id IN (SELECT id FROM _cleanup_suite_ids);

DELETE FROM apt_qli.lava_suite
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

-- cascade by job_id, not qt_*'s own fetched_at — no FK exists, so this avoids orphan logs
DELETE FROM apt_qli.qt_testcase_log
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

DELETE FROM apt_qli.qt_job_log_status
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

-- required by FK test_analysis.job_id -> lava_job.job_id (not in the 12-table scope)
DELETE FROM apt_qli.test_analysis
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

DELETE FROM apt_qli.lava_job
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids);

-- ═════════════ C. LOOKUP TABLE ═════════════
-- orphan cleanup only — target has no timestamp column, not date-scoped
DELETE t FROM apt_qli.target t
LEFT JOIN apt_qli.test_result tr ON tr.target_id = t.id
WHERE tr.id IS NULL;

-- ═════════════ D. SCHEDULER AUDIT LOGS (own TIMESTAMP columns) ═════════════

DELETE FROM apt_qli.sync_log
WHERE started_at >= @start_date AND started_at < @end_date;

DELETE FROM apt_qli.sync_progress
WHERE started_at >= @start_date AND started_at < @end_date;

COMMIT;

SET SQL_SAFE_UPDATES = 1;
```

## 3. Leftover check (run after COMMIT — every row should be 0)

```sql
SELECT 'workflow_run' AS tbl, COUNT(*) AS leftover
FROM apt_qli.workflow_run
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids)

UNION ALL
SELECT 'premerge_axiom_result', COUNT(*)
FROM apt_qli.premerge_axiom_result
WHERE run_id IN (SELECT run_id FROM _cleanup_run_ids)

UNION ALL
SELECT 'distro_table', COUNT(*)
FROM apt_qli.distro_table
WHERE id IN (SELECT id FROM _cleanup_distro_ids)

UNION ALL
SELECT 'test_result', COUNT(*)
FROM apt_qli.test_result
WHERE distro_table_id IN (SELECT id FROM _cleanup_distro_ids)

UNION ALL
SELECT 'pull_request', COUNT(*)
FROM apt_qli.pull_request pr
LEFT JOIN apt_qli.workflow_run wr ON wr.pr_number = pr.pr_number
WHERE pr.created_at >= @start_iso AND pr.created_at < @end_iso
  AND wr.run_id IS NULL

UNION ALL
SELECT 'lava_job', COUNT(*)
FROM apt_qli.lava_job
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'test_analysis', COUNT(*)
FROM apt_qli.test_analysis
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'lava_suite', COUNT(*)
FROM apt_qli.lava_suite
WHERE id IN (SELECT id FROM _cleanup_suite_ids)

UNION ALL
SELECT 'lava_test_case', COUNT(*)
FROM apt_qli.lava_test_case
WHERE suite_id IN (SELECT id FROM _cleanup_suite_ids)

UNION ALL
SELECT 'qt_job_log_status', COUNT(*)
FROM apt_qli.qt_job_log_status
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'qt_testcase_log', COUNT(*)
FROM apt_qli.qt_testcase_log
WHERE job_id IN (SELECT job_id FROM _cleanup_job_ids)

UNION ALL
SELECT 'target (orphans)', COUNT(*)
FROM apt_qli.target t
LEFT JOIN apt_qli.test_result tr ON tr.target_id = t.id
WHERE tr.id IS NULL

UNION ALL
SELECT 'sync_log', COUNT(*)
FROM apt_qli.sync_log
WHERE started_at >= @start_date AND started_at < @end_date

UNION ALL
SELECT 'sync_progress', COUNT(*)
FROM apt_qli.sync_progress
WHERE started_at >= @start_date AND started_at < @end_date;
```

Once every row reads 0, drop the snapshot tables:

```sql
DROP TABLE IF EXISTS _cleanup_run_ids;
DROP TABLE IF EXISTS _cleanup_job_ids;
DROP TABLE IF EXISTS _cleanup_distro_ids;
DROP TABLE IF EXISTS _cleanup_suite_ids;
```
