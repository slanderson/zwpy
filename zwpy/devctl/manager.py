"""Core dev environment orchestration shared by CLI, MCP server, and dev router."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

from zwpy.devctl.paths import (
    get_control_socket_path,
    get_envs_dir,
    get_logs_dir,
    get_main_repo_dir,
)
from zwpy.devctl.registry import (
    MAIN_SLUG,
    BackendConfig,
    allocate_port,
    delete_backend,
    find_backend_by_worktree,
    list_all_backends,
    load_backend,
    main_backend_config,
    preview_data_dir,
    read_git_info,
    sanitize_slug,
    save_backend,
    utc_now_iso,
)
from zwpy.devctl.snapshot import VALID_SNAPSHOT_SOURCES, install_snapshot_to_db


class DevCtlError(RuntimeError):
    """Raised on user-facing devctl validation or operation errors."""


def control_request(
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 30.0,
) -> dict[str, Any] | None:
    """Send a local control command to the running dev router over its Unix socket.

    Returns None if the router is not currently running.
    """
    sock_path = get_control_socket_path()
    if not sock_path.exists():
        return None
    req = {"action": action, **(payload or {})}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(sock_path))
            sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
            sock.shutdown(socket.SHUT_WR)
            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(8192)
                if not chunk:
                    break
                chunks.append(chunk)
    except OSError:
        return None

    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        return None
    try:
        return json.loads(raw.splitlines()[0])
    except json.JSONDecodeError:
        return {"ok": False, "error": f"Invalid router control response: {raw[:200]}"}


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def _ensure_symlink(link_path: Path, target: Path) -> None:
    """Point link_path at target without deleting real non-symlink directories/files."""
    if link_path.is_symlink():
        try:
            if link_path.resolve() == target.resolve():
                return
        except OSError:
            pass
        link_path.unlink()
    elif link_path.exists():
        # Preserve real files/directories if someone explicitly placed them here
        return
    link_path.symlink_to(target)


def _is_own_path(path: Path, main_path: Path) -> bool:
    if not path.exists() or path.is_symlink():
        return False
    try:
        return path.resolve() != main_path.resolve()
    except OSError:
        return True


def prepare_preview_data_dir(
    slug: str,
    worktree_path: Path,
    *,
    clone_db: bool = False,
    db_source: str = "live",
) -> dict[str, Any]:
    """Ensure preview data dir exists with isolated user.db and smart ref/audio links."""
    main_data = get_main_repo_dir() / "data"
    wt_data = worktree_path / "data"
    env_data = preview_data_dir(slug)
    env_data.mkdir(parents=True, exist_ok=True)

    # Use worktree's own ref.db / ref_manifest.json / hanzi_json when present; else symlink main's
    uses_own_ref = False
    for name in ("ref.db", "ref_manifest.json", "hanzi_json"):
        wt_item = wt_data / name
        main_item = main_data / name
        dest_item = env_data / name
        if _is_own_path(wt_item, main_item):
            _ensure_symlink(dest_item, wt_item.resolve())
            if name == "ref.db":
                uses_own_ref = True
        elif main_item.exists():
            _ensure_symlink(dest_item, main_item.resolve())

    # Always share TTS audio_cache with main dev so audio isn't regenerated per branch
    main_audio = main_data / "audio_cache"
    main_audio.mkdir(parents=True, exist_ok=True)
    _ensure_symlink(env_data / "audio_cache", main_audio.resolve())

    user_db = env_data / "user.db"
    db_info: dict[str, Any] | None = None
    if clone_db or not user_db.exists():
        db_info = install_snapshot_to_db(user_db, source=db_source)

    return {
        "data_dir": str(env_data),
        "uses_own_ref": uses_own_ref,
        "db_cloned": db_info is not None,
        "db_info": db_info,
    }


def resolve_uvicorn_spec(
    worktree_path: Path,
    port: int,
    *,
    sync_venv: bool = True,
) -> tuple[list[str], dict[str, str], bool]:
    """Determine the uvicorn command & extra env vars for a repo/worktree.

    Reuses main's .venv when uv.lock matches and the worktree has no .venv of its own;
    otherwise syncs/uses the worktree's own .venv so dependency changes work cleanly.

    Returns (argv, extra_env, uses_own_venv).
    """
    main_repo = get_main_repo_dir()
    wt_resolved = worktree_path.resolve()
    main_resolved = main_repo.resolve()
    is_main = wt_resolved == main_resolved

    wt_venv_uvicorn = wt_resolved / ".venv" / "bin" / "uvicorn"
    main_venv_uvicorn = main_resolved / ".venv" / "bin" / "uvicorn"

    lock_matches = (
        is_main
        or _file_sha256(wt_resolved / "uv.lock") == _file_sha256(main_resolved / "uv.lock")
    )

    extra_env: dict[str, str] = {}
    uses_own_venv = False

    if is_main:
        uvicorn_bin = main_venv_uvicorn
    elif lock_matches and not wt_venv_uvicorn.exists() and main_venv_uvicorn.exists():
        uvicorn_bin = main_venv_uvicorn
        extra_env["PYTHONPATH"] = str(wt_resolved)
    else:
        uses_own_venv = True
        if sync_venv:
            uv_bin = shutil.which("uv") or "/usr/local/bin/uv"
            proc = subprocess.run(
                [uv_bin, "sync", "--frozen", "--directory", str(wt_resolved)],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            if proc.returncode != 0:
                raise DevCtlError(
                    f"uv sync failed in {wt_resolved}: {(proc.stderr or proc.stdout).strip()}"
                )
        uvicorn_bin = wt_venv_uvicorn

    if not uvicorn_bin.exists():
        raise DevCtlError(f"uvicorn executable not found at {uvicorn_bin}")

    argv = [
        str(uvicorn_bin),
        "zwpy.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--reload",
        "--reload-dir",
        str(wt_resolved / "zwpy"),
        "--proxy-headers",
        "--forwarded-allow-ips=127.0.0.1",
    ]
    return argv, extra_env, uses_own_venv


def _resolve_target_backend(
    target: str | None = None,
    worktree: str | Path | None = None,
) -> BackendConfig:
    if target:
        slug = MAIN_SLUG if target.strip().lower() == MAIN_SLUG else sanitize_slug(target)
        cfg = load_backend(slug)
        if cfg is not None:
            return cfg
        raise DevCtlError(f"Unknown dev backend {target!r}")

    if worktree:
        wt_path = Path(worktree).expanduser().resolve()
        if wt_path == get_main_repo_dir().resolve():
            return main_backend_config()
        cfg = find_backend_by_worktree(wt_path)
        if cfg is not None:
            return cfg
        raise DevCtlError(f"No dev backend registered for worktree {wt_path}")

    return main_backend_config()


def dev_up(
    worktree: str | Path,
    *,
    name: str | None = None,
    clone_db: bool = False,
    db_source: str = "live",
    start: bool = True,
) -> dict[str, Any]:
    """Register (or update) a worktree preview backend and warm it up via the dev router."""
    wt_path = Path(worktree).expanduser().resolve()
    if not wt_path.is_dir():
        raise DevCtlError(f"Worktree directory does not exist: {wt_path}")
    if not (wt_path / "zwpy").is_dir():
        raise DevCtlError(f"Directory does not look like a zwpy checkout: {wt_path}")
    if db_source not in VALID_SNAPSHOT_SOURCES:
        raise DevCtlError(f"Invalid db_source {db_source!r}; expected {VALID_SNAPSHOT_SOURCES}")

    # Handle main repo cleanly without creating a duplicate preview
    if wt_path == get_main_repo_dir().resolve():
        if clone_db:
            return dev_clone_db(MAIN_SLUG, source=db_source, restart=start)
        cfg = main_backend_config()
        router_resp = control_request("start", {"slug": MAIN_SLUG}) if start else None
        return {
            "ok": True,
            "backend": cfg.to_dict(),
            "git": read_git_info(wt_path),
            "router": router_resp,
        }

    git_info = read_git_info(wt_path)
    existing = find_backend_by_worktree(wt_path)

    if existing and not existing.is_main:
        slug = existing.slug
        label = (name or "").strip() or existing.label
        port = existing.port
        created_at = existing.created_at
        prev_db_source = existing.db_source
        prev_db_cloned_at = existing.db_cloned_at
        prev_db_snapshot_time = existing.db_snapshot_time
    else:
        raw_label = (name or "").strip() or git_info.get("branch") or wt_path.name
        base_slug = sanitize_slug(raw_label)
        if base_slug == MAIN_SLUG:
            base_slug = f"{base_slug}-wt"
        slug = base_slug
        all_backends = list_all_backends()
        used_slugs = {b.slug for b in all_backends}
        suffix = 2
        while slug in used_slugs:
            slug = f"{base_slug[:36]}-{suffix}"
            suffix += 1
        label = raw_label
        port = allocate_port(all_backends)
        created_at = utc_now_iso()
        prev_db_source = None
        prev_db_cloned_at = None
        prev_db_snapshot_time = None

    # Stop existing preview if we're replacing its user.db so SQLite has no open handles
    if clone_db and existing:
        control_request("stop", {"slug": slug})

    prep = prepare_preview_data_dir(slug, wt_path, clone_db=clone_db, db_source=db_source)
    db_info = prep.get("db_info")

    # Pre-validate / sync venv if uv.lock differs from main
    _, _, uses_own_venv = resolve_uvicorn_spec(wt_path, port, sync_venv=True)

    cfg = BackendConfig(
        slug=slug,
        label=label,
        worktree_path=str(wt_path),
        branch=git_info.get("branch") or wt_path.name,
        port=port,
        data_dir=prep["data_dir"],
        is_main=False,
        db_source=db_info["source"] if db_info else prev_db_source,
        db_cloned_at=db_info["cloned_at"] if db_info else prev_db_cloned_at,
        db_snapshot_time=db_info["snapshot_time"] if db_info else prev_db_snapshot_time,
        created_at=created_at,
        updated_at=utc_now_iso(),
    )
    save_backend(cfg)

    router_resp: dict[str, Any] | None = None
    if start:
        router_resp = control_request("restart", {"slug": slug})

    return {
        "ok": True,
        "backend": cfg.to_dict(),
        "git": git_info,
        "uses_own_ref": prep["uses_own_ref"],
        "uses_own_venv": uses_own_venv,
        "db_cloned": prep["db_cloned"],
        "router": router_resp,
    }


def dev_clone_db(
    target: str | None = None,
    *,
    worktree: str | Path | None = None,
    source: str = "live",
    restart: bool = True,
) -> dict[str, Any]:
    """Refresh user.db for a dev backend (or main) from prod live or morning backup."""
    if source not in VALID_SNAPSHOT_SOURCES:
        raise DevCtlError(f"Invalid source {source!r}; expected {VALID_SNAPSHOT_SOURCES}")

    cfg = _resolve_target_backend(target=target, worktree=worktree)
    slug = cfg.slug

    # Check whether backend was running and stop it cleanly before overwriting user.db
    status_resp = control_request("status", {"slug": slug})
    was_running = bool(status_resp and status_resp.get("status") == "running")
    if was_running:
        control_request("stop", {"slug": slug})

    dest_db = Path(cfg.data_dir) / "user.db"
    db_info = install_snapshot_to_db(dest_db, source=source)

    cfg.db_source = db_info["source"]
    cfg.db_cloned_at = db_info["cloned_at"]
    cfg.db_snapshot_time = db_info.get("snapshot_time")
    save_backend(cfg)

    router_resp: dict[str, Any] | None = None
    if restart and (was_running or cfg.is_main):
        router_resp = control_request("start", {"slug": slug})

    return {
        "ok": True,
        "slug": slug,
        "db_info": db_info,
        "restarted": bool(router_resp and router_resp.get("ok")),
        "router": router_resp,
    }


def dev_rebase_main(worktree: str | Path) -> dict[str, Any]:
    """Safely rebase a feature worktree branch onto local `main`.

    Never modifies `main`, never pushes, and aborts cleanly on merge conflicts so
    sandboxed sessions are never left stuck in a detached HEAD mid-rebase state.
    """
    wt_path = Path(worktree).expanduser().resolve()
    if not wt_path.is_dir():
        raise DevCtlError(f"Worktree directory does not exist: {wt_path}")
    if wt_path == get_main_repo_dir().resolve():
        raise DevCtlError("Refusing to rebase inside the main repo checkout; run on a feature worktree.")

    git_info = read_git_info(wt_path)
    branch = git_info.get("branch", "")
    if not branch or branch == "HEAD":
        raise DevCtlError("Worktree is in a detached HEAD state; cannot rebase cleanly.")
    if branch == MAIN_SLUG:
        raise DevCtlError("Current branch is 'main'; rebase-main is only for feature branches.")
    if git_info.get("dirty"):
        raise DevCtlError("Worktree has uncommitted changes. Commit or stash them before rebasing.")

    before_sha = git_info.get("commit_short", "")
    proc = subprocess.run(
        ["git", "-C", str(wt_path), "rebase", MAIN_SLUG],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        conflict_proc = subprocess.run(
            ["git", "-C", str(wt_path), "diff", "--name-only", "--diff-filter=U"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        conflicting_files = [
            line.strip() for line in conflict_proc.stdout.splitlines() if line.strip()
        ]
        subprocess.run(
            ["git", "-C", str(wt_path), "rebase", "--abort"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return {
            "ok": False,
            "aborted": True,
            "branch": branch,
            "before_commit": before_sha,
            "conflicting_files": conflicting_files,
            "error": (proc.stderr or proc.stdout).strip(),
        }

    after_info = read_git_info(wt_path)
    existing = find_backend_by_worktree(wt_path)
    if existing and not existing.is_main:
        existing.branch = after_info.get("branch") or existing.branch
        save_backend(existing)

    return {
        "ok": True,
        "branch": branch,
        "before_commit": before_sha,
        "after_commit": after_info.get("commit_short", ""),
        "changed": before_sha != after_info.get("commit_short", ""),
        "output": (proc.stdout or proc.stderr).strip(),
    }


def dev_cleanup(
    target: str | None = None,
    *,
    worktree: str | Path | None = None,
    remove_data: bool = True,
) -> dict[str, Any]:
    """Stop a branch preview and remove it from the switcher (resumable via dev_up)."""
    cfg = _resolve_target_backend(target=target, worktree=worktree)
    if cfg.is_main:
        raise DevCtlError("Cannot clean up the built-in 'main' backend.")

    control_request("stop", {"slug": cfg.slug})
    deleted = delete_backend(cfg.slug)

    removed_data = False
    if remove_data:
        env_root = get_envs_dir() / cfg.slug
        if env_root.exists():
            shutil.rmtree(env_root, ignore_errors=True)
            removed_data = True

    return {
        "ok": True,
        "slug": cfg.slug,
        "label": cfg.label,
        "worktree_path": cfg.worktree_path,
        "manifest_removed": deleted,
        "data_removed": removed_data,
        "resumable": True,
    }


def dev_list() -> dict[str, Any]:
    """List all registered dev backends with live runtime status and git info."""
    router_resp = control_request("list")
    runtime_by_slug: dict[str, dict[str, Any]] = {}
    router_running = bool(router_resp and router_resp.get("ok"))
    if router_running and router_resp:
        for item in router_resp.get("backends", []):
            runtime_by_slug[item["slug"]] = item

    items: list[dict[str, Any]] = []
    for cfg in list_all_backends():
        git_info = read_git_info(Path(cfg.worktree_path))
        rt = runtime_by_slug.get(cfg.slug, {})
        items.append(
            {
                **cfg.to_dict(),
                "branch": git_info.get("branch") or cfg.branch,
                "commit_short": git_info.get("commit_short", ""),
                "dirty": git_info.get("dirty", False),
                "worktree_exists": git_info.get("exists", False),
                "status": rt.get("status", "sleeping" if router_running else "router_stopped"),
                "last_activity": rt.get("last_activity"),
                "pid": rt.get("pid"),
            }
        )
    return {
        "ok": True,
        "router_running": router_running,
        "backends": items,
    }


def dev_logs(
    target: str | None = None,
    *,
    worktree: str | Path | None = None,
    lines: int = 80,
) -> dict[str, Any]:
    """Return the last N lines of a backend's uvicorn log file."""
    cfg = _resolve_target_backend(target=target, worktree=worktree)
    log_path = get_logs_dir() / f"{cfg.slug}.log"
    if not log_path.exists():
        return {"ok": True, "slug": cfg.slug, "log_path": str(log_path), "lines": []}
    all_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    tail = all_lines[-max(1, min(lines, 1000)) :]
    return {
        "ok": True,
        "slug": cfg.slug,
        "log_path": str(log_path),
        "lines": tail,
    }
