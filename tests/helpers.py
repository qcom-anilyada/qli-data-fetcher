from __future__ import annotations

from pathlib import Path

from qli_data_fetcher.config import Settings
from qli_data_fetcher.models import Cell, DistroData, JobData, SuiteData, WorkflowData


def settings_for(path: Path) -> Settings:
    return Settings(
        github_token="", github_auth_mode="token", lava_username="", lava_token="",
        lava_host="lava.infra.foundries.io", lava_ssl_verify=True,
        sqlite_path=path, mysql_host="", mysql_port=3306, mysql_user="",
        mysql_password="", mysql_database="apt_qli",
        lava_workers=2, lava_log_workers=2, github_workers=2,
        expected_master_distros=("qcom-distro",),
        expected_wrynose_distros=(),
    )


def workflow_data(run_id: int, pr_number: int, job_id: int, target: str | None = None) -> WorkflowData:
    job = JobData(
        job_id=job_id, device=target or f"device-{job_id}",
        device_type="device-type", worker=f"worker-{job_id}", status="complete",
        duration_seconds=20.5, created_at="2026-11-01T00:00:00Z",
        started_at="2026-11-01T00:00:10Z",
        suites=[SuiteData(suite_id=job_id + 1000, raw_name="1_smoke", name="smoke",
                          cases=[{"name": "boot", "result": "pass", "measurement": None, "unit": None}])],
        testcase_index=[{"name": "boot", "lava_test_id": job_id + 2000,
                         "lava_suite_id": job_id + 1000, "suite_name": "smoke"}],
    )
    cell = Cell(
        test_name="boot", target=target or f"device-{job_id}", result="pass",
        lava_url=f"https://lava.infra.foundries.io/results/testcase/{job_id + 2000}",
        known_issue_url="https://issues.example/known/1", lava_job_id=job_id,
        lava_suite_id=job_id + 1000, lava_test_id=job_id + 2000,
    )
    return WorkflowData(
        run={"run_id": run_id, "pr_number": pr_number, "workflow_file": "test-pr.yml",
             "conclusion": "success", "created_at": "2026-11-01T00:00:00Z",
             "run_started_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-01T00:01:00Z"},
        pr={"pr_number": pr_number, "pr_title": f"PR {pr_number}", "pr_author": "author",
            "pr_url": f"https://github.com/example/repo/pull/{pr_number}", "state": "closed",
            "base_branch": "master", "pr_category": "master",
            "created_at": "2026-10-01T00:00:00Z", "merged_at": None},
        distros=[DistroData(distro="qcom-distro", source="fixture", artifact_id=None,
                            summary_line="Pass: 1 Fail: 0 Total: 1", devices=[cell.target], cells=[cell])],
        jobs={job_id: job},
    )


def qt_payload(job_id: int, body: str = "suite output") -> dict:
    return {
        "job_status": "complete", "fetch_status": "ok", "suite_count": 1,
        "case_count": 0, "error_msg": None,
        "rows": [(job_id, "smoke", "smoke", body, "suite_log", 1,
                  f"device-{job_id}", "device-type", f"worker-{job_id}")],
    }
