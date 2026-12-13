"""Tests for multi-backend dev router, zero-sudo snapshot daemon, CLI, MCP, and logo switcher metadata."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zwpy.auth import (
    clear_all_rate_limits,
    create_session_token,
    generate_auth_secret,
    hash_password,
)
from zwpy.devctl.manager import (
    DevCtlError,
    dev_cleanup,
    dev_clone_db,
    dev_list,
    dev_rebase_main,
    dev_up,
    prepare_preview_data_dir,
    resolve_uvicorn_spec,
)
from zwpy.devctl.mcp_server import TOOLS, handle_rpc_message
from zwpy.devctl.registry import (
    MAIN_SLUG,
    BackendConfig,
    allocate_port,
    delete_backend,
    load_backend,
    sanitize_slug,
    save_backend,
)
from zwpy.devctl.router import BACKEND_COOKIE_NAME, BackendSupervisor, ManagedProcess, create_router_app
from zwpy.devctl.snapshot import SnapshotError, install_snapshot_to_db, request_prod_snapshot
from zwpy.devctl.snapshotd import create_snapshot, serve_unix_socket
from zwpy.main import create_app


def _make_sample_user_db(path: Path, marker: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('marker', ?)", (marker,))
        conn.commit()
    finally:
        conn.close()


def _read_marker(db_path: Path) -> str:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT v FROM meta WHERE k = 'marker'").fetchone()[0]
    finally:
        conn.close()


def _make_gz_backup(gz_path: Path, marker: str) -> None:
    raw_db = gz_path.with_suffix("")
    _make_sample_user_db(raw_db, marker)
    gz_path.parent.mkdir(parents=True, exist_ok=True)
    with open(raw_db, "rb") as src, gzip.open(gz_path, "wb") as dst:
        dst.write(src.read())
    raw_db.unlink()


@pytest.fixture()
def devctl_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Set up an isolated main repo, state dir, prod data dir, backup dir, and live snapshot socket."""
    main_repo = tmp_path / "main_repo"
    (main_repo / "zwpy").mkdir(parents=True)
    (main_repo / "data" / "hanzi_json").mkdir(parents=True)
    (main_repo / "data" / "ref.db").write_text("main-ref-db", encoding="utf-8")
    (main_repo / "data" / "ref_manifest.json").write_text("{}", encoding="utf-8")
    (main_repo / "uv.lock").write_text("lock-v1\n", encoding="utf-8")
    main_uv = main_repo / ".venv" / "bin" / "uvicorn"
    main_uv.parent.mkdir(parents=True)
    main_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    main_uv.chmod(0o755)

    state_dir = tmp_path / "state"
    prod_data = tmp_path / "prod_data"
    backup_dir = tmp_path / "backups"
    out_dir = tmp_path / "snap_out"
    sock_path = tmp_path / "snapshot.sock"

    _make_sample_user_db(prod_data / "user.db", "live-prod-state")
    _make_gz_backup(backup_dir / "user-20261211T043000Z.db.gz", "yesterday-backup")
    _make_gz_backup(backup_dir / "user-20261212T043005Z.db.gz", "today-morning-backup")

    # Run snapshotd unix socket listener in a background daemon thread
    server_thread = threading.Thread(
        target=serve_unix_socket,
        kwargs={
            "sock_path": sock_path,
            "prod_data_dir": prod_data,
            "backup_dir": backup_dir,
            "out_dir": out_dir,
        },
        daemon=True,
    )
    server_thread.start()
    for _ in range(50):
        if sock_path.exists():
            break
        time.sleep(0.02)
    assert sock_path.exists()

    monkeypatch.setenv("ZWPY_DEV_MAIN_REPO", str(main_repo))
    monkeypatch.setenv("ZWPY_DEV_STATE_DIR", str(state_dir))
    monkeypatch.setenv("ZWPY_DEV_ENV_FILE", str(tmp_path / "dev.env"))
    monkeypatch.setenv("ZWPY_SNAPSHOT_SOCK", str(sock_path))
    monkeypatch.setenv("ZWPY_PROD_DATA_DIR", str(prod_data))
    monkeypatch.setenv("ZWPY_BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("ZWPY_SNAPSHOT_OUT_DIR", str(out_dir))

    return {
        "tmp_path": tmp_path,
        "main_repo": main_repo,
        "state_dir": state_dir,
        "prod_data": prod_data,
        "backup_dir": backup_dir,
        "sock_path": sock_path,
    }


def test_registry_slug_sanitization_and_ports(devctl_env):
    assert sanitize_slug("feat/Audio_Fix 2!") == "feat-audio-fix-2"
    assert sanitize_slug("   ") == "branch"

    p1 = allocate_port()
    assert p1 == 8101
    cfg = BackendConfig(
        slug="audio-fix",
        label="Audio Fix",
        worktree_path="/tmp/wt1",
        branch="feat/audio-fix",
        port=p1,
        data_dir="/tmp/d1",
    )
    save_backend(cfg)
    loaded = load_backend("audio-fix")
    assert loaded is not None
    assert loaded.label == "Audio Fix"
    assert allocate_port() == 8102

    assert delete_backend("audio-fix") is True
    assert load_backend("audio-fix") is None


def test_snapshot_daemon_live_and_morning_zero_sudo(devctl_env):
    tmp_path = devctl_env["tmp_path"]

    # Live WAL-safe snapshot via Unix socket
    live_dest = tmp_path / "dest_live.db"
    live_info = install_snapshot_to_db(live_dest, source="live")
    assert live_info["source"] == "live"
    assert _read_marker(live_dest) == "live-prod-state"

    # Morning backup snapshot via Unix socket picks newest .db.gz
    morning_dest = tmp_path / "dest_morning.db"
    morning_info = install_snapshot_to_db(morning_dest, source="morning")
    assert morning_info["source"] == "morning"
    assert morning_info["snapshot_time"] == "2026-12-12T04:30:05Z"
    assert morning_info["backup_file"] == "user-20261212T043005Z.db.gz"
    assert _read_marker(morning_dest) == "today-morning-backup"

    # Invalid source raises SnapshotError
    with pytest.raises(SnapshotError):
        request_prod_snapshot(source="invalid")

    # Direct create_snapshot also validates source
    bad = create_snapshot("bogus", out_dir=tmp_path / "out2")
    assert bad["ok"] is False


def test_smart_ref_db_and_venv_resolution(devctl_env):
    tmp_path = devctl_env["tmp_path"]
    main_repo = devctl_env["main_repo"]

    # Worktree A: matches main's uv.lock and has no local ref.db
    wt_a = tmp_path / "wt_a"
    (wt_a / "zwpy").mkdir(parents=True)
    (wt_a / "uv.lock").write_text("lock-v1\n", encoding="utf-8")

    prep_a = prepare_preview_data_dir("wt-a", wt_a, clone_db=True, db_source="live")
    assert prep_a["uses_own_ref"] is False
    data_a = Path(prep_a["data_dir"])
    assert (data_a / "ref.db").is_symlink()
    assert (data_a / "ref.db").resolve() == (main_repo / "data" / "ref.db").resolve()
    assert (data_a / "audio_cache").is_symlink()
    assert _read_marker(data_a / "user.db") == "live-prod-state"

    argv_a, env_a, own_venv_a = resolve_uvicorn_spec(wt_a, 8101, sync_venv=False)
    assert own_venv_a is False
    assert argv_a[0] == str(main_repo / ".venv" / "bin" / "uvicorn")
    assert env_a["PYTHONPATH"] == str(wt_a.resolve())

    # Worktree B: has its own ref.db and its own .venv / changed uv.lock
    wt_b = tmp_path / "wt_b"
    (wt_b / "zwpy").mkdir(parents=True)
    (wt_b / "data").mkdir(parents=True)
    (wt_b / "data" / "ref.db").write_text("branch-custom-ref", encoding="utf-8")
    (wt_b / "uv.lock").write_text("lock-v2-extra-dep\n", encoding="utf-8")
    wt_b_uv = wt_b / ".venv" / "bin" / "uvicorn"
    wt_b_uv.parent.mkdir(parents=True)
    wt_b_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    wt_b_uv.chmod(0o755)

    prep_b = prepare_preview_data_dir("wt-b", wt_b, clone_db=True, db_source="morning")
    assert prep_b["uses_own_ref"] is True
    data_b = Path(prep_b["data_dir"])
    assert (data_b / "ref.db").resolve() == (wt_b / "data" / "ref.db").resolve()
    assert _read_marker(data_b / "user.db") == "today-morning-backup"

    argv_b, env_b, own_venv_b = resolve_uvicorn_spec(wt_b, 8102, sync_venv=False)
    assert own_venv_b is True
    assert argv_b[0] == str(wt_b_uv.resolve())
    assert "PYTHONPATH" not in env_b


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_dev_rebase_main_clean_dirty_and_conflict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    (repo / "zwpy").mkdir()
    (repo / "shared.txt").write_text("base\n", encoding="utf-8")
    (repo / "feature.txt").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    # Create a real git worktree on a feature branch
    wt = tmp_path / "wt_feat"
    _git(repo, "worktree", "add", "-b", "feat/demo", str(wt))
    (wt / "feature.txt").write_text("feature change\n", encoding="utf-8")
    _git(wt, "add", "feature.txt")
    _git(wt, "commit", "-m", "feat commit")

    # Advance main on a different file (clean rebase)
    (repo / "main_only.txt").write_text("main update\n", encoding="utf-8")
    _git(repo, "add", "main_only.txt")
    _git(repo, "commit", "-m", "main commit")

    monkeypatch.setenv("ZWPY_DEV_MAIN_REPO", str(repo))
    monkeypatch.setenv("ZWPY_DEV_STATE_DIR", str(tmp_path / "state"))

    # Refuses to rebase main repo itself
    with pytest.raises(DevCtlError):
        dev_rebase_main(repo)

    # Refuses when worktree is dirty
    (wt / "untracked_dirty.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(DevCtlError, match="uncommitted"):
        dev_rebase_main(wt)
    (wt / "untracked_dirty.txt").unlink()

    # Clean rebase succeeds
    res = dev_rebase_main(wt)
    assert res["ok"] is True
    assert res["changed"] is True
    assert (wt / "main_only.txt").read_text(encoding="utf-8") == "main update\n"

    # Now create a conflict on shared.txt and verify clean abort
    (repo / "shared.txt").write_text("from-main\n", encoding="utf-8")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-m", "main conflict edit")

    (wt / "shared.txt").write_text("from-feature\n", encoding="utf-8")
    _git(wt, "add", "shared.txt")
    _git(wt, "commit", "-m", "feature conflict edit")

    conflict_res = dev_rebase_main(wt)
    assert conflict_res["ok"] is False
    assert conflict_res["aborted"] is True
    assert "shared.txt" in conflict_res["conflicting_files"]
    # Verify worktree is NOT left in detached HEAD mid-rebase state
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "feat/demo"
    assert _git(wt, "status", "--porcelain") == ""


def _start_stub_backend(name: str) -> tuple[HTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"backend": name, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


class _StubSupervisor(BackendSupervisor):
    """Test supervisor pointing directly at in-process stub HTTP backends."""

    def __init__(self, port_map: dict[str, int], *, failing_slugs: set[str] | None = None):
        super().__init__(idle_timeout_seconds=60)
        self._port_map = port_map
        self._failing_slugs = failing_slugs or set()
        self._fake_running: set[str] = set()

    def is_running(self, slug: str) -> bool:
        return slug in self._fake_running

    def runtime_info(self, slug: str) -> dict[str, Any]:
        return {
            "slug": slug,
            "status": "running" if slug in self._fake_running else "sleeping",
            "pid": 12345 if slug in self._fake_running else None,
            "last_activity": 0 if slug in self._fake_running else None,
        }

    async def ensure_running(self, cfg: BackendConfig) -> Any:
        if cfg.slug in self._failing_slugs:
            raise RuntimeError("simulated startup crash")
        self._fake_running.add(cfg.slug)

        class _FakeMP:
            port = self._port_map[cfg.slug]

        return _FakeMP()

    async def stop(self, slug: str) -> bool:
        was = slug in self._fake_running
        self._fake_running.discard(slug)
        return was


def test_router_auth_cookie_switching_refresh_db_and_recovery(
    devctl_env, monkeypatch: pytest.MonkeyPatch
):
    tmp_path = devctl_env["tmp_path"]
    wt = tmp_path / "wt_ui"
    (wt / "zwpy").mkdir(parents=True)
    (wt / "uv.lock").write_text("lock-v1\n", encoding="utf-8")

    # Register preview backend without starting real uvicorn
    up_res = dev_up(wt, name="Fancy UI", start=False)
    slug = up_res["backend"]["slug"]
    assert slug == "fancy-ui"

    srv_main, port_main = _start_stub_backend("main-stub")
    srv_feat, port_feat = _start_stub_backend("feat-stub")
    try:
        # Configure router auth matching prod/dev single-user signed cookies
        secret = generate_auth_secret()
        monkeypatch.setenv("ZWPY_AUTH_PASSWORD_HASH", hash_password("secret-pw"))
        monkeypatch.setenv("ZWPY_AUTH_SECRET", secret)
        monkeypatch.setenv("ZWPY_ENV", "dev")

        sup = _StubSupervisor({MAIN_SLUG: port_main, slug: port_feat})
        router_app = create_router_app(
            supervisor=sup,
            enable_control_socket=False,
            enable_reaper=False,
            warm_main_on_start=False,
        )

        with TestClient(router_app) as tc:
            # Unauthenticated calls to /_dev/* are rejected
            assert tc.get("/_dev/backends").status_code == 401
            assert tc.post("/_dev/select", json={"slug": slug}).status_code == 401
            assert tc.post("/_dev/refresh-db", json={"source": "morning"}).status_code == 401
            assert tc.get("/_dev", follow_redirects=False).status_code == 302

            # Authenticate with valid zwpy_session cookie
            token = create_session_token({"user_id": "spenser", "display_name": "Spenser"})
            tc.cookies.set("zwpy_session", token)

            # Default routes to main
            r_main = tc.get("/api/v1/health")
            assert r_main.status_code == 200
            assert r_main.json()["backend"] == "main-stub"
            assert r_main.headers["x-zwpy-dev-backend"] == "main"

            # List backends shows main + fancy-ui
            listed = tc.get("/_dev/backends").json()
            assert listed["active"] == "main"
            slugs = [b["slug"] for b in listed["backends"]]
            assert slugs == ["main", "fancy-ui"]

            # Switch to fancy-ui via POST /_dev/select
            sel = tc.post("/_dev/select", json={"slug": slug})
            assert sel.status_code == 200
            assert sel.json()["active"] == slug
            assert BACKEND_COOKIE_NAME in sel.headers.get("set-cookie", "")

            r_feat = tc.get("/api/v1/health")
            assert r_feat.status_code == 200
            assert r_feat.json()["backend"] == "feat-stub"
            assert r_feat.headers["x-zwpy-dev-backend"] == slug

            # Refresh DB from morning backup through the router endpoint
            ref_res = tc.post("/_dev/refresh-db", json={"slug": slug, "source": "morning"})
            assert ref_res.status_code == 200
            assert ref_res.json()["db_source"] == "morning"
            feat_cfg = load_backend(slug)
            assert feat_cfg is not None
            assert _read_marker(Path(feat_cfg.data_dir) / "user.db") == "today-morning-backup"

            # Refresh DB from live prod through the router endpoint
            ref_live = tc.post("/_dev/refresh-db", json={"slug": slug, "source": "live"})
            assert ref_live.status_code == 200
            assert _read_marker(Path(feat_cfg.data_dir) / "user.db") == "live-prod-state"

            # Stale cookie falls back gracefully to main
            tc.cookies.clear()
            tc.cookies.set("zwpy_session", token)
            tc.cookies.set(BACKEND_COOKIE_NAME, "deleted-branch")
            r_fallback = tc.get("/api/v1/health")
            assert r_fallback.status_code == 200
            assert r_fallback.json()["backend"] == "main-stub"
            assert r_fallback.headers["x-zwpy-dev-backend"] == "main"

            # Crash recovery HTML page for authenticated browser vs minimal for unauthenticated
            sup._failing_slugs.add(slug)
            tc.cookies.clear()
            tc.cookies.set("zwpy_session", token)
            tc.cookies.set(BACKEND_COOKIE_NAME, slug)
            r_err_html = tc.get("/", headers={"Accept": "text/html"})
            assert r_err_html.status_code == 502
            assert "Fancy UI" in r_err_html.text
            assert "/_dev/select" in r_err_html.text

            tc.cookies.clear()
            tc.cookies.set(BACKEND_COOKIE_NAME, slug)
            r_err_anon = tc.get("/", headers={"Accept": "text/html"})
            assert r_err_anon.status_code == 502
            assert "Fancy UI" not in r_err_anon.text
    finally:
        srv_main.shutdown()
        srv_feat.shutdown()


def test_supervisor_reaps_idle_preview_only(devctl_env):
    async def _run():
        sup = BackendSupervisor(idle_timeout_seconds=10)
        main_proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)", start_new_session=True
        )
        feat_proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)", start_new_session=True
        )
        log_main = open(os.devnull, "wb")
        log_feat = open(os.devnull, "wb")
        try:
            old_ts = time.monotonic() - 120
            sup._procs[MAIN_SLUG] = ManagedProcess(
                slug=MAIN_SLUG, port=8100, proc=main_proc, log_handle=log_main, last_activity=old_ts
            )
            sup._procs["idle-branch"] = ManagedProcess(
                slug="idle-branch",
                port=8101,
                proc=feat_proc,
                log_handle=log_feat,
                last_activity=old_ts,
            )
            reaped = await sup.reap_idle()
            assert reaped == ["idle-branch"]
            assert sup.is_running(MAIN_SLUG) is True
            assert sup.is_running("idle-branch") is False
        finally:
            await sup.shutdown_all()

    asyncio.run(_run())


def test_mcp_server_tools_and_resumable_cleanup(devctl_env):
    tmp_path = devctl_env["tmp_path"]
    wt = tmp_path / "wt_mcp"
    (wt / "zwpy").mkdir(parents=True)
    (wt / "uv.lock").write_text("lock-v1\n", encoding="utf-8")

    # Initialize & tools/list
    init_resp = handle_rpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "zwpy-dev"

    list_resp = handle_rpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert list_resp is not None
    tool_names = {t["name"] for t in list_resp["result"]["tools"]}
    assert tool_names == {
        "dev_up",
        "dev_clone_db",
        "dev_rebase_main",
        "dev_cleanup",
        "dev_list",
        "dev_logs",
    }
    # Explicitly verify no prod deploy or push tool exists
    assert not any("prod" in name or "push" in name for name in tool_names)

    # Deploy preview via MCP
    up_resp = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "dev_up", "arguments": {"worktree": str(wt), "name": "Stroke Polish"}},
        }
    )
    assert up_resp is not None
    assert up_resp["result"]["isError"] is False
    up_payload = json.loads(up_resp["result"]["content"][0]["text"])
    assert up_payload["backend"]["slug"] == "stroke-polish"

    # List via MCP
    ls_resp = handle_rpc_message(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "dev_list"}}
    )
    ls_payload = json.loads(ls_resp["result"]["content"][0]["text"])
    assert any(b["slug"] == "stroke-polish" for b in ls_payload["backends"])

    # Clean up via MCP
    clean_resp = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "dev_cleanup", "arguments": {"worktree": str(wt)}},
        }
    )
    clean_payload = json.loads(clean_resp["result"]["content"][0]["text"])
    assert clean_payload["ok"] is True
    assert clean_payload["resumable"] is True
    assert load_backend("stroke-polish") is None

    # Resuming the same worktree works seamlessly
    resume = dev_up(wt, name="Stroke Polish", start=False)
    assert resume["ok"] is True
    assert resume["backend"]["slug"] == "stroke-polish"


def test_dynamic_manifest_and_authenticated_dev_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    clear_all_rate_limits()
    monkeypatch.setenv("ZWPY_AUTH_PASSWORD_HASH", hash_password("pw"))
    monkeypatch.setenv("ZWPY_AUTH_SECRET", generate_auth_secret())

    # Prod manifest & apple-touch-icon keep slate-blue #1e293b
    monkeypatch.setenv("ZWPY_ENV", "prod")
    with TestClient(create_app()) as tc_prod:
        m_prod = tc_prod.get("/static/manifest.json").json()
        assert m_prod["theme_color"] == "#1e293b"
        assert m_prod["icons"] == [
            {"src": "/static/apple-touch-icon.png?v=2", "sizes": "180x180", "type": "image/png"}
        ]
        prod_icon = tc_prod.get("/static/apple-touch-icon.png")
        assert prod_icon.status_code == 200
        assert prod_icon.headers["content-type"] == "image/png"
        assert tc_prod.get("/apple-touch-icon.png").content == prod_icon.content
        assert tc_prod.get("/apple-touch-icon-precomposed.png").content == prod_icon.content
        prod_html = tc_prod.get("/").text
        assert 'content="zwpy"' in prod_html
        assert 'href="/static/apple-touch-icon.png?v=2"' in prod_html

    # Dev manifest & apple-touch-icon use red #b83b2a and auth/me hides dev_backend until authenticated
    monkeypatch.setenv("ZWPY_ENV", "dev")
    monkeypatch.setenv("ZWPY_DEV_BACKEND", "audio-fix")
    monkeypatch.setenv("ZWPY_DEV_LABEL", "Audio Fix")
    with TestClient(create_app()) as tc_dev:
        m_dev = tc_dev.get("/static/manifest.json").json()
        assert m_dev["theme_color"] == "#b83b2a"
        assert m_dev["icons"] == [
            {"src": "/static/apple-touch-icon.png?v=2", "sizes": "180x180", "type": "image/png"}
        ]
        dev_icon = tc_dev.get("/static/apple-touch-icon.png")
        assert dev_icon.status_code == 200
        assert dev_icon.content != prod_icon.content
        dev_html = tc_dev.get("/").text
        assert 'content="zwpy dev"' in dev_html
        assert 'content="#b83b2a"' in dev_html

        anon_me = tc_dev.get("/api/v1/auth/me").json()
        assert "dev_backend" not in anon_me

        login = tc_dev.post("/api/v1/auth/login", json={"password": "pw"})
        assert login.status_code == 200
        assert login.json()["dev_backend"] == "audio-fix"
        assert login.json()["dev_label"] == "Audio Fix"

        authed_me = tc_dev.get("/api/v1/auth/me").json()
        assert authed_me["dev_backend"] == "audio-fix"
        assert authed_me["dev_label"] == "Audio Fix"
    clear_all_rate_limits()
