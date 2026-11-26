import unittest

from qli_data_fetcher.pipeline import _duration_summary


class PerformanceHelperTests(unittest.TestCase):
    def test_duration_summary_reports_true_median_and_percentile(self):
        summary = _duration_summary({1: 1.0, 2: 3.0, 3: 5.0, 4: 9.0})

        self.assertEqual(summary["timing_jobs"], 4)
        self.assertEqual(summary["median_seconds"], 4.0)
        self.assertEqual(summary["p95_seconds"], 9.0)
        self.assertEqual(summary["max_seconds"], 9.0)
        self.assertEqual(summary["slowest_jobs"], [
            {"job_id": 4, "seconds": 9.0},
            {"job_id": 3, "seconds": 5.0},
            {"job_id": 2, "seconds": 3.0},
            {"job_id": 1, "seconds": 1.0},
        ])


if __name__ == "__main__":
    unittest.main()
