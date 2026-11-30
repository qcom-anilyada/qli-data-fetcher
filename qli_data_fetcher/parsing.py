from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlsplit

import yaml

from .models import Cell

try:
    from yaml import CSafeLoader as _YAML_LOADER
except ImportError:  # pragma: no cover - only when the wheel lacks libyaml
    from yaml import SafeLoader as _YAML_LOADER


def yaml_load(text: str) -> Any:
    """Parse YAML with libyaml's C loader when the installed wheel has it.

    `yaml.safe_load` selects PyYAML's pure-Python loader, which costs seconds
    of GIL-holding CPU on a multi-megabyte LAVA job log and therefore
    serialises the whole log-fetch thread pool. The C loader is ~8.5x faster
    and returns equal results; both raise `yaml.YAMLError` subclasses, so
    callers' error handling is unaffected.
    """
    return yaml.load(text, Loader=_YAML_LOADER)


LINK_RE = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)", re.I)
SUB_RE = re.compile(r"</?sub\b[^>]*>", re.I)
PUBLISH_RE = re.compile(
    r"^[^/]+\s*/\s*Test\s+(?P<a>.+?)\s*/\s*Publish\s+Summary\s+(?P<b>.+?)\s*$",
    re.I,
)


class SummaryError(ValueError):
    pass


def plain(value: str) -> str:
    return html.unescape(SUB_RE.sub("", value or "")).strip()


def split_row(line: str) -> list[str] | None:
    text = line.strip()
    if not text.startswith("|") or not text.endswith("|"):
        return None
    cells: list[str] = []
    cur: list[str] = []
    i = 1
    while i < len(text) - 1:
        if text[i] == "\\" and i + 1 < len(text) - 1 and text[i + 1] == "|":
            cur.append("|")
            i += 2
        elif text[i] == "|":
            cells.append("".join(cur).strip())
            cur = []
            i += 1
        else:
            cur.append(text[i])
            i += 1
    cells.append("".join(cur).strip())
    return cells


def _separator(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", x.strip()) for x in cells)


def _details(markdown: str, title: str) -> list[str] | None:
    lines = markdown.splitlines()
    matches = [i for i, line in enumerate(lines)
               if (m := re.search(r"<summary>\s*(.*?)\s*</summary>", line, re.I))
               and plain(m.group(1)).casefold().startswith(title.casefold())]
    if not matches:
        return None
    start = matches[0] + 1
    end = next((i for i in range(start, len(lines)) if "</details>" in lines[i].casefold()), len(lines))
    return lines[start:end]


def result_kind(raw: str) -> str:
    low = plain(raw).casefold()
    if ":ballot_box_with_check:" in low or "known failure" in low:
        return "known failure"
    if "unexpected pass" in low:
        return "fail"
    if ":white_check_mark:" in low or "[pass]" in low or re.search(r"\bpass(?:ed)?\b", low):
        return "pass"
    if ":x:" in low or "[fail]" in low or re.search(r"\bfail(?:ed|ure)?\b", low):
        return "fail"
    if any(tag in low for tag in (":warning:", ":zzz:", "[skip]", "skip")):
        return "skip"
    return "na"


def _table_section(markdown: str, title: str) -> list[list[str]]:
    section = _details(markdown, title)
    if section is None:
        return []
    result: list[list[str]] = []
    for line in section:
        row = split_row(line)
        if row and not _separator(row):
            result.append(row)
    return result


def _parse_jobs(markdown: str) -> list[dict]:
    rows = _table_section(markdown, "All jobs summary")
    if not rows:
        return []
    headers = [plain(x).casefold() for x in rows[0]]
    indexes = {
        "job": next((i for i, x in enumerate(headers) if x in {"job id", "job"}), -1),
        "target": next((i for i, x in enumerate(headers) if x in {"device", "target"}), -1),
        "state": next((i for i, x in enumerate(headers) if x in {"state", "status"}), -1),
        "health": next((i for i, x in enumerate(headers) if x == "health"), -1),
    }
    if indexes["job"] < 0 or indexes["target"] < 0:
        return []
    jobs = []
    for row in rows[1:]:
        if max(indexes.values()) >= len(row):
            continue
        links = LINK_RE.findall(row[indexes["job"]])
        url = links[0][1] if links else ""
        parsed = urlsplit(url)
        match = re.search(r"/(?:results|scheduler/job)/(\d+)/?$", parsed.path)
        target = plain(row[indexes["target"]])
        if not match or not target:
            continue
        jobs.append({
            "job_id": int(match.group(1)), "target": target,
            "state": plain(row[indexes["state"]]) if indexes["state"] >= 0 else None,
            "health": plain(row[indexes["health"]]) if indexes["health"] >= 0 else None,
            "url": url,
        })
    return jobs


def _failure_links(markdown: str) -> dict[tuple[str, str], str]:
    """Map (normalized testcase, target) to LAVA testcase URL from Failures."""
    out: dict[tuple[str, str], str] = {}
    for title in ("Failures", "Known failures"):
        rows = _table_section(markdown, title)
        if not rows:
            continue
        headers = [plain(x).casefold() for x in rows[0]]
        device_i = next((i for i, x in enumerate(headers) if x in {"device", "target"}), -1)
        test_i = next((i for i, x in enumerate(headers) if x in {"test", "testcase", "test case"}), -1)
        status_i = next((i for i, x in enumerate(headers) if x in {"status", "result"}), -1)
        if min(device_i, test_i, status_i) < 0:
            continue
        for row in rows[1:]:
            if max(device_i, test_i, status_i) >= len(row):
                continue
            test = plain(row[test_i])
            target = plain(row[device_i])
            urls = [url for _, url in LINK_RE.findall(row[status_i])]
            lava = next((u for u in urls if "lava.infra.foundries.io" in (urlsplit(u).hostname or "")), None)
            if test and target and lava:
                out[(test.casefold(), target.casefold())] = lava
    return out


def parse_summary(markdown: str, distro: str, source: str, artifact_id: int | None = None):
    section = _details(markdown, "All results")
    if section is None:
        raise SummaryError("All results section missing")
    header_idx = -1
    headers: list[str] = []
    for i, line in enumerate(section):
        row = split_row(line)
        if row:
            norm = [plain(x) for x in row]
            if len(norm) >= 3 and norm[0].casefold() == "test" and norm[-1].casefold() == "test":
                header_idx, headers = i, norm
                break
    if header_idx < 0:
        raise SummaryError("All results header with Test at both edges missing")
    targets = headers[1:-1]
    if not targets or any(not x for x in targets) or len({x.casefold() for x in targets}) != len(targets):
        raise SummaryError("All results has missing or duplicate target columns")
    sep_idx = header_idx + 1
    while sep_idx < len(section) and not section[sep_idx].strip():
        sep_idx += 1
    sep = split_row(section[sep_idx]) if sep_idx < len(section) else None
    if not sep or not _separator(sep) or len(sep) != len(headers):
        raise SummaryError("All results separator does not match the header")

    job_rows = _parse_jobs(markdown)
    jobs_by_target: dict[str, list[int]] = {}
    for job in job_rows:
        jobs_by_target.setdefault(job["target"].casefold(), []).append(job["job_id"])
    failure_urls = _failure_links(markdown)
    cells: list[Cell] = []
    footer = False
    row_count = 0
    for line_num, line in enumerate(section[sep_idx + 1:], start=sep_idx + 2):
        row = split_row(line)
        if not row:
            continue
        norm = [plain(x) for x in row]
        if len(norm) >= 3 and norm[0].casefold() == "test" and norm[-1].casefold() == "test":
            footer = True
            break
        if _separator(norm):
            continue
        if len(row) != len(headers) or norm[0] != norm[-1]:
            raise SummaryError(f"All results row {line_num} has an invalid testcase edge/column count")
        test_name = norm[0]
        row_count += 1
        for target, raw in zip(targets, row[1:-1]):
            kind = result_kind(raw)
            links = [url for _, url in LINK_RE.findall(raw)]
            def is_lava_url(url: str) -> bool:
                host = (urlsplit(url).hostname or "").casefold()
                return host == "lava.infra.foundries.io" or host.endswith(".lava.infra.foundries.io")
            lava_source = next((url for url in links if is_lava_url(url)), None)
            issue_source = next((url for url in links if not is_lava_url(url)), None)
            known_issue = issue_source if kind == "known failure" else None
            lava_url = lava_source
            if kind in {"fail", "known failure"} and not lava_url:
                lava_url = failure_urls.get((test_name.casefold(), target.casefold()))
            job_id = suite_id = test_id = None
            if lava_url:
                path = urlsplit(lava_url).path
                match = re.search(r"/jobs/(\d+)/suites/(\d+)/tests/(\d+)", path)
                if match:
                    job_id, suite_id, test_id = map(int, match.groups())
                else:
                    match = re.search(r"/(?:results|scheduler/job)/(\d+)/?$", path)
                    if match:
                        job_id = int(match.group(1))
                    else:
                        match = re.search(r"/results/testcase/(\d+)/?$", path)
                        if match:
                            test_id = int(match.group(1))
            needs_candidate_lookup = (
                not job_id and not test_id and kind not in {"na", "skip"}
            ) or (test_id is not None and job_id is None)
            candidates = jobs_by_target.get(target.casefold(), []) if needs_candidate_lookup else []
            cells.append(Cell(
                test_name=test_name, target=target, result=kind,
                raw_cell=raw, lava_url=lava_url, known_issue_url=known_issue,
                lava_job_id=job_id, lava_suite_id=suite_id, lava_test_id=test_id,
                candidate_job_ids=sorted(set(candidates)),
            ))
    if not footer:
        raise SummaryError("Repeated All results footer header missing")
    if not row_count:
        raise SummaryError("All results matrix has no testcase rows")
    # Reject duplicate logical cells before they can collide in the DB unique key.
    keys = [(c.test_name.casefold(), c.target.casefold()) for c in cells]
    if len(keys) != len(set(keys)):
        raise SummaryError("All results contains duplicate testcase/target cells")
    summary = ""
    for line in markdown.splitlines():
        if "Pass:" in line and "Fail:" in line and re.search(r"Total:\s*\d+", line):
            summary = plain(line.strip().strip("'\"<>"))
            break
    return {
        "distro": distro, "source": source, "artifact_id": artifact_id,
        "summary_line": summary, "devices": targets, "cells": cells,
        "all_jobs": job_rows,
    }


def distro_from_job_name(name: str) -> str | None:
    match = PUBLISH_RE.match((name or "").strip())
    if not match:
        return None
    left = match.group("a").strip()
    right = re.sub(r"\s+summary$", "", match.group("b").strip(), flags=re.I).strip()
    return right if left.casefold() == right.casefold() else None


def normalize_suite_name(name: str) -> str:
    return re.sub(r"^\d+_", "", str(name or ""), count=1)


def is_lava_suite(name: str) -> bool:
    """Return whether a LAVA suite is the infrastructure-only `lava` suite."""
    return normalize_suite_name(name).strip().casefold() == "lava"

