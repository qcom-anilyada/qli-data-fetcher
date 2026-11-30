from __future__ import annotations

import datetime as dt
import logging
import re
import ssl
import threading
import xmlrpc.client
from typing import Any
from urllib.parse import quote

import yaml

from .config import Settings
from .models import JobData, SuiteData
from .parsing import is_lava_suite, normalize_suite_name, yaml_load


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
            return yaml_load(value)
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
        self._metrics_lock = threading.Lock()
        self._rpc_metrics = {
            "multicall_requests": 0,
            "multicall_subcalls": 0,
            "individual_requests": 0,
            "multicall_fallback_groups": 0,
            "multicall_fallback_subcalls": 0,
        }

    def metrics_snapshot(self) -> dict[str, int]:
        with self._metrics_lock:
            return dict(self._rpc_metrics)

    def _metric(self, name: str, amount: int = 1) -> None:
        with self._metrics_lock:
            self._rpc_metrics[name] += amount

    @staticmethod
    def _rpc_call(server, method_name: str, params: list[Any]) -> Any:
        method = server
        for component in method_name.split("."):
            method = getattr(method, component)
        return method(*params)

    @staticmethod
    def _multicall_value(value: Any) -> Any:
        if isinstance(value, dict) and {"faultCode", "faultString"}.issubset(value):
            raise LavaError(f"XML-RPC subcall fault {value['faultCode']}: {value['faultString']}")
        if isinstance(value, xmlrpc.client.Fault):
            raise value
        if not isinstance(value, (list, tuple)) or len(value) != 1:
            raise LavaError("LAVA multicall returned a malformed subcall result")
        return value[0]

    def _individual_calls(self, server, calls: list[tuple[str, list[Any]]]) -> list[Any]:
        results = []
        for method_name, params in calls:
            self._metric("individual_requests")
            try:
                results.append(self._rpc_call(server, method_name, params))
            except Exception as exc:
                results.append(exc)
        return results

    def _call_group(self, server, calls: list[tuple[str, list[Any]]]) -> list[Any]:
        """Execute independent LAVA calls in one XML-RPC request, with safe fallback."""
        if not calls:
            return []
        self._metric("multicall_requests")
        self._metric("multicall_subcalls", len(calls))
        request = [
            {"methodName": method_name, "params": params}
            for method_name, params in calls
        ]
        try:
            response = server.system.multicall(request)
            if not isinstance(response, (list, tuple)) or len(response) != len(calls):
                raise LavaError("LAVA multicall returned an unexpected result count")
        except Exception as exc:
            LOG.warning(
                "LAVA multicall unavailable; retrying %d subcalls individually (%s)",
                len(calls), type(exc).__name__,
            )
            self._metric("multicall_fallback_groups")
            self._metric("multicall_fallback_subcalls", len(calls))
            return self._individual_calls(server, calls)

        results = []
        for (method_name, params), item in zip(calls, response):
            try:
                results.append(self._multicall_value(item))
            except Exception as exc:
                LOG.debug("LAVA multicall subcall %s failed; retrying individually", method_name)
                self._metric("multicall_fallback_subcalls")
                results.extend(self._individual_calls(server, [(method_name, params)]))
        return results

    @staticmethod
    def _rpc_result(value: Any, method_name: str) -> Any:
        if isinstance(value, Exception):
            raise LavaError(f"LAVA XML-RPC {method_name} failed: {value}") from value
        return value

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
            job_key = str(job_id)
            basic_calls = [
                ("scheduler.job_details", [job_key]),
                ("scheduler.job_state", [job_key]),
                ("scheduler.job_health", [job_key]),
                ("results.get_testjob_suites_list_yaml", [job_key]),
                ("results.get_testjob_results_yaml", [job_key]),
            ]
            details, state_resp, health_resp, suite_response, results_response = [
                self._rpc_result(value, method_name)
                for (method_name, _), value in zip(
                    basic_calls, self._call_group(server, basic_calls)
                )
            ]
            if not isinstance(details, dict) or str(details.get("id", job_id)) != str(job_id):
                raise LavaError(f"Unexpected details payload for job {job_id}")
            state_resp = state_resp or {}
            health_resp = health_resp or {}
            state = str(state_resp.get("job_state", "Unknown"))
            health = str(health_resp.get("job_health", "Unknown"))

            device = details.get("actual_device_id") or details.get("device")
            device_type = details.get("device_type") or details.get("requested_device_type_id")
            worker = None

            submitted = details.get("submit_time")
            started = details.get("start_time")
            ended = details.get("end_time")
            start_dt, end_dt = _as_datetime(started), _as_datetime(ended)
            duration = (end_dt - start_dt).total_seconds() if start_dt and end_dt else None

            raw_suites = _as_list(suite_response)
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

            all_result_rows = _as_list(results_response)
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

            follow_up_calls: list[tuple[str, list[Any]]] = []
            worker_call_index = None
            if device:
                worker_call_index = len(follow_up_calls)
                follow_up_calls.append(("scheduler.devices.show", [str(device)]))
            suite_call_indexes = {}
            for suite_row in suite_rows:
                suite_call_indexes[suite_row["raw_name"]] = len(follow_up_calls)
                follow_up_calls.append((
                    "results.get_testsuite_results_yaml",
                    [job_key, suite_row["raw_name"]],
                ))
            follow_up_results = self._call_group(server, follow_up_calls)

            if worker_call_index is not None:
                device_info = follow_up_results[worker_call_index]
                if isinstance(device_info, Exception):
                    LOG.warning(
                        "LAVA worker lookup failed for job %s: %s",
                        job_id, type(device_info).__name__,
                    )
                else:
                    device_info = device_info or {}
                    worker = (device_info.get("worker_host") or device_info.get("worker_hostname")
                              or device_info.get("worker"))

            suites: list[SuiteData] = []
            suite_errors = []
            for suite_row in suite_rows:
                raw_name = suite_row["raw_name"]
                try:
                    case_response = follow_up_results[suite_call_indexes[raw_name]]
                    case_rows = _as_list(self._rpc_result(
                        case_response,
                        f"results.get_testsuite_results_yaml({raw_name})",
                    ))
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

