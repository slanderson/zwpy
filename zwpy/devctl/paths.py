"""Configurable runtime paths and defaults for the zwpy dev workflow."""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_MAIN_REPO = Path("/home/spenser/dev/zwpy")
DEFAULT_ROUTER_PORT = 8001
DEFAULT_MAIN_PORT = 8100
DEFAULT_IDLE_TIMEOUT_SECONDS = 45 * 60  # 45 minutes
DEFAULT_SNAPSHOT_SOCK = Path("/run/zwpy-snapshot/sock")
DEFAULT_SNAPSHOT_OUT_DIR = Path("/var/cache/zwpy-snapshots")
DEFAULT_PROD_DATA_DIR = Path("/var/lib/zwpy")
DEFAULT_BACKUP_DIR = Path("/var/backups/zwpy")


def get_main_repo_dir() -> Path:
    raw = os.environ.get("ZWPY_DEV_MAIN_REPO", "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_MAIN_REPO


def get_state_dir() -> Path:
    raw = os.environ.get("ZWPY_DEV_STATE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".local" / "state" / "zwpy-dev"


def get_backends_dir() -> Path:
    return get_state_dir() / "backends"


def get_envs_dir() -> Path:
    return get_state_dir() / "envs"


def get_logs_dir() -> Path:
    return get_state_dir() / "logs"


def get_main_meta_path() -> Path:
    return get_state_dir() / "main_meta.json"


def get_control_socket_path() -> Path:
    return get_state_dir() / "router.sock"


def get_dev_env_file() -> Path:
    raw = os.environ.get("ZWPY_DEV_ENV_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".config" / "zwpy" / "dev.env"


def get_snapshot_socket_path() -> Path:
    raw = os.environ.get("ZWPY_SNAPSHOT_SOCK", "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_SNAPSHOT_SOCK


def get_snapshot_out_dir() -> Path:
    raw = os.environ.get("ZWPY_SNAPSHOT_OUT_DIR", "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_SNAPSHOT_OUT_DIR


def get_prod_data_dir() -> Path:
    raw = os.environ.get("ZWPY_PROD_DATA_DIR", "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_PROD_DATA_DIR


def get_backup_dir() -> Path:
    raw = os.environ.get("ZWPY_BACKUP_DIR", "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_BACKUP_DIR


def get_router_port() -> int:
    raw = os.environ.get("ZWPY_DEV_ROUTER_PORT", "").strip()
    return int(raw) if raw else DEFAULT_ROUTER_PORT


def get_main_port() -> int:
    raw = os.environ.get("ZWPY_DEV_MAIN_PORT", "").strip()
    return int(raw) if raw else DEFAULT_MAIN_PORT


def get_idle_timeout_seconds() -> int:
    raw = os.environ.get("ZWPY_DEV_IDLE_SECONDS", "").strip()
    return max(10, int(raw)) if raw else DEFAULT_IDLE_TIMEOUT_SECONDS


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a systemd-style KEY=VALUE env file without mutating os.environ."""
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            result[key] = val
    return result
