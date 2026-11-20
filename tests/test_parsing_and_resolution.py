import unittest

from qli_data_fetcher.models import DistroData, JobData
from qli_data_fetcher.parsing import parse_summary
from qli_data_fetcher.pipeline import _resolve_cells


SUMMARY = """
<details><summary>All results</summary>
| Test | device-A | device-B | Test |
| --- | --- | --- | --- |
| boot | [pass](https://lava.infra.foundries.io/results/5001) | na | boot |
| AudioRecord_Config01 | [known failure](https://issues.example/known/77) | na | AudioRecord_Config01 |
| ordinary-fail | fail | na | ordinary-fail |
| unresolved-fail | fail | na | unresolved-fail |
| Test | device-A | device-B | Test |
</details>

<details><summary>Failures</summary>
| Test | Target | Status |
| --- | --- | --- |
| AudioRecord_Config01 | device-A | [known failure](https://lava.infra.foundries.io/results/testcase/9001) |
| ordinary-fail | device-A | [fail](https://lava.infra.foundries.io/results/testcase/9002) |
</details>

<details><summary>All jobs summary</summary>
| Job ID | Device | State | Health |
| --- | --- | --- | --- |
| [5001](https://lava.infra.foundries.io/results/5001) | device-A | Finished | Complete |
</details>
"""


class SummaryParsingTests(unittest.TestCase):
    def setUp(self):
        parsed = parse_summary(SUMMARY, "qcom-distro", "fixture")
        self.distro = DistroData(**parsed)
        self.cells = {(cell.test_name, cell.target): cell for cell in self.distro.cells}

    def test_repeated_test_edges_and_all_jobs_are_parsed(self):
        self.assertEqual(self.distro.devices, ["device-A", "device-B"])
        self.assertEqual(len(self.distro.cells), 8)
        self.assertEqual(self.distro.all_jobs[0]["job_id"], 5001)
        self.assertEqual(self.distro.all_jobs[0]["target"], "device-A")
        self.assertEqual(self.cells[("ordinary-fail", "device-A")].lava_test_id, 9002)

    def test_known_issue_url_and_failure_table_lava_url_are_separate(self):
        cell = self.cells[("AudioRecord_Config01", "device-A")]
        self.assertEqual(cell.result, "known failure")
        self.assertEqual(cell.known_issue_url, "https://issues.example/known/77")
        self.assertEqual(cell.lava_url, "https://lava.infra.foundries.io/results/testcase/9001")
        self.assertEqual(cell.lava_test_id, 9001)
        self.assertEqual(cell.candidate_job_ids, [5001])

    def test_resolves_suite_and_test_ids_from_lava_job_but_leaves_ambiguous_missing(self):
        job = JobData(
            job_id=5001, device="device-A", device_type="type-A", worker="worker-A",
            status="complete", testcase_index=[
                {"name": "AudioRecord_Config01", "lava_test_id": 9001, "lava_suite_id": 8001},
                {"name": "ordinary-fail", "lava_test_id": 9002, "lava_suite_id": 8001},
            ],
        )
        result = _resolve_cells([self.distro], {5001: job})
        known = self.cells[("AudioRecord_Config01", "device-A")]
        self.assertEqual((known.lava_job_id, known.lava_suite_id, known.lava_test_id), (5001, 8001, 9001))
        missing = self.cells[("unresolved-fail", "device-A")]
        self.assertEqual(missing.lava_url, "unresolved")
        self.assertIn("no matching testcase", missing.unresolved_reason)
        not_applicable = self.cells[("unresolved-fail", "device-B")]
        self.assertIsNone(not_applicable.lava_url)
        self.assertEqual(result["unresolved"], 1)

    def test_multiple_matching_lava_jobs_are_not_guessed(self):
        cell = self.cells[("unresolved-fail", "device-A")]
        cell.candidate_job_ids = [5101, 5102]
        jobs = {
            jid: JobData(job_id=jid, testcase_index=[
                {"name": "unresolved-fail", "lava_test_id": None,
                 "lava_suite_id": jid + 1},
            ]) for jid in (5101, 5102)
        }
        _resolve_cells([self.distro], jobs)
        self.assertEqual(cell.lava_url, "unresolved")
        self.assertIn("ambiguous", cell.unresolved_reason)

    def test_failed_identifier_lookup_preserves_a_valid_matrix_lava_link(self):
        cell = self.cells[("ordinary-fail", "device-A")]
        source_url = cell.lava_url
        result = _resolve_cells([self.distro], {})
        self.assertEqual(cell.lava_url, source_url)
        self.assertEqual(cell.lava_test_id, 9002)
        self.assertIsNone(cell.lava_job_id)
        self.assertIn("could not verify", cell.unresolved_reason)
        self.assertGreaterEqual(result["unresolved"], 1)


if __name__ == "__main__":
    unittest.main()
