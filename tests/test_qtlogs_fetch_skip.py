import unittest

from qli_data_fetcher.qtlogs import build_log_rows, needs_raw_log

JOB = {"status": "complete", "device": "device-A", "device_type": "dt", "worker": "w1"}
RAW_LOG = """
- msg: "<LAVA_SIGNAL_STARTRUN 1_smoke>"
- msg: "test output"
- msg: "<LAVA_SIGNAL_ENDRUN 1_smoke>"
"""


class NeedsRawLogTests(unittest.TestCase):
    def test_a_boot_only_complete_job_does_not_need_its_log(self):
        for testcases in ([], ["boot"], ["BOOT"], ["Boot"]):
            with self.subTest(testcases=testcases):
                self.assertFalse(needs_raw_log("complete", testcases))

    def test_a_complete_job_with_real_testcases_needs_its_log(self):
        self.assertTrue(needs_raw_log("complete", ["AudioRecord"]))
        self.assertTrue(needs_raw_log("complete", ["boot", "AudioRecord"]))

    def test_an_incomplete_job_needs_its_log_for_the_exception_text(self):
        for testcases in ([], ["boot"], ["AudioRecord"]):
            with self.subTest(testcases=testcases):
                self.assertTrue(needs_raw_log("incomplete", testcases))

    def test_any_other_state_does_not_need_its_log(self):
        for status in ("running", "canceled", "submitted", "unknown", None, ""):
            with self.subTest(status=status):
                self.assertFalse(needs_raw_log(status, ["AudioRecord"]))


class SkippedFetchProducesTheSameRowsTests(unittest.TestCase):
    def test_a_boot_only_job_ignores_the_log_body(self):
        # This is what makes skipping the download safe: the body is unused, so
        # passing "" instead of fetching megabytes changes nothing.
        with_log = build_log_rows(550078, JOB, ["boot"], RAW_LOG)
        without_log = build_log_rows(550078, JOB, ["boot"], "")
        self.assertEqual(with_log, without_log)
        self.assertEqual(with_log["rows"][0][3], "(boot-only job — no testcase log emitted)")

    def test_a_job_with_no_testcases_ignores_the_log_body(self):
        self.assertEqual(build_log_rows(550078, JOB, [], RAW_LOG),
                         build_log_rows(550078, JOB, [], ""))

    def test_an_unhandled_state_ignores_the_log_body(self):
        job = dict(JOB, status="running")
        self.assertEqual(build_log_rows(550078, job, ["AudioRecord"], RAW_LOG),
                         build_log_rows(550078, job, ["AudioRecord"], ""))

    def test_a_job_that_needs_its_log_still_uses_it(self):
        payload = build_log_rows(550078, JOB, ["AudioRecord"], RAW_LOG)
        self.assertNotEqual(payload, build_log_rows(550078, JOB, ["AudioRecord"], ""))
        self.assertIn("test output", payload["rows"][0][3])


if __name__ == "__main__":
    unittest.main()
