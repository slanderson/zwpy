"""Backend registry, slug sanitization, port allocation, and git metadata helpers."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from zwpy.devctl.paths import (
    get_backends_dir,
    get_envs_dir,
    get_main_meta_path,
    get_main_port,
    get_main_repo_dir,
)

MAIN_SLUG = "main"
PREVIEW_PORT_MIN = 8101
PREVIEW_PORT_MAX = 8199
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_slug(raw: str) -> str:
    """Convert an arbitrary branch/worktree/label name into a URL/cookie-safe slug."""
    cleaned = _SLUG_RE.sub("-", raw.strip().lower()).strip("-")
    cleaned = cleaned[:40].strip("-")
    return cleaned or "branch"


@dataclass
class BackendConfig:
    slug: str
    label: str
    worktree_path: str
    branch: str
    port: int
    data_dir: str
    is_main: bool = False
    db_source: str | None = None
    db_cloned_at: str | None = None
    db_snapshot_time: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackendConfig:
        return cls(
            slug=str(data["slug"]),
            label=str(data.get("label") or data["slug"]),
            worktree_path=str(data["worktree_path"]),
            branch=str(data.get("branch") or ""),
            port=int(data["port"]),
            data_dir=str(data["data_dir"]),
            is_main=bool(data.get("is_main", False)),
            db_source=data.get("db_source"),
            db_cloned_at=data.get("db_cloned_at"),
            db_snapshot_time=data.get("db_snapshot_time"),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
        )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_git_info(repo_dir: Path) -> dict[str, Any]:
    """Read branch, short commit, and dirty flag for a git repo/worktree."""
    if not repo_dir.exists():
        return {
            "exists": False,
            "branch": "",
            "commit": "",
            "commit_short": "",
            "dirty": False,
        }

    def _run_git(*args: str) -> str:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_dir), *args],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except Exception:
            return ""

    branch = _run_git("rev-parse", "--abbrev-ref", "HEAD")
    commit = _run_git("rev-parse", "HEAD")
    status_out = _run_git("status", "--porcelain")
    return {
        "exists": True,
        "branch": branch,
        "commit": commit,
        "commit_short": commit[:7] if commit else "",
        "dirty": bool(status_out),
    }


def _load_main_meta() -> dict[str, Any]:
    meta_path = get_main_meta_path()
    if not meta_path.exists():
        return {}
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_main_meta(updates: dict[str, Any]) -> dict[str, Any]:
    meta = _load_main_meta()
    meta.update(updates)
    meta["updated_at"] = utc_now_iso()
    _atomic_write_json(get_main_meta_path(), meta)
    return meta


def main_backend_config() -> BackendConfig:
    main_repo = get_main_repo_dir()
    meta = _load_main_meta()
    return BackendConfig(
        slug=MAIN_SLUG,
        label="main",
        worktree_path=str(main_repo),
        branch=MAIN_SLUG,
        port=get_main_port(),
        data_dir=str(main_repo / "data"),
        is_main=True,
        db_source=meta.get("db_source"),
        db_cloned_at=meta.get("db_cloned_at"),
        db_snapshot_time=meta.get("db_snapshot_time"),
        created_at=str(meta.get("created_at") or ""),
        updated_at=str(meta.get("updated_at") or ""),
    )


def backend_manifest_path(slug: str) -> Path:
    return get_backends_dir() / f"{slug}.json"


def preview_data_dir(slug: str) -> Path:
    return get_envs_dir() / slug / "data"


def load_backend(slug: str) -> BackendConfig | None:
    if slug == MAIN_SLUG:
        return main_backend_config()
    path = backend_manifest_path(slug)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return BackendConfig.from_dict(data)
    except Exception:
        return None


def save_backend(cfg: BackendConfig) -> None:
    if cfg.is_main or cfg.slug == MAIN_SLUG:
        save_main_meta(
            {
                "db_source": cfg.db_source,
                "db_cloned_at": cfg.db_cloned_at,
                "db_snapshot_time": cfg.db_snapshot_time,
            }
        )
        return
    now = utc_now_iso()
    if not cfg.created_at:
        cfg.created_at = now
    cfg.updated_at = now
    _atomic_write_json(backend_manifest_path(cfg.slug), cfg.to_dict())


def delete_backend(slug: str) -> bool:
    if slug == MAIN_SLUG:
        raise ValueError("Cannot delete the built-in 'main' backend")
    path = backend_manifest_path(slug)
    if path.exists():
        path.unlink()
        return True
    return False


def list_preview_backends() -> list[BackendConfig]:
    backends_dir = get_backends_dir()
    if not backends_dir.exists():
        return []
    out: list[BackendConfig] = []
    for p in sorted(backends_dir.glob("*.json")):
        try:
            cfg = BackendConfig.from_dict(json.loads(p.read_text(encoding="utf-8")))
            if cfg.slug != MAIN_SLUG:
                out.append(cfg)
        except Exception:
            continue
    out.sort(key=lambda c: c.updated_at or c.created_at, reverse=True)
    return out


def list_all_backends() -> list[BackendConfig]:
    return [main_backend_config(), *list_preview_backends()]


def find_backend_by_worktree(worktree_path: Path) -> BackendConfig | None:
    target = str(worktree_path.resolve())
    for cfg in list_all_backends():
        try:
            if str(Path(cfg.worktree_path).resolve()) == target:
                return cfg
        except Exception:
            if cfg.worktree_path == target:
                return cfg
    return None


def allocate_port(existing: list[BackendConfig] | None = None) -> int:
    backends = existing if existing is not None else list_all_backends()
    used = {cfg.port for cfg in backends}
    for port in range(PREVIEW_PORT_MIN, PREVIEW_PORT_MAX + 1):
        if port not in used:
            return port
    raise RuntimeError(f"No free preview ports in range {PREVIEW_PORT_MIN}-{PREVIEW_PORT_MAX}")
