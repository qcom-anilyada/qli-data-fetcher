from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[1]

# LAVA concurrency. Both pools are bounded by the LAVA API rather than by this
# machine: a worker spends its time blocked on a socket, not on a core, so the
# local core count is not the useful limit and is deliberately not consulted.
#
# The two pools do different work and do not scale alike. Measured on one
# workflow of 130 jobs:
#
#   metadata (XML-RPC round trips, N5)   8 -> 32.8s   16 -> 18.7s   32 -> 16.6s
#   Qt logs  (log payload download, N8)  8 -> 142s    16 -> 171s
#
# Metadata is latency-bound, so concurrency hides the round trips and the knee
# sits near 16. Log fetching is bandwidth-bound: past 8 workers the same pipe
# is divided more ways, per-job latency triples, and total time gets worse.
LAVA_WORKER_CEILING = 64
DEFAULT_LAVA_WORKERS = 16
DEFAULT_LAVA_LOG_WORKERS = 8


def _bool(value: str | None, default: bool = True) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().casefold() not in {"0", "false", "no", "off"}


def _workers(value: str | None, default: int) -> int:
    """Clamp a worker-count setting to 1..LAVA_WORKER_CEILING."""
    if value is None or not value.strip():
        return min(LAVA_WORKER_CEILING, max(1, default))
    return min(LAVA_WORKER_CEILING, max(1, int(value)))


def _csv(value: str | None) -> tuple[str, ...]:
    return tuple(item.strip() for item in (value or "").split(",") if item.strip())


@dataclass(frozen=True)
class Settings:
    github_token: str
    github_auth_mode: str
    lava_username: str
    lava_token: str
    lava_host: str
    lava_ssl_verify: bool
    sqlite_path: Path
    mysql_host: str
    mysql_port: int
    mysql_user: str
    mysql_password: str
    mysql_database: str
    lava_workers: int
    lava_log_workers: int
    expected_master_distros: tuple[str, ...]
    expected_wrynose_distros: tuple[str, ...]

    @classmethod
    def load(cls, env_file: Path | None = None) -> "Settings":
        load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)
        github_auth_mode = os.getenv("GITHUB_AUTH_MODE", "token").strip().casefold()
        if github_auth_mode not in {"token", "gh"}:
            raise ValueError("GITHUB_AUTH_MODE must be 'token' or 'gh'")
        sqlite_path = Path(os.getenv("SQLITE_PATH", "data/qli_data_fetcher.sqlite3"))
        if not sqlite_path.is_absolute():
            sqlite_path = PROJECT_ROOT / sqlite_path
        return cls(
            github_token=os.getenv("GITHUB_TOKEN", "").strip(),
            github_auth_mode=github_auth_mode,
            lava_username=os.getenv("LAVA_USERNAME", "").strip(),
            lava_token=os.getenv("LAVA_TOKEN", "").strip(),
            lava_host=os.getenv("LAVA_HOST", "lava.infra.foundries.io").strip(),
            lava_ssl_verify=_bool(os.getenv("LAVA_SSL_VERIFY")),
            sqlite_path=sqlite_path,
            mysql_host=os.getenv("DB_HOST", "").strip(),
            mysql_port=int(os.getenv("DB_PORT", "3306")),
            mysql_user=os.getenv("DB_USER", "").strip(),
            mysql_password=os.getenv("DB_PASSWORD", ""),
            mysql_database=os.getenv("DB_NAME", "apt_qli").strip(),
            lava_workers=_workers(os.getenv("MAX_WORKERS_LAVA"), DEFAULT_LAVA_WORKERS),
            lava_log_workers=_workers(os.getenv("MAX_WORKERS_LAVA_LOGS"),
                                      DEFAULT_LAVA_LOG_WORKERS),
            expected_master_distros=_csv(os.getenv(
                "EXPECTED_DISTROS_MASTER",
                "nodistro,qcom-distro,qcom-distro_linux-qcom-6.18",
            )),
            expected_wrynose_distros=_csv(os.getenv("EXPECTED_DISTROS_WRYNOSE", "")),
        )

    def require_github(self) -> None:
        if self.github_auth_mode == "token" and not self.github_token:
            raise RuntimeError("GITHUB_TOKEN is required; set it in QLI_DATA_FETCHER/.env")

    def require_lava(self) -> None:
        if not self.lava_username or not self.lava_token:
            raise RuntimeError("LAVA_USERNAME and LAVA_TOKEN are required for LAVA enrichment")


