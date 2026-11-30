from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Worker pool sizes. Workers spend their time blocked on a socket rather than on
# a core, so the local core count is not the useful limit and is not consulted.
#
# Both LAVA pools scale with concurrency. An earlier measurement concluded that
# log fetching was bandwidth-bound and got worse past 8 workers; that was wrong.
# The regression was GIL contention on parsing a multi-megabyte log with
# PyYAML's pure-Python loader, not a saturated link. With parsing.yaml_load
# using libyaml, 24 jobs through the real log path measured:
#
#   pure-Python loader,  8 workers   54.4s   (0.44 jobs/s)
#   libyaml loader,      8 workers   11.1s   (2.16 jobs/s)
#   libyaml loader,     16 workers    8.5s   (2.84 jobs/s)
#
# Network alone is flat at ~2.5s per job and scales 9.2x from 1 to 16 workers.
# Metadata is many small XML-RPC round trips and its knee sits near 16: on 30
# jobs, 32 workers saved only 0.4s over 16.
LAVA_WORKER_CEILING = 64
DEFAULT_LAVA_WORKERS = 16
DEFAULT_LAVA_LOG_WORKERS = 16

# GitHub is rate-limited rather than latency-limited, and its secondary limits
# punish high concurrency, so this pool gets a much lower ceiling of its own.
GITHUB_WORKER_CEILING = 16
DEFAULT_GITHUB_WORKERS = 8


def _bool(value: str | None, default: bool = True) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().casefold() not in {"0", "false", "no", "off"}


def _workers(value: str | None, default: int, ceiling: int = LAVA_WORKER_CEILING) -> int:
    """Clamp a worker-count setting to 1..ceiling."""
    if value is None or not value.strip():
        return min(ceiling, max(1, default))
    return min(ceiling, max(1, int(value)))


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
    github_workers: int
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
            github_workers=_workers(os.getenv("MAX_WORKERS_GITHUB"),
                                    DEFAULT_GITHUB_WORKERS, GITHUB_WORKER_CEILING),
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


