from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Cell:
    test_name: str
    target: str
    result: str
    raw_cell: str = ""
    lava_url: str | None = None
    known_issue_url: str | None = None
    lava_job_id: int | None = None
    lava_suite_id: int | None = None
    lava_test_id: int | None = None
    candidate_job_ids: list[int] = field(default_factory=list)
    unresolved_reason: str | None = None

    def json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SuiteData:
    suite_id: int | None
    raw_name: str
    name: str
    cases: list[dict[str, Any]] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        counts = {"total": len(self.cases), "passed": 0, "failed": 0, "skipped": 0}
        for case in self.cases:
            result = str(case.get("result", "")).casefold()
            if result == "pass":
                counts["passed"] += 1
            elif result == "fail":
                counts["failed"] += 1
            elif result in {"skip", "skipped"}:
                counts["skipped"] += 1
        return counts


@dataclass
class JobData:
    job_id: int
    device: str | None = None
    device_type: str | None = None
    worker: str | None = None
    status: str | None = None
    duration_seconds: float | None = None
    created_at: str | None = None
    started_at: str | None = None
    suites: list[SuiteData] = field(default_factory=list)
    testcase_index: list[dict[str, Any]] = field(default_factory=list)
    candidate_only: bool = False
    error: str | None = None

    def json(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "device": self.device,
            "device_type": self.device_type,
            "worker": self.worker,
            "status": self.status,
            "duration_seconds": self.duration_seconds,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "candidate_only": self.candidate_only,
            "error": self.error,
            "suites": [
                {"lava_suite_id": s.suite_id, "suite_name": s.name,
                 **s.counts, "test_cases": s.cases}
                for s in self.suites
            ],
            "testcase_index": self.testcase_index,
        }


@dataclass
class DistroData:
    distro: str
    source: str
    artifact_id: int | None
    summary_line: str
    devices: list[str]
    cells: list[Cell]
    all_jobs: list[dict[str, Any]] = field(default_factory=list)

    def json(self) -> dict[str, Any]:
        return {
            "distro": self.distro,
            "source": self.source,
            "artifact_id": self.artifact_id,
            "summary_line": self.summary_line,
            "devices": self.devices,
            "cells": [c.json() for c in self.cells],
            "all_jobs": self.all_jobs,
        }


@dataclass
class WorkflowData:
    run: dict[str, Any]
    pr: dict[str, Any]
    distros: list[DistroData]
    jobs: dict[int, JobData] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)
    node_results: list[dict[str, Any]] = field(default_factory=list)

    def json(self) -> dict[str, Any]:
        return {
            "workflow": self.run,
            "pull_request": self.pr,
            "distros": [d.json() for d in self.distros],
            "lava_jobs": [self.jobs[key].json() for key in sorted(self.jobs)],
            "qt_logs": {
                "status": "deferred in JSON mode",
                "raw_log_text": "<not fetched in JSON mode>",
            },
            "errors": self.errors,
            "nodes": self.node_results,
        }

