"""Multi-backend development reverse proxy with lazy wake, idle sleep, and recovery UI.

Runs on 127.0.0.1:8001 behind Caddy (`dev.zwpy.spenseranderson.com`).
Routes traffic to `main` (:8100) or registered worktree previews (:8101-8199)
based on the `zwpy_dev_backend` cookie, waking sleeping previews on demand and
reaping idle previews after ZWPY_DEV_IDLE_SECONDS (default 45 min).
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import os
import signal
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from zwpy.auth import get_optional_user, should_set_secure_cookie
from zwpy.devctl.manager import resolve_uvicorn_spec
from zwpy.devctl.paths import (
    get_control_socket_path,
    get_dev_env_file,
    get_idle_timeout_seconds,
    get_logs_dir,
    load_env_file,
)
from zwpy.devctl.registry import (
    MAIN_SLUG,
    BackendConfig,
    list_all_backends,
    load_backend,
    main_backend_config,
    read_git_info,
    save_backend,
    utc_now_iso,
)
from zwpy.devctl.snapshot import VALID_SNAPSHOT_SOURCES, install_snapshot_to_db

BACKEND_COOKIE_NAME = "zwpy_dev_backend"
STARTUP_TIMEOUT_SECONDS = 20.0
REAPER_INTERVAL_SECONDS = 60.0

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


class SelectBackendIn(BaseModel):
    slug: str


class RefreshDbIn(BaseModel):
    slug: str | None = None
    source: str = "live"


class StopBackendIn(BaseModel):
    slug: str


@dataclass
class ManagedProcess:
    slug: str
    port: int
    proc: asyncio.subprocess.Process
    log_handle: BinaryIO
    started_at: str = field(default_factory=utc_now_iso)
    last_activity: float = field(default_factory=time.monotonic)

    @property
    def is_alive(self) -> bool:
        return self.proc.returncode is None


class BackendSupervisor:
    """Supervises on-demand uvicorn backend processes with idle sleep."""

    def __init__(self, *, idle_timeout_seconds: int | None = None) -> None:
        self._procs: dict[str, ManagedProcess] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._idle_timeout_override = idle_timeout_seconds
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0))

    @property
    def idle_timeout_seconds(self) -> int:
        if self._idle_timeout_override is not None:
            return self._idle_timeout_override
        return get_idle_timeout_seconds()

    def _lock_for(self, slug: str) -> asyncio.Lock:
        lock = self._locks.get(slug)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[slug] = lock
        return lock

    def is_running(self, slug: str) -> bool:
        mp = self._procs.get(slug)
        if mp is None:
            return False
        if not mp.is_alive:
            self._cleanup_dead(slug)
            return False
        return True

    def _cleanup_dead(self, slug: str) -> None:
        mp = self._procs.pop(slug, None)
        if mp is not None:
            try:
                mp.log_handle.close()
            except OSError:
                pass

    def runtime_info(self, slug: str) -> dict[str, Any]:
        mp = self._procs.get(slug)
        if mp is None or not mp.is_alive:
            if mp is not None:
                self._cleanup_dead(slug)
            return {"slug": slug, "status": "sleeping", "pid": None, "last_activity": None}
        idle_sec = max(0, int(time.monotonic() - mp.last_activity))
        return {
            "slug": slug,
            "status": "running",
            "pid": mp.proc.pid,
            "port": mp.port,
            "started_at": mp.started_at,
            "idle_seconds": idle_sec,
            "last_activity": idle_sec,
        }

    def touch(self, slug: str) -> None:
        mp = self._procs.get(slug)
        if mp is not None and mp.is_alive:
            mp.last_activity = time.monotonic()

    async def ensure_running(self, cfg: BackendConfig) -> ManagedProcess:
        mp = self._procs.get(cfg.slug)
        if mp is not None and mp.is_alive and mp.port == cfg.port:
            mp.last_activity = time.monotonic()
            return mp

        async with self._lock_for(cfg.slug):
            mp = self._procs.get(cfg.slug)
            if mp is not None and mp.is_alive and mp.port == cfg.port:
                mp.last_activity = time.monotonic()
                return mp
            if mp is not None:
                await self._stop_unlocked(cfg.slug)
            return await self._start_unlocked(cfg)

    async def _start_unlocked(self, cfg: BackendConfig) -> ManagedProcess:
        wt_path = Path(cfg.worktree_path)
        if not wt_path.is_dir():
            raise RuntimeError(f"Worktree directory no longer exists: {wt_path}")

        argv, extra_env, _ = resolve_uvicorn_spec(wt_path, cfg.port, sync_venv=False)

        env = dict(os.environ)
        env.update(load_env_file(get_dev_env_file()))
        env.update(extra_env)
        env["ZWPY_ENV"] = "dev"
        env["ZWPY_DEV_BACKEND"] = cfg.slug
        env["ZWPY_DEV_LABEL"] = cfg.label
        env["ZWPY_DATA_DIR"] = cfg.data_dir

        logs_dir = get_logs_dir()
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = logs_dir / f"{cfg.slug}.log"
        log_handle = open(log_path, "ab")
        banner = f"\n=== [{utc_now_iso()}] Starting {cfg.slug} on :{cfg.port} ({wt_path}) ===\n"
        log_handle.write(banner.encode("utf-8"))
        log_handle.flush()

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(wt_path),
                env=env,
                stdout=log_handle,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception:
            log_handle.close()
            raise

        mp = ManagedProcess(slug=cfg.slug, port=cfg.port, proc=proc, log_handle=log_handle)
        self._procs[cfg.slug] = mp

        # Wait until backend responds to health check or exits early
        deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
        health_url = f"http://127.0.0.1:{cfg.port}/api/v1/health"
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                self._cleanup_dead(cfg.slug)
                raise RuntimeError(
                    f"Backend '{cfg.slug}' exited immediately with code {proc.returncode}"
                )
            try:
                res = await self._client.get(health_url, timeout=1.5)
                if res.status_code == 200:
                    mp.last_activity = time.monotonic()
                    return mp
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.15)

        await self._stop_unlocked(cfg.slug)
        raise RuntimeError(
            f"Backend '{cfg.slug}' did not pass health check on :{cfg.port} within {int(STARTUP_TIMEOUT_SECONDS)}s"
        )

    async def stop(self, slug: str) -> bool:
        async with self._lock_for(slug):
            return await self._stop_unlocked(slug)

    async def _stop_unlocked(self, slug: str) -> bool:
        mp = self._procs.pop(slug, None)
        if mp is None:
            return False
        try:
            if mp.is_alive:
                try:
                    os.killpg(mp.proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(mp.proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(mp.proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await mp.proc.wait()
        finally:
            try:
                mp.log_handle.close()
            except OSError:
                pass
        return True

    async def restart(self, cfg: BackendConfig) -> ManagedProcess:
        async with self._lock_for(cfg.slug):
            await self._stop_unlocked(cfg.slug)
            return await self._start_unlocked(cfg)

    async def reap_idle(self) -> list[str]:
        now = time.monotonic()
        timeout = self.idle_timeout_seconds
        reaped: list[str] = []
        for slug, mp in list(self._procs.items()):
            if not mp.is_alive:
                self._cleanup_dead(slug)
                continue
            if slug == MAIN_SLUG:
                continue
            cfg = load_backend(slug)
            worktree_gone = cfg is None or not Path(cfg.worktree_path).is_dir()
            if worktree_gone or (now - mp.last_activity) > timeout:
                await self.stop(slug)
                reaped.append(slug)
        return reaped

    async def shutdown_all(self) -> None:
        for slug in list(self._procs.keys()):
            await self.stop(slug)
        await self._client.aclose()


def resolve_backend(request: Request) -> tuple[BackendConfig, bool]:
    """Resolve target backend for an incoming request.

    Returns (backend_config, cookie_was_stale).
    Extension point: to add subdomain routing (`<slug>.dev.zwpy...`) later,
    inspect `request.headers.get("host")` here before falling back to the cookie.
    """
    requested = (request.cookies.get(BACKEND_COOKIE_NAME) or MAIN_SLUG).strip()
    if not requested or requested == MAIN_SLUG:
        return main_backend_config(), False
    cfg = load_backend(requested)
    if cfg is None:
        return main_backend_config(), True
    return cfg, False


def _tail_log(slug: str, lines: int = 30) -> str:
    log_path = get_logs_dir() / f"{slug}.log"
    if not log_path.exists():
        return "(no log output yet)"
    content = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:]) or "(empty log)"


def _render_recovery_html(
    *,
    title: str,
    message: str,
    active_slug: str,
    backends: list[dict[str, Any]],
    log_tail: str = "",
) -> str:
    items_html = []
    for b in backends:
        slug = html_lib.escape(str(b["slug"]))
        label = html_lib.escape(str(b["label"]))
        status = html_lib.escape(str(b.get("status", "sleeping")))
        branch = html_lib.escape(str(b.get("branch") or ""))
        sha = html_lib.escape(str(b.get("commit_short") or ""))
        meta = " · ".join(p for p in [branch, sha, status] if p)
        active_badge = " (selected)" if b["slug"] == active_slug else ""
        items_html.append(
            f'<button class="item" data-slug="{slug}">'
            f'<span class="name">{label}{active_badge}</span>'
            f'<span class="meta">{meta}</span>'
            f"</button>"
        )
    log_block = (
        f"<details open><summary>Recent backend log</summary><pre>{html_lib.escape(log_tail)}</pre></details>"
        if log_tail
        else ""
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html_lib.escape(title)} — zwpy dev</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #f6f4ef; color: #1f242c; margin: 0; padding: 24px 16px; }}
  .card {{ max-width: 520px; margin: 0 auto; background: #fff; border: 1px solid #ddd8cc; border-radius: 14px; padding: 20px; box-shadow: 0 4px 16px rgba(0,0,0,.06); }}
  h1 {{ font-size: 18px; margin: 0 0 8px; color: #b83b2a; }}
  p {{ margin: 0 0 16px; font-size: 14px; color: #5d6470; line-height: 1.45; }}
  .list {{ display: flex; flex-direction: column; gap: 8px; }}
  .item {{ text-align: left; border: 1px solid #ddd8cc; background: #faf8f4; border-radius: 10px; padding: 10px 12px; cursor: pointer; display: flex; flex-direction: column; gap: 2px; }}
  .item:hover {{ border-color: #b83b2a; background: #faeae7; }}
  .name {{ font-weight: 600; font-size: 14px; color: #1f242c; }}
  .meta {{ font-size: 12px; color: #5d6470; font-family: ui-monospace, monospace; }}
  pre {{ background: #1e242c; color: #e5e7eb; padding: 10px; border-radius: 8px; font-size: 11px; overflow-x: auto; max-height: 220px; }}
  details {{ margin-top: 16px; font-size: 13px; }}
</style>
</head>
<body>
<div class="card">
  <h1>{html_lib.escape(title)}</h1>
  <p>{html_lib.escape(message)}</p>
  <div class="list">{"".join(items_html)}</div>
  {log_block}
</div>
<script>
document.querySelectorAll('.item').forEach(btn => {{
  btn.addEventListener('click', async () => {{
    btn.disabled = true;
    await fetch('/_dev/select', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ slug: btn.dataset.slug }})
    }});
    window.location.href = '/';
  }});
}});
</script>
</body>
</html>"""


def _build_backends_payload(supervisor: BackendSupervisor, active_slug: str) -> dict[str, Any]:
    backends: list[dict[str, Any]] = []
    for cfg in list_all_backends():
        git_info = read_git_info(Path(cfg.worktree_path))
        rt = supervisor.runtime_info(cfg.slug)
        backends.append(
            {
                "slug": cfg.slug,
                "label": cfg.label,
                "is_main": cfg.is_main,
                "branch": git_info.get("branch") or cfg.branch,
                "commit_short": git_info.get("commit_short", ""),
                "dirty": git_info.get("dirty", False),
                "worktree_exists": git_info.get("exists", False),
                "status": rt["status"],
                "idle_seconds": rt.get("idle_seconds"),
                "db_source": cfg.db_source,
                "db_cloned_at": cfg.db_cloned_at,
                "db_snapshot_time": cfg.db_snapshot_time,
            }
        )
    return {"active": active_slug, "backends": backends}


def create_router_app(
    *,
    supervisor: BackendSupervisor | None = None,
    enable_control_socket: bool = True,
    enable_reaper: bool = True,
    warm_main_on_start: bool = False,
) -> FastAPI:
    """Create the FastAPI dev router application."""
    sup = supervisor or BackendSupervisor()

    async def _handle_control_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=5.0)
            req = json.loads(raw.decode("utf-8", errors="replace").strip() or "{}")
            action = str(req.get("action") or "")
            slug = str(req.get("slug") or MAIN_SLUG)

            if action == "list":
                resp: dict[str, Any] = {
                    "ok": True,
                    "backends": [sup.runtime_info(b.slug) for b in list_all_backends()],
                }
            elif action == "status":
                resp = {"ok": True, **sup.runtime_info(slug)}
            elif action == "stop":
                stopped = await sup.stop(slug)
                resp = {"ok": True, "slug": slug, "stopped": stopped}
            elif action in {"start", "restart"}:
                cfg = load_backend(slug)
                if cfg is None:
                    resp = {"ok": False, "error": f"Unknown backend {slug!r}"}
                else:
                    mp = (
                        await sup.restart(cfg)
                        if action == "restart"
                        else await sup.ensure_running(cfg)
                    )
                    resp = {
                        "ok": True,
                        "slug": cfg.slug,
                        "port": mp.port,
                        "pid": mp.proc.pid,
                        "status": "running",
                    }
            else:
                resp = {"ok": False, "error": f"Unknown control action: {action!r}"}
        except Exception as exc:
            resp = {"ok": False, "error": str(exc)}

        try:
            writer.write((json.dumps(resp) + "\n").encode("utf-8"))
            await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Load dev.env into os.environ for router-side session cookie verification
        for k, v in load_env_file(get_dev_env_file()).items():
            os.environ.setdefault(k, v)

        ctrl_server: asyncio.AbstractServer | None = None
        ctrl_sock = get_control_socket_path()
        if enable_control_socket:
            ctrl_sock.parent.mkdir(parents=True, exist_ok=True)
            if ctrl_sock.exists():
                ctrl_sock.unlink()
            ctrl_server = await asyncio.start_unix_server(_handle_control_client, path=str(ctrl_sock))
            os.chmod(ctrl_sock, 0o600)

        reaper_task: asyncio.Task[None] | None = None
        if enable_reaper:
            async def _reap_loop() -> None:
                while True:
                    await asyncio.sleep(REAPER_INTERVAL_SECONDS)
                    try:
                        await sup.reap_idle()
                    except Exception:
                        pass

            reaper_task = asyncio.create_task(_reap_loop())

        if warm_main_on_start:
            try:
                await sup.ensure_running(main_backend_config())
            except Exception:
                pass

        try:
            yield
        finally:
            if reaper_task is not None:
                reaper_task.cancel()
            if ctrl_server is not None:
                ctrl_server.close()
                await ctrl_server.wait_closed()
                ctrl_sock.unlink(missing_ok=True)
            await sup.shutdown_all()

    app = FastAPI(title="zwpy-dev-router", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.supervisor = sup

    def _require_dev_auth(request: Request) -> dict[str, str]:
        user = get_optional_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        return user

    @app.get("/_dev", include_in_schema=False)
    async def dev_picker_page(request: Request):
        if get_optional_user(request) is None:
            return RedirectResponse("/", status_code=302)
        cfg, _ = resolve_backend(request)
        payload = _build_backends_payload(sup, cfg.slug)
        return HTMLResponse(
            _render_recovery_html(
                title="zwpy Dev Backend Switcher",
                message="Pick a dev backend to route dev.zwpy.spenseranderson.com to:",
                active_slug=cfg.slug,
                backends=payload["backends"],
            )
        )

    @app.get("/_dev/backends")
    async def dev_backends(request: Request) -> dict[str, Any]:
        _require_dev_auth(request)
        cfg, _ = resolve_backend(request)
        return _build_backends_payload(sup, cfg.slug)

    @app.post("/_dev/select")
    async def dev_select(body: SelectBackendIn, request: Request, response: Response) -> dict[str, Any]:
        _require_dev_auth(request)
        slug = body.slug.strip() or MAIN_SLUG
        cfg = load_backend(slug)
        if cfg is None:
            raise HTTPException(status_code=404, detail=f"Unknown backend: {slug}")
        response.set_cookie(
            key=BACKEND_COOKIE_NAME,
            value=cfg.slug,
            max_age=30 * 86400,
            httponly=True,
            samesite="lax",
            secure=should_set_secure_cookie(request),
            path="/",
        )
        return {"ok": True, "active": cfg.slug, "label": cfg.label}

    @app.post("/_dev/refresh-db")
    async def dev_refresh_db(body: RefreshDbIn, request: Request) -> dict[str, Any]:
        _require_dev_auth(request)
        source = (body.source or "live").strip().lower()
        if source not in VALID_SNAPSHOT_SOURCES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid source {source!r}; expected one of {VALID_SNAPSHOT_SOURCES}",
            )

        if body.slug:
            cfg = load_backend(body.slug.strip())
            if cfg is None:
                raise HTTPException(status_code=404, detail=f"Unknown backend: {body.slug}")
        else:
            cfg, _ = resolve_backend(request)

        was_running = sup.is_running(cfg.slug)
        if was_running:
            await sup.stop(cfg.slug)

        dest_db = Path(cfg.data_dir) / "user.db"
        try:
            db_info = await asyncio.to_thread(install_snapshot_to_db, dest_db, source=source)
        except Exception as exc:
            if was_running:
                try:
                    await sup.ensure_running(cfg)
                except Exception:
                    pass
            raise HTTPException(status_code=500, detail=f"DB refresh failed: {exc}") from exc

        cfg.db_source = db_info["source"]
        cfg.db_cloned_at = db_info["cloned_at"]
        cfg.db_snapshot_time = db_info.get("snapshot_time")
        save_backend(cfg)

        if was_running or cfg.is_main:
            try:
                await sup.ensure_running(cfg)
            except Exception as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"DB refreshed, but backend '{cfg.slug}' failed to restart: {exc}",
                ) from exc

        return {
            "ok": True,
            "slug": cfg.slug,
            "db_source": cfg.db_source,
            "db_cloned_at": cfg.db_cloned_at,
            "db_snapshot_time": cfg.db_snapshot_time,
        }

    @app.post("/_dev/stop")
    async def dev_stop_backend(body: StopBackendIn, request: Request) -> dict[str, Any]:
        _require_dev_auth(request)
        slug = body.slug.strip()
        if slug == MAIN_SLUG:
            raise HTTPException(status_code=400, detail="Cannot stop 'main' from switcher")
        stopped = await sup.stop(slug)
        return {"ok": True, "slug": slug, "stopped": stopped}

    @app.api_route(
        "/{full_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def proxy_all(full_path: str, request: Request) -> Response:
        cfg, cookie_stale = resolve_backend(request)

        try:
            mp = await sup.ensure_running(cfg)
        except Exception as exc:
            accept = request.headers.get("accept", "")
            authed = get_optional_user(request) is not None
            if "text/html" in accept and not full_path.startswith("api/"):
                if authed:
                    payload = _build_backends_payload(sup, cfg.slug)
                    return HTMLResponse(
                        _render_recovery_html(
                            title=f"Backend '{cfg.label}' failed to start",
                            message=str(exc),
                            active_slug=cfg.slug,
                            backends=payload["backends"],
                            log_tail=_tail_log(cfg.slug),
                        ),
                        status_code=502,
                    )
                return HTMLResponse(
                    "<!doctype html><html><body><h1>Dev backend unavailable</h1>"
                    "<p>Please try again or contact the host owner.</p></body></html>",
                    status_code=502,
                )
            return JSONResponse(
                {
                    "detail": (
                        f"Dev backend '{cfg.slug}' failed to start: {exc}"
                        if authed
                        else "Dev backend unavailable"
                    )
                },
                status_code=502,
            )

        query = request.url.query
        target_url = f"http://127.0.0.1:{mp.port}/{full_path}"
        if query:
            target_url = f"{target_url}?{query}"

        fwd_headers: list[tuple[str, str]] = []
        for k, v in request.headers.items():
            kl = k.lower()
            if kl in _HOP_BY_HOP_HEADERS or kl == "content-length":
                continue
            fwd_headers.append((k, v))

        body_bytes = await request.body()
        try:
            upstream = await sup._client.request(
                method=request.method,
                url=target_url,
                headers=fwd_headers,
                content=body_bytes,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            accept = request.headers.get("accept", "")
            if "text/html" in accept and not full_path.startswith("api/"):
                payload = _build_backends_payload(sup, cfg.slug)
                return HTMLResponse(
                    _render_recovery_html(
                        title=f"Backend '{cfg.label}' is unreachable",
                        message=str(exc),
                        active_slug=cfg.slug,
                        backends=payload["backends"],
                        log_tail=_tail_log(cfg.slug),
                    ),
                    status_code=502,
                )
            return JSONResponse(
                {"detail": f"Upstream '{cfg.slug}' error: {exc}"},
                status_code=502,
            )

        sup.touch(cfg.slug)

        resp = Response(content=upstream.content, status_code=upstream.status_code)
        for k, v in upstream.headers.multi_items():
            kl = k.lower()
            if kl in _HOP_BY_HOP_HEADERS or kl in {
                "content-length",
                "content-encoding",
                "date",
                "server",
            }:
                continue
            resp.headers.append(k, v)
        resp.headers["X-Zwpy-Dev-Backend"] = cfg.slug

        if cookie_stale:
            resp.set_cookie(
                key=BACKEND_COOKIE_NAME,
                value=MAIN_SLUG,
                max_age=30 * 86400,
                httponly=True,
                samesite="lax",
                secure=should_set_secure_cookie(request),
                path="/",
            )
        return resp

    return app


app = create_router_app(warm_main_on_start=True)
