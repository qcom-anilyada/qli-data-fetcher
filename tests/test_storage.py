import sqlite3
import tempfile
import unittest
from pathlib import Path

from qli_data_fetcher.storage import AlreadyIngested, Store

from tests.helpers import qt_payload, settings_for, workflow_data


class SQLiteStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "stage.sqlite3"
        self.store = Store("sqlite", settings_for(self.db_path))
        self.store.ensure_schema()

    def tearDown(self):
        self.temp.cleanup()

    def test_workflow_insert_is_idempotent_and_persists_known_issue_and_lava_fields(self):
        data = workflow_data(101, 501, 9001)
        self.store.persist_workflow(data, {9001: qt_payload(9001)})
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        result = conn.execute(
            "SELECT tr.result,tr.lava_job_id,tr.lava_suite_id,tr.lava_test_id,tr.known_issue_url "
            "FROM test_result tr JOIN distro_table dt ON dt.id=tr.distro_table_id WHERE dt.run_id=101"
        ).fetchone()
        self.assertEqual(result["known_issue_url"], "https://issues.example/known/1")
        self.assertEqual((result["lava_job_id"], result["lava_suite_id"], result["lava_test_id"]),
                         (9001, 10001, 11001))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM lava_test_case").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT worker FROM lava_job WHERE job_id=9001").fetchone()[0], "worker-9001")
        self.assertEqual(conn.execute("SELECT log_text FROM qt_testcase_log WHERE job_id=9001").fetchone()[0], "suite output")
        conn.close()

        changed = workflow_data(101, 501, 9002)
        changed.distros[0].cells[0].result = "fail"
        with self.assertRaises(AlreadyIngested):
            self.store.persist_workflow(changed)
        conn = sqlite3.connect(self.db_path)
        self.assertEqual(conn.execute("SELECT result FROM test_result").fetchone()[0], "pass")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM lava_job").fetchone()[0], 1)
        conn.close()

    def test_qt_log_job_with_error_status_is_still_idempotently_skipped(self):
        self.assertTrue(self.store.persist_log_job(9301, {
            "job_status": "complete", "fetch_status": "error", "suite_count": 0,
            "case_count": 0, "error_msg": "temporary LAVA error", "rows": [],
        }))
        self.assertFalse(self.store.persist_log_job(9301, qt_payload(9301, "new content")))
        conn = sqlite3.connect(self.db_path)
        status = conn.execute("SELECT fetch_status,error_msg FROM qt_job_log_status WHERE job_id=9301").fetchone()
        self.assertEqual(status, ("error", "temporary LAVA error"))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM qt_testcase_log WHERE job_id=9301").fetchone()[0], 0)
        conn.close()

    def test_empty_run_selection_does_not_expand_to_all_pending_logs(self):
        self.store.persist_workflow(workflow_data(111, 511, 9111))
        self.assertEqual(self.store.pending_log_jobs([]), {})
        self.assertEqual(self.store.pending_log_jobs(), {9111: ["boot"]})

    def test_cleanup_preview_deletes_axiom_and_test_analysis_rows_with_their_parents(self):
        self.store.persist_workflow(workflow_data(201, 601, 9201, "shared-device"), {9201: qt_payload(9201)})
        self.store.persist_workflow(workflow_data(202, 601, 9201, "shared-device"))
        self.store.persist_workflow(workflow_data(203, 603, 9202), {9202: qt_payload(9202)})
        self.store.persist_workflow(workflow_data(204, 604, 9203), {9203: qt_payload(9203)})
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO premerge_axiom_result (run_id,target_display,vtype,config) VALUES (202,'target','type','config')")
        conn.execute("INSERT INTO test_analysis (job_id,suite_name,testcase_name) VALUES (9202,'smoke','boot')")
        conn.execute("INSERT INTO sync_log (status) VALUES ('keep')")
        conn.commit()
        conn.close()

        # Run 201 is left out of the selection so job 9201 (shared with 202)
        # stays "shared outside the selection" and is retained.
        preview = self.store.cleanup_preview([202, 203, 204])
        self.assertNotIn("blocked_runs_by_axiom_fk", preview)
        self.assertEqual(preview["eligible_run_ids"], [202, 203, 204])
        retained = {item["job_id"] for item in preview["retained_jobs"]}
        self.assertEqual(retained, {9201})
        self.assertEqual(preview["deletable_job_ids"], [9202, 9203])
        self.assertEqual(preview["delete_counts"]["premerge_axiom_result"], 1)
        self.assertEqual(preview["delete_counts"]["test_analysis"], 1)

        conn = sqlite3.connect(self.db_path)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM workflow_run").fetchone()[0], 4)
        conn.close()

        result = self.store.execute_cleanup(preview)
        self.assertTrue(result["deleted"])
        self.assertNotIn("retained_blocked_runs", result)
        conn = sqlite3.connect(self.db_path)
        self.assertEqual({row[0] for row in conn.execute("SELECT run_id FROM workflow_run")}, {201})
        self.assertEqual({row[0] for row in conn.execute("SELECT job_id FROM lava_job")}, {9201})
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM qt_job_log_status WHERE job_id=9203").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM test_analysis WHERE job_id=9202").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM premerge_axiom_result WHERE run_id=202").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sync_log").fetchone()[0], 1)
        self.assertEqual({row[0] for row in conn.execute("SELECT pr_number FROM pull_request")}, {601})
        conn.close()

    def test_cleanup_missing_sqlite_database_is_a_safe_dry_run(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = Store("sqlite", settings_for(Path(folder) / "not-created.sqlite3"))
            self.assertFalse(missing.cleanup_preflight())
            preview = missing.cleanup_preview([1])
            self.assertIn("no initialized schema", preview["note"])
            self.assertFalse(missing.execute_cleanup(preview)["deleted"])
            self.assertFalse(missing.settings.sqlite_path.exists())


if __name__ == "__main__":
    unittest.main()
