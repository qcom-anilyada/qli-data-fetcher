from __future__ import annotations

from typing import Any

import yaml

from .models import JobData
from .parsing import is_lava_suite, normalize_suite_name, yaml_load


def parse_entries(text: str) -> list[dict]:
    try:
        parsed = yaml_load(text)
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
    except yaml.YAMLError:
        pass
    rows = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            try:
                item = yaml_load(stripped[2:])
                if isinstance(item, dict):
                    rows.append(item)
            except yaml.YAMLError:
                continue
    return rows


def slice_suite_logs(text: str) -> dict[str, str]:
    entries = parse_entries(text)
    pieces: dict[str, list[str]] = {}
    active = None
    saw_markers = False
    for entry in entries:
        msg = entry.get("msg", "")
        msg = msg if isinstance(msg, str) else str(msg)
        if "<LAVA_SIGNAL_STARTRUN " in msg:
            saw_markers = True
            words = msg.strip("<>").split()
            if len(words) > 1:
                active = normalize_suite_name(words[1])
                pieces.setdefault(active, []).append(msg)
            continue
        if "<LAVA_SIGNAL_ENDRUN " in msg:
            words = msg.strip("<>").split()
            if len(words) > 1:
                name = normalize_suite_name(words[1])
                pieces.setdefault(name, []).append(msg)
            active = None
            continue
        if active:
            pieces.setdefault(active, []).append(msg)
    if saw_markers:
        return {name: "\n".join(lines) for name, lines in pieces.items()}
    all_messages = [str(row.get("msg", "")) for row in entries if row.get("msg")]
    return {"__boot__": "\n".join(all_messages)} if all_messages else {}


def extract_exceptions(text: str) -> str:
    errors = set()
    for entry in parse_entries(text):
        if str(entry.get("lvl", "")).casefold() in {"exception", "error"}:
            errors.add(f"[{entry.get('lvl')}] {entry.get('msg', '')}")
    return "\n".join(sorted(errors)) if errors else "(no exception/error entries)"


def _boot_only(testcases: list[str]) -> bool:
    return not testcases or (len(testcases) == 1 and testcases[0].casefold() == "boot")


def needs_raw_log(status: str | None, testcases: list[str]) -> bool:
    """Return whether build_log_rows will read the log body for this job.

    A boot-only complete job gets a fixed placeholder row and any job in another
    state gets no rows at all, so downloading the (often multi-megabyte) log for
    those only to discard it is pure cost. Keep this in step with build_log_rows.
    """
    if status == "complete":
        return not _boot_only(testcases)
    return status == "incomplete"


def build_log_rows(job_id: int, job: JobData | dict, testcases: list[str], raw_log: str) -> dict[str, Any]:
    if isinstance(job, JobData):
        status = job.status or "unknown"
        device, device_type, worker = job.device, job.device_type, job.worker
    else:
        status = str(job.get("status") or "unknown")
        device, device_type, worker = job.get("device"), job.get("device_type"), job.get("worker")
    rows: list[tuple] = []
    suite_count = case_count = 0

    def add(suite: str, testcase: str, body: str, log_type: str):
        rows.append((job_id, suite, testcase, body, log_type,
                     len(body.splitlines()) if body else 0, device, device_type, worker))

    if status == "complete":
        if _boot_only(testcases):
            add("boot", "boot", "(boot-only job — no testcase log emitted)", "suite_log")
        else:
            suites = slice_suite_logs(raw_log)
            if suites:
                for suite, body in suites.items():
                    if is_lava_suite(suite):
                        continue
                    add(suite, suite, body, "suite_log")
            else:
                suite = testcases[0] if testcases else "__job__"
                add(suite, suite, raw_log or "(log available but no suite markers found)", "suite_log")
        suite_count = len(rows)
        return {"job_status": status, "fetch_status": "ok", "suite_count": suite_count,
                "case_count": 0, "error_msg": None, "rows": rows}

    if status == "incomplete":
        exception_text = extract_exceptions(raw_log)
        for testcase in sorted(set(testcases)):
            add("__exception__", testcase, exception_text, "exception")
        case_count = len(rows)
        fetch_status = "ok" if rows else "empty"
        return {"job_status": status, "fetch_status": fetch_status, "suite_count": 0,
                "case_count": case_count, "error_msg": None if rows else "no testcases for incomplete job",
                "rows": rows}

    return {"job_status": status[:20], "fetch_status": "skipped", "suite_count": 0,
            "case_count": 0, "error_msg": f"status={status}", "rows": []}


def error_log_payload(job_status: str | None, error: Exception | str) -> dict[str, Any]:
    return {"job_status": (job_status or "error")[:20], "fetch_status": "error",
            "suite_count": 0, "case_count": 0, "error_msg": str(error)[:500], "rows": []}

