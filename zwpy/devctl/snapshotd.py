"""Socket-activated zero-sudo prod DB snapshot helper (runs as user `zwpy`).

Protocol:
  - Client writes one JSON line: {"source": "live" | "morning"}\n
  - Server responds with one JSON line:
    {"ok": true, "path": "/var/cache/zwpy-snapshots/snap-....db", "source": "...", "snapshot_time": "..."}

Can run either:
  1. Systemd socket-activated (`Accept=yes`, `StandardInput=socket`, `StandardOutput=socket`)
     via `python -m zwpy.devctl.snapshotd --stdio`
  2. Standalone Unix socket listener (useful for testing/dev)
     via `python -m zwpy.devctl.snapshotd --listen /path/to/sock`
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from zwpy.db import backup_user_db
from zwpy.devctl.paths import (
    get_backup_dir,
    get_prod_data_dir,
    get_snapshot_out_dir,
)
from zwpy.devctl.registry import utc_now_iso

SNAPSHOT_TTL_SECONDS = 5 * 60
_BACKUP_STAMP_RE = re.compile(r"user-(\d{8}T\d{6}Z)\.db\.gz$")


def _cleanup_old_snapshots(out_dir: Path, ttl_seconds: int = SNAPSHOT_TTL_SECONDS) -> None:
    if not out_dir.exists():
        return
    cutoff = time.time() - ttl_seconds
    for p in out_dir.glob("snap-*.db*"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
        except OSError:
            continue


def _parse_backup_timestamp(filename: str) -> str | None:
    m = _BACKUP_STAMP_RE.search(filename)
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def _find_latest_morning_backup(backup_dir: Path) -> Path:
    if not backup_dir.is_dir():
        raise FileNotFoundError(f"Backup directory not found: {backup_dir}")
    candidates = sorted(backup_dir.glob("user-*.db.gz"), key=lambda p: p.name, reverse=True)
    if not candidates:
        raise FileNotFoundError(f"No daily backup .db.gz files found in {backup_dir}")
    return candidates[0]


def _verify_sqlite_integrity(db_path: Path) -> None:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row or row[0] != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {row}")
    finally:
        conn.close()


def create_snapshot(
    source: str,
    *,
    prod_data_dir: Path | None = None,
    backup_dir: Path | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    """Create a read-only prod snapshot ('live' or 'morning') in out_dir."""
    src = (source or "live").strip().lower()
    if src not in {"live", "morning"}:
        return {"ok": False, "error": f"Unsupported snapshot source: {source!r}"}

    target_out_dir = out_dir or get_snapshot_out_dir()
    target_out_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_snapshots(target_out_dir)

    snap_id = uuid.uuid4().hex[:12]
    final_path = target_out_dir / f"snap-{src}-{snap_id}.db"
    tmp_path = target_out_dir / f".snap-{src}-{snap_id}.tmp"

    try:
        if src == "live":
            prod_db = (prod_data_dir or get_prod_data_dir()) / "user.db"
            if not prod_db.is_file():
                return {"ok": False, "error": f"Production user.db not found at {prod_db}"}
            backup_user_db(prod_db, tmp_path)
            os.chmod(tmp_path, 0o640)
            os.replace(tmp_path, final_path)
            return {
                "ok": True,
                "path": str(final_path),
                "source": "live",
                "snapshot_time": utc_now_iso(),
            }

        # Morning backup: decompress latest daily .db.gz snapshot from /var/backups/zwpy/
        gz_path = _find_latest_morning_backup(backup_dir or get_backup_dir())
        with gzip.open(gz_path, "rb") as gz_in, open(tmp_path, "wb") as db_out:
            shutil.copyfileobj(gz_in, db_out)
        _verify_sqlite_integrity(tmp_path)
        os.chmod(tmp_path, 0o640)
        os.replace(tmp_path, final_path)
        return {
            "ok": True,
            "path": str(final_path),
            "source": "morning",
            "snapshot_time": _parse_backup_timestamp(gz_path.name) or utc_now_iso(),
            "backup_file": gz_path.name,
        }
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        final_path.unlink(missing_ok=True)
        return {"ok": False, "error": str(exc)}


def handle_request_line(
    raw_line: str,
    *,
    prod_data_dir: Path | None = None,
    backup_dir: Path | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    line = raw_line.strip()
    if not line:
        source = "live"
    else:
        try:
            req = json.loads(line)
            source = str(req.get("source") or "live")
        except Exception as exc:
            return {"ok": False, "error": f"Invalid JSON request: {exc}"}
    return create_snapshot(
        source,
        prod_data_dir=prod_data_dir,
        backup_dir=backup_dir,
        out_dir=out_dir,
    )


def serve_stdio() -> int:
    raw = sys.stdin.readline()
    resp = handle_request_line(raw)
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
    return 0 if resp.get("ok") else 1


def serve_unix_socket(
    sock_path: Path,
    *,
    prod_data_dir: Path | None = None,
    backup_dir: Path | None = None,
    out_dir: Path | None = None,
    mode: int = 0o660,
) -> None:
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    if sock_path.exists():
        sock_path.unlink()

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
        srv.bind(str(sock_path))
        os.chmod(sock_path, mode)
        srv.listen(8)
        while True:
            conn, _ = srv.accept()
            with conn:
                data = b""
                while b"\n" not in data and len(data) < 4096:
                    chunk = conn.recv(1024)
                    if not chunk:
                        break
                    data += chunk
                resp = handle_request_line(
                    data.decode("utf-8", errors="replace"),
                    prod_data_dir=prod_data_dir,
                    backup_dir=backup_dir,
                    out_dir=out_dir,
                )
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="zwpy read-only prod DB snapshot helper")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--stdio",
        action="store_true",
        help="Handle one JSON request over stdin/stdout (systemd Accept=yes mode)",
    )
    group.add_argument(
        "--listen",
        type=Path,
        help="Listen on a Unix domain socket path",
    )
    args = parser.parse_args(argv)
    if args.listen:
        serve_unix_socket(args.listen)
        return 0
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
