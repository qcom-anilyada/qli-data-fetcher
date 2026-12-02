from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .config import IST, Settings, parse_instant
from .models import WorkflowData


# SQLite's CURRENT_TIMESTAMP is UTC, while the MySQL destination's server clock
# is IST and every timestamp it stores carries "+05:30". A staging row must not
# read 5h30m behind the production row it mirrors, so the bookkeeping defaults
# use the same instant and the same suffix.
SQLITE_NOW_IST = "(strftime('%Y-%m-%dT%H:%M:%S','now','+05:30')||'+05:30')"

SQLITE_SCHEMA = f"""
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS pull_request (
  pr_number INTEGER PRIMARY KEY, pr_title TEXT, pr_author TEXT, pr_url TEXT,
  state TEXT, base_branch TEXT, pr_category TEXT, created_at TEXT, merged_at TEXT,
  synced_at TEXT DEFAULT {SQLITE_NOW_IST}
);
CREATE TABLE IF NOT EXISTS workflow_run (
  run_id INTEGER PRIMARY KEY, pr_number INTEGER REFERENCES pull_request(pr_number),
  workflow_file TEXT, conclusion TEXT, created_at TEXT, run_started_at TEXT,
  updated_at TEXT, duration_seconds INTEGER, synced_at TEXT DEFAULT {SQLITE_NOW_IST}
);
CREATE TABLE IF NOT EXISTS distro_table (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL REFERENCES workflow_run(run_id),
  distro TEXT NOT NULL, summary_line TEXT, synced_at TEXT DEFAULT {SQLITE_NOW_IST},
  UNIQUE(run_id,distro)
);
CREATE TABLE IF NOT EXISTS target (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS test_result (
  id INTEGER PRIMARY KEY AUTOINCREMENT, distro_table_id INTEGER NOT NULL REFERENCES distro_table(id),
  test_name TEXT NOT NULL, target_id INTEGER NOT NULL REFERENCES target(id), result TEXT NOT NULL,
  lava_job_id INTEGER, lava_suite_id INTEGER, lava_test_id INTEGER,
  lava_url TEXT, known_issue_url TEXT,
  UNIQUE(distro_table_id,test_name,target_id)
);
CREATE TABLE IF NOT EXISTS lava_job (
  job_id INTEGER PRIMARY KEY, device TEXT, device_type TEXT, worker TEXT, status TEXT,
  duration_seconds REAL, created_at TEXT, started_at TEXT, fetched_at TEXT DEFAULT {SQLITE_NOW_IST}
);
CREATE TABLE IF NOT EXISTS lava_suite (
  id INTEGER PRIMARY KEY AUTOINCREMENT, lava_suite_id INTEGER, job_id INTEGER NOT NULL REFERENCES lava_job(job_id),
  suite_name TEXT NOT NULL, total INTEGER DEFAULT 0, passed INTEGER DEFAULT 0,
  failed INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, UNIQUE(job_id,suite_name)
);
CREATE TABLE IF NOT EXISTS lava_test_case (
  id INTEGER PRIMARY KEY AUTOINCREMENT, suite_id INTEGER NOT NULL REFERENCES lava_suite(id),
  name TEXT NOT NULL, result TEXT, measurement REAL, unit TEXT
);
CREATE TABLE IF NOT EXISTS qt_job_log_status (
  job_id INTEGER PRIMARY KEY, job_status TEXT, fetch_status TEXT, suite_count INTEGER DEFAULT 0,
  case_count INTEGER DEFAULT 0, error_msg TEXT, fetched_at TEXT DEFAULT {SQLITE_NOW_IST}
);
CREATE TABLE IF NOT EXISTS qt_testcase_log (
  job_id INTEGER NOT NULL, suite_name TEXT NOT NULL, testcase_name TEXT NOT NULL,
  log_text TEXT, log_type TEXT, line_count INTEGER DEFAULT 0,
  device TEXT, device_type TEXT, worker TEXT, fetched_at TEXT DEFAULT {SQLITE_NOW_IST},
  PRIMARY KEY(job_id,suite_name,testcase_name)
);
-- Legacy tables exist only so local cleanup tests reflect MySQL references.
CREATE TABLE IF NOT EXISTS test_analysis (
  test_analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER NOT NULL REFERENCES lava_job(job_id), suite_name TEXT NOT NULL DEFAULT '',
  testcase_name TEXT NOT NULL, testcase_analysis TEXT, failure_type TEXT
);
CREATE TABLE IF NOT EXISTS premerge_axiom_result (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL REFERENCES workflow_run(run_id),
  target_display TEXT NOT NULL, vtype TEXT NOT NULL, config TEXT NOT NULL,
  total INTEGER DEFAULT 0, pass INTEGER DEFAULT 0, fail INTEGER DEFAULT 0, na INTEGER DEFAULT 0,
  rca_key TEXT, UNIQUE(run_id,target_display,vtype,config)
);
-- Both tracking tables mirror the live apt_qli columns exactly, so a row the
-- fetcher writes is read by the dashboard the same way a scheduler row is.
-- sync_log records scheduled runs, sync_progress manual ones.
CREATE TABLE IF NOT EXISTS sync_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT DEFAULT {SQLITE_NOW_IST},
  finished_at TEXT, status TEXT DEFAULT 'running', date_from TEXT, date_to TEXT,
  runs_synced INTEGER DEFAULT 0, prs_synced INTEGER DEFAULT 0,
  tables_synced INTEGER DEFAULT 0, jobs_triaged INTEGER DEFAULT 0, error_msg TEXT
);
CREATE TABLE IF NOT EXISTS sync_progress (
  id INTEGER PRIMARY KEY AUTOINCREMENT, sync_type TEXT DEFAULT 'manual',
  date_from TEXT, date_to TEXT, status TEXT DEFAULT 'queued',
  current_step TEXT DEFAULT '', step_detail TEXT DEFAULT '',
  progress_pct INTEGER DEFAULT 0, triggered_by TEXT DEFAULT 'user',
  started_at TEXT DEFAULT {SQLITE_NOW_IST}, finished_at TEXT, error_msg TEXT
);
"""

# CREATE TABLE IF NOT EXISTS leaves an older staging sync_log at its original
# six columns, so the counters are topped up separately.
SQLITE_COLUMN_TOPUP = {
    "sync_log": {
        "status": "TEXT DEFAULT 'running'",
        "runs_synced": "INTEGER DEFAULT 0",
        "prs_synced": "INTEGER DEFAULT 0",
        "tables_synced": "INTEGER DEFAULT 0",
        "jobs_triaged": "INTEGER DEFAULT 0",
    },
}

CORE_MYSQL_TABLES = {
    "pull_request", "workflow_run", "distro_table", "target", "test_result",
    "lava_job", "lava_suite", "lava_test_case", "qt_job_log_status", "qt_testcase_log",
}

# Observability, not data. A missing tracking table disables tracking with a
# warning; it must never block an ingest or a cleanup, so these stay out of
# CORE_MYSQL_TABLES, which is a hard precondition for both.
TRACKING_TABLES = {"sync_log", "sync_progress"}

# Seconds. The I/O budget is deliberately generous: a single workflow's Qt log
# insert can carry megabytes, and the cleanup classification scans the whole
# test_result table. It exists to bound a hang, not to cap honest work.
MYSQL_CONNECT_TIMEOUT = 10
MYSQL_IO_TIMEOUT = 600

# Rows per IN(...) list. A cleanup selection can name tens of thousands of ids;
# one list that long is a packet-size and query-planner risk on both backends.
IN_CHUNK = 400


class StoreError(RuntimeError):
    pass


class AlreadyIngested(Exception):
    pass


class Store:
    def __init__(self, backend: str, settings: Settings):
        self.backend = backend.casefold()
        self.settings = settings
        # Assume the column until a MySQL preflight proves otherwise; the SQLite
        # schema always has it.
        self.has_known_issue_url = True
        self.tracking_tables: set[str] = set(TRACKING_TABLES)
        if self.backend not in {"sqlite", "mysql"}:
            raise StoreError("backend must be sqlite or mysql")
        if self.backend == "mysql":
            if not (settings.mysql_host and settings.mysql_user and settings.mysql_password):
                raise StoreError("DB_HOST, DB_USER, and DB_PASSWORD are required for MySQL")

    def connect(self, autocommit: bool = False):
        if self.backend == "sqlite":
            self.settings.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.settings.sqlite_path), timeout=30)
            if autocommit:
                conn.isolation_level = None
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            return conn
        try:
            import pymysql
            return pymysql.connect(
                host=self.settings.mysql_host, port=self.settings.mysql_port,
                user=self.settings.mysql_user, password=self.settings.mysql_password,
                database=self.settings.mysql_database, charset="utf8mb4",
                cursorclass=pymysql.cursors.DictCursor, autocommit=autocommit,
                # Without these a wedged server or a dropped route leaves the run
                # blocked on a socket read with no upper bound.
                connect_timeout=MYSQL_CONNECT_TIMEOUT,
                read_timeout=MYSQL_IO_TIMEOUT, write_timeout=MYSQL_IO_TIMEOUT,
            )
        except Exception as exc:
            raise StoreError(f"Could not connect to MySQL: {exc}") from exc

    def ensure_schema(self, allow_migration: bool = False) -> dict:
        """Validate the destination and report what was found, without altering it.

        Returns the facts the N0 node reports. The only DDL this ever issues is
        the known_issue_url column, and only when explicitly allowed: the live
        test_result holds over a million rows, so adding a column to it is a
        deliberate act, not a side effect of the first ingest.
        """
        info: dict = {"backend": self.backend, "known_issue_url": "present"}
        if self.backend == "sqlite":
            conn = self.connect()
            try:
                conn.executescript(SQLITE_SCHEMA)
                self._topup_sqlite_columns(conn)
            finally:
                conn.close()
            info["tracking_tables"] = sorted(self.tracking_tables)
            return info
        conn = self.connect()
        try:
            with self._cursor(conn) as cur:
                present = self._table_names(cur)
                missing = CORE_MYSQL_TABLES - present
                if missing:
                    raise StoreError("Required MySQL tables missing: " + ", ".join(sorted(missing)))
                self.tracking_tables = TRACKING_TABLES & present
                cur.execute("SHOW COLUMNS FROM test_result")
                columns = {row["Field"].casefold() for row in cur.fetchall()}
                if "known_issue_url" in columns:
                    self.has_known_issue_url = True
                elif allow_migration:
                    cur.execute("ALTER TABLE test_result ADD COLUMN known_issue_url TEXT NULL")
                    self.has_known_issue_url = True
                    info["known_issue_url"] = "added"
                else:
                    # Every other column still writes; only this one is dropped
                    # from the INSERT, so no row is lost over a missing column.
                    self.has_known_issue_url = False
                    info["known_issue_url"] = "absent - column skipped"
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        info["tracking_tables"] = sorted(self.tracking_tables)
        missing_tracking = sorted(TRACKING_TABLES - self.tracking_tables)
        if missing_tracking:
            info["tracking_tables_missing"] = missing_tracking
        return info

    def _topup_sqlite_columns(self, conn) -> None:
        for table, wanted in SQLITE_COLUMN_TOPUP.items():
            existing = {str(row["name"]).casefold()
                        for row in conn.execute(f"pragma table_info({table})").fetchall()}
            if not existing:
                continue
            for column, declaration in wanted.items():
                if column.casefold() not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        conn.commit()

    def cleanup_preflight(self) -> bool:
        """Validate cleanup tables without creating or migrating a database."""
        if self.backend == "sqlite" and not self.settings.sqlite_path.exists():
            return False
        conn = self.connect()
        try:
            with self._cursor(conn) as cur:
                tables = self._table_names(cur)
                if not tables:
                    if self.backend == "sqlite":
                        return False
                    raise StoreError("The MySQL database has no tables")
                missing = CORE_MYSQL_TABLES - tables
                if missing:
                    raise StoreError("Cleanup requires tables missing from the destination: " + ", ".join(sorted(missing)))
            return True
        finally:
            conn.close()

    def _table_names(self, cur) -> set[str]:
        if self.backend == "sqlite":
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            return {str(row["name"]).casefold() for row in cur.fetchall()}
        cur.execute("SHOW TABLES")
        return {str(next(iter(row.values()))).casefold() for row in cur.fetchall()}

    def has_run(self, run_id: int) -> bool:
        conn = self.connect()
        try:
            with self._cursor(conn) as cur:
                cur.execute("SELECT 1 FROM workflow_run WHERE run_id=%s LIMIT 1" % self.ph, (int(run_id),))
                return cur.fetchone() is not None
        finally:
            conn.close()

    @property
    def ph(self) -> str:
        return "%s" if self.backend == "mysql" else "?"

    @contextmanager
    def _cursor(self, conn) -> Iterator[Any]:
        cur = conn.cursor()
        try:
            yield cur
        finally:
            cur.close()

    def persist_workflow(self, data: WorkflowData, qt_by_job: dict[int, dict] | None = None) -> None:
        """Insert-only transaction. Existing run IDs are never updated."""
        conn = self.connect()
        try:
            if self.backend == "sqlite":
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.begin()
            p = self.ph
            run_id = int(data.run["run_id"])
            with self._cursor(conn) as cur:
                cur.execute(f"SELECT 1 FROM workflow_run WHERE run_id={p}", (run_id,))
                if cur.fetchone():
                    raise AlreadyIngested(str(run_id))

                pr = data.pr
                self._insert_pr(cur, pr)
                run_values = (
                    run_id, int(data.run["pr_number"]), data.run.get("workflow_file"),
                    data.run.get("conclusion"), _ist(data.run.get("created_at")),
                    _ist(data.run.get("run_started_at")), _ist(data.run.get("updated_at")),
                    _duration(data.run.get("run_started_at"), data.run.get("updated_at"),
                              data.run.get("conclusion")),
                )
                try:
                    cur.execute(
                        f"INSERT INTO workflow_run (run_id,pr_number,workflow_file,conclusion,created_at,run_started_at,updated_at,duration_seconds) "
                        f"VALUES ({','.join([p]*8)})", run_values,
                    )
                except Exception:
                    # A concurrent MySQL writer may pass the initial SELECT and
                    # win the primary-key insert. Report the run as already saved.
                    lock = " FOR UPDATE" if self.backend == "mysql" else ""
                    cur.execute(f"SELECT 1 FROM workflow_run WHERE run_id={p}{lock}", (run_id,))
                    if cur.fetchone():
                        raise AlreadyIngested(str(run_id))
                    raise

                distro_ids: dict[str, int] = {}
                for distro in data.distros:
                    cur.execute(
                        f"INSERT INTO distro_table (run_id,distro,summary_line) VALUES ({p},{p},{p})",
                        (run_id, distro.distro, distro.summary_line),
                    )
                    distro_ids[distro.distro] = int(cur.lastrowid)

                target_names = sorted({cell.target for distro in data.distros for cell in distro.cells})
                for name in target_names:
                    if self.backend == "sqlite":
                        cur.execute("INSERT OR IGNORE INTO target(name) VALUES (?)", (name,))
                    else:
                        cur.execute("INSERT IGNORE INTO target(name) VALUES (%s)", (name,))
                target_ids = {}
                if target_names:
                    for group in _chunks(target_names, 400):
                        placeholders = ",".join([p] * len(group))
                        cur.execute(f"SELECT id,name FROM target WHERE name IN ({placeholders})", tuple(group))
                        target_ids.update({row["name"]: int(row["id"]) for row in cur.fetchall()})

                # known_issue_url is dropped from the statement, not the data,
                # when the destination has no such column; see ensure_schema.
                columns = ["distro_table_id", "test_name", "target_id", "result",
                           "lava_job_id", "lava_suite_id", "lava_test_id", "lava_url"]
                if self.has_known_issue_url:
                    columns.append("known_issue_url")
                result_rows = []
                for distro in data.distros:
                    for cell in distro.cells:
                        row = (distro_ids[distro.distro], cell.test_name, target_ids[cell.target],
                               _db_result(cell.result), cell.lava_job_id, cell.lava_suite_id,
                               cell.lava_test_id, cell.lava_url)
                        if self.has_known_issue_url:
                            row += (cell.known_issue_url,)
                        result_rows.append(row)
                self._many(cur,
                    f"INSERT INTO test_result ({','.join(columns)}) "
                    f"VALUES ({','.join([p]*len(columns))})", result_rows)

                job_map = {jid: job for jid, job in data.jobs.items() if not job.candidate_only}
                for job in job_map.values():
                    self._insert_job(cur, job)
                for job in job_map.values():
                    self._insert_suites(cur, job)
                if qt_by_job:
                    for jid, payload in qt_by_job.items():
                        self._insert_qt_job(cur, jid, payload)
            conn.commit()
        except AlreadyIngested:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _insert_pr(self, cur, pr: dict) -> None:
        p = self.ph
        vals = (pr["pr_number"], pr.get("pr_title"), pr.get("pr_author"), pr.get("pr_url"),
                pr.get("state"), pr.get("base_branch"), pr.get("pr_category"),
                _ist(pr.get("created_at")), _ist(pr.get("merged_at")))
        if self.backend == "sqlite":
            cur.execute(
                "INSERT OR IGNORE INTO pull_request (pr_number,pr_title,pr_author,pr_url,state,base_branch,pr_category,created_at,merged_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)", vals,
            )
        else:
            cur.execute(
                "INSERT IGNORE INTO pull_request (pr_number,pr_title,pr_author,pr_url,state,base_branch,pr_category,created_at,merged_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals,
            )

    def _insert_job(self, cur, job) -> None:
        p = self.ph
        values = (job.job_id, job.device, job.device_type, job.worker, job.status,
                  job.duration_seconds, _ist(job.created_at), _ist(job.started_at))
        if self.backend == "sqlite":
            cur.execute("INSERT OR IGNORE INTO lava_job (job_id,device,device_type,worker,status,duration_seconds,created_at,started_at) VALUES (?,?,?,?,?,?,?,?)", values)
        else:
            cur.execute("INSERT IGNORE INTO lava_job (job_id,device,device_type,worker,status,duration_seconds,created_at,started_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", values)

    def _insert_suites(self, cur, job) -> None:
        p = self.ph
        cases = []
        for suite in job.suites:
            counts = suite.counts
            values = (suite.suite_id, job.job_id, suite.name, counts["total"], counts["passed"], counts["failed"], counts["skipped"])
            if self.backend == "sqlite":
                cur.execute("INSERT OR IGNORE INTO lava_suite (lava_suite_id,job_id,suite_name,total,passed,failed,skipped) VALUES (?,?,?,?,?,?,?)", values)
            else:
                cur.execute("INSERT IGNORE INTO lava_suite (lava_suite_id,job_id,suite_name,total,passed,failed,skipped) VALUES (%s,%s,%s,%s,%s,%s,%s)", values)
            inserted = cur.rowcount == 1
            cur.execute(f"SELECT id FROM lava_suite WHERE job_id={p} AND suite_name={p}", (job.job_id, suite.name))
            row = cur.fetchone()
            if not row:
                continue
            suite_pk = int(row["id"])
            if inserted:
                cases.extend((suite_pk, c.get("name") or "", c.get("result"), c.get("measurement"), c.get("unit")) for c in suite.cases)
        if cases:
            self._many(cur,
                f"INSERT INTO lava_test_case (suite_id,name,result,measurement,unit) VALUES ({','.join([p]*5)})", cases)

    def _insert_qt_job(self, cur, job_id: int, payload: dict) -> None:
        # Claim the job's one-time log status first; its PK is the concurrency guard.
        if not self._insert_qt_status(cur, job_id, payload, ignore_duplicate=True):
            return
        rows = payload.get("rows", [])
        if self.backend == "sqlite":
            sql = "INSERT OR IGNORE INTO qt_testcase_log (job_id,suite_name,testcase_name,log_text,log_type,line_count,device,device_type,worker) VALUES (?,?,?,?,?,?,?,?,?)"
        else:
            sql = "INSERT IGNORE INTO qt_testcase_log (job_id,suite_name,testcase_name,log_text,log_type,line_count,device,device_type,worker) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)"
        self._many(cur, sql, rows)

    def _insert_qt_status(self, cur, job_id: int, payload: dict, ignore_duplicate: bool = False) -> bool:
        p = self.ph
        values = (job_id, payload.get("job_status"), payload.get("fetch_status"),
                  int(payload.get("suite_count", 0)), int(payload.get("case_count", 0)), payload.get("error_msg"))
        verb = "INSERT"
        if ignore_duplicate:
            verb = "INSERT OR IGNORE" if self.backend == "sqlite" else "INSERT IGNORE"
        cur.execute(
            f"{verb} INTO qt_job_log_status (job_id,job_status,fetch_status,suite_count,case_count,error_msg) VALUES ({','.join([p]*6)})",
            values,
        )
        return cur.rowcount == 1

    def _many(self, cur, sql: str, rows: list[tuple]) -> None:
        if rows:
            cur.executemany(sql, rows)

    def job_case_names(self, run_ids: list[int]) -> dict[int, list[str]]:
        if not run_ids:
            return {}
        p = self.ph
        conn = self.connect()
        out: dict[int, set[str]] = {}
        try:
            with self._cursor(conn) as cur:
                for chunk in _chunks(run_ids, 400):
                    marks = ",".join([p] * len(chunk))
                    cur.execute(
                        f"SELECT tr.lava_job_id,tr.test_name FROM test_result tr "
                        f"JOIN distro_table dt ON dt.id=tr.distro_table_id "
                        f"WHERE dt.run_id IN ({marks}) AND tr.lava_job_id IS NOT NULL",
                        tuple(chunk),
                    )
                    for row in cur.fetchall():
                        out.setdefault(int(row["lava_job_id"]), set()).add(str(row["test_name"]))
            return {jid: sorted(names) for jid, names in out.items()}
        finally:
            conn.close()

    def job_context(self, job_ids: list[int]) -> dict[int, dict]:
        if not job_ids:
            return {}
        p = self.ph
        conn = self.connect()
        out: dict[int, dict] = {}
        try:
            with self._cursor(conn) as cur:
                for chunk in _chunks(job_ids, 400):
                    marks = ",".join([p] * len(chunk))
                    cur.execute(
                        f"SELECT DISTINCT tr.lava_job_id,tr.test_name,lj.device,lj.device_type,lj.worker,lj.status "
                        f"FROM test_result tr LEFT JOIN lava_job lj ON lj.job_id=tr.lava_job_id "
                        f"WHERE tr.lava_job_id IN ({marks})", tuple(chunk),
                    )
                    for row in cur.fetchall():
                        jid = int(row["lava_job_id"])
                        item = out.setdefault(jid, {"testcases": set(), "device": None, "device_type": None, "worker": None, "status": None})
                        item["testcases"].add(str(row["test_name"]))
                        for field in ("device", "device_type", "worker", "status"):
                            item[field] = item[field] or row[field]
            return {jid: {**item, "testcases": sorted(item["testcases"])} for jid, item in out.items()}
        finally:
            conn.close()

    def already_logged(self, job_ids: list[int]) -> set[int]:
        if not job_ids:
            return set()
        p = self.ph
        conn = self.connect()
        found: set[int] = set()
        try:
            with self._cursor(conn) as cur:
                for chunk in _chunks(job_ids, 500):
                    marks = ",".join([p] * len(chunk))
                    cur.execute(f"SELECT job_id FROM qt_job_log_status WHERE job_id IN ({marks})", tuple(chunk))
                    found.update(int(row["job_id"]) for row in cur.fetchall())
            return found
        finally:
            conn.close()

    def pending_log_jobs(self, run_ids: list[int] | None = None) -> dict[int, list[str]]:
        if run_ids is not None and not run_ids:
            return {}
        p = self.ph
        conn = self.connect()
        out: dict[int, set[str]] = {}
        try:
            with self._cursor(conn) as cur:
                base = (
                    "SELECT DISTINCT tr.lava_job_id,tr.test_name FROM test_result tr "
                    "LEFT JOIN qt_job_log_status qs ON qs.job_id=tr.lava_job_id "
                    "WHERE tr.lava_job_id IS NOT NULL AND qs.job_id IS NULL"
                )
                if run_ids:
                    for chunk in _chunks(run_ids, 400):
                        marks = ",".join([p] * len(chunk))
                        cur.execute(base + f" AND tr.distro_table_id IN (SELECT id FROM distro_table WHERE run_id IN ({marks}))", tuple(chunk))
                        for row in cur.fetchall():
                            out.setdefault(int(row["lava_job_id"]), set()).add(str(row["test_name"]))
                else:
                    cur.execute(base)
                    for row in cur.fetchall():
                        out.setdefault(int(row["lava_job_id"]), set()).add(str(row["test_name"]))
            return {jid: sorted(names) for jid, names in out.items()}
        finally:
            conn.close()

    def persist_log_job(self, job_id: int, payload: dict) -> bool:
        conn = self.connect()
        try:
            if self.backend == "sqlite":
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.begin()
            with self._cursor(conn) as cur:
                # Insert the unique status claim before log rows, so a losing
                # concurrent writer cannot leave partial or mixed log content.
                if not self._insert_qt_status(cur, job_id, payload, ignore_duplicate=True):
                    conn.rollback()
                    return False
                rows = payload.get("rows", [])
                if rows:
                    if self.backend == "sqlite":
                        self._many(cur, "INSERT OR IGNORE INTO qt_testcase_log (job_id,suite_name,testcase_name,log_text,log_type,line_count,device,device_type,worker) VALUES (?,?,?,?,?,?,?,?,?)", rows)
                    else:
                        self._many(cur, "INSERT IGNORE INTO qt_testcase_log (job_id,suite_name,testcase_name,log_text,log_type,line_count,device,device_type,worker) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", rows)
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def read_manifest_job_cases(self, run_ids: list[int]) -> dict[int, list[str]]:
        return self.job_case_names(run_ids)

    def workflow_ids(self, start_date: str, end_date: str) -> list[int]:
        conn = self.connect()
        try:
            with self._cursor(conn) as cur:
                cur.execute(
                    f"SELECT run_id FROM workflow_run WHERE substr(created_at,1,10) BETWEEN {self.ph} AND {self.ph} ORDER BY run_id",
                    (start_date, end_date),
                )
                return [int(row["run_id"]) for row in cur.fetchall()]
        finally:
            conn.close()

    def _query_chunked(self, cur, template: str, ids: list[int], column: str) -> list[int]:
        """Run an IN(...) query over `ids` in batches and collect one column."""
        out: list[int] = []
        for chunk in _chunks(ids, IN_CHUNK):
            marks = ",".join([self.ph] * len(chunk))
            cur.execute(template.format(marks=marks), tuple(chunk))
            out.extend(int(row[column]) for row in cur.fetchall())
        return out

    def _count_chunked(self, cur, template: str, ids: list[int]) -> int:
        total = 0
        for chunk in _chunks(ids, IN_CHUNK):
            marks = ",".join([self.ph] * len(chunk))
            total += _count(cur, template.format(marks=marks), tuple(chunk))
        return total

    def _execute_chunked(self, cur, template: str, ids: list[int]) -> None:
        for chunk in _chunks(ids, IN_CHUNK):
            marks = ",".join([self.ph] * len(chunk))
            cur.execute(template.format(marks=marks), tuple(chunk))

    def _classify_jobs(self, cur, eligible: list[int], tables: set[str]) -> tuple[list[int], list[dict]]:
        """Split the jobs a selection touches into deletable and retained.

        One aggregate pass over test_result instead of two queries per job.
        test_result has no index on lava_job_id, so the per-job form rescanned
        the whole table twice for every one of tens of thousands of jobs; a
        single GROUP BY costs one scan no matter how many jobs are involved.

        A job is retained when it also appears under a run outside the deletion
        set (`outside`), or when test_analysis still references it.
        """
        if not eligible:
            return [], []
        marks = ",".join([self.ph] * len(eligible))
        cur.execute(
            f"SELECT tr.lava_job_id AS job_id,"
            f" MAX(CASE WHEN dt.run_id IN ({marks}) THEN 1 ELSE 0 END) AS inside,"
            f" MAX(CASE WHEN dt.run_id IN ({marks}) THEN 0 ELSE 1 END) AS outside"
            f" FROM test_result tr JOIN distro_table dt ON dt.id=tr.distro_table_id"
            f" WHERE tr.lava_job_id IS NOT NULL"
            f" GROUP BY tr.lava_job_id HAVING inside=1",
            tuple(eligible) * 2,
        )
        touched = {int(row["job_id"]): bool(int(row["outside"])) for row in cur.fetchall()}
        pinned: set[int] = set()
        if touched and "test_analysis" in tables:
            # test_analysis names a few thousand distinct jobs at most, so
            # reading them once and intersecting in Python is cheaper than
            # chunked IN(...) lists against an unindexed column.
            cur.execute("SELECT DISTINCT job_id FROM test_analysis WHERE job_id IS NOT NULL")
            pinned = {int(row["job_id"]) for row in cur.fetchall()} & set(touched)
        deletable: list[int] = []
        retained: list[dict] = []
        for job_id in sorted(touched):
            shared = touched[job_id]
            legacy = job_id in pinned
            if shared or legacy:
                retained.append({"job_id": job_id, "shared_outside_selection": shared,
                                 "referenced_by_test_analysis": legacy})
            else:
                deletable.append(job_id)
        return deletable, retained

    def _orphan_prs(self, cur, pr_numbers: list[int], eligible: list[int]) -> list[int]:
        """PR rows whose every remaining workflow_run is inside the deletion set."""
        if not pr_numbers or not eligible:
            return []
        run_marks = ",".join([self.ph] * len(eligible))
        out: list[int] = []
        for chunk in _chunks(pr_numbers, IN_CHUNK):
            pr_marks = ",".join([self.ph] * len(chunk))
            cur.execute(
                f"SELECT pr_number FROM workflow_run WHERE pr_number IN ({pr_marks}) "
                f"GROUP BY pr_number "
                f"HAVING SUM(CASE WHEN run_id IN ({run_marks}) THEN 0 ELSE 1 END)=0",
                tuple(chunk) + tuple(eligible),
            )
            out.extend(int(row["pr_number"]) for row in cur.fetchall())
        return sorted(out)

    def cleanup_preview(self, run_ids: list[int]) -> dict:
        """Read-only dependency-aware deletion estimate."""
        if not self.cleanup_preflight():
            return {
                "run_ids": [], "delete_counts": {}, "blocked_runs_by_axiom_fk": [],
                "retained_jobs": [],
                "note": "SQLite destination is missing or has no initialized schema; no rows are available.",
            }
        empty = {"run_ids": [], "delete_counts": {}, "blocked_runs_by_axiom_fk": [], "retained_jobs": []}
        if not run_ids:
            return empty
        p = self.ph
        conn = self.connect()
        try:
            with self._cursor(conn) as cur:
                runs = []
                for chunk in _chunks(list(run_ids), IN_CHUNK):
                    marks = ",".join([p] * len(chunk))
                    cur.execute(f"SELECT run_id,pr_number FROM workflow_run WHERE run_id IN ({marks})",
                                tuple(chunk))
                    runs.extend(cur.fetchall())
                selected = sorted({int(r["run_id"]) for r in runs})
                prs = sorted({int(r["pr_number"]) for r in runs if r["pr_number"] is not None})
                if not selected:
                    return empty
                tables = self._table_names(cur)
                job_ids = sorted(set(self._query_chunked(
                    cur,
                    "SELECT DISTINCT tr.lava_job_id FROM test_result tr "
                    "JOIN distro_table dt ON dt.id=tr.distro_table_id "
                    "WHERE dt.run_id IN ({marks}) AND tr.lava_job_id IS NOT NULL",
                    selected, "lava_job_id")))
                blocked_runs = []
                if "premerge_axiom_result" in tables:
                    blocked_runs = sorted(set(self._query_chunked(
                        cur,
                        "SELECT DISTINCT run_id FROM premerge_axiom_result WHERE run_id IN ({marks})",
                        selected, "run_id")))
                eligible = [rid for rid in selected if rid not in set(blocked_runs)]
                eligible_dt = sorted(set(self._query_chunked(
                    cur, "SELECT id FROM distro_table WHERE run_id IN ({marks})", eligible, "id")))
                deletable_jobs, retained_jobs = self._classify_jobs(cur, eligible, tables)
                counts = {
                    "workflow_run": len(eligible), "pull_request_candidates": 0,
                    "distro_table": len(eligible_dt),
                    "test_result": self._count_chunked(
                        cur, "SELECT COUNT(*) AS n FROM test_result WHERE distro_table_id IN ({marks})",
                        eligible_dt),
                    "lava_job": len(deletable_jobs), "lava_suite": 0, "lava_test_case": 0,
                    "qt_job_log_status": 0, "qt_testcase_log": 0, "target_orphans_possible": 0,
                    "premerge_axiom_result": 0, "test_analysis": 0, "sync_log": 0,
                    "sync_progress": 0,
                }
                if deletable_jobs:
                    suite_ids = sorted(set(self._query_chunked(
                        cur, "SELECT id FROM lava_suite WHERE job_id IN ({marks})", deletable_jobs, "id")))
                    counts["lava_suite"] = len(suite_ids)
                    counts["lava_test_case"] = self._count_chunked(
                        cur, "SELECT COUNT(*) AS n FROM lava_test_case WHERE suite_id IN ({marks})", suite_ids)
                    counts["qt_job_log_status"] = self._count_chunked(
                        cur, "SELECT COUNT(*) AS n FROM qt_job_log_status WHERE job_id IN ({marks})", deletable_jobs)
                    counts["qt_testcase_log"] = self._count_chunked(
                        cur, "SELECT COUNT(*) AS n FROM qt_testcase_log WHERE job_id IN ({marks})", deletable_jobs)
                deletable_prs = self._orphan_prs(cur, prs, eligible)
                target_ids = sorted(set(self._query_chunked(
                    cur, "SELECT DISTINCT target_id FROM test_result WHERE distro_table_id IN ({marks})",
                    eligible_dt, "target_id")))
                counts["pull_request_candidates"] = len(deletable_prs)
                counts["target_orphans_possible"] = len(target_ids)
                return {
                    "run_ids": selected, "blocked_runs_by_axiom_fk": blocked_runs,
                    "eligible_run_ids": eligible, "candidate_job_ids": job_ids,
                    "deletable_job_ids": deletable_jobs, "retained_jobs": retained_jobs,
                    "pr_numbers": deletable_prs, "target_ids": target_ids,
                    "delete_counts": counts,
                    "note": "Legacy test_analysis, premerge_axiom_result, sync_log, and sync_progress rows are preserved. Runs with Axiom references are blocked; jobs still referenced by retained runs or test_analysis are retained.",
                }
        finally:
            conn.close()

    def execute_cleanup(self, preview: dict) -> dict:
        if not self.cleanup_preflight():
            return {"deleted": False, "reason": "SQLite destination is missing or has no initialized schema"}
        requested_ids = list(preview.get("eligible_run_ids", []))
        if not requested_ids:
            return {"deleted": False, "reason": "no eligible workflow runs", **preview}
        conn = self.connect()
        try:
            if self.backend == "sqlite":
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.begin()
            with self._cursor(conn) as cur:
                current_ids = sorted(set(self._query_chunked(
                    cur, "SELECT run_id FROM workflow_run WHERE run_id IN ({marks})",
                    requested_ids, "run_id")))
                if not current_ids:
                    conn.rollback()
                    return {"deleted": False, "reason": "selected workflow runs no longer exist"}
                tables = self._table_names(cur)
                blocked = []
                if "premerge_axiom_result" in tables:
                    blocked = sorted(set(self._query_chunked(
                        cur, "SELECT DISTINCT run_id FROM premerge_axiom_result WHERE run_id IN ({marks})",
                        current_ids, "run_id")))
                run_ids = [rid for rid in current_ids if rid not in set(blocked)]
                if not run_ids:
                    conn.rollback()
                    return {"deleted": False, "reason": "all selected workflow runs are blocked by preserved Axiom references",
                            "retained_blocked_runs": blocked}
                # Recompute IDs under the transaction; never rely only on a stale preview.
                dt_ids = sorted(set(self._query_chunked(
                    cur, "SELECT id FROM distro_table WHERE run_id IN ({marks})", run_ids, "id")))
                safe_jobs, retained_jobs = self._classify_jobs(cur, run_ids, tables)
                pr_nums = sorted(set(self._query_chunked(
                    cur, "SELECT DISTINCT pr_number FROM workflow_run WHERE run_id IN ({marks}) AND pr_number IS NOT NULL",
                    run_ids, "pr_number")))
                target_ids = sorted(set(self._query_chunked(
                    cur, "SELECT DISTINCT target_id FROM test_result WHERE distro_table_id IN ({marks})",
                    dt_ids, "target_id")))
                # Clear selected matrix references first in case the production
                # schema enforces a FK from test_result.lava_job_id to lava_job.
                self._execute_chunked(cur, "DELETE FROM test_result WHERE distro_table_id IN ({marks})", dt_ids)
                if safe_jobs:
                    suite_ids = sorted(set(self._query_chunked(
                        cur, "SELECT id FROM lava_suite WHERE job_id IN ({marks})", safe_jobs, "id")))
                    self._execute_chunked(cur, "DELETE FROM qt_testcase_log WHERE job_id IN ({marks})", safe_jobs)
                    self._execute_chunked(cur, "DELETE FROM qt_job_log_status WHERE job_id IN ({marks})", safe_jobs)
                    self._execute_chunked(cur, "DELETE FROM lava_test_case WHERE suite_id IN ({marks})", suite_ids)
                    self._execute_chunked(cur, "DELETE FROM lava_suite WHERE job_id IN ({marks})", safe_jobs)
                    self._execute_chunked(cur, "DELETE FROM lava_job WHERE job_id IN ({marks})", safe_jobs)
                self._execute_chunked(cur, "DELETE FROM distro_table WHERE run_id IN ({marks})", run_ids)
                self._execute_chunked(cur, "DELETE FROM workflow_run WHERE run_id IN ({marks})", run_ids)
                # Remove only PR dictionary rows with no remaining workflow.
                self._execute_chunked(
                    cur,
                    "DELETE FROM pull_request WHERE pr_number IN ({marks}) "
                    "AND pr_number NOT IN (SELECT pr_number FROM workflow_run WHERE pr_number IS NOT NULL)",
                    pr_nums)
                self._execute_chunked(
                    cur,
                    "DELETE FROM target WHERE id IN ({marks}) "
                    "AND id NOT IN (SELECT target_id FROM test_result)",
                    target_ids)
            conn.commit()
            return {"deleted": True, "deleted_run_ids": run_ids,
                    "retained_blocked_runs": sorted(set(blocked) | set(preview.get("blocked_runs_by_axiom_fk", []))),
                    "retained_jobs": retained_jobs,
                    "note": preview.get("note")}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _count(cur, sql: str, params: tuple) -> int:
    cur.execute(sql, params)
    row = cur.fetchone()
    return int(row["n"]) if row else 0


def _db_result(value: str) -> str:
    return "fail" if value == "unexpected pass" else value


def _ist(value: str | None) -> str | None:
    """Render an upstream timestamp the way every other writer of this DB does.

    The offset is kept in the text. Every varchar timestamp column in apt_qli
    holds "...T...+05:30", and the dashboard's own to_ist_str treats a value
    containing "+05:30" as already converted -- a space-separated, offset-less
    value is therefore shifted a second time, 5h30m too far. Writing the
    canonical form is what makes the value idempotent and parseable as aware.
    """
    if not value:
        return None
    parsed = parse_instant(value)
    if parsed is None:
        # Not something this function can convert; hand it through untouched
        # rather than dropping a value the caller may still recognise.
        return str(value)
    return parsed.astimezone(IST).strftime("%Y-%m-%dT%H:%M:%S+05:30")


def _duration(start: str | None, end: str | None, conclusion: str | None) -> int | None:
    """Elapsed seconds, but only once the run has actually concluded.

    GitHub keeps moving updated_at while a run is in flight, so computing a
    duration from it would store a number that is wrong the moment it is read.
    An unfinished run has no duration; NULL says that honestly.
    """
    if not conclusion or not start or not end:
        return None
    try:
        a = datetime.fromisoformat(start.replace("Z", "+00:00"))
        b = datetime.fromisoformat(end.replace("Z", "+00:00"))
        return max(0, int((b - a).total_seconds()))
    except Exception:
        return None

