"""SQLite connection management, forward-only migrations, backups, and integrity checks."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from zwpy.config import get_ref_db_path, get_user_db_path

DEFAULT_USER_SETTINGS: dict[str, Any] = {
    "timezone": "America/Los_Angeles",
    "day_rollover_hour": 4,
    "desired_retention": 0.9,
    "daily_new_limit": 20,
    "daily_review_limit": 100,
    "writing_daily_new_limit": 5,
    "writing_daily_review_limit": 100,
    "grammar_daily_new_limit": 1,
    "grammar_daily_review_limit": 50,
    "grammar_desired_retention": 0.96,
    "grammar_maximum_interval": 21,
    "script_preference": "simplified",
    "active_track_id": "ref:hsk30_vocab_revised",
    "active_stage": "1",
    "tts_voice": "zh-CN-XiaoxiaoNeural",
    "tts_speed": 1.0,
    "show_familiar_button": True,
}

MIGRATIONS: list[tuple[int, str, str]] = [
    (
        1,
        "initial_schema",
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_settings (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_notes (
            concept_key TEXT PRIMARY KEY,
            note_md TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_tracks (
            track_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_track_items (
            track_id TEXT NOT NULL,
            stage TEXT NOT NULL DEFAULT '1',
            order_index INTEGER NOT NULL,
            concept_key TEXT NOT NULL,
            target_skill TEXT NOT NULL DEFAULT 'reading',
            PRIMARY KEY (track_id, concept_key, target_skill),
            FOREIGN KEY (track_id) REFERENCES user_tracks(track_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_user_track_items_order
            ON user_track_items(track_id, stage, order_index);

        CREATE TABLE IF NOT EXISTS media_sources (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            audio_url TEXT,
            meta_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS texts (
            id TEXT PRIMARY KEY,
            media_id TEXT NOT NULL,
            seq_index INTEGER NOT NULL,
            raw_text TEXT NOT NULL,
            en_translation TEXT NOT NULL DEFAULT '',
            start_ms INTEGER,
            end_ms INTEGER,
            tokenizer_version TEXT NOT NULL DEFAULT 'v1',
            created_at TEXT NOT NULL,
            FOREIGN KEY (media_id) REFERENCES media_sources(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS text_tokens (
            text_id TEXT NOT NULL,
            token_idx INTEGER NOT NULL,
            start_idx INTEGER NOT NULL,
            end_idx INTEGER NOT NULL,
            surface TEXT NOT NULL,
            token_type TEXT NOT NULL,
            pinyin TEXT NOT NULL DEFAULT '',
            concept_key TEXT,
            PRIMARY KEY (text_id, token_idx),
            FOREIGN KEY (text_id) REFERENCES texts(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS media_concepts (
            media_id TEXT NOT NULL,
            concept_key TEXT NOT NULL,
            occurrence_count INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (media_id, concept_key),
            FOREIGN KEY (media_id) REFERENCES media_sources(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS exposure_events (
            event_id TEXT PRIMARY KEY,
            concept_key TEXT NOT NULL,
            skill TEXT NOT NULL,
            event_type TEXT NOT NULL,
            prompt_type TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL DEFAULT '',
            source_text_id TEXT,
            duration_ms INTEGER,
            retracted_event_id TEXT,
            meta_json TEXT NOT NULL DEFAULT '{}',
            occurred_at TEXT NOT NULL,
            received_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_events_concept_skill
            ON exposure_events(concept_key, skill, occurred_at, event_id);
        CREATE INDEX IF NOT EXISTS idx_events_retracted
            ON exposure_events(retracted_event_id)
            WHERE retracted_event_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_events_occurred
            ON exposure_events(occurred_at);

        CREATE TABLE IF NOT EXISTS concept_skill_state (
            concept_key TEXT NOT NULL,
            skill TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'unseen',
            mastery_score REAL NOT NULL DEFAULT 0.0,
            srs_active INTEGER NOT NULL DEFAULT 0,
            prior_familiarity INTEGER NOT NULL DEFAULT 0,
            exposure_count INTEGER NOT NULL DEFAULT 0,
            friction_count INTEGER NOT NULL DEFAULT 0,
            last_exposed_at TEXT,
            last_updated_at TEXT NOT NULL,
            PRIMARY KEY (concept_key, skill)
        );
        CREATE INDEX IF NOT EXISTS idx_css_status ON concept_skill_state(skill, status, srs_active);

        CREATE TABLE IF NOT EXISTS srs_cards (
            concept_key TEXT NOT NULL,
            skill TEXT NOT NULL,
            fsrs_state TEXT NOT NULL,
            step INTEGER,
            stability REAL,
            difficulty REAL,
            fsrs_due_at TEXT,
            effective_due_at TEXT,
            last_review_at TEXT,
            reps INTEGER NOT NULL DEFAULT 0,
            lapses INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (concept_key, skill)
        );
        CREATE INDEX IF NOT EXISTS idx_srs_due ON srs_cards(skill, effective_due_at);
        """,
    ),
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def open_ref_db(ref_path: Path | None = None) -> sqlite3.Connection:
    """Open ref.db strictly read-only."""
    path = (ref_path or get_ref_db_path()).resolve()
    if not path.exists():
        raise FileNotFoundError(
            f"Reference DB not found at {path}. Run: .venv/bin/python -m zwpy.etl.build_ref"
        )
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _apply_migrations(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    applied = {
        row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }
    now = utc_now_iso()
    for version, name, sql in MIGRATIONS:
        if version in applied:
            continue
        with conn:
            conn.executescript(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, now),
            )
    # Seed default settings without overwriting existing user preferences
    with conn:
        for k, v in DEFAULT_USER_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO user_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                (k, json.dumps(v), now),
            )


def open_user_db(
    user_path: Path | None = None,
    *,
    attach_ref: bool = True,
    ref_path: Path | None = None,
) -> sqlite3.Connection:
    """Open user.db with WAL mode, busy_timeout, foreign_keys, migrations, and optional ref ATTACH."""
    path = (user_path or get_user_db_path()).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(f"file:{path}?mode=rwc", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    _apply_migrations(conn)

    if attach_ref:
        rpath = (ref_path or get_ref_db_path()).resolve()
        if not rpath.exists():
            conn.close()
            raise FileNotFoundError(
                f"Reference DB not found at {rpath}. Run: .venv/bin/python -m zwpy.etl.build_ref"
            )
        conn.execute(f"ATTACH DATABASE 'file:{rpath}?mode=ro' AS ref;")

    return conn


def get_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return merged user_settings dict."""
    settings = dict(DEFAULT_USER_SETTINGS)
    for row in conn.execute("SELECT key, value_json FROM user_settings").fetchall():
        settings[row["key"]] = json.loads(row["value_json"])
    return settings


def update_settings(conn: sqlite3.Connection, updates: dict[str, Any]) -> dict[str, Any]:
    """Persist partial user_settings updates and return full settings."""
    now = utc_now_iso()
    with conn:
        for k, v in updates.items():
            conn.execute(
                """
                INSERT INTO user_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (k, json.dumps(v), now),
            )
    return get_settings(conn)


def backup_user_db(src_path: Path | None = None, dest_path: Path | None = None) -> Path:
    """Create a WAL-safe online snapshot of user.db using SQLite's backup API."""
    src = (src_path or get_user_db_path()).resolve()
    if dest_path is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest_path = src.parent / f"user_backup_{stamp}.db"
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src))
    dst_conn = sqlite3.connect(str(dest_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dest_path


def check_orphan_concepts(conn: sqlite3.Connection) -> list[str]:
    """Verify every concept_key referenced in user.db exists in ref.concepts or ref.concept_aliases."""
    tables = [
        "exposure_events",
        "concept_skill_state",
        "srs_cards",
        "user_notes",
        "user_track_items",
    ]
    orphans: set[str] = set()
    for tbl in tables:
        rows = conn.execute(
            f"""
            SELECT DISTINCT u.concept_key
            FROM {tbl} u
            LEFT JOIN ref.concepts c ON c.concept_key = u.concept_key
            LEFT JOIN ref.concept_aliases a ON a.alias_key = u.concept_key
            WHERE c.concept_key IS NULL AND a.alias_key IS NULL
            """
        ).fetchall()
        for r in rows:
            orphans.add(r[0])
    return sorted(orphans)
