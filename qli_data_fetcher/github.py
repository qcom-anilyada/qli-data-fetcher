from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timezone
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import Settings, ist_bounds, parse_instant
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
        self.gh_executable = None
        self.workers = settings.github_workers
        self._token = settings.github_token
        self._sessions = threading.local()
        if settings.github_auth_mode == "gh":
            self.gh_executable = shutil.which("gh")
            if not self.gh_executable:
                raise GitHubError("GITHUB_AUTH_MODE=gh requires the GitHub CLI ('gh') on PATH")

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "qli-data-fetcher/0.1",
        })
        retry = Retry(total=3, connect=3, read=2, backoff_factor=0.5,
                      status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=frozenset({"GET"}))
        session.mount("https://", HTTPAdapter(max_retries=retry))
        return session

    @property
    def session(self) -> requests.Session | None:
        """One requests.Session per thread, or None in gh mode.

        A Session is only safe to share between threads while nothing mutates
        it. resolve_prs fetches PRs and comments concurrently, so give each
        worker its own session and connection pool rather than rely on that.
        """
        if self.gh_executable:
            return None
        session = getattr(self._sessions, "session", None)
        if session is None:
            session = self._new_session()
            self._sessions.session = session
        return session

    def _http(self) -> requests.Session:
        session = self.session
        if session is None:
            raise GitHubError("An HTTP session is not available in gh mode")
        return session

    def _fetch_each(self, numbers: Iterable[int], fetch: Callable[[int], Any],
                    failure_message: str) -> dict[int, Any]:
        """Fetch one item per number concurrently, keyed by number.

        Each number is an independent request, so a failure drops only that
        number — the same behaviour as the serial loops this replaces. Callers
        merge in their own sequence order, which is what keeps the downstream
        `setdefault` first-wins resolution independent of completion order.
        """
        ordered = list(dict.fromkeys(numbers))
        results: dict[int, Any] = {}
        if len(ordered) < 2 or self.workers < 2:
            for number in ordered:
                try:
                    results[number] = fetch(number)
                except Exception as exc:
                    LOG.warning(failure_message, number, exc)
            return results
        with ThreadPoolExecutor(max_workers=min(self.workers, len(ordered))) as pool:
            futures = {pool.submit(fetch, number): number for number in ordered}
            for future in as_completed(futures):
                number = futures[future]
                try:
                    results[number] = future.result()
                except Exception as exc:
                    LOG.warning(failure_message, number, exc)
        return results

    def get(self, path_or_url: str, params: dict | None = None) -> Any:
        if self.gh_executable:
            return self._gh_get(path_or_url, params)
        url = path_or_url if path_or_url.startswith("https://") else f"{API}{path_or_url}"
        response = self._http().get(url, params=params, timeout=(10, 60))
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

    def _gh_get(self, path_or_url: str, params: dict | None = None) -> Any:
        parsed = urlsplit(path_or_url)
        if parsed.scheme:
            if parsed.netloc.casefold() != "api.github.com":
                raise GitHubError(f"Refusing non-GitHub API URL: {parsed.netloc}")
            endpoint = parsed.path.lstrip("/")
        else:
            endpoint = path_or_url.lstrip("/")
        query = dict(params or {})
        if parsed.query:
            for item in parsed.query.split("&"):
                if "=" in item:
                    key, value = item.split("=", 1)
                    query.setdefault(key, value)

        command = [self.gh_executable, "api", "--method", "GET", endpoint]
        for key, value in query.items():
            command.extend(("--field", f"{key}={value}"))
        child_env = os.environ.copy()
        # In gh mode, use gh's saved auth, not an unrelated/stale token loaded
        # from this application's .env. gh gives these variables precedence.
        child_env.pop("GH_TOKEN", None)
        child_env.pop("GITHUB_TOKEN", None)
        response = None
        detail = ""
        for attempt in range(4):
            try:
                response = subprocess.run(command, capture_output=True, timeout=120, env=child_env)
            except subprocess.TimeoutExpired as exc:
                if attempt == 3:
                    raise GitHubError(f"GitHub CLI request timed out for {endpoint}") from exc
                time.sleep(0.5 * (2 ** attempt))
                continue
            if response.returncode == 0:
                break
            detail = response.stderr.decode("utf-8", errors="replace").strip()
            if "HTTP 401" in detail or "Requires authentication" in detail:
                raise GitHubError(
                    "GitHub rejected the GitHub CLI credentials for "
                    f"{endpoint}. Re-authenticate with `gh auth login "
                    "--hostname github.com --git-protocol https --web`, then "
                    "verify with `gh api user --jq .login`. "
                    f"GitHub response: {detail[:300]}"
                )
            transient = any(f"HTTP {status}" in detail for status in (429, 500, 502, 503, 504))
            if not transient or attempt == 3:
                raise GitHubError(f"gh api failed for {endpoint}: {detail[:500] or 'unknown error'}")
            time.sleep(0.5 * (2 ** attempt))
        if response is None or response.returncode:
            raise GitHubError(f"gh api failed for {endpoint}: {detail[:500] or 'unknown error'}")
        if parsed.path.endswith("/zip") or response.stdout[:2] == b"PK":
            return response.stdout
        try:
            return json.loads(response.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return response.stdout.decode("utf-8", errors="replace")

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
        # Spelled out as instants, not as bare dates: GitHub reads a bare date
        # in `created` as UTC, which would shift an Asia/Kolkata window by
        # 5h30m at both edges. See config.ist_bounds.
        low, high = ist_bounds(start_date, end_date)
        created = f"{low.isoformat()}..{high.isoformat()}"
        combined = []
        for workflow in ("test-pr.yml", "test-pr-wrynose.yml"):
            try:
                runs = self._pages(
                    f"/repos/{OWNER}/{REPO}/actions/workflows/{workflow}/runs",
                    "workflow_runs", {"created": created},
                )
            except (requests.HTTPError, GitHubError) as exc:
                not_found = getattr(exc.response, "status_code", None) == 404
                if isinstance(exc, GitHubError) and "404" in str(exc):
                    not_found = True
                if not_found:
                    LOG.info("Workflow %s is not present; skipping it", workflow)
                    continue
                raise
            for run in runs:
                run["_workflow_file"] = workflow
            combined.extend(runs)
        return sorted(combined, key=lambda x: (x.get("created_at", ""), int(x.get("id", 0))))

    def run_jobs(self, run_id: int) -> list[dict]:
        return self._pages(
            f"/repos/{OWNER}/{REPO}/actions/runs/{run_id}/jobs", "jobs", {"filter": "latest"}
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
        if self.gh_executable:
            data = self.get(url)
            return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
        response = self._http().get(url, timeout=(10, 60), allow_redirects=True)
        response.raise_for_status()
        return response.text

    def check_run(self, url: str) -> dict:
        return self.get(url)

    def pull_request(self, number: int) -> dict:
        return self.get(f"/repos/{OWNER}/{REPO}/pulls/{number}")

    def pull_requests_updated(self, start_date: str, end_date: str) -> list[dict]:
        path = f"/repos/{OWNER}/{REPO}/pulls"
        low, high = ist_bounds(start_date, end_date)
        result: list[dict] = []
        page = 1
        while True:
            batch = self.get(path, {
                "state": "all", "sort": "updated", "direction": "desc",
                "per_page": 100, "page": page,
            })
            if not isinstance(batch, list):
                raise GitHubError("Unexpected pull-request list response")
            older_than_range = False
            for pr in batch:
                # updated_at is UTC and the range is Asia/Kolkata, so the two
                # are compared as instants. Comparing date prefixes instead
                # both dropped PRs inside the window and, worse, tripped the
                # early exit below on a PR that was still in range.
                updated = parse_instant(pr.get("updated_at"))
                if updated is None:
                    continue
                if updated < low:
                    older_than_range = True
                    break
                if updated <= high:
                    result.append(pr)
            if older_than_range or len(batch) < 100:
                return result
            page += 1

    def issue_comments(self, issue_number: int) -> list[dict]:
        return self._pages(f"/repos/{OWNER}/{REPO}/issues/{issue_number}/comments", "")

    def repo_comments_since(self, since: str) -> list[dict]:
        return self._pages(f"/repos/{OWNER}/{REPO}/issues/comments", "", {"since": since})

    def resolve_prs(self, runs: list[dict], start_date: str, end_date: str) -> dict[int, dict]:
        wanted = {int(r["id"]) for r in runs}
        by_id: dict[int, dict] = {}
        # The bot comment contains the run URL and lives on the PR's issue
        # timeline. Search those comments once before walking PRs and fetching
        # each PR's comment pages individually.
        unresolved = set(wanted)
        # `since` is UTC, so it is derived from the window's IST lower bound
        # rather than from the date string. Taking the date verbatim started the
        # scan 5h30m late and missed the bot comments for every run triggered in
        # the early hours of the first IST day, which then fell through to the
        # much slower per-PR comment walk.
        since = ist_bounds(start_date, end_date)[0].astimezone(
            timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            comments = self.repo_comments_since(since)
            runs_by_issue: dict[int, set[int]] = {}
            for comment in comments:
                if not self._is_actions_bot(comment):
                    continue
                matches = {int(value) for value in RUN_URL_RE.findall(comment.get("body", ""))
                           if int(value) in unresolved}
                if not matches:
                    continue
                issue = re.search(r"/issues/(\d+)$", str(comment.get("issue_url", "")))
                if issue:
                    runs_by_issue.setdefault(int(issue.group(1)), set()).update(matches)

            fetched = self._fetch_each(runs_by_issue, self.pull_request,
                                       "PR metadata fetch failed for #%s: %s")
            # Merge in discovery order, not completion order, so that two issues
            # claiming the same run resolve to the same PR as the serial version.
            for number, matched_runs in runs_by_issue.items():
                pr = fetched.get(number)
                if pr is None:
                    continue
                for run_id in matched_runs:
                    by_id.setdefault(run_id, pr)
            unresolved = wanted - set(by_id)
        except Exception as exc:
            LOG.warning("Actions bot comment lookup failed; falling back to PR scan: %s", exc)

        # Fallback for older or missing bot comments. Stop paging once the
        # descending updated-at list is older than the requested date range.
        if unresolved:
            try:
                prs = self.pull_requests_updated(start_date, end_date)
            except Exception as exc:
                LOG.warning("Updated PR list fetch failed: %s", exc)
                prs = []
            fetched = self._fetch_each([int(pr["number"]) for pr in prs], self.issue_comments,
                                       "PR comment fetch failed for #%s: %s")
            for pr in prs:
                comments = fetched.get(int(pr["number"]))
                if comments is None:
                    continue
                self._map_bot_comments(comments, pr, unresolved, by_id)
            unresolved = wanted - set(by_id)

        if unresolved:
            LOG.warning("Could not map workflow runs to PRs: %s", sorted(unresolved))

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
        # Summary artifacts are self-contained: besides the complete test matrix,
        # they include the All jobs summary that maps target names to LAVA jobs.
        # Read them first so a transient failure in GitHub's often-large Jobs API
        # response cannot prevent us from recovering the actual test data.
        artifacts_error = None
        try:
            artifacts = self.run_artifacts(run_id)
        except Exception as exc:
            artifacts_error = exc
            artifacts = []
            LOG.warning("Artifact listing failed for run %s: %s", run_id, exc)

        artifacts_by_name: dict[str, list[dict]] = {}
        artifact_distros: list[str] = []
        available_artifact_names: set[str] = set()
        suffix = "-test_job_summary"
        for artifact in artifacts:
            name = str(artifact.get("name", ""))
            artifacts_by_name.setdefault(name.casefold(), []).append(artifact)
            if not artifact.get("expired"):
                available_artifact_names.add(name.casefold())
            if not artifact.get("expired") and name.casefold().endswith(suffix):
                distro = name[:-len(suffix)].strip()
                if distro and distro.casefold() not in {x.casefold() for x in artifact_distros}:
                    artifact_distros.append(distro)

        workflow = str(run.get("_workflow_file", run.get("path", "")))
        expected = settings.expected_wrynose_distros if "wrynose" in workflow.casefold() else settings.expected_master_distros
        expected = list(expected)

        # The jobs API is only needed to discover older/no-artifact distros or to
        # fall back to Checks/job logs. In particular, do not request filter=all:
        # rerun-heavy workflows can return hundreds of duplicate-attempt jobs.
        missing_artifact_distros = [
            distro for distro in expected
            if f"{distro}-test_job_summary".casefold() not in available_artifact_names
        ]
        jobs_error = None
        jobs: list[dict] = []
        if missing_artifact_distros or not artifact_distros or not expected:
            try:
                jobs = self.run_jobs(run_id)
            except Exception as exc:
                jobs_error = exc
                LOG.warning("Jobs listing failed for run %s; using summary artifacts: %s", run_id, exc)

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

        distros = list(dict.fromkeys([
            *expected,
            *discovered,
            *artifact_distros,
        ]))
        if not distros:
            reasons = ["no distro summary artifacts or publish-summary jobs found"]
            if artifacts_error:
                reasons.append(f"artifact listing failed: {artifacts_error}")
            if jobs_error:
                reasons.append(f"jobs listing failed: {jobs_error}")
            raise IncompleteRunError(reasons)

        tables = []
        missing = []
        for distro in distros:
            job = newest.get(distro.casefold())
            artifact_name = f"{distro}-test_job_summary"
            candidates = [a for a in artifacts_by_name.get(artifact_name.casefold(), [])
                          if not a.get("expired")]
            candidates.sort(key=lambda a: str(a.get("created_at", "")), reverse=True)
            parsed = None
            parse_errors = []
            authentication_failed = False
            for artifact in candidates:
                try:
                    markdown = self._read_summary_archive(
                        self.artifact_zip(int(artifact["id"])), artifact_name
                    )
                    parsed = parse_summary(markdown, distro, "github_artifact", int(artifact["id"]))
                    break
                except Exception as exc:
                    parse_errors.append(str(exc))
                    error_text = str(exc).casefold()
                    if ("rejected the github cli credentials" in error_text
                            or "rejected github_token" in error_text
                            or "http 401" in error_text
                            or "requires authentication" in error_text):
                        authentication_failed = True
                        break
            if parsed is None:
                if job:
                    fallback_summaries = self._fallback_summaries(job)
                else:
                    fallback_summaries = ()
                for markdown, source in fallback_summaries:
                    try:
                        parsed = parse_summary(markdown, distro, source)
                        break
                    except Exception as exc:
                        parse_errors.append(str(exc))
            if parsed is None:
                reason = f"{distro}: no complete summary"
                if not candidates and not job:
                    reason += "; no matching artifact or publish-summary job"
                if parse_errors:
                    reason += "; " + "; ".join(parse_errors[-3:])
                missing.append(reason)
                if authentication_failed:
                    missing.append(
                        "Stopping artifact downloads because GitHub authentication was rejected"
                    )
                    break
                continue
            tables.append(parsed)
        if missing:
            if jobs_error:
                missing.append(f"GitHub jobs listing failed: {jobs_error}")
            if artifacts_error:
                missing.append(f"GitHub artifact listing failed: {artifacts_error}")
            raise IncompleteRunError(missing, partial_tables=tables)
        if not tables:
            reasons = ["no distro summaries parsed"]
            if jobs_error:
                reasons.append(f"GitHub jobs listing failed: {jobs_error}")
            if artifacts_error:
                reasons.append(f"GitHub artifact listing failed: {artifacts_error}")
            raise IncompleteRunError(reasons)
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
    def __init__(self, reasons: list[str], partial_tables: list[dict] | None = None):
        self.reasons = reasons
        self.partial_tables = partial_tables or []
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

