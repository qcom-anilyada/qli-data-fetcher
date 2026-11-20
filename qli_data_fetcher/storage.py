from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import Settings
from .models import WorkflowData


SQLITE_SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS pull_request (
  pr_number INTEGER PRIMARY KEY, pr_title TEXT, pr_author TEXT, pr_url TEXT,
  state TEXT, base_branch TEXT, pr_category TEXT, created_at TEXT, merged_at TEXT,
  synced_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS workflow_run (
  run_id INTEGER PRIMARY KEY, pr_number INTEGER REFERENCES pull_request(pr_number),
  workflow_file TEXT, conclusion TEXT, created_at TEXT, run_started_at TEXT,
  updated_at TEXT, duration_seconds INTEGER, synced_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS distro_table (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL REFERENCES workflow_run(run_id),
  distro TEXT NOT NULL, summary_line TEXT, synced_at TEXT DEFAULT CURRENT_TIMESTAMP,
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
  duration_seconds REAL, created_at TEXT, started_at TEXT, fetched_at TEXT DEFAULT CURRENT_TIMESTAMP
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
  case_count INTEGER DEFAULT 0, error_msg TEXT, fetched_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS qt_testcase_log (
  job_id INTEGER NOT NULL, suite_name TEXT NOT NULL, testcase_name TEXT NOT NULL,
  log_text TEXT, log_type TEXT, line_count INTEGER DEFAULT 0,
  device TEXT, device_type TEXT, worker TEXT, fetched_at TEXT DEFAULT CURRENT_TIMESTAMP,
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
CREATE TABLE IF NOT EXISTS sync_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT DEFAULT CURRENT_TIMESTAMP,
  finished_at TEXT, status TEXT, date_from TEXT, date_to TEXT, error_msg TEXT
);
"""

CORE_MYSQL_TABLES = {
    "pull_request", "workflow_run", "distro_table", "target", "test_result",
    "lava_job", "lava_suite", "lava_test_case", "qt_job_log_status", "qt_testcase_log",
}


class StoreError(RuntimeError):
    pass


class AlreadyIngested(Exception):
    pass


class Store:
    def __init__(self, backend: str, settings: Settings):
        self.backend = backend.casefold()
        self.settings = settings
        if self.backend not in {"sqlite", "mysql"}:
            raise StoreError("backend must be sqlite or mysql")
        if self.backend == "mysql":
            if not (settings.mysql_host and settings.mysql_user and settings.mysql_password):
                raise StoreError("DB_HOST, DB_USER, and DB_PASSWORD are required for MySQL")

    def connect(self):
        if self.backend == "sqlite":
            self.settings.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.settings.sqlite_path), timeout=30)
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
                cursorclass=pymysql.cursors.DictCursor, autocommit=False,
            )
        except Exception as exc:
            raise StoreError(f"Could not connect to MySQL: {exc}") from exc

    def ensure_schema(self, migrate_known_issue: bool = True) -> None:
        if self.backend == "sqlite":
            conn = self.connect()
            try:
                conn.executescript(SQLITE_SCHEMA)
            finally:
                conn.close()
            return
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SHOW TABLES")
                present = {next(iter(row.values())) for row in cur.fetchall()}
                missing = CORE_MYSQL_TABLES - {str(x).casefold() for x in present}
                if missing:
                    raise StoreError("Required MySQL tables missing: " + ", ".join(sorted(missing)))
                if migrate_known_issue:
                    cur.execute("SHOW COLUMNS FROM test_result")
                    columns = {row["Field"].casefold() for row in cur.fetchall()}
                    if "known_issue_url" not in columns:
                        cur.execute("ALTER TABLE test_result ADD COLUMN known_issue_url TEXT NULL")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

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
                    _duration(data.run.get("run_started_at"), data.run.get("updated_at")),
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

                result_rows = []
                for distro in data.distros:
                    for cell in distro.cells:
                        result_rows.append((
                            distro_ids[distro.distro], cell.test_name, target_ids[cell.target],
                            _db_result(cell.result), cell.lava_job_id, cell.lava_suite_id,
                            cell.lava_test_id, cell.lava_url, cell.known_issue_url,
                        ))
                self._many(cur,
                    "INSERT INTO test_result (distro_table_id,test_name,target_id,result,lava_job_id,lava_suite_id,lava_test_id,lava_url,known_issue_url) "
                    f"VALUES ({','.join([p]*9)})", result_rows)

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

    def cleanup_preview(self, run_ids: list[int]) -> dict:
        """Read-only dependency-aware deletion estimate."""
        if not self.cleanup_preflight():
            return {
                "run_ids": [], "delete_counts": {}, "blocked_runs_by_axiom_fk": [],
                "retained_jobs": [],
                "note": "SQLite destination is missing or has no initialized schema; no rows are available.",
            }
        if not run_ids:
            return {"run_ids": [], "delete_counts": {}, "blocked_runs_by_axiom_fk": [], "retained_jobs": []}
        p = self.ph
        conn = self.connect()
        try:
            with self._cursor(conn) as cur:
                marks = ",".join([p] * len(run_ids))
                cur.execute(f"SELECT run_id,pr_number FROM workflow_run WHERE run_id IN ({marks})", tuple(run_ids))
                runs = cur.fetchall()
                selected = [int(r["run_id"]) for r in runs]
                prs = sorted({int(r["pr_number"]) for r in runs if r["pr_number"] is not None})
                if not selected:
                    return {"run_ids": [], "delete_counts": {}, "blocked_runs_by_axiom_fk": [], "retained_jobs": []}
                tables = self._table_names(cur)
                run_marks = ",".join([p] * len(selected))
                cur.execute(
                    f"SELECT DISTINCT tr.lava_job_id FROM test_result tr "
                    f"JOIN distro_table dt ON dt.id=tr.distro_table_id "
                    f"WHERE dt.run_id IN ({run_marks}) AND tr.lava_job_id IS NOT NULL",
                    tuple(selected),
                )
                job_ids = [int(row["lava_job_id"]) for row in cur.fetchall()]
                blocked_runs = []
                if "premerge_axiom_result" in tables:
                    cur.execute(f"SELECT DISTINCT run_id FROM premerge_axiom_result WHERE run_id IN ({run_marks})", tuple(selected))
                    blocked_runs = [int(r["run_id"]) for r in cur.fetchall()]
                eligible = [rid for rid in selected if rid not in set(blocked_runs)]
                eligible_marks = ",".join([p] * len(eligible)) or "NULL"
                cur.execute(f"SELECT id FROM distro_table WHERE run_id IN ({eligible_marks})", tuple(eligible))
                eligible_dt = [int(r["id"]) for r in cur.fetchall()]
                eligible_dt_marks = ",".join([p] * len(eligible_dt)) or "NULL"
                cur.execute(f"SELECT DISTINCT lava_job_id FROM test_result WHERE distro_table_id IN ({eligible_dt_marks}) AND lava_job_id IS NOT NULL", tuple(eligible_dt))
                eligible_jobs = [int(r["lava_job_id"]) for r in cur.fetchall()]
                retained_jobs = []
                deletable_jobs = []
                for jid in eligible_jobs:
                    cur.execute(
                        f"SELECT COUNT(*) AS n FROM test_result tr JOIN distro_table dt ON dt.id=tr.distro_table_id WHERE tr.lava_job_id={p} AND dt.run_id NOT IN ({eligible_marks})",
                        (jid, *eligible),
                    )
                    shared = int(cur.fetchone()["n"]) > 0
                    legacy = False
                    if "test_analysis" in tables:
                        cur.execute(f"SELECT COUNT(*) AS n FROM test_analysis WHERE job_id={p}", (jid,))
                        legacy = int(cur.fetchone()["n"]) > 0
                    if shared or legacy:
                        retained_jobs.append({"job_id": jid, "shared_outside_selection": shared,
                                              "referenced_by_test_analysis": legacy})
                    else:
                        deletable_jobs.append(jid)
                counts = {
                    "workflow_run": len(eligible), "pull_request_candidates": 0,
                    "distro_table": len(eligible_dt),
                    "test_result": _count(cur, f"SELECT COUNT(*) AS n FROM test_result WHERE distro_table_id IN ({eligible_dt_marks})", tuple(eligible_dt)),
                    "lava_job": len(deletable_jobs), "lava_suite": 0, "lava_test_case": 0,
                    "qt_job_log_status": 0, "qt_testcase_log": 0, "target_orphans_possible": 0,
                    "premerge_axiom_result": 0, "test_analysis": 0, "sync_log": 0,
                }
                if deletable_jobs:
                    jm = ",".join([p] * len(deletable_jobs))
                    cur.execute(f"SELECT id FROM lava_suite WHERE job_id IN ({jm})", tuple(deletable_jobs))
                    suite_ids = [int(r["id"]) for r in cur.fetchall()]
                    sm = ",".join([p] * len(suite_ids)) or "NULL"
                    counts["lava_suite"] = len(suite_ids)
                    counts["lava_test_case"] = _count(cur, f"SELECT COUNT(*) AS n FROM lava_test_case WHERE suite_id IN ({sm})", tuple(suite_ids))
                    counts["qt_job_log_status"] = _count(cur, f"SELECT COUNT(*) AS n FROM qt_job_log_status WHERE job_id IN ({jm})", tuple(deletable_jobs))
                    counts["qt_testcase_log"] = _count(cur, f"SELECT COUNT(*) AS n FROM qt_testcase_log WHERE job_id IN ({jm})", tuple(deletable_jobs))
                deletable_prs = []
                if eligible:
                    for pn in prs:
                        cur.execute(f"SELECT COUNT(*) AS n FROM workflow_run WHERE pr_number={p} AND run_id NOT IN ({eligible_marks})", (pn, *eligible))
                        if int(cur.fetchone()["n"]) == 0:
                            deletable_prs.append(pn)
                target_ids = []
                if eligible_dt:
                    cur.execute(f"SELECT DISTINCT target_id FROM test_result WHERE distro_table_id IN ({eligible_dt_marks})", tuple(eligible_dt))
                    target_ids = [int(r["target_id"]) for r in cur.fetchall()]
                counts["pull_request_candidates"] = len(deletable_prs)
                counts["target_orphans_possible"] = len(target_ids)
                return {
                    "run_ids": selected, "blocked_runs_by_axiom_fk": blocked_runs,
                    "eligible_run_ids": eligible, "candidate_job_ids": job_ids,
                    "deletable_job_ids": deletable_jobs, "retained_jobs": retained_jobs,
                    "pr_numbers": deletable_prs, "target_ids": target_ids,
                    "delete_counts": counts,
                    "note": "Legacy test_analysis, premerge_axiom_result, and sync_log rows are preserved. Runs with Axiom references are blocked; jobs still referenced by retained runs or test_analysis are retained.",
                }
        finally:
            conn.close()

    def execute_cleanup(self, preview: dict) -> dict:
        if not self.cleanup_preflight():
            return {"deleted": False, "reason": "SQLite destination is missing or has no initialized schema"}
        requested_ids = list(preview.get("eligible_run_ids", []))
        if not requested_ids:
            return {"deleted": False, "reason": "no eligible workflow runs", **preview}
        p = self.ph
        conn = self.connect()
        try:
            if self.backend == "sqlite":
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.begin()
            with self._cursor(conn) as cur:
                requested_marks = ",".join([p] * len(requested_ids))
                cur.execute(f"SELECT run_id FROM workflow_run WHERE run_id IN ({requested_marks})", tuple(requested_ids))
                current_ids = [int(row["run_id"]) for row in cur.fetchall()]
                if not current_ids:
                    conn.rollback()
                    return {"deleted": False, "reason": "selected workflow runs no longer exist"}
                tables = self._table_names(cur)
                blocked = []
                current_marks = ",".join([p] * len(current_ids))
                if "premerge_axiom_result" in tables:
                    cur.execute(f"SELECT DISTINCT run_id FROM premerge_axiom_result WHERE run_id IN ({current_marks})", tuple(current_ids))
                    blocked = [int(row["run_id"]) for row in cur.fetchall()]
                run_ids = [rid for rid in current_ids if rid not in set(blocked)]
                if not run_ids:
                    conn.rollback()
                    return {"deleted": False, "reason": "all selected workflow runs are blocked by preserved Axiom references",
                            "retained_blocked_runs": blocked}
                marks = ",".join([p] * len(run_ids))
                # Recompute IDs under the transaction; never rely only on a stale preview.
                cur.execute(f"SELECT id FROM distro_table WHERE run_id IN ({marks})", tuple(run_ids))
                dt_ids = [int(r["id"]) for r in cur.fetchall()]
                dtm = ",".join([p] * len(dt_ids)) or "NULL"
                cur.execute(f"SELECT DISTINCT lava_job_id FROM test_result WHERE distro_table_id IN ({dtm}) AND lava_job_id IS NOT NULL", tuple(dt_ids))
                maybe_jobs = [int(r["lava_job_id"]) for r in cur.fetchall()]
                safe_jobs = []
                retained_jobs = []
                for jid in maybe_jobs:
                    cur.execute(f"SELECT COUNT(*) AS n FROM test_result tr JOIN distro_table dt ON dt.id=tr.distro_table_id WHERE tr.lava_job_id={p} AND dt.run_id NOT IN ({marks})", (jid, *run_ids))
                    shared = int(cur.fetchone()["n"]) > 0
                    legacy = False
                    if "test_analysis" in tables:
                        cur.execute(f"SELECT COUNT(*) AS n FROM test_analysis WHERE job_id={p}", (jid,))
                        legacy = int(cur.fetchone()["n"]) > 0
                    if not shared and not legacy:
                        safe_jobs.append(jid)
                    else:
                        retained_jobs.append({"job_id": jid, "shared_outside_selection": shared,
                                              "referenced_by_test_analysis": legacy})
                cur.execute(f"SELECT DISTINCT pr_number FROM workflow_run WHERE run_id IN ({marks}) AND pr_number IS NOT NULL", tuple(run_ids))
                pr_nums = [int(row["pr_number"]) for row in cur.fetchall()]
                cur.execute(f"SELECT DISTINCT target_id FROM test_result WHERE distro_table_id IN ({dtm})", tuple(dt_ids))
                target_ids = [int(row["target_id"]) for row in cur.fetchall()]
                # Clear selected matrix references first in case the production
                # schema enforces a FK from test_result.lava_job_id to lava_job.
                cur.execute(f"DELETE FROM test_result WHERE distro_table_id IN ({dtm})", tuple(dt_ids))
                if safe_jobs:
                    jm = ",".join([p] * len(safe_jobs))
                    cur.execute(f"SELECT id FROM lava_suite WHERE job_id IN ({jm})", tuple(safe_jobs))
                    suite_ids = [int(r["id"]) for r in cur.fetchall()]
                    sm = ",".join([p] * len(suite_ids)) or "NULL"
                    cur.execute(f"DELETE FROM qt_testcase_log WHERE job_id IN ({jm})", tuple(safe_jobs))
                    cur.execute(f"DELETE FROM qt_job_log_status WHERE job_id IN ({jm})", tuple(safe_jobs))
                    cur.execute(f"DELETE FROM lava_test_case WHERE suite_id IN ({sm})", tuple(suite_ids))
                    cur.execute(f"DELETE FROM lava_suite WHERE job_id IN ({jm})", tuple(safe_jobs))
                    cur.execute(f"DELETE FROM lava_job WHERE job_id IN ({jm})", tuple(safe_jobs))
                cur.execute(f"DELETE FROM distro_table WHERE run_id IN ({marks})", tuple(run_ids))
                cur.execute(f"DELETE FROM workflow_run WHERE run_id IN ({marks})", tuple(run_ids))
                # Remove only PR dictionary rows with no remaining workflow.
                if pr_nums:
                    pm = ",".join([p] * len(pr_nums))
                    cur.execute(f"DELETE FROM pull_request WHERE pr_number IN ({pm}) AND pr_number NOT IN (SELECT pr_number FROM workflow_run WHERE pr_number IS NOT NULL)", tuple(pr_nums))
                if target_ids:
                    tm = ",".join([p] * len(target_ids))
                    cur.execute(f"DELETE FROM target WHERE id IN ({tm}) AND id NOT IN (SELECT target_id FROM test_result)", tuple(target_ids))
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

    def _many(self, cur, sql: str, rows: list[tuple]) -> None:
        if rows:
            cur.executemany(sql, rows)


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
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        ist = timezone(timedelta(hours=5, minutes=30), "Asia/Kolkata")
        return parsed.astimezone(ist).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(value)


def _duration(start: str | None, end: str | None) -> int | None:
    if not start or not end:
        return None
    try:
        a = datetime.fromisoformat(start.replace("Z", "+00:00"))
        b = datetime.fromisoformat(end.replace("Z", "+00:00"))
        return max(0, int((b - a).total_seconds()))
    except Exception:
        return None

