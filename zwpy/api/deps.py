"""FastAPI dependencies (DB connection & auth seam)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Any

from fastapi import HTTPException, Request

from zwpy.auth import get_optional_user
from zwpy.db import open_user_db


def get_current_user(request: Request) -> dict[str, Any]:
    """Authenticate via signed HttpOnly session cookie when auth is configured.

    When `ZWPY_AUTH_PASSWORD_HASH` is unset (local dev / pytest), returns a local
    placeholder user so tests and local scripts work with zero configuration.
    """
    user = get_optional_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def get_db() -> Iterator[sqlite3.Connection]:
    """Open a per-request SQLite connection (user.db WAL + ref.db mode=ro attached)."""
    conn = open_user_db(attach_ref=True)
    try:
        yield conn
    finally:
        conn.close()
