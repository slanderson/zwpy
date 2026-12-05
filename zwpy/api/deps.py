"""FastAPI dependencies (DB connection & auth seam)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Any

from zwpy.db import open_user_db


def get_current_user() -> dict[str, Any]:
    """Single-user local dev seam.

    Replace with HttpOnly session cookie / bearer token / Tailscale identity header
    when deploying to a VPS without touching any route handler signatures.
    """
    return {"user_id": "local", "display_name": "Local User"}


def get_db() -> Iterator[sqlite3.Connection]:
    """Open a per-request SQLite connection (user.db WAL + ref.db mode=ro attached)."""
    conn = open_user_db(attach_ref=True)
    try:
        yield conn
    finally:
        conn.close()
