"""UI-agnostic JSON /api/v1/ endpoints for zwpy.

Note: All SQLite-touching endpoints use plain `def` (not `async def`) so FastAPI
runs them in its worker threadpool without blocking the event loop.
"""

from __future__ import annotations

import json
import re
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from zwpy.api.deps import get_current_user, get_db
from zwpy.auth import (
    clear_login_failures,
    create_session_token,
    get_app_env,
    get_client_ip,
    get_cookie_name,
    get_dev_backend,
    get_dev_label,
    get_optional_user,
    get_session_ttl_seconds,
    is_auth_enabled,
    is_login_rate_limited,
    record_login_failure,
    should_set_secure_cookie,
    verify_credentials,
)
from zwpy.audio import (
    DEFAULT_VOICE,
    AudioGenerationError,
    build_audio_url,
    compute_asset_key,
    ensure_audio_file_async,
)
from zwpy.canon import is_hanzi, pinyin_num_to_marked
from zwpy.config import get_audio_cache_dir, get_user_db_path
from zwpy.db import backup_user_db, get_settings, update_settings, utc_now_iso
from zwpy.engine.characters import (
    get_character_anatomy_detail,
    get_component_profile,
    hydrate_character_anatomy,
    list_components_atlas,
)
from zwpy.engine.replay import (
    VALID_EVENT_TYPES,
    VALID_SKILLS,
    get_scheduler_params,
    ingest_events_batch,
    parse_iso_utc,
    preview_card_intervals,
    replay_all,
)
from zwpy.engine.segment import lookup_at_index
from zwpy.engine.session import build_study_session

router = APIRouter(prefix="/api/v1", tags=["v1"])


# ---------------------------------------------------------------------------
# Pydantic request models
# ---------------------------------------------------------------------------


class EventIn(BaseModel):
    event_id: str | None = None
    concept_key: str
    skill: str
    event_type: str
    prompt_type: str = ""
    outcome: str = ""
    source_text_id: str | None = None
    duration_ms: int | None = None
    retracted_event_id: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
    occurred_at: str | None = None


class EventsBatchIn(BaseModel):
    events: list[EventIn]


class TapLookupIn(BaseModel):
    text: str
    index: int = Field(ge=0)


class NoteUpdateIn(BaseModel):
    note_md: str


class BulkTrackActionIn(BaseModel):
    action: str  # 'retire' | 'refresh' | 'queue' | 'known' | 'unseen'
    skill: str = "reading"
    stage: str | None = None
    concept_keys: list[str] | None = None
    only_unseen: bool = True


class CustomTrackCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""


class CustomTrackAddItemIn(BaseModel):
    concept_key: str
    target_skill: str = "reading"
    stage: str = "1"


class SettingsPatchIn(BaseModel):
    updates: dict[str, Any]


class LoginIn(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    username: str | None = Field(default=None, max_length=64)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _attach_sense_example_audio(
    senses: list[dict[str, Any]] | None, voice: str, speed: float
) -> None:
    if not senses:
        return
    for s in senses:
        ex = s.get("example")
        if isinstance(ex, dict) and ex.get("zh"):
            ex["audio_url"] = build_audio_url(ex["zh"], voice=voice, speed=speed)


def _attach_audio_url(item: dict[str, Any], voice: str, speed: float) -> dict[str, Any]:
    text = item.get("audio_text") or item.get("simplified") or item.get("char")
    if text:
        item["audio_url"] = build_audio_url(text, voice=voice, speed=speed)
    _attach_sense_example_audio(item.get("senses"), voice, speed)
    for rd in item.get("readings") or []:
        if isinstance(rd, dict):
            r_text = rd.get("audio_text") or rd.get("simplified")
            if r_text:
                rd["audio_url"] = build_audio_url(r_text, voice=voice, speed=speed)
            _attach_sense_example_audio(rd.get("senses"), voice, speed)
    return item


def _row_to_reading_dict(r: sqlite3.Row, voice: str, speed: float) -> dict[str, Any]:
    senses = json.loads(r["senses_json"]) if r["senses_json"] else []
    item: dict[str, Any] = {
        "concept_key": r["concept_key"],
        "simplified": r["simplified"],
        "traditional": r["traditional"],
        "pinyin_num": r["pinyin_num"],
        "pinyin_marked": r["pinyin_marked"],
        "definitions": json.loads(r["definitions_json"]),
        "senses": senses,
        "sense_source": r["sense_source"],
        "pos": r["pos"],
        "classifiers": json.loads(r["classifiers_json"]),
        "is_separable": bool(r["is_separable"]),
        "is_chengyu": bool(r["is_chengyu"]),
        "freq_rank": r["freq_rank"],
        "reading_rank": r["reading_rank"],
        "reading_tier": r["reading_tier"],
        "badges": json.loads(r["badges_json"]),
        "reading_state": {
            "status": r["status"] or "unseen",
            "mastery_score": r["mastery_score"] or 0.0,
            "srs_active": bool(r["srs_active"]),
            "prior_familiarity": bool(r["prior_familiarity"]),
            "stability": r["stability"],
        },
    }
    if "note_md" in r.keys():
        item["note_md"] = r["note_md"] or ""
    _attach_audio_url(item, voice, speed)
    return item


def _fetch_constituent_chars(
    conn: sqlite3.Connection,
    simplified: str,
    primary_concept_key: str | None = None,
) -> list[dict[str, Any]]:
    """Return ordered constituent character entries for a simplified word."""
    cols = {r["name"] for r in conn.execute("PRAGMA ref.table_info(characters)").fetchall()}
    anat_col = "ch.anatomy_json" if "anatomy_json" in cols else "'{}' AS anatomy_json"

    if primary_concept_key:
        rows = conn.execute(
            f"""
            SELECT wc.position, wc.contextual_pinyin, ch.concept_key, ch.char,
                   ch.readings_json, ch.trad_variants_json,
                   ch.radical, ch.decomposition, ch.stroke_count, ch.etymology_json,
                   {anat_col},
                   c.primary_pinyin, c.badges_json,
                   w_css.status AS writing_status
            FROM ref.word_characters wc
            JOIN ref.characters ch ON ch.concept_key = wc.char_key
            JOIN ref.concepts c ON c.concept_key = ch.concept_key
            LEFT JOIN concept_skill_state w_css
                ON w_css.concept_key = ch.concept_key AND w_css.skill = 'writing'
            WHERE wc.lexeme_key = ?
            ORDER BY wc.position ASC
            """,
            (primary_concept_key,),
        ).fetchall()
        if rows:
            return [
                {
                    "concept_key": r["concept_key"],
                    "char": r["char"],
                    "pinyin": pinyin_num_to_marked(r["contextual_pinyin"]) or r["primary_pinyin"],
                    "readings": [
                        pinyin_num_to_marked(p) for p in json.loads(r["readings_json"])
                    ],
                    "radical": r["radical"],
                    "decomposition": r["decomposition"],
                    "stroke_count": r["stroke_count"],
                    "etymology": json.loads(r["etymology_json"]),
                    "anatomy": hydrate_character_anatomy(conn, r["anatomy_json"]),
                    "badges": json.loads(r["badges_json"]),
                    "writing_status": r["writing_status"] or "unseen",
                }
                for r in rows
            ]

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ch in simplified:
        if not is_hanzi(ch) or ch in seen:
            continue
        seen.add(ch)
        r = conn.execute(
            f"""
            SELECT ch.concept_key, ch.char, ch.readings_json, ch.trad_variants_json,
                   ch.radical, ch.decomposition, ch.stroke_count, ch.etymology_json,
                   {anat_col},
                   c.primary_pinyin, c.badges_json,
                   w_css.status AS writing_status
            FROM ref.characters ch
            JOIN ref.concepts c ON c.concept_key = ch.concept_key
            LEFT JOIN concept_skill_state w_css
                ON w_css.concept_key = ch.concept_key AND w_css.skill = 'writing'
            WHERE ch.char = ?
            """,
            (ch,),
        ).fetchone()
        if r:
            out.append(
                {
                    "concept_key": r["concept_key"],
                    "char": r["char"],
                    "pinyin": r["primary_pinyin"],
                    "readings": [
                        pinyin_num_to_marked(p) for p in json.loads(r["readings_json"])
                    ],
                    "radical": r["radical"],
                    "decomposition": r["decomposition"],
                    "stroke_count": r["stroke_count"],
                    "etymology": json.loads(r["etymology_json"]),
                    "anatomy": hydrate_character_anatomy(conn, r["anatomy_json"]),
                    "badges": json.loads(r["badges_json"]),
                    "writing_status": r["writing_status"] or "unseen",
                }
            )
    return out


def _sanitize_fts_query(q: str) -> str:
    """Build a safe FTS5 prefix query from arbitrary user input."""
    cleaned = re.sub(r'["\'()*^:+~\\-]', " ", q).strip()
    tokens = [t for t in cleaned.split() if t]
    if not tokens:
        return ""
    return " ".join(f'"{tok}"*' for tok in tokens)


# ---------------------------------------------------------------------------
# Auth & Health & Stats
# ---------------------------------------------------------------------------


@router.get("/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    """Return authentication status and environment label without raising 401."""
    user = get_optional_user(request)
    payload: dict[str, Any] = {
        "auth_enabled": is_auth_enabled(),
        "authenticated": user is not None,
        "user": user,
        "env": get_app_env(),
    }
    if user is not None:
        dev_backend = get_dev_backend()
        if dev_backend is not None:
            payload["dev_backend"] = dev_backend
            payload["dev_label"] = get_dev_label()
    return payload


@router.post("/auth/login")
def auth_login(
    body: LoginIn,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    """Verify credentials and set an HttpOnly signed session cookie."""
    if not is_auth_enabled():
        return {
            "auth_enabled": False,
            "authenticated": True,
            "user": {"user_id": "local", "display_name": "Local User"},
            "env": get_app_env(),
            "dev_backend": get_dev_backend(),
            "dev_label": get_dev_label(),
        }

    client_ip = get_client_ip(request)
    if is_login_rate_limited(client_ip):
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts. Please wait a few minutes and try again.",
        )

    user = verify_credentials(body.username, body.password)
    if user is None:
        record_login_failure(client_ip)
        raise HTTPException(status_code=401, detail="Invalid password")

    clear_login_failures(client_ip)
    ttl = get_session_ttl_seconds()
    token = create_session_token(user, ttl_seconds=ttl)
    response.set_cookie(
        key=get_cookie_name(),
        value=token,
        max_age=ttl,
        httponly=True,
        samesite="lax",
        secure=should_set_secure_cookie(request),
        path="/",
    )
    return {
        "auth_enabled": True,
        "authenticated": True,
        "user": user,
        "env": get_app_env(),
        "dev_backend": get_dev_backend(),
        "dev_label": get_dev_label(),
    }


@router.post("/auth/logout")
def auth_logout(request: Request, response: Response) -> dict[str, Any]:
    """Clear the session cookie."""
    response.delete_cookie(
        key=get_cookie_name(),
        path="/",
        httponly=True,
        samesite="lax",
        secure=should_set_secure_cookie(request),
    )
    return {"authenticated": False, "env": get_app_env()}


@router.get("/health")
def health(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    if is_auth_enabled() and get_optional_user(request) is None:
        return {"status": "ok", "env": get_app_env()}
    meta = {
        r["key"]: r["value"]
        for r in conn.execute("SELECT key, value FROM ref.ref_meta").fetchall()
    }
    concept_count = conn.execute("SELECT COUNT(*) FROM ref.concepts").fetchone()[0]
    event_count = conn.execute("SELECT COUNT(*) FROM exposure_events").fetchone()[0]
    return {
        "status": "ok",
        "env": get_app_env(),
        "ref_meta": meta,
        "ref_concepts": concept_count,
        "user_events": event_count,
    }


@router.get("/stats")
def get_stats(
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    by_skill: dict[str, dict[str, int]] = {}
    rows = conn.execute(
        """
        SELECT skill, status, prior_familiarity, COUNT(*) AS cnt
        FROM concept_skill_state
        GROUP BY skill, status, prior_familiarity
        """
    ).fetchall()
    for r in rows:
        sk = r["skill"]
        bucket = by_skill.setdefault(
            sk, {"queued": 0, "refresh": 0, "learning": 0, "known": 0, "retired": 0}
        )
        if r["prior_familiarity"] and r["status"] == "queued":
            bucket["refresh"] += r["cnt"]
        elif r["status"] in bucket:
            bucket[r["status"]] += r["cnt"]

    total_events = conn.execute("SELECT COUNT(*) FROM exposure_events").fetchone()[0]
    return {
        "by_skill": by_skill,
        "total_events": total_events,
    }


# ---------------------------------------------------------------------------
# Study Session & Events
# ---------------------------------------------------------------------------


@router.get("/session")
def get_session(
    skill: str = Query("reading"),
    track_id: str | None = Query(None),
    stage: str | None = Query(None),
    limit: int | None = Query(None, ge=1, le=500),
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    if skill not in VALID_SKILLS:
        raise HTTPException(status_code=400, detail=f"Invalid skill: {skill}")
    settings = get_settings(conn)
    voice = settings.get("tts_voice", DEFAULT_VOICE)
    speed = float(settings.get("tts_speed", 1.0))

    session = build_study_session(
        conn, skill=skill, track_id=track_id, stage=stage, limit=limit
    )
    for card in session["cards"]:
        _attach_audio_url(card, voice, speed)
    for card in session.get("learning_cards", []):
        _attach_audio_url(card, voice, speed)
    return session


@router.post("/events")
def post_events(
    body: EventsBatchIn,
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    payload = []
    for ev in body.events:
        if ev.skill not in VALID_SKILLS:
            raise HTTPException(status_code=400, detail=f"Invalid skill: {ev.skill}")
        if ev.event_type not in VALID_EVENT_TYPES:
            raise HTTPException(
                status_code=400, detail=f"Invalid event_type: {ev.event_type}"
            )
        payload.append(ev.model_dump())

    results = ingest_events_batch(conn, payload)
    settings = get_settings(conn)
    updated_out = []
    for r in results:
        card_out = None
        previews_out = None
        if r.card:
            card_out = {
                "fsrs_state": r.card.fsrs_state,
                "step": r.card.step,
                "stability": r.card.stability,
                "difficulty": r.card.difficulty,
                "fsrs_due_at": r.card.fsrs_due_at,
                "effective_due_at": r.card.effective_due_at,
                "last_review_at": r.card.last_review_at,
                "reps": r.card.reps,
                "lapses": r.card.lapses,
            }
            preview_now = (
                parse_iso_utc(r.card.effective_due_at)
                if r.card.effective_due_at
                and r.card.fsrs_state in ("learning", "relearning")
                else None
            )
            ret, max_ivl = get_scheduler_params(settings, r.state.skill)
            previews_out = preview_card_intervals(
                r.card,
                prior_familiarity=bool(r.state.prior_familiarity),
                desired_retention=ret,
                maximum_interval=max_ivl,
                now_utc=preview_now,
            )
        updated_out.append(
            {
                "concept_key": r.state.concept_key,
                "skill": r.state.skill,
                "state": {
                    "status": r.state.status,
                    "fsrs_state": r.card.fsrs_state if r.card else "new",
                    "mastery_score": r.state.mastery_score,
                    "srs_active": bool(r.state.srs_active),
                    "prior_familiarity": bool(r.state.prior_familiarity),
                    "exposure_count": r.state.exposure_count,
                    "friction_count": r.state.friction_count,
                    "last_exposed_at": r.state.last_exposed_at,
                },
                "card": card_out,
                "button_previews": previews_out,
            }
        )
    return {
        "ingested": len(payload),
        "updated": updated_out,
    }


@router.post("/replay-all")
def post_replay_all(
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    recomputed = replay_all(conn)
    return {"recomputed_pairs": recomputed}


# ---------------------------------------------------------------------------
# Dictionary Search, Tap Lookup & Concept Detail
# ---------------------------------------------------------------------------


@router.get("/dictionary/search")
def dictionary_search(
    q: str = Query("", max_length=120),
    limit: int = Query(25, ge=1, le=80),
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    query = q.strip()
    if not query:
        return {"query": "", "results": []}

    settings = get_settings(conn)
    voice = settings.get("tts_voice", DEFAULT_VOICE)
    speed = float(settings.get("tts_speed", 1.0))

    has_cjk = any(is_hanzi(ch) for ch in query)
    # Track matched simplified headwords in priority order + which reading matched
    ordered_simps: list[str] = []
    matched_key_by_simp: dict[str, str] = {}
    fetch_cap = limit * 4

    def _record_matches(rows: list[sqlite3.Row]) -> None:
        for r in rows:
            simp = r["simplified"]
            if simp not in matched_key_by_simp:
                matched_key_by_simp[simp] = r["concept_key"]
                ordered_simps.append(simp)

    base_select = """
        SELECT l.concept_key, l.simplified, l.traditional, l.pinyin_num, l.pinyin_marked,
               l.definitions_json, l.senses_json, l.sense_source, l.pos, l.classifiers_json,
               l.is_separable, l.freq_rank, l.reading_rank, l.reading_tier, l.is_chengyu,
               c.badges_json,
               css.status, css.mastery_score, css.srs_active, css.prior_familiarity,
               sc.stability
        FROM ref.lexemes l
        JOIN ref.concepts c ON c.concept_key = l.concept_key
        LEFT JOIN concept_skill_state css
            ON css.concept_key = l.concept_key AND css.skill = 'reading'
        LEFT JOIN srs_cards sc
            ON sc.concept_key = l.concept_key AND sc.skill = 'reading'
    """

    # 1. Exact Hanzi or exact toneless pinyin matches first
    if has_cjk:
        exact_rows = conn.execute(
            """
            SELECT l.concept_key, l.simplified
            FROM ref.lexemes l
            WHERE l.simplified = ? OR l.traditional = ?
            ORDER BY (l.reading_tier = 'rare') ASC, l.reading_rank ASC, COALESCE(l.freq_rank, 999999) ASC
            LIMIT ?
            """,
            (query, query, fetch_cap),
        ).fetchall()
        _record_matches(exact_rows)

        if len(ordered_simps) < limit:
            prefix_rows = conn.execute(
                """
                SELECT l.concept_key, l.simplified
                FROM ref.lexemes l
                WHERE l.simplified LIKE ? OR l.traditional LIKE ?
                ORDER BY LENGTH(l.simplified) ASC, (l.reading_tier = 'rare') ASC,
                         COALESCE(l.freq_rank, 999999) ASC, l.reading_rank ASC
                LIMIT ?
                """,
                (f"{query}%", f"{query}%", fetch_cap),
            ).fetchall()
            _record_matches(prefix_rows)
    else:
        q_plain = re.sub(r"\s+", "", query.lower()).replace("u:", "v").replace("ü", "v")
        exact_py = conn.execute(
            """
            SELECT l.concept_key, l.simplified
            FROM ref.lexemes l
            WHERE l.pinyin_plain = ?
            ORDER BY (l.reading_tier = 'rare') ASC, COALESCE(l.freq_rank, 999999) ASC, l.reading_rank ASC
            LIMIT ?
            """,
            (q_plain, fetch_cap),
        ).fetchall()
        _record_matches(exact_py)

    # 2. FTS5 search: prioritize core_glosses matches first, then full definitions/pinyin
    if len(ordered_simps) < limit:
        fts_q = _sanitize_fts_query(query.replace("u:", "v").replace("ü", "v"))
        if fts_q:
            if not has_cjk:
                core_rows = conn.execute(
                    """
                    SELECT l.concept_key, l.simplified
                    FROM ref.lexemes_fts f
                    JOIN ref.lexemes l ON l.concept_key = f.concept_key
                    WHERE f.core_glosses MATCH ?
                    ORDER BY (l.reading_tier = 'rare') ASC, COALESCE(l.freq_rank, 999999) ASC,
                             l.reading_rank ASC, LENGTH(l.simplified) ASC
                    LIMIT ?
                    """,
                    (fts_q, fetch_cap),
                ).fetchall()
                _record_matches(core_rows)

            if len(ordered_simps) < limit:
                fts_rows = conn.execute(
                    """
                    SELECT l.concept_key, l.simplified
                    FROM ref.lexemes_fts f
                    JOIN ref.lexemes l ON l.concept_key = f.concept_key
                    WHERE f.lexemes_fts MATCH ?
                    ORDER BY (l.reading_tier = 'rare') ASC, COALESCE(l.freq_rank, 999999) ASC,
                             l.reading_rank ASC, LENGTH(l.simplified) ASC
                    LIMIT ?
                    """,
                    (fts_q, fetch_cap),
                ).fetchall()
                _record_matches(fts_rows)

    selected_simps = ordered_simps[:limit]
    if not selected_simps:
        return {"query": query, "results": []}

    # Batch-fetch all readings for the matched simplified headwords in one query
    placeholders = ",".join("?" for _ in selected_simps)
    all_rows = conn.execute(
        base_select
        + f"""
        WHERE l.simplified IN ({placeholders})
        ORDER BY l.reading_rank ASC, (l.reading_tier = 'rare') ASC, l.concept_key ASC
        """,
        selected_simps,
    ).fetchall()

    readings_by_simp: dict[str, list[dict[str, Any]]] = {}
    for r in all_rows:
        rd = _row_to_reading_dict(r, voice, speed)
        readings_by_simp.setdefault(r["simplified"], []).append(rd)

    results: list[dict[str, Any]] = []
    for simp in selected_simps:
        readings = readings_by_simp.get(simp) or []
        if not readings:
            continue
        matched_ck = matched_key_by_simp.get(simp)
        primary = next((rd for rd in readings if rd["concept_key"] == matched_ck), readings[0])
        merged_badges: list[str] = []
        for rd in readings:
            if rd["reading_tier"] == "rare":
                continue
            for b in rd["badges"]:
                if b not in merged_badges:
                    merged_badges.append(b)
        results.append(
            {
                "simplified": simp,
                "concept_key": primary["concept_key"],
                "matched_concept_key": matched_ck,
                "traditional": primary["traditional"],
                "pinyin_num": primary["pinyin_num"],
                "pinyin_marked": primary["pinyin_marked"],
                "definitions": primary["definitions"],
                "senses": primary["senses"],
                "sense_source": primary["sense_source"],
                "pos": primary["pos"],
                "classifiers": primary["classifiers"],
                "is_separable": primary["is_separable"],
                "is_chengyu": primary["is_chengyu"],
                "reading_rank": primary["reading_rank"],
                "reading_tier": primary["reading_tier"],
                "badges": merged_badges or primary["badges"],
                "audio_url": primary.get("audio_url", ""),
                "reading_state": primary["reading_state"],
                "readings": readings,
            }
        )

    # Also surface matching grammar concepts so global '/' search links both vocab & grammar
    grammar_results: list[dict[str, Any]] = []
    gram_seen: set[str] = set()
    gram_like = f"%{query}%"
    gram_rows = conn.execute(
        """
        SELECT gp.concept_key, gp.slug, gp.stage, gp.category, gp.title, gp.pattern,
               gp.summary, gp.has_full_lesson,
               css.status, css.mastery_score, css.srs_active, sc.stability
        FROM ref.grammar_points gp
        LEFT JOIN concept_skill_state css
            ON css.concept_key = gp.concept_key AND css.skill = 'grammar'
        LEFT JOIN srs_cards sc
            ON sc.concept_key = gp.concept_key AND sc.skill = 'grammar'
        WHERE gp.title LIKE ? OR gp.pattern LIKE ? OR gp.key_lexemes_json LIKE ? OR gp.summary LIKE ?
        ORDER BY gp.has_full_lesson DESC, gp.stage ASC, gp.concept_key ASC
        LIMIT 6
        """,
        (gram_like, gram_like, gram_like, gram_like),
    ).fetchall()
    for gr in gram_rows:
        ck = gr["concept_key"]
        if ck in gram_seen:
            continue
        gram_seen.add(ck)
        grammar_results.append(
            {
                "concept_key": ck,
                "slug": gr["slug"],
                "stage": gr["stage"],
                "category": gr["category"],
                "title": gr["title"],
                "pattern": gr["pattern"],
                "summary": gr["summary"],
                "has_full_lesson": bool(gr["has_full_lesson"]),
                "grammar_state": {
                    "status": gr["status"] or "unseen",
                    "mastery_score": gr["mastery_score"] or 0.0,
                    "srs_active": bool(gr["srs_active"]),
                    "stability": gr["stability"],
                },
            }
        )
    if len(grammar_results) < 6 and not has_cjk:
        g_fts = _sanitize_fts_query(query)
        if g_fts:
            fts_grows = conn.execute(
                """
                SELECT gp.concept_key, gp.slug, gp.stage, gp.category, gp.title, gp.pattern,
                       gp.summary, gp.has_full_lesson,
                       css.status, css.mastery_score, css.srs_active, sc.stability
                FROM ref.grammar_fts gf
                JOIN ref.grammar_points gp ON gp.concept_key = gf.concept_key
                LEFT JOIN concept_skill_state css
                    ON css.concept_key = gp.concept_key AND css.skill = 'grammar'
                LEFT JOIN srs_cards sc
                    ON sc.concept_key = gp.concept_key AND sc.skill = 'grammar'
                WHERE gf.grammar_fts MATCH ?
                ORDER BY gp.has_full_lesson DESC, gp.stage ASC
                LIMIT 6
                """,
                (g_fts,),
            ).fetchall()
            for gr in fts_grows:
                ck = gr["concept_key"]
                if ck in gram_seen or len(grammar_results) >= 6:
                    continue
                gram_seen.add(ck)
                grammar_results.append(
                    {
                        "concept_key": ck,
                        "slug": gr["slug"],
                        "stage": gr["stage"],
                        "category": gr["category"],
                        "title": gr["title"],
                        "pattern": gr["pattern"],
                        "summary": gr["summary"],
                        "has_full_lesson": bool(gr["has_full_lesson"]),
                        "grammar_state": {
                            "status": gr["status"] or "unseen",
                            "mastery_score": gr["mastery_score"] or 0.0,
                            "srs_active": bool(gr["srs_active"]),
                            "stability": gr["stability"],
                        },
                    }
                )

    return {
        "query": query,
        "results": results,
        "grammar_results": grammar_results,
    }


def _fetch_related_grammar_for_lexemes(
    conn: sqlite3.Connection,
    concept_keys: list[str],
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Return grammar concepts linked via `uses_lexeme` to any of `concept_keys`."""
    if not concept_keys:
        return []
    placeholders = ",".join("?" for _ in concept_keys)
    rows = conn.execute(
        f"""
        SELECT DISTINCT gp.concept_key, gp.slug, gp.stage, gp.category,
               gp.title, gp.pattern, gp.has_full_lesson,
               css.status AS grammar_status
        FROM ref.concept_relations cr
        JOIN ref.grammar_points gp ON gp.concept_key = cr.src_key
        LEFT JOIN concept_skill_state css
            ON css.concept_key = gp.concept_key AND css.skill = 'grammar'
        WHERE cr.rel_type = 'uses_lexeme' AND cr.dst_key IN ({placeholders})
        ORDER BY gp.stage ASC, gp.concept_key ASC
        LIMIT ?
        """,
        [*concept_keys, limit],
    ).fetchall()
    return [
        {
            "concept_key": r["concept_key"],
            "slug": r["slug"],
            "stage": r["stage"],
            "category": r["category"],
            "title": r["title"],
            "pattern": r["pattern"],
            "has_full_lesson": bool(r["has_full_lesson"]),
            "status": r["grammar_status"] or "unseen",
        }
        for r in rows
    ]


def _fetch_containing_words(
    conn: sqlite3.Connection,
    simplified: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Return common multi-character words containing `simplified` as a contiguous substring."""
    hanzi_chars = [ch for ch in simplified if is_hanzi(ch)]
    if not hanzi_chars:
        return []
    anchor_char_key = f"char:{hanzi_chars[0]}"
    rows = conn.execute(
        """
        SELECT l.concept_key, l.simplified, l.pinyin_marked, l.senses_json, l.definitions_json,
               l.freq_rank, l.sense_source, c.badges_json,
               css.status, css.mastery_score, css.srs_active, css.prior_familiarity,
               sc.stability
        FROM ref.word_characters wc
        JOIN ref.lexemes l ON l.concept_key = wc.lexeme_key
        JOIN ref.concepts c ON c.concept_key = l.concept_key
        LEFT JOIN concept_skill_state css
            ON css.concept_key = l.concept_key AND css.skill = 'reading'
        LEFT JOIN srs_cards sc
            ON sc.concept_key = l.concept_key AND sc.skill = 'reading'
        WHERE wc.char_key = ?
          AND l.simplified != ?
          AND INSTR(l.simplified, ?) > 0
          AND l.reading_tier != 'rare'
          AND l.reading_rank = 1
        GROUP BY l.simplified
        ORDER BY (l.sense_source = 'curated') DESC,
                 COALESCE(l.freq_rank, 999999) ASC,
                 LENGTH(l.simplified) ASC,
                 l.simplified ASC
        LIMIT ?
        """,
        (anchor_char_key, simplified, simplified, limit),
    ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        senses = json.loads(r["senses_json"]) if r["senses_json"] else []
        defs = json.loads(r["definitions_json"]) if r["definitions_json"] else []
        core = [s for s in senses if s.get("tier") == "core" and s.get("gloss")]
        pool = core or [s for s in senses if s.get("gloss")]
        if pool:
            summary = " · ".join(
                f"({s['pos']}) {s['gloss']}" if s.get("pos") else s["gloss"]
                for s in pool[:2]
            )
        else:
            summary = " · ".join(defs[:2])
        out.append(
            {
                "concept_key": r["concept_key"],
                "simplified": r["simplified"],
                "pinyin_marked": r["pinyin_marked"],
                "summary": summary,
                "definitions": defs[:3],
                "badges": json.loads(r["badges_json"]),
                "status": r["status"] or "unseen",
                "reading_state": {
                    "status": r["status"] or "unseen",
                    "mastery_score": r["mastery_score"] or 0.0,
                    "srs_active": bool(r["srs_active"]),
                    "prior_familiarity": bool(r["prior_familiarity"]),
                    "stability": r["stability"],
                },
            }
        )
    return out


@router.get("/dictionary/word/{word:path}")
def get_dictionary_word(
    word: str,
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Unified headword dictionary entry showing all readings of a written Chinese word."""
    _ = user
    target = word.strip()
    if not target:
        raise HTTPException(status_code=400, detail="Empty word")

    settings = get_settings(conn)
    voice = settings.get("tts_voice", DEFAULT_VOICE)
    speed = float(settings.get("tts_speed", 1.0))

    # Resolve simplified headword (also accept Traditional input seamlessly)
    simp_row = conn.execute(
        """
        SELECT simplified FROM ref.lexemes
        WHERE simplified = ?
        LIMIT 1
        """,
        (target,),
    ).fetchone()
    if simp_row:
        simplified = simp_row["simplified"]
    else:
        trad_row = conn.execute(
            """
            SELECT simplified FROM ref.lexemes
            WHERE traditional = ?
            ORDER BY (reading_tier = 'rare') ASC, reading_rank ASC
            LIMIT 1
            """,
            (target,),
        ).fetchone()
        if not trad_row:
            raise HTTPException(status_code=404, detail=f"Word not found: {target}")
        simplified = trad_row["simplified"]

    rows = conn.execute(
        """
        SELECT l.concept_key, l.simplified, l.traditional, l.pinyin_num, l.pinyin_marked,
               l.definitions_json, l.senses_json, l.sense_source, l.pos, l.classifiers_json,
               l.is_separable, l.freq_rank, l.reading_rank, l.reading_tier, l.is_chengyu,
               c.badges_json,
               css.status, css.mastery_score, css.srs_active, css.prior_familiarity,
               sc.stability,
               un.note_md
        FROM ref.lexemes l
        JOIN ref.concepts c ON c.concept_key = l.concept_key
        LEFT JOIN concept_skill_state css
            ON css.concept_key = l.concept_key AND css.skill = 'reading'
        LEFT JOIN srs_cards sc
            ON sc.concept_key = l.concept_key AND sc.skill = 'reading'
        LEFT JOIN user_notes un
            ON un.concept_key = l.concept_key
        WHERE l.simplified = ?
        ORDER BY l.reading_rank ASC, (l.reading_tier = 'rare') ASC, l.concept_key ASC
        """,
        (simplified,),
    ).fetchall()

    readings = [_row_to_reading_dict(r, voice, speed) for r in rows]
    merged_badges: list[str] = []
    min_freq: int | None = None
    for rd in readings:
        if rd["reading_tier"] != "rare":
            for b in rd["badges"]:
                if b not in merged_badges:
                    merged_badges.append(b)
            fr = rd.get("freq_rank")
            if isinstance(fr, int) and (min_freq is None or fr < min_freq):
                min_freq = fr

    primary_ck = readings[0]["concept_key"] if readings else None
    characters = _fetch_constituent_chars(conn, simplified, primary_concept_key=primary_ck)
    containing_words = _fetch_containing_words(conn, simplified, limit=20)
    related_grammar = _fetch_related_grammar_for_lexemes(
        conn, [rd["concept_key"] for rd in readings], limit=12
    )

    return {
        "simplified": simplified,
        "freq_rank": min_freq,
        "badges": merged_badges,
        "readings": readings,
        "characters": characters,
        "containing_words": containing_words,
        "related_grammar": related_grammar,
    }


@router.get("/grammar")
def list_grammar(
    stage: int | None = Query(None, ge=1, le=7),
    category: str = Query(""),
    status: str = Query("all"),
    q: str = Query("", max_length=120),
    ready_only: bool = Query(False),
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Browse and search the curated grammar curriculum with live mastery state."""
    _ = user
    where = ["1=1"]
    params: list[Any] = []
    if stage is not None:
        where.append("gp.stage = ?")
        params.append(stage)
    if category.strip():
        where.append("gp.category = ?")
        params.append(category.strip())
    if ready_only:
        where.append("gp.has_full_lesson = 1")
    if status == "unseen":
        where.append("(css.status IS NULL OR css.status = 'unseen')")
    elif status == "refresh":
        where.append("css.status = 'queued' AND COALESCE(css.prior_familiarity, 0) = 1")
    elif status in ("queued", "learning", "known", "retired"):
        where.append("css.status = ?")
        params.append(status)

    query = q.strip()
    if query:
        like = f"%{query}%"
        where.append(
            "(gp.title LIKE ? OR gp.pattern LIKE ? OR gp.summary LIKE ? "
            "OR gp.explanation_md LIKE ? OR gp.key_lexemes_json LIKE ? OR gp.category LIKE ?)"
        )
        params.extend([like, like, like, like, like, like])

    where_sql = " AND ".join(where)
    rows = conn.execute(
        f"""
        SELECT gp.concept_key, gp.slug, gp.stage, gp.category, gp.title, gp.pattern,
               gp.summary, gp.references_json, gp.key_lexemes_json, gp.has_full_lesson,
               c.badges_json, c.sort_rank,
               css.status, css.mastery_score, css.srs_active, css.prior_familiarity,
               sc.stability, sc.reps, sc.lapses, sc.effective_due_at,
               (SELECT COUNT(*) FROM ref.ref_text_concepts rtc
                WHERE rtc.concept_key = gp.concept_key AND rtc.role = 'primary') AS sentence_count
        FROM ref.grammar_points gp
        JOIN ref.concepts c ON c.concept_key = gp.concept_key
        LEFT JOIN concept_skill_state css
            ON css.concept_key = gp.concept_key AND css.skill = 'grammar'
        LEFT JOIN srs_cards sc
            ON sc.concept_key = gp.concept_key AND sc.skill = 'grammar'
        WHERE {where_sql}
        ORDER BY gp.stage ASC, c.sort_rank ASC, gp.concept_key ASC
        """,
        params,
    ).fetchall()

    items = [
        {
            "concept_key": r["concept_key"],
            "slug": r["slug"],
            "stage": r["stage"],
            "category": r["category"],
            "title": r["title"],
            "pattern": r["pattern"],
            "summary": r["summary"],
            "references": json.loads(r["references_json"]),
            "key_lexemes": json.loads(r["key_lexemes_json"]),
            "badges": json.loads(r["badges_json"]),
            "has_full_lesson": bool(r["has_full_lesson"]),
            "sentence_count": r["sentence_count"] or 0,
            "state": {
                "status": r["status"] or "unseen",
                "mastery_score": r["mastery_score"] or 0.0,
                "srs_active": bool(r["srs_active"]),
                "prior_familiarity": bool(r["prior_familiarity"]),
                "stability": r["stability"],
                "reps": r["reps"] or 0,
                "lapses": r["lapses"] or 0,
                "effective_due_at": r["effective_due_at"],
            },
        }
        for r in rows
    ]

    # Unfiltered facets for filter UI
    stage_rows = conn.execute(
        """
        SELECT gp.stage,
               COUNT(*) AS total,
               SUM(gp.has_full_lesson) AS ready,
               SUM(CASE WHEN css.status IN ('known', 'retired') THEN 1 ELSE 0 END) AS known
        FROM ref.grammar_points gp
        LEFT JOIN concept_skill_state css
            ON css.concept_key = gp.concept_key AND css.skill = 'grammar'
        GROUP BY gp.stage
        ORDER BY gp.stage ASC
        """
    ).fetchall()
    cat_rows = conn.execute(
        """
        SELECT category, COUNT(*) AS total
        FROM ref.grammar_points
        GROUP BY category
        ORDER BY total DESC, category ASC
        """
    ).fetchall()

    return {
        "total": len(items),
        "items": items,
        "stages": [dict(r) for r in stage_rows],
        "categories": [dict(r) for r in cat_rows],
    }


@router.post("/dictionary/lookup")
def dictionary_tap_lookup(
    body: TapLookupIn,
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Strictly neutral two-level tap lookup (word candidates + constituent characters)."""
    _ = user
    settings = get_settings(conn)
    voice = settings.get("tts_voice", DEFAULT_VOICE)
    speed = float(settings.get("tts_speed", 1.0))

    res = lookup_at_index(conn, body.text, body.index)
    for cand in res["candidates"]:
        _attach_audio_url(cand, voice, speed)
    for ch in res["characters"]:
        _attach_audio_url(ch, voice, speed)
    return res


@router.get("/concepts/{concept_key:path}")
def get_concept_detail(
    concept_key: str,
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    # Resolve alias if present
    alias = conn.execute(
        "SELECT canonical_key FROM ref.concept_aliases WHERE alias_key = ?",
        (concept_key,),
    ).fetchone()
    if alias:
        concept_key = alias["canonical_key"]

    concept = conn.execute(
        "SELECT * FROM ref.concepts WHERE concept_key = ?", (concept_key,)
    ).fetchone()
    if not concept:
        raise HTTPException(status_code=404, detail=f"Concept not found: {concept_key}")

    settings = get_settings(conn)
    voice = settings.get("tts_voice", DEFAULT_VOICE)
    speed = float(settings.get("tts_speed", 1.0))

    states: dict[str, Any] = {}
    for srow in conn.execute(
        """
        SELECT css.*, sc.fsrs_state, sc.stability, sc.difficulty,
               sc.fsrs_due_at, sc.effective_due_at, sc.reps, sc.lapses
        FROM concept_skill_state css
        LEFT JOIN srs_cards sc
            ON sc.concept_key = css.concept_key AND sc.skill = css.skill
        WHERE css.concept_key = ?
        """,
        (concept_key,),
    ).fetchall():
        states[srow["skill"]] = {
            "status": srow["status"],
            "mastery_score": srow["mastery_score"],
            "srs_active": bool(srow["srs_active"]),
            "prior_familiarity": bool(srow["prior_familiarity"]),
            "exposure_count": srow["exposure_count"],
            "friction_count": srow["friction_count"],
            "stability": srow["stability"],
            "effective_due_at": srow["effective_due_at"],
            "reps": srow["reps"] or 0,
            "lapses": srow["lapses"] or 0,
        }

    note_row = conn.execute(
        "SELECT note_md, updated_at FROM user_notes WHERE concept_key = ?",
        (concept_key,),
    ).fetchone()

    detail: dict[str, Any] = {
        "concept_key": concept["concept_key"],
        "kind": concept["kind"],
        "display": concept["display"],
        "primary_pinyin": concept["primary_pinyin"],
        "badges": json.loads(concept["badges_json"]),
        "states": states,
        "note_md": note_row["note_md"] if note_row else "",
    }

    if concept["kind"] == "lexeme":
        lx = conn.execute(
            "SELECT * FROM ref.lexemes WHERE concept_key = ?", (concept_key,)
        ).fetchone()
        if lx:
            senses = json.loads(lx["senses_json"]) if lx["senses_json"] else []
            _attach_sense_example_audio(senses, voice, speed)
            detail["lexeme"] = {
                "simplified": lx["simplified"],
                "traditional": lx["traditional"],
                "pinyin_num": lx["pinyin_num"],
                "pinyin_marked": lx["pinyin_marked"],
                "definitions": json.loads(lx["definitions_json"]),
                "senses": senses,
                "sense_source": lx["sense_source"],
                "reading_rank": lx["reading_rank"],
                "reading_tier": lx["reading_tier"],
                "pos": lx["pos"],
                "classifiers": json.loads(lx["classifiers_json"]),
                "is_separable": bool(lx["is_separable"]),
                "is_chengyu": bool(lx["is_chengyu"]),
                "freq_rank": lx["freq_rank"],
            }
            detail["audio_url"] = build_audio_url(
                lx["simplified"], voice=voice, speed=speed
            )
            detail["characters"] = _fetch_constituent_chars(
                conn, lx["simplified"], primary_concept_key=concept_key
            )
            detail["related_grammar"] = _fetch_related_grammar_for_lexemes(
                conn, [concept_key], limit=12
            )

    elif concept["kind"] == "grammar":
        gp = conn.execute(
            "SELECT * FROM ref.grammar_points WHERE concept_key = ?", (concept_key,)
        ).fetchone()
        if gp:
            detail["grammar"] = {
                "slug": gp["slug"],
                "stage": gp["stage"],
                "category": gp["category"],
                "title": gp["title"],
                "pattern": gp["pattern"],
                "summary": gp["summary"],
                "explanation_md": gp["explanation_md"],
                "pitfalls": json.loads(gp["pitfalls_json"]),
                "references": json.loads(gp["references_json"]),
                "key_lexemes": json.loads(gp["key_lexemes_json"]),
                "has_full_lesson": bool(gp["has_full_lesson"]),
            }
            # Spoken example sentences
            ex_rows = conn.execute(
                """
                SELECT rt.id, rt.raw_text, rt.pinyin, rt.en_translation,
                       rtc.role, rtc.highlight, rtc.note
                FROM ref.ref_text_concepts rtc
                JOIN ref.ref_texts rt ON rt.id = rtc.text_id
                WHERE rtc.concept_key = ?
                ORDER BY (CASE WHEN rtc.role = 'primary' THEN 0 ELSE 1 END) ASC, rt.seq_index ASC
                LIMIT 20
                """,
                (concept_key,),
            ).fetchall()
            examples: list[dict[str, Any]] = []
            for er in ex_rows:
                sec_rows = conn.execute(
                    """
                    SELECT g2.concept_key, g2.title, g2.stage
                    FROM ref.ref_text_concepts rtc2
                    JOIN ref.grammar_points g2 ON g2.concept_key = rtc2.concept_key
                    WHERE rtc2.text_id = ? AND rtc2.concept_key != ?
                    ORDER BY g2.stage ASC, g2.concept_key ASC
                    """,
                    (er["id"], concept_key),
                ).fetchall()
                examples.append(
                    {
                        "text_id": er["id"],
                        "raw_text": er["raw_text"],
                        "pinyin": er["pinyin"],
                        "en_translation": er["en_translation"],
                        "role": er["role"],
                        "highlight": er["highlight"],
                        "note": er["note"],
                        "audio_url": build_audio_url(er["raw_text"], voice=voice, speed=speed),
                        "secondary_grammar": [
                            {
                                "concept_key": sr["concept_key"],
                                "title": sr["title"],
                                "stage": sr["stage"],
                            }
                            for sr in sec_rows
                        ],
                    }
                )
            detail["examples"] = examples

            # Linked grammatical words (Grammar -> Dictionary), deduplicated per written word
            lex_rows = conn.execute(
                """
                SELECT l.concept_key, l.simplified, l.pinyin_marked,
                       l.senses_json, l.definitions_json,
                       l.reading_tier, l.reading_rank, l.freq_rank,
                       css.status
                FROM ref.concept_relations cr
                JOIN ref.lexemes l ON l.concept_key = cr.dst_key
                LEFT JOIN concept_skill_state css
                    ON css.concept_key = l.concept_key AND css.skill = 'reading'
                WHERE cr.src_key = ? AND cr.rel_type = 'uses_lexeme'
                ORDER BY (l.reading_tier = 'rare') ASC,
                         l.reading_rank ASC,
                         COALESCE(l.freq_rank, 999999) ASC
                """,
                (concept_key,),
            ).fetchall()
            linked_lexemes: list[dict[str, Any]] = []
            seen_lex_simp: set[str] = set()
            for r in lex_rows:
                simp = r["simplified"]
                if simp in seen_lex_simp:
                    continue
                seen_lex_simp.add(simp)
                senses = json.loads(r["senses_json"]) if r["senses_json"] else []
                core = [s["gloss"] for s in senses if s.get("tier") == "core" and s.get("gloss")]
                glosses = core[:2] or [s["gloss"] for s in senses if s.get("gloss")][:2]
                if not glosses:
                    glosses = json.loads(r["definitions_json"])[:2]
                linked_lexemes.append(
                    {
                        "concept_key": r["concept_key"],
                        "simplified": simp,
                        "pinyin_marked": r["pinyin_marked"],
                        "definitions": glosses,
                        "status": r["status"] or "unseen",
                    }
                )
                if len(linked_lexemes) >= 20:
                    break
            detail["linked_lexemes"] = linked_lexemes

            # Contrasting grammar patterns
            con_rows = conn.execute(
                """
                SELECT DISTINCT g2.concept_key, g2.slug, g2.stage, g2.title, g2.pattern,
                       css.status
                FROM ref.concept_relations cr
                JOIN ref.grammar_points g2 ON g2.concept_key = cr.dst_key
                LEFT JOIN concept_skill_state css
                    ON css.concept_key = g2.concept_key AND css.skill = 'grammar'
                WHERE cr.src_key = ? AND cr.rel_type = 'contrasts_with'
                ORDER BY g2.stage ASC, g2.concept_key ASC
                """,
                (concept_key,),
            ).fetchall()
            detail["contrasts"] = [
                {
                    "concept_key": r["concept_key"],
                    "slug": r["slug"],
                    "stage": r["stage"],
                    "title": r["title"],
                    "pattern": r["pattern"],
                    "status": r["status"] or "unseen",
                }
                for r in con_rows
            ]

    elif concept["kind"] == "char":
        ch = conn.execute(
            "SELECT * FROM ref.characters WHERE concept_key = ?", (concept_key,)
        ).fetchone()
        if ch:
            ch_keys = ch.keys()
            anat_str = ch["anatomy_json"] if "anatomy_json" in ch_keys else "{}"
            detail["character"] = {
                "char": ch["char"],
                "readings": [
                    pinyin_num_to_marked(p) for p in json.loads(ch["readings_json"])
                ],
                "trad_variants": json.loads(ch["trad_variants_json"]),
                "radical": ch["radical"],
                "decomposition": ch["decomposition"],
                "stroke_count": ch["stroke_count"],
                "etymology": json.loads(ch["etymology_json"]),
                "anatomy": hydrate_character_anatomy(conn, anat_str),
            }
            detail["audio_url"] = build_audio_url(ch["char"], voice=voice, speed=speed)
            detail["example_words"] = _fetch_containing_words(conn, ch["char"], limit=20)

    return detail


# ---------------------------------------------------------------------------
# Character Anatomy & Building-Block Component Explorer
# ---------------------------------------------------------------------------


@router.get("/characters/{char}")
def get_character_detail_route(
    char: str,
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Return full visual anatomy, recursive components, families, and personal mnemonic."""
    _ = user
    settings = get_settings(conn)
    voice = settings.get("tts_voice", "zh-CN-XiaoxiaoNeural")
    speed = float(settings.get("tts_speed", 1.0))

    detail = get_character_anatomy_detail(conn, char)
    if not detail:
        raise HTTPException(status_code=404, detail=f"Character not found: {char}")
    detail["audio_url"] = build_audio_url(detail["char"], voice=voice, speed=speed)
    detail["containing_words"] = _fetch_containing_words(conn, detail["char"], limit=16)
    return detail


@router.get("/components")
def list_components_route(
    category: str = Query(""),
    kind: str = Query(""),
    q: str = Query("", max_length=60),
    min_chars: int = Query(0, ge=0),
    sort: str = Query("usage"),
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Browse the canonical Building-Block Atlas with live writing mastery coverage."""
    _ = user
    return list_components_atlas(
        conn,
        category=category,
        kind=kind,
        q=q,
        min_chars=min_chars,
        sort=sort,
    )


@router.get("/components/detail")
def get_component_detail_route(
    id: str = Query(..., min_length=1, max_length=40),
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Return full Component Profile (variants, hook, sound family, and characters grouped by role)."""
    _ = user
    profile = get_component_profile(conn, id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Component not found: {id}")
    return profile


@router.put("/concepts/{concept_key:path}/note")
def save_concept_note(
    concept_key: str,
    body: NoteUpdateIn,
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    now = utc_now_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO user_notes (concept_key, note_md, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(concept_key) DO UPDATE SET note_md = excluded.note_md, updated_at = excluded.updated_at
            """,
            (concept_key, body.note_md, now),
        )
    return {"concept_key": concept_key, "note_md": body.note_md, "updated_at": now}


# ---------------------------------------------------------------------------
# Curriculum Tracks, Bulk Onboarding/Refresh & Custom Lists
# ---------------------------------------------------------------------------


@router.get("/tracks")
def list_tracks(
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    tracks_out: list[dict[str, Any]] = []

    ref_tracks = conn.execute(
        "SELECT track_id, name, description, source FROM ref.curriculum_tracks"
    ).fetchall()
    for t in ref_tracks:
        tid = t["track_id"]
        stage_rows = conn.execute(
            """
            SELECT ci.stage, ci.target_skill,
                   COUNT(*) AS total,
                   SUM(CASE WHEN css.status IS NULL OR css.status = 'unseen' THEN 1 ELSE 0 END) AS unseen,
                   SUM(CASE WHEN css.status = 'queued' AND COALESCE(css.prior_familiarity, 0) = 0 THEN 1 ELSE 0 END) AS queued,
                   SUM(CASE WHEN css.status = 'queued' AND COALESCE(css.prior_familiarity, 0) = 1 THEN 1 ELSE 0 END) AS refresh,
                   SUM(CASE WHEN css.status = 'learning' THEN 1 ELSE 0 END) AS learning,
                   SUM(CASE WHEN css.status = 'known' THEN 1 ELSE 0 END) AS known,
                   SUM(CASE WHEN css.status = 'retired' THEN 1 ELSE 0 END) AS retired
            FROM ref.curriculum_items ci
            LEFT JOIN concept_skill_state css
                ON css.concept_key = ci.concept_key AND css.skill = ci.target_skill
            WHERE ci.track_id = ?
            GROUP BY ci.stage, ci.target_skill
            ORDER BY CAST(ci.stage AS INTEGER) ASC, ci.stage ASC
            """,
            (tid,),
        ).fetchall()
        tracks_out.append(
            {
                "track_id": tid,
                "name": t["name"],
                "description": t["description"],
                "source": t["source"],
                "is_custom": False,
                "stages": [dict(r) for r in stage_rows],
            }
        )

    usr_tracks = conn.execute(
        "SELECT track_id, name, description, created_at FROM user_tracks ORDER BY created_at DESC"
    ).fetchall()
    for t in usr_tracks:
        tid = t["track_id"]
        stage_rows = conn.execute(
            """
            SELECT ti.stage, ti.target_skill,
                   COUNT(*) AS total,
                   SUM(CASE WHEN css.status IS NULL OR css.status = 'unseen' THEN 1 ELSE 0 END) AS unseen,
                   SUM(CASE WHEN css.status = 'queued' AND COALESCE(css.prior_familiarity, 0) = 0 THEN 1 ELSE 0 END) AS queued,
                   SUM(CASE WHEN css.status = 'queued' AND COALESCE(css.prior_familiarity, 0) = 1 THEN 1 ELSE 0 END) AS refresh,
                   SUM(CASE WHEN css.status = 'learning' THEN 1 ELSE 0 END) AS learning,
                   SUM(CASE WHEN css.status = 'known' THEN 1 ELSE 0 END) AS known,
                   SUM(CASE WHEN css.status = 'retired' THEN 1 ELSE 0 END) AS retired
            FROM user_track_items ti
            LEFT JOIN concept_skill_state css
                ON css.concept_key = ti.concept_key AND css.skill = ti.target_skill
            WHERE ti.track_id = ?
            GROUP BY ti.stage, ti.target_skill
            """,
            (tid,),
        ).fetchall()
        tracks_out.append(
            {
                "track_id": tid,
                "name": t["name"],
                "description": t["description"],
                "source": "Custom Track",
                "is_custom": True,
                "stages": [dict(r) for r in stage_rows],
            }
        )

    return {"tracks": tracks_out}


@router.get("/tracks/{track_id}/items")
def get_track_items(
    track_id: str,
    stage: str | None = Query(None),
    status: str = Query("all"),
    q: str = Query(""),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    is_custom = track_id.startswith("usr:")
    tbl = "user_track_items" if is_custom else "ref.curriculum_items"

    where = ["ti.track_id = ?"]
    params: list[Any] = [track_id]
    if stage:
        where.append("ti.stage = ?")
        params.append(stage)
    if status == "unseen":
        where.append("(css.status IS NULL OR css.status = 'unseen')")
    elif status == "refresh":
        where.append("css.status = 'queued' AND COALESCE(css.prior_familiarity, 0) = 1")
    elif status in ("queued", "learning", "known", "retired"):
        where.append("css.status = ?")
        params.append(status)
    if q.strip():
        where.append(
            "(c.display LIKE ? OR c.primary_pinyin LIKE ? "
            "OR COALESCE(l.definitions_json, '') LIKE ? "
            "OR COALESCE(gp.pattern, '') LIKE ? OR COALESCE(gp.summary, '') LIKE ? OR COALESCE(gp.category, '') LIKE ?)"
        )
        like = f"%{q.strip()}%"
        params.extend([like, like, like, like, like, like])

    where_sql = " AND ".join(where)
    total = conn.execute(
        f"""
        SELECT COUNT(*)
        FROM {tbl} ti
        JOIN ref.concepts c ON c.concept_key = ti.concept_key
        LEFT JOIN ref.lexemes l ON l.concept_key = ti.concept_key
        LEFT JOIN ref.grammar_points gp ON gp.concept_key = ti.concept_key
        LEFT JOIN concept_skill_state css
            ON css.concept_key = ti.concept_key AND css.skill = ti.target_skill
        WHERE {where_sql}
        """,
        params,
    ).fetchone()[0]

    rows = conn.execute(
        f"""
        SELECT ti.stage, ti.order_index, ti.concept_key, ti.target_skill,
               c.kind, c.display, c.primary_pinyin, c.badges_json,
               l.traditional, l.definitions_json, l.senses_json, l.pos,
               ch.radical, ch.stroke_count, ch.etymology_json,
               gp.pattern AS gram_pattern, gp.category AS gram_category,
               gp.summary AS gram_summary, gp.has_full_lesson AS gram_ready,
               css.status, css.mastery_score, css.srs_active, css.prior_familiarity,
               sc.stability
        FROM {tbl} ti
        JOIN ref.concepts c ON c.concept_key = ti.concept_key
        LEFT JOIN ref.lexemes l ON l.concept_key = ti.concept_key
        LEFT JOIN ref.characters ch ON ch.concept_key = ti.concept_key
        LEFT JOIN ref.grammar_points gp ON gp.concept_key = ti.concept_key
        LEFT JOIN concept_skill_state css
            ON css.concept_key = ti.concept_key AND css.skill = ti.target_skill
        LEFT JOIN srs_cards sc
            ON sc.concept_key = ti.concept_key AND sc.skill = ti.target_skill
        WHERE {where_sql}
        ORDER BY CAST(ti.stage AS INTEGER) ASC, ti.stage ASC, ti.order_index ASC
        LIMIT ? OFFSET ?
        """,
        [*params, limit, offset],
    ).fetchall()

    items = []
    for r in rows:
        defs: list[str] = []
        senses: list[dict[str, Any]] = []
        if r["senses_json"]:
            senses = json.loads(r["senses_json"])
            core_s = [s["gloss"] for s in senses if s.get("tier") == "core" and s.get("gloss")]
            defs = (core_s or [s["gloss"] for s in senses if s.get("gloss")])[:3]
        elif r["definitions_json"]:
            defs = json.loads(r["definitions_json"])[:3]
        elif r["etymology_json"]:
            et = json.loads(r["etymology_json"])
            if et.get("definition"):
                defs = [et["definition"]]
        elif r["gram_summary"]:
            defs = [r["gram_summary"]]
        items.append(
            {
                "stage": r["stage"],
                "order_index": r["order_index"],
                "concept_key": r["concept_key"],
                "target_skill": r["target_skill"],
                "kind": r["kind"],
                "display": r["display"],
                "traditional": r["traditional"] or r["display"],
                "pinyin": r["primary_pinyin"],
                "pos": r["pos"] or "",
                "definitions": defs,
                "senses": senses[:4],
                "badges": json.loads(r["badges_json"]),
                "stroke_count": r["stroke_count"],
                "grammar_pattern": r["gram_pattern"],
                "grammar_category": r["gram_category"],
                "has_full_lesson": bool(r["gram_ready"]) if r["kind"] == "grammar" else None,
                "state": {
                    "status": r["status"] or "unseen",
                    "mastery_score": r["mastery_score"] or 0.0,
                    "srs_active": bool(r["srs_active"]),
                    "prior_familiarity": bool(r["prior_familiarity"]),
                    "stability": r["stability"],
                },
            }
        )

    return {"track_id": track_id, "stage": stage, "total": total, "items": items}


@router.post("/tracks/{track_id}/bulk-action")
def bulk_track_action(
    track_id: str,
    body: BulkTrackActionIn,
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    """Bulk-mark a track stage (or explicit concept_keys) as retired/refresh/queued/known."""
    _ = user
    action_map = {
        "retire": ("retired", {}),
        "retired": ("retired", {}),
        "known": ("known", {}),
        "refresh": ("refresh", {"prior_familiarity": True}),
        "queue": ("queued", {}),
        "queued": ("queued", {}),
        "unseen": ("unseen", {}),
    }
    if body.action not in action_map:
        raise HTTPException(status_code=400, detail=f"Invalid action: {body.action}")
    if body.skill not in VALID_SKILLS:
        raise HTTPException(status_code=400, detail=f"Invalid skill: {body.skill}")

    outcome, meta = action_map[body.action]
    target_keys: list[str] = []

    if body.concept_keys is not None:
        target_keys = list(dict.fromkeys(body.concept_keys))
    else:
        is_custom = track_id.startswith("usr:")
        tbl = "user_track_items" if is_custom else "ref.curriculum_items"
        params: list[Any] = [body.skill, track_id]
        stage_clause = ""
        if body.stage:
            stage_clause = "AND ti.stage = ?"
            params.append(body.stage)
        unseen_clause = ""
        if body.only_unseen:
            unseen_clause = "AND (css.status IS NULL OR css.status = 'unseen')"
        rows = conn.execute(
            f"""
            SELECT ti.concept_key
            FROM {tbl} ti
            LEFT JOIN concept_skill_state css
                ON css.concept_key = ti.concept_key AND css.skill = ?
            WHERE ti.track_id = ? {stage_clause} {unseen_clause}
            ORDER BY CAST(ti.stage AS INTEGER) ASC, ti.stage ASC, ti.order_index ASC
            """,
            params,
        ).fetchall()
        target_keys = [r["concept_key"] for r in rows]

    now = utc_now_iso()
    events = [
        {
            "event_id": str(uuid.uuid4()),
            "concept_key": ck,
            "skill": body.skill,
            "event_type": "manual_status",
            "prompt_type": "bulk_track_action",
            "outcome": outcome,
            "meta": {**meta, "track_id": track_id, "stage": body.stage},
            "occurred_at": now,
        }
        for ck in target_keys
    ]
    ingest_events_batch(conn, events)
    return {
        "track_id": track_id,
        "stage": body.stage,
        "action": body.action,
        "affected": len(target_keys),
    }


@router.post("/tracks/custom")
def create_custom_track(
    body: CustomTrackCreateIn,
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    tid = f"usr:{uuid.uuid4().hex[:10]}"
    now = utc_now_iso()
    with conn:
        conn.execute(
            "INSERT INTO user_tracks (track_id, name, description, created_at) VALUES (?, ?, ?, ?)",
            (tid, body.name.strip(), body.description.strip(), now),
        )
    return {
        "track_id": tid,
        "name": body.name.strip(),
        "description": body.description.strip(),
        "created_at": now,
    }


@router.post("/tracks/{track_id}/items")
def add_custom_track_item(
    track_id: str,
    body: CustomTrackAddItemIn,
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    if not track_id.startswith("usr:"):
        raise HTTPException(status_code=400, detail="Can only add items to usr:* tracks")
    if body.target_skill not in VALID_SKILLS:
        raise HTTPException(status_code=400, detail=f"Invalid skill: {body.target_skill}")
    exists = conn.execute(
        "SELECT 1 FROM ref.concepts WHERE concept_key = ?", (body.concept_key,)
    ).fetchone()
    if not exists:
        raise HTTPException(status_code=404, detail="Concept not found in ref.db")
    max_ord = conn.execute(
        "SELECT COALESCE(MAX(order_index), 0) FROM user_track_items WHERE track_id = ?",
        (track_id,),
    ).fetchone()[0]
    with conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO user_track_items
                (track_id, stage, order_index, concept_key, target_skill)
            VALUES (?, ?, ?, ?, ?)
            """,
            (track_id, body.stage, max_ord + 1, body.concept_key, body.target_skill),
        )
    return {"track_id": track_id, "concept_key": body.concept_key, "added": True}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@router.get("/settings")
def read_settings(
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    return get_settings(conn)


@router.patch("/settings")
def patch_settings(
    body: SettingsPatchIn,
    user: dict[str, Any] = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    _ = user
    return update_settings(conn, body.updates)


# ---------------------------------------------------------------------------
# On-Demand WAL-Safe Backup Export
# ---------------------------------------------------------------------------


@router.get("/backup/export")
def export_user_db_backup(
    user: dict[str, Any] = Depends(get_current_user),
) -> FileResponse:
    """Stream a WAL-safe online snapshot of user.db for on-demand download."""
    _ = user
    src = get_user_db_path()
    if not src.exists():
        raise HTTPException(status_code=404, detail="user.db not initialized yet")

    import os

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    fd, tmp_name = tempfile.mkstemp(prefix="zwpy_export_", suffix=".db")
    os.close(fd)
    dest = Path(tmp_name)
    dest.unlink(missing_ok=True)
    backup_user_db(src_path=src, dest_path=dest)
    return FileResponse(
        dest,
        media_type="application/x-sqlite3",
        filename=f"zwpy-user-{stamp}.db",
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(dest.unlink, missing_ok=True),
    )


# ---------------------------------------------------------------------------
# Audio (TTS Cache)
# ---------------------------------------------------------------------------


@router.get("/audio/{asset_key}")
async def get_audio(
    asset_key: str,
    text: str | None = Query(None, max_length=200),
    voice: str = Query(DEFAULT_VOICE),
    speed: float = Query(1.0, ge=0.5, le=2.0),
    user: dict[str, Any] = Depends(get_current_user),
) -> FileResponse:
    """Serve cached .mp3 audio with immutable Cache-Control, generating on miss."""
    _ = user
    if not re.fullmatch(r"[0-9a-f]{16,32}", asset_key):
        raise HTTPException(status_code=400, detail="Invalid asset_key")

    cache_dir = get_audio_cache_dir()
    cached = cache_dir / f"{asset_key}.mp3"
    if cached.exists() and cached.stat().st_size > 0:
        return FileResponse(
            cached,
            media_type="audio/mpeg",
            headers={"Cache-Control": "private, max-age=31536000, immutable"},
        )

    if not text:
        raise HTTPException(status_code=404, detail="Audio asset not cached and no text supplied")

    expected_key = compute_asset_key(text, voice=voice, speed=speed)
    if expected_key != asset_key:
        raise HTTPException(status_code=400, detail="asset_key does not match parameters")

    try:
        path = await ensure_audio_file_async(
            text, voice=voice, speed=speed, cache_dir=cache_dir
        )
    except AudioGenerationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return FileResponse(
        path,
        media_type="audio/mpeg",
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )
