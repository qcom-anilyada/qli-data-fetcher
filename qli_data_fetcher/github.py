from __future__ import annotations

import io
import logging
import re
import zipfile
from typing import Any
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import Settings
from .parsing import SummaryError, distro_from_job_name, parse_summary


LOG = logging.getLogger(__name__)
OWNER = "qualcomm-linux"
REPO = "meta-qcom"
API = "https://api.github.com"
RUN_URL_RE = re.compile(r"https://github\.com/[^/]+/[^/]+/actions/runs/(\d+)")


class GitHubError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, settings: Settings):
        settings.require_github()
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {settings.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "qli-data-fetcher/0.1",
        })
        retry = Retry(total=3, connect=3, read=2, backoff_factor=0.5,
                      status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=frozenset({"GET"}))
        self.session.mount("https://", HTTPAdapter(max_retries=retry))

    def get(self, path_or_url: str, params: dict | None = None) -> Any:
        url = path_or_url if path_or_url.startswith("https://") else f"{API}{path_or_url}"
        response = self.session.get(url, params=params, timeout=(10, 60))
        if response.status_code == 401:
            raise GitHubError("GitHub rejected GITHUB_TOKEN (401)")
        if response.status_code == 403:
            detail = response.headers.get("X-RateLimit-Remaining", "unknown")
            raise GitHubError(f"GitHub request denied/rate-limited (403, remaining={detail})")
        response.raise_for_status()
        if "application/zip" in response.headers.get("Content-Type", ""):
            return response.content
        if response.content[:2] == b"PK":
            return response.content
        return response.json()

    def _pages(self, path: str, key: str, params: dict | None = None) -> list[dict]:
        page = 1
        items: list[dict] = []
        while True:
            query = dict(params or {})
            query.update(per_page=100, page=page)
            data = self.get(path, query)
            batch = data.get(key, []) if isinstance(data, dict) else data
            if not isinstance(batch, list):
                raise GitHubError(f"Unexpected GitHub payload at {path}")
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1

    def run_by_id(self, run_id: int) -> dict:
        return self.get(f"/repos/{OWNER}/{REPO}/actions/runs/{run_id}")

    def workflow_runs(self, start_date: str, end_date: str) -> list[dict]:
        combined = []
        for workflow in ("test-pr.yml", "test-pr-wrynose.yml"):
            try:
                runs = self._pages(
                    f"/repos/{OWNER}/{REPO}/actions/workflows/{workflow}/runs",
                    "workflow_runs", {"created": f"{start_date}..{end_date}"},
                )
            except requests.HTTPError as exc:
                if getattr(exc.response, "status_code", None) == 404:
                    LOG.info("Workflow %s is not present; skipping it", workflow)
                    continue
                raise
            for run in runs:
                run["_workflow_file"] = workflow
            combined.extend(runs)
        return sorted(combined, key=lambda x: (x.get("created_at", ""), int(x.get("id", 0))))

    def run_jobs(self, run_id: int) -> list[dict]:
        return self._pages(
            f"/repos/{OWNER}/{REPO}/actions/runs/{run_id}/jobs", "jobs", {"filter": "all"}
        )

    def run_artifacts(self, run_id: int) -> list[dict]:
        return self._pages(f"/repos/{OWNER}/{REPO}/actions/runs/{run_id}/artifacts", "artifacts")

    def artifact_zip(self, artifact_id: int) -> bytes:
        data = self.get(f"/repos/{OWNER}/{REPO}/actions/artifacts/{artifact_id}/zip")
        if not isinstance(data, bytes):
            raise GitHubError(f"Artifact {artifact_id} did not return a ZIP archive")
        return data

    def job_logs(self, job_id: int) -> str:
        url = f"{API}/repos/{OWNER}/{REPO}/actions/jobs/{job_id}/logs"
        response = self.session.get(url, timeout=(10, 60), allow_redirects=True)
        response.raise_for_status()
        return response.text

    def check_run(self, url: str) -> dict:
        return self.get(url)

    def pull_request(self, number: int) -> dict:
        return self.get(f"/repos/{OWNER}/{REPO}/pulls/{number}")

    def pull_requests_updated(self, start_date: str, end_date: str) -> list[dict]:
        items = self._pages(f"/repos/{OWNER}/{REPO}/pulls", "", {
            "state": "all", "sort": "updated", "direction": "desc",
        })
        return [p for p in items if start_date <= str(p.get("updated_at", ""))[:10] <= end_date]

    def issue_comments(self, issue_number: int) -> list[dict]:
        return self._pages(f"/repos/{OWNER}/{REPO}/issues/{issue_number}/comments", "")

    def repo_comments_since(self, since: str) -> list[dict]:
        return self._pages(f"/repos/{OWNER}/{REPO}/issues/comments", "", {"since": since})

    def resolve_prs(self, runs: list[dict], start_date: str, end_date: str) -> dict[int, dict]:
        wanted = {int(r["id"]) for r in runs}
        by_id: dict[int, dict] = {}
        prs = self.pull_requests_updated(start_date, end_date)
        for pr in prs:
            number = int(pr["number"])
            try:
                comments = self.issue_comments(number)
            except Exception as exc:
                LOG.warning("PR comment fetch failed for #%s: %s", number, exc)
                continue
            self._map_bot_comments(comments, pr, wanted, by_id)
        unresolved = wanted - set(by_id)
        if unresolved:
            since = f"{start_date}T00:00:00Z"
            try:
                comments = self.repo_comments_since(since)
                pr_cache: dict[int, dict | None] = {}
                for comment in comments:
                    if not self._is_actions_bot(comment):
                        continue
                    matches = [int(x) for x in RUN_URL_RE.findall(comment.get("body", ""))
                               if int(x) in unresolved]
                    if not matches:
                        continue
                    issue_url = comment.get("issue_url", "")
                    issue = re.search(r"/issues/(\d+)$", issue_url)
                    if not issue:
                        continue
                    number = int(issue.group(1))
                    if number not in pr_cache:
                        try:
                            pr_cache[number] = self.pull_request(number)
                        except Exception:
                            pr_cache[number] = None
                    pr = pr_cache[number]
                    if pr:
                        for run_id in matches:
                            by_id.setdefault(run_id, pr)
            except Exception as exc:
                LOG.warning("Supplemental PR-comment scan failed: %s", exc)

        result = {}
        for run_id, pr in by_id.items():
            title = str(pr.get("title", "")).strip()
            wf = next((r.get("_workflow_file") for r in runs if int(r["id"]) == run_id), "")
            wrynose_title = title.casefold().startswith(("[wrynose]", "[backport wrynose]"))
            if wf == "test-pr.yml" and wrynose_title:
                continue
            if wf == "test-pr-wrynose.yml" and not wrynose_title:
                continue
            result[run_id] = pr
        return result

    @staticmethod
    def _is_actions_bot(comment: dict) -> bool:
        login = str((comment.get("user") or {}).get("login", "")).casefold()
        return login in {"github-actions[bot]", "github-actions"}

    @classmethod
    def _map_bot_comments(cls, comments: list[dict], pr: dict, wanted: set[int], out: dict[int, dict]) -> None:
        for comment in comments:
            if not cls._is_actions_bot(comment):
                continue
            for run_id in map(int, RUN_URL_RE.findall(comment.get("body", ""))):
                if run_id in wanted:
                    out.setdefault(run_id, pr)

    def summaries_for_run(self, run: dict, settings: Settings) -> list[dict]:
        run_id = int(run["id"])
        jobs = self.run_jobs(run_id)
        newest: dict[str, dict] = {}
        discovered: list[str] = []
        for job in jobs:
            distro = distro_from_job_name(job.get("name", ""))
            if not distro:
                continue
            key = distro.casefold()
            if key not in newest:
                newest[key] = job
                discovered.append(distro)
            elif _job_attempt_key(job) > _job_attempt_key(newest[key]):
                newest[key] = job
        workflow = str(run.get("_workflow_file", run.get("path", "")))
        expected = settings.expected_wrynose_distros if "wrynose" in workflow.casefold() else settings.expected_master_distros
        distros = list(dict.fromkeys([*expected, *discovered]))
        if not discovered:
            raise GitHubError("No distro publish-summary jobs found for this workflow")

        try:
            artifacts = self.run_artifacts(run_id)
        except Exception as exc:
            LOG.warning("Artifact listing failed for run %s: %s", run_id, exc)
            artifacts = []
        artifacts_by_name: dict[str, list[dict]] = {}
        for artifact in artifacts:
            artifacts_by_name.setdefault(str(artifact.get("name", "")).casefold(), []).append(artifact)

        tables = []
        missing = []
        for distro in distros:
            job = newest.get(distro.casefold())
            if not job:
                if distro in expected:
                    missing.append(f"expected distro job missing: {distro}")
                continue
            artifact_name = f"{distro}-test_job_summary"
            candidates = [a for a in artifacts_by_name.get(artifact_name.casefold(), []) if not a.get("expired")]
            candidates.sort(key=lambda a: str(a.get("created_at", "")), reverse=True)
            parsed = None
            parse_errors = []
            for artifact in candidates:
                try:
                    markdown = self._read_summary_archive(
                        self.artifact_zip(int(artifact["id"])), artifact_name
                    )
                    parsed = parse_summary(markdown, distro, "github_artifact", int(artifact["id"]))
                    break
                except Exception as exc:
                    parse_errors.append(str(exc))
            if parsed is None:
                for markdown, source in self._fallback_summaries(job):
                    try:
                        parsed = parse_summary(markdown, distro, source)
                        break
                    except Exception as exc:
                        parse_errors.append(str(exc))
            if parsed is None:
                missing.append(f"{distro}: no complete summary; " + "; ".join(parse_errors[-3:]))
                continue
            tables.append(parsed)
        if missing:
            raise IncompleteRunError(missing)
        if not tables:
            raise IncompleteRunError(["no distro summaries parsed"])
        return tables

    def _fallback_summaries(self, job: dict):
        check_url = job.get("check_run_url")
        if check_url:
            try:
                check = self.check_run(check_url)
                output = check.get("output") or {}
                text = "\n".join(x for x in (output.get("summary"), output.get("text")) if x)
                if text.strip():
                    yield text, "checks_api_fallback"
            except Exception as exc:
                LOG.debug("Checks API fallback failed for job %s: %s", job.get("id"), exc)
        try:
            text = self.job_logs(int(job["id"]))
            if text.strip():
                yield text, "job_logs_fallback"
        except Exception as exc:
            LOG.debug("Job-log fallback failed for job %s: %s", job.get("id"), exc)

    @staticmethod
    def _read_summary_archive(data: bytes, artifact_name: str) -> str:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = archive.namelist()
                full = [n for n in names if "short" not in n.casefold() and not n.endswith("/")]
                preferred = [n for n in full if n.rsplit("/", 1)[-1].casefold() == artifact_name.casefold()]
                candidates = preferred or [n for n in full if n.casefold().endswith((".md", ".txt", "summary"))]
                if not candidates:
                    raise GitHubError(f"Artifact {artifact_name} has no full summary file")
                return archive.read(candidates[0]).decode("utf-8-sig", errors="replace")
        except zipfile.BadZipFile as exc:
            raise GitHubError(f"Artifact {artifact_name} is not a valid ZIP") from exc


class IncompleteRunError(GitHubError):
    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__("; ".join(reasons))


def _job_attempt_key(job: dict) -> tuple:
    return (int(job.get("run_attempt") or 0), str(job.get("started_at") or ""), int(job.get("id") or 0))


def make_pr_record(pr: dict) -> dict:
    return {
        "pr_number": int(pr["number"]), "pr_title": pr.get("title"),
        "pr_author": (pr.get("user") or {}).get("login"),
        "pr_url": pr.get("html_url"), "state": pr.get("state"),
        "base_branch": (pr.get("base") or {}).get("ref"),
        "pr_category": "wrynose" if str(pr.get("title", "")).casefold().startswith(("[wrynose]", "[backport wrynose]")) else "master",
        "created_at": pr.get("created_at"), "merged_at": pr.get("merged_at"),
    }


def make_run_record(run: dict, pr_number: int) -> dict:
    return {
        "run_id": int(run["id"]), "pr_number": pr_number,
        "workflow_file": run.get("_workflow_file") or run.get("path", "test-pr.yml").split("/")[-1],
        "conclusion": run.get("conclusion"), "created_at": run.get("created_at"),
        "run_started_at": run.get("run_started_at"), "updated_at": run.get("updated_at"),
    }


def run_dates(run: dict) -> tuple[str, str]:
    created = str(run.get("created_at", ""))[:10]
    return created, created

