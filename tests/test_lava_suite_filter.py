import datetime as dt
import unittest
import xmlrpc.client
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from qli_data_fetcher.config import Settings
from qli_data_fetcher.lava import LavaClient
from qli_data_fetcher.qtlogs import build_log_rows
from tests.helpers import settings_for


class LavaSuiteFilterTests(unittest.TestCase):
    def test_fetch_job_decodes_multicall_responses_without_changing_job_data(self):
        settings = replace(settings_for(Path("unused.sqlite3")),
                           lava_username="lava-user", lava_token="lava-token")
        client = LavaClient(settings)
        server = Mock()
        details = {
            "id": "550078", "actual_device_id": "device-A", "device_type": "type-A",
            "submit_time": dt.datetime(2026, 11, 26, 10, 0),
            "start_time": dt.datetime(2026, 11, 26, 10, 1),
            "end_time": dt.datetime(2026, 11, 26, 10, 2),
        }
        suite = {"name": "2_smoke", "id": 12}
        testcase = {"id": 102, "name": "boot", "suite": "2_smoke", "result": "pass"}
        case = {"name": "boot", "result": "pass", "measurement": "1.25", "unit": "s"}
        server.system.multicall.side_effect = [
            [
                [details],
                [{"job_state": "Finished"}],
                [{"job_health": "Complete"}],
                [[{"name": "lava", "id": 10}, suite]],
                [[
                    {"id": 100, "name": "internal-check", "suite": "lava", "result": "pass"},
                    testcase,
                ]],
            ],
            [
                [{"worker_host": "worker-A"}],
                [[case]],
            ],
        ]
        client._server = Mock(return_value=server)

        job = client.fetch_job(550078)

        self.assertEqual(job.job_id, 550078)
        self.assertEqual(job.device, "device-A")
        self.assertEqual(job.device_type, "type-A")
        self.assertEqual(job.worker, "worker-A")
        self.assertEqual(job.status, "complete")
        self.assertEqual(job.duration_seconds, 60)
        self.assertEqual([(item.raw_name, item.name) for item in job.suites], [("2_smoke", "smoke")])
        self.assertEqual(job.suites[0].cases, [{
            "name": "boot", "result": "pass", "measurement": 1.25, "unit": "s",
        }])
        self.assertEqual(job.testcase_index, [{
            "lava_test_id": 102, "name": "boot", "suite_raw_name": "2_smoke",
            "suite_name": "smoke", "lava_suite_id": 12, "result": "pass",
        }])
        self.assertEqual(server.system.multicall.call_count, 2)
        self.assertEqual(client.metrics_snapshot(), {
            "multicall_requests": 2, "multicall_subcalls": 7,
            "individual_requests": 0, "multicall_fallback_groups": 0,
            "multicall_fallback_subcalls": 0,
        })

    def test_multicall_subcall_fault_falls_back_only_for_that_call(self):
        settings = replace(settings_for(Path("unused.sqlite3")),
                           lava_username="lava-user", lava_token="lava-token")
        client = LavaClient(settings)
        server = Mock()
        server.system.multicall.return_value = [
            xmlrpc.client.Fault(1, "temporary subcall failure"),
            ["version-A"],
        ]
        server.scheduler.job_state.return_value = {"job_state": "Finished"}

        result = client._call_group(server, [
            ("scheduler.job_state", ["550078"]),
            ("system.version", []),
        ])

        self.assertEqual(result, [{"job_state": "Finished"}, "version-A"])
        server.scheduler.job_state.assert_called_once_with("550078")
        self.assertEqual(client.metrics_snapshot(), {
            "multicall_requests": 1, "multicall_subcalls": 2,
            "individual_requests": 1, "multicall_fallback_groups": 0,
            "multicall_fallback_subcalls": 1,
        })

    def test_infrastructure_suite_and_testcases_are_excluded_from_job_data(self):
        settings = replace(settings_for(Path("unused.sqlite3")),
                           lava_username="lava-user", lava_token="lava-token")
        client = LavaClient(settings)
        server = Mock()
        server.scheduler.job_details.return_value = {
            "id": "550078", "actual_device_id": "device-A", "device_type": "type-A",
        }
        server.scheduler.job_state.return_value = {"job_state": "Finished"}
        server.scheduler.job_health.return_value = {"job_health": "Complete"}
        server.scheduler.devices.show.return_value = {"worker_host": "worker-A"}
        server.results.get_testjob_suites_list_yaml.return_value = [
            {"name": "lava", "id": 10},
            {"name": "1_lava", "id": 11},
            {"name": "2_smoke", "id": 12},
        ]
        server.results.get_testjob_results_yaml.return_value = [
            {"id": 100, "name": "internal-check", "suite": "lava", "result": "pass"},
            {"id": 101, "name": "prefixed-internal-check", "suite": "1_lava", "result": "pass"},
            {"id": 102, "name": "boot", "suite": "2_smoke", "result": "pass"},
        ]
        server.results.get_testsuite_results_yaml.return_value = [
            {"name": "boot", "result": "pass"},
        ]
        client._server = Mock(return_value=server)

        job = client.fetch_job(550078)

        self.assertEqual([(suite.raw_name, suite.name) for suite in job.suites], [("2_smoke", "smoke")])
        self.assertEqual([case["name"] for case in job.suites[0].cases], ["boot"])
        self.assertEqual([test["name"] for test in job.testcase_index], ["boot"])
        server.results.get_testsuite_results_yaml.assert_called_once_with("550078", "2_smoke")

    def test_qt_log_rows_skip_the_lava_suite(self):
        raw_log = """
- msg: "<LAVA_SIGNAL_STARTRUN lava>"
- msg: "internal infrastructure output"
- msg: "<LAVA_SIGNAL_ENDRUN lava>"
- msg: "<LAVA_SIGNAL_STARTRUN 1_smoke>"
- msg: "test output"
- msg: "<LAVA_SIGNAL_ENDRUN 1_smoke>"
"""

        payload = build_log_rows(
            550078, {"status": "complete", "device": "device-A"},
            ["AudioRecord"], raw_log,
        )

        self.assertEqual([row[1] for row in payload["rows"]], ["smoke"])
        self.assertNotIn("internal infrastructure output", payload["rows"][0][3])


if __name__ == "__main__":
    unittest.main()
