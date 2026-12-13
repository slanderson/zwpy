"""Client for requesting zero-sudo read-only prod DB snapshots over a Unix socket."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

from zwpy.devctl.paths import get_snapshot_socket_path
from zwpy.devctl.registry import utc_now_iso

VALID_SNAPSHOT_SOURCES = ("live", "morning")
LEGACY_SNAPSHOT_HELPER = Path("/usr/local/bin/zwpy-snapshot-prod")


class SnapshotError(RuntimeError):
    """Raised when a production DB snapshot cannot be obtained."""


def request_prod_snapshot(
    source: str = "live",
    *,
    socket_path: Path | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Request a WAL-safe live or morning-backup prod snapshot from zwpy-snapshotd."""
    src = source.strip().lower()
    if src not in VALID_SNAPSHOT_SOURCES:
        raise SnapshotError(
            f"Invalid snapshot source {source!r}; expected one of {VALID_SNAPSHOT_SOURCES}"
        )

    sock_path = socket_path or get_snapshot_socket_path()
    if not sock_path.exists():
        # Seamless transition before zwpy-snapshot.socket is enabled on the host
        if (
            socket_path is None
            and src == "live"
            and LEGACY_SNAPSHOT_HELPER.is_file()
            and os.access(LEGACY_SNAPSHOT_HELPER, os.X_OK)
        ):
            proc = subprocess.run(
                ["sudo", "-n", str(LEGACY_SNAPSHOT_HELPER)],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode == 0:
                legacy_path = Path(proc.stdout.strip().splitlines()[-1])
                if legacy_path.is_file():
                    return {
                        "path": legacy_path,
                        "source": "live",
                        "snapshot_time": utc_now_iso(),
                        "backup_file": None,
                    }
        raise SnapshotError(
            f"Snapshot socket not found at {sock_path}. "
            "Install/enable zwpy-snapshot.socket (see scripts/install-dev-workflow.sh --system)."
        )

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(sock_path))
            payload = (json.dumps({"source": src}) + "\n").encode("utf-8")
            sock.sendall(payload)
            sock.shutdown(socket.SHUT_WR)

            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
    except OSError as exc:
        raise SnapshotError(f"Failed to contact snapshot service at {sock_path}: {exc}") from exc

    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        raise SnapshotError("Snapshot service returned an empty response")
    try:
        resp = json.loads(raw.splitlines()[0])
    except json.JSONDecodeError as exc:
        raise SnapshotError(f"Snapshot service returned invalid JSON: {raw[:200]}") from exc

    if not resp.get("ok"):
        raise SnapshotError(str(resp.get("error") or "Unknown snapshot error"))

    snap_path = Path(str(resp["path"]))
    if not snap_path.is_file():
        raise SnapshotError(f"Snapshot file does not exist or is unreadable: {snap_path}")

    return {
        "path": snap_path,
        "source": str(resp.get("source") or src),
        "snapshot_time": resp.get("snapshot_time"),
        "backup_file": resp.get("backup_file"),
    }


def install_snapshot_to_db(
    dest_db: Path,
    *,
    source: str = "live",
    socket_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch a prod DB snapshot and atomically install it into dest_db."""
    snap = request_prod_snapshot(source=source, socket_path=socket_path)
    src_path: Path = snap["path"]

    dest_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest_db.with_name(f".{dest_db.name}.{os.getpid()}.tmp")
    try:
        shutil.copyfile(src_path, tmp_dest)
        os.chmod(tmp_dest, 0o640)
        # Clear any stale WAL/SHM sidecars before swapping in the fresh DB file
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{dest_db}{suffix}")
            if sidecar.exists():
                sidecar.unlink()
        os.replace(tmp_dest, dest_db)
    finally:
        if tmp_dest.exists():
            tmp_dest.unlink(missing_ok=True)

    return {
        "dest": str(dest_db),
        "source": snap["source"],
        "cloned_at": utc_now_iso(),
        "snapshot_time": snap.get("snapshot_time"),
        "backup_file": snap.get("backup_file"),
    }
