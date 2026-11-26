from __future__ import annotations

import datetime as dt
import logging
import re
import ssl
import xmlrpc.client
from typing import Any
from urllib.parse import quote

import yaml

from .config import Settings
from .models import JobData, SuiteData
from .parsing import is_lava_suite, normalize_suite_name


LOG = logging.getLogger(__name__)


class LavaError(RuntimeError):
    pass


class _TimeoutTransport(xmlrpc.client.SafeTransport):
    def __init__(self, context: ssl.SSLContext, timeout: float = 35):
        super().__init__(context=context)
        self.timeout = timeout

    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = self.timeout
        return connection


def _decode_yaml(value: Any) -> Any:
    if isinstance(value, xmlrpc.client.Binary):
        value = value.data
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            return yaml.safe_load(value)
        except yaml.YAMLError as exc:
            raise LavaError(f"LAVA returned invalid YAML: {exc}") from exc
    return value


def _as_list(value: Any) -> list:
    decoded = _decode_yaml(value)
    if decoded is None:
        return []
    if isinstance(decoded, dict):
        return [decoded]
    if not isinstance(decoded, list):
        raise LavaError("LAVA XML-RPC result was not a list")
    return decoded


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, xmlrpc.client.DateTime):
        try:
            return dt.datetime.strptime(str(value), "%Y%m%dT%H:%M:%S").isoformat()
        except ValueError:
            return str(value)
    if isinstance(value, dt.datetime):
        return value.isoformat()
    return str(value)


def _as_datetime(value: Any) -> dt.datetime | None:
    if isinstance(value, xmlrpc.client.DateTime):
        try:
            return dt.datetime.strptime(str(value), "%Y%m%dT%H:%M:%S")
        except ValueError:
            return None
    if isinstance(value, dt.datetime):
        return value
    return None


def _status(state: str, health: str) -> str:
    if state not in {"Finished", "Canceled"}:
        return "running"
    if state == "Canceled":
        return "canceled"
    if health == "Complete":
        return "complete"
    if health == "Incomplete":
        return "incomplete"
    return "unknown"


class LavaClient:
    def __init__(self, settings: Settings):
        settings.require_lava()
        self.settings = settings

    def _server(self):
        if self.settings.lava_ssl_verify:
            context = ssl.create_default_context()
        else:
            LOG.warning("LAVA TLS certificate verification is disabled by configuration")
            context = ssl._create_unverified_context()
        user = quote(self.settings.lava_username, safe="")
        token = quote(self.settings.lava_token, safe="")
        url = f"https://{user}:{token}@{self.settings.lava_host}/RPC2/"
        return xmlrpc.client.ServerProxy(
            url, allow_none=True, use_builtin_types=True,
            transport=_TimeoutTransport(context),
        )

    def fetch_job(self, job_id: int) -> JobData:
        server = self._server()
        try:
            details = server.scheduler.job_details(str(job_id))
            if not isinstance(details, dict) or str(details.get("id", job_id)) != str(job_id):
                raise LavaError(f"Unexpected details payload for job {job_id}")
            state_resp = server.scheduler.job_state(str(job_id)) or {}
            health_resp = server.scheduler.job_health(str(job_id)) or {}
            state = str(state_resp.get("job_state", "Unknown"))
            health = str(health_resp.get("job_health", "Unknown"))

            device = details.get("actual_device_id") or details.get("device")
            device_type = details.get("device_type") or details.get("requested_device_type_id")
            worker = None
            if device:
                try:
                    device_info = server.scheduler.devices.show(str(device)) or {}
                    worker = (device_info.get("worker_host") or device_info.get("worker_hostname")
                              or device_info.get("worker"))
                except Exception as exc:
                    LOG.warning("LAVA worker lookup failed for job %s/device %s: %s", job_id, device, exc)

            submitted = details.get("submit_time")
            started = details.get("start_time")
            ended = details.get("end_time")
            start_dt, end_dt = _as_datetime(started), _as_datetime(ended)
            duration = (end_dt - start_dt).total_seconds() if start_dt and end_dt else None

            raw_suites = _as_list(server.results.get_testjob_suites_list_yaml(str(job_id)))
            suite_rows: list[dict] = []
            for item in raw_suites:
                if isinstance(item, dict):
                    name = item.get("name") or item.get("suite")
                    suite_id = item.get("id")
                else:
                    name, suite_id = str(item), None
                if not name:
                    continue
                if is_lava_suite(str(name)):
                    LOG.debug("Skipping infrastructure suite %r for LAVA job %s", name, job_id)
                    continue
                suite_rows.append({"raw_name": str(name), "id": _integer(suite_id)})

            all_result_rows = _as_list(server.results.get_testjob_results_yaml(str(job_id)))
            testcase_index = []
            suite_id_by_name = {x["raw_name"].casefold(): x["id"] for x in suite_rows}
            for item in all_result_rows:
                if not isinstance(item, dict):
                    continue
                metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                name = item.get("name") or metadata.get("case")
                suite_raw = str(item.get("suite") or "")
                if is_lava_suite(suite_raw):
                    continue
                test_id = _integer(item.get("id"))
                if test_id is None:
                    match = re.search(r"/results/testcase/(\d+)/?$", str(item.get("url", "")))
                    test_id = int(match.group(1)) if match else None
                if name:
                    testcase_index.append({
                        "lava_test_id": test_id,
                        "name": str(name),
                        "suite_raw_name": suite_raw,
                        "suite_name": normalize_suite_name(suite_raw),
                        "lava_suite_id": suite_id_by_name.get(suite_raw.casefold()),
                        "result": item.get("result"),
                    })

            suites: list[SuiteData] = []
            suite_errors = []
            for suite_row in suite_rows:
                raw_name = suite_row["raw_name"]
                try:
                    case_rows = _as_list(server.results.get_testsuite_results_yaml(str(job_id), raw_name))
                    cases = []
                    for case in case_rows:
                        if not isinstance(case, dict):
                            continue
                        metadata = case.get("metadata") if isinstance(case.get("metadata"), dict) else {}
                        cases.append({
                            "name": str(case.get("name") or metadata.get("case") or ""),
                            "result": str(case.get("result") or "unknown").casefold(),
                            "measurement": _number(case.get("measurement")),
                            "unit": case.get("unit"),
                        })
                    suites.append(SuiteData(
                        suite_id=suite_row["id"], raw_name=raw_name,
                        name=normalize_suite_name(raw_name), cases=cases,
                    ))
                except Exception as exc:
                    suite_errors.append(f"{raw_name}: {exc}")

            return JobData(
                job_id=int(job_id), device=str(device) if device else None,
                device_type=str(device_type) if device_type else None,
                worker=str(worker) if worker else None,
                status=_status(state, health), duration_seconds=duration,
                created_at=_iso(submitted), started_at=_iso(started),
                suites=suites, testcase_index=testcase_index,
                error="; ".join(suite_errors) if suite_errors else None,
            )
        except Exception as exc:
            detail = str(exc)
            for secret in (self.settings.lava_username, self.settings.lava_token,
                           quote(self.settings.lava_username, safe=""), quote(self.settings.lava_token, safe="")):
                if secret:
                    detail = detail.replace(secret, "[REDACTED]")
            raise LavaError(f"LAVA job {job_id}: {type(exc).__name__}: {detail}") from exc

    def fetch_log_context(self, job_id: int) -> dict:
        """Fetch only job/device status fields for logs-only mode."""
        server = self._server()
        details = server.scheduler.job_details(str(job_id))
        if not isinstance(details, dict):
            raise LavaError(f"Unexpected job details for {job_id}")
        state = (server.scheduler.job_state(str(job_id)) or {}).get("job_state", "Unknown")
        health = (server.scheduler.job_health(str(job_id)) or {}).get("job_health", "Unknown")
        device = details.get("actual_device_id") or details.get("device")
        worker = None
        if device:
            try:
                device_info = server.scheduler.devices.show(str(device)) or {}
                worker = device_info.get("worker_host") or device_info.get("worker_hostname") or device_info.get("worker")
            except Exception:
                pass
        started, ended = _as_datetime(details.get("start_time")), _as_datetime(details.get("end_time"))
        return {
            "status": _status(str(state), str(health)),
            "device": device,
            "device_type": details.get("device_type") or details.get("requested_device_type_id"),
            "worker": worker,
            "duration_seconds": (ended - started).total_seconds() if started and ended else None,
        }

    def fetch_log(self, job_id: int) -> str:
        server = self._server()
        first_error = None
        try:
            response = server.scheduler.jobs.logs(str(job_id))
            payload = response[1] if isinstance(response, (list, tuple)) and len(response) > 1 else response
            if isinstance(payload, xmlrpc.client.Binary):
                payload = payload.data
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8", errors="replace")
            if payload and str(payload).strip():
                return str(payload)
        except Exception as exc:
            first_error = exc
        try:
            output = server.scheduler.job_output(str(job_id))
            if isinstance(output, xmlrpc.client.Binary):
                output = output.data
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            return str(output or "")
        except Exception as exc:
            raise LavaError(f"Both LAVA log APIs failed for job {job_id}: {first_error}; {exc}") from exc


def _integer(value: Any) -> int | None:
    try:
        return int(value) if value is not None and str(value).strip() else None
    except (TypeError, ValueError):
        return None


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None and str(value).strip() else None
    except (TypeError, ValueError):
        return None

