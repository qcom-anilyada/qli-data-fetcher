"""Run tracking rows for the dashboard.

Two tables, two audiences, and the split matters. `sync_log` is the scheduler's
history, and the live scheduler derives its next window from
`MAX(sync_log.date_to) - 1 day`; an ad-hoc CLI backfill of an old range written
there would drag the scheduler backwards over ground it has already covered.
Manual runs therefore write `sync_progress`, which is the table the dashboard
polls for live progress, and only scheduled runs write `sync_log`.

Everything in this module is observability. A tracking failure must never
change an ingest's outcome, so every statement is guarded: the first failure
logs one warning, and the tracker then disables itself for the rest of the run.
"""

from __future__ import annotations

import logging
import os
import re

from .storage import SQLITE_NOW_IST, Store

LOGGER = logging.getLogger(__name__)

AUTO = "auto"
MANUAL = "manual"
SCHEDULED = "scheduled"
OFF = "off"
MODES = (AUTO, MANUAL, SCHEDULED, OFF)

TABLE_FOR_MODE = {MANUAL: "sync_progress", SCHEDULED: "sync_log"}

# Live vocabularies, read off apt_qli. sync_log uses running/success/error;
# sync_progress defaults to 'queued' and its finished rows say 'completed'.
RUNNING = "running"
LOG_SUCCESS = "success"
PROGRESS_SUCCESS = "completed"
FAILED = "error"

# Live column widths. current_step is varchar(10), which holds the node ordinal
# and nothing else, so the readable node name goes to step_detail (varchar(500)).
STEP_WIDTH = 10
DETAIL_WIDTH = 500
ACTOR_WIDTH = 50
ERROR_WIDTH = 2000

_ORDINAL = re.compile(r"^(N\d+)")

COUNTER_KEYS = ("runs_synced", "prs_synced", "tables_synced", "jobs_triaged")


def resolve_mode(choice: str | None) -> str:
    """Turn `auto` into a concrete routing decision.

    GitHub Actions sets GITHUB_ACTIONS=true in every job, so that variable is
    what distinguishes a scheduled run from somebody's terminal.
    """
    mode = (choice or AUTO).casefold()
    if mode != AUTO:
        return mode
    return SCHEDULED if os.environ.get("GITHUB_ACTIONS", "").casefold() == "true" else MANUAL


def default_actor() -> str:
    for name in ("GITHUB_ACTOR", "USERNAME", "USER"):
        value = os.environ.get(name)
        if value:
            return value[:ACTOR_WIDTH]
    return "user"


def tracker_for(store: Store | None, mode: str | None, logger: logging.Logger | None = None,
                triggered_by: str | None = None) -> SyncTracker:
    """Build the tracker a run should use, or a no-op one.

    A missing tracking table is a reason to stop tracking, never a reason to
    stop ingesting, which is why the tracking tables are probed rather than
    being part of the destination's hard preconditions. `store` is None in the
    modes that write no database at all, and those are never tracked.
    """
    log = logger or LOGGER
    resolved = resolve_mode(mode)
    if store is None or resolved == OFF:
        return SyncTracker(store, None, log)
    table = TABLE_FOR_MODE.get(resolved)
    if table is None:
        log.warning("unknown --sync-tracking value %r; tracking disabled", mode)
        return SyncTracker(store, None, log)
    if table not in getattr(store, "tracking_tables", set()):
        log.warning("destination has no %s table; run tracking disabled", table)
        return SyncTracker(store, None, log)
    return SyncTracker(store, table, log, triggered_by or default_actor())


class SyncTracker:
    """One tracking row, updated in place as the run proceeds.

    Holds its own autocommit connection. The ingest's own connection sits
    inside a long transaction per workflow, so progress written through it
    would be invisible to the dashboard until that transaction committed --
    which defeats the point of a progress table.
    """

    def __init__(self, store: Store | None, table: str | None,
                 logger: logging.Logger | None = None, triggered_by: str = "user") -> None:
        self.store = store
        self.table = table
        self.logger = logger or LOGGER
        self.triggered_by = triggered_by[:ACTOR_WIDTH]
        self.sync_id: int | None = None
        self.enabled = table is not None
        self._conn = None
        self._total = 0
        self._done = 0
        self._reported = False

    # --- plumbing ---------------------------------------------------------

    @property
    def active(self) -> bool:
        return self.enabled and self.sync_id is not None

    @property
    def ph(self) -> str:
        """Parameter marker of the destination; "?" is the inert default."""
        return self.store.ph if self.store is not None else "?"

    def _run(self, sql: str, params: tuple) -> int | None:
        store = self.store
        if not self.enabled or store is None:
            return None
        try:
            if self._conn is None:
                self._conn = store.connect(autocommit=True)
            conn = self._conn
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                row_id = cur.lastrowid
            finally:
                cur.close()
            # Harmless under autocommit on both backends, and the one thing
            # that makes the row visible if autocommit were ever not honoured.
            conn.commit()
            return int(row_id) if row_id else None
        except Exception as exc:
            self._disable(exc)
            return None

    def _disable(self, exc: Exception) -> None:
        self.enabled = False
        if not self._reported:
            self._reported = True
            self.logger.warning("run tracking disabled (%s): %s: %s",
                                self.table, type(exc).__name__, exc)
        self.close()

    def _now(self) -> str:
        """Server-side clock expression. SQLite's CURRENT_TIMESTAMP is UTC."""
        if self.store is not None and self.store.backend == "mysql":
            return "NOW()"
        return SQLITE_NOW_IST

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    # --- lifecycle --------------------------------------------------------

    def start(self, date_from: str | None = None, date_to: str | None = None,
              total_steps: int = 0) -> None:
        if not self.enabled:
            return
        self.total(total_steps)
        p = self.ph
        if self.table == "sync_progress":
            self.sync_id = self._run(
                "INSERT INTO sync_progress "
                "(sync_type,date_from,date_to,status,current_step,step_detail,progress_pct,triggered_by) "
                f"VALUES ({','.join([p] * 8)})",
                (MANUAL, date_from, date_to, RUNNING, "N0", "Starting", 0, self.triggered_by))
        else:
            self.sync_id = self._run(
                f"INSERT INTO sync_log (status,date_from,date_to) VALUES ({p},{p},{p})",
                (RUNNING, date_from, date_to))
        if self.sync_id is None and self.enabled:
            self.logger.warning("run tracking disabled (%s): insert returned no row id", self.table)
            self.enabled = False
            self.close()

    def dates(self, date_from: str | None, date_to: str | None) -> None:
        """Backfill the window once it is known.

        A --workflow-id run has no date range on the command line; the range it
        actually covered is only known after the run metadata is fetched.
        """
        if not self.active or not (date_from or date_to):
            return
        p = self.ph
        self._run(f"UPDATE {self.table} SET date_from={p}, date_to={p} WHERE id={p}",
                  (date_from, date_to, self.sync_id))

    def total(self, steps: int) -> None:
        """Declare how many steps the run expects, for progress_pct."""
        try:
            self._total = max(0, int(steps))
        except (TypeError, ValueError):
            self._total = 0

    def step(self, name: str, run_id: int | None = None) -> None:
        """Record the step now starting. Called for every node, in every mode."""
        if not self.active or self.table != "sync_progress":
            # sync_log has no progress columns; its row is written once at the
            # start and once at the end, exactly as the scheduler writes it.
            if self.active:
                self._done += 1
            return
        self._done += 1
        detail = name if run_id is None else "{} run={}".format(name, run_id)
        p = self.ph
        self._run(
            f"UPDATE sync_progress SET current_step={p}, step_detail={p}, progress_pct={p} WHERE id={p}",
            (_ordinal(name), detail[:DETAIL_WIDTH], self._pct(), self.sync_id))

    def _pct(self) -> int:
        # Capped below 100 while work remains: only finish() may claim 100, so
        # a polled row can never read complete while the run is still going.
        if self._total <= 0:
            return 0
        return min(99, int(self._done * 100 / self._total))

    def finish(self, status: str = "ok", counters: dict | None = None,
               error_msg: str | None = None, detail: str | None = None) -> None:
        if not self.active:
            self.close()
            return
        ok = status == "ok"
        counts = {key: int((counters or {}).get(key, 0) or 0) for key in COUNTER_KEYS}
        p = self.ph
        error = (error_msg or None)
        if error is not None:
            error = str(error)[:ERROR_WIDTH]
        if self.table == "sync_progress":
            summary = detail or "Sync complete - {} runs, {} PRs, {} distro tables".format(
                counts["runs_synced"], counts["prs_synced"], counts["tables_synced"])
            self._run(
                f"UPDATE sync_progress SET status={p}, finished_at={self._now()}, "
                f"current_step={p}, step_detail={p}, progress_pct={p}, error_msg={p} WHERE id={p}",
                (PROGRESS_SUCCESS if ok else FAILED,
                 ("✓" if ok else "x")[:STEP_WIDTH],
                 (summary if ok else (error or "Sync failed"))[:DETAIL_WIDTH],
                 100 if ok else self._pct(), error, self.sync_id))
        else:
            self._run(
                f"UPDATE sync_log SET status={p}, finished_at={self._now()}, "
                f"runs_synced={p}, prs_synced={p}, tables_synced={p}, jobs_triaged={p}, "
                f"error_msg={p} WHERE id={p}",
                (LOG_SUCCESS if ok else FAILED, counts["runs_synced"], counts["prs_synced"],
                 counts["tables_synced"], counts["jobs_triaged"], error, self.sync_id))
        self.close()


def _ordinal(name: str) -> str:
    """"N5_parallel_LAVA_XMLRPC_enrichment" -> "N5"; current_step is varchar(10)."""
    match = _ORDINAL.match(str(name))
    return (match.group(1) if match else str(name))[:STEP_WIDTH]
