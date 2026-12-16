"""Batch study session builder with timezone rollover, daily caps, and refresh queues."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from zwpy.db import get_settings
from zwpy.engine.characters import hydrate_character_anatomy
from zwpy.engine.mastery import RETIRE_SUGGEST_STABILITY_DAYS
from zwpy.engine.replay import (
    DEFAULT_MAX_INTERVAL_DAYS,
    get_scheduler_params,
    parse_iso_utc,
    preview_card_intervals,
)


def compute_study_day_window(
    tz_name: str = "America/Los_Angeles",
    rollover_hour: int = 4,
    now_utc: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Return (day_start_utc, day_end_utc) using Anki-style rollover hour."""
    now = now_utc or datetime.now(timezone.utc)
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    local_now = now.astimezone(tz)
    rollover_today = local_now.replace(
        hour=rollover_hour, minute=0, second=0, microsecond=0
    )
    if local_now < rollover_today:
        start_local = rollover_today - timedelta(days=1)
    else:
        start_local = rollover_today
    end_local = start_local + timedelta(days=1)
    return (start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc))


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _hydrate_lexeme_card(
    conn: sqlite3.Connection,
    concept_key: str,
    skill: str,
    queue_bucket: str,
    state_row: dict[str, Any] | None,
    card_row: dict[str, Any] | None,
    *,
    desired_retention: float = 0.9,
    maximum_interval: int = DEFAULT_MAX_INTERVAL_DAYS,
    now_utc: datetime | None = None,
) -> dict[str, Any] | None:
    lx = conn.execute(
        """
        SELECT l.concept_key, l.simplified, l.traditional, l.pinyin_num, l.pinyin_marked,
               l.definitions_json, l.senses_json, l.sense_source, l.pos, l.classifiers_json,
               l.is_separable, l.freq_rank, l.reading_rank, l.reading_tier, l.is_chengyu,
               c.badges_json
        FROM ref.lexemes l
        JOIN ref.concepts c ON c.concept_key = l.concept_key
        WHERE l.concept_key = ?
        """,
        (concept_key,),
    ).fetchone()
    if not lx:
        return None

    note_row = conn.execute(
        "SELECT note_md FROM user_notes WHERE concept_key = ?", (concept_key,)
    ).fetchone()

    sibling_rows = conn.execute(
        """
        SELECT concept_key, traditional, pinyin_num, pinyin_marked, pos, reading_rank, reading_tier,
               senses_json, definitions_json
        FROM ref.lexemes
        WHERE simplified = ? AND concept_key != ? AND reading_tier != 'rare'
        ORDER BY reading_rank ASC, concept_key ASC
        LIMIT 6
        """,
        (lx["simplified"], concept_key),
    ).fetchall()
    other_readings: list[dict[str, Any]] = []
    for sr in sibling_rows:
        s_senses = json.loads(sr["senses_json"]) if sr["senses_json"] else []
        s_defs = json.loads(sr["definitions_json"])
        summary = (
            s_senses[0]["gloss"]
            if s_senses and s_senses[0].get("gloss")
            else (s_defs[0] if s_defs else "")
        )
        other_readings.append(
            {
                "concept_key": sr["concept_key"],
                "traditional": sr["traditional"],
                "pinyin_num": sr["pinyin_num"],
                "pinyin_marked": sr["pinyin_marked"],
                "pos": sr["pos"],
                "reading_rank": sr["reading_rank"],
                "reading_tier": sr["reading_tier"],
                "summary": summary,
            }
        )

    stability = card_row["stability"] if card_row else None
    prior_fam = bool(state_row["prior_familiarity"]) if state_row else False
    previews = preview_card_intervals(
        card_row,
        prior_familiarity=prior_fam,
        desired_retention=desired_retention,
        maximum_interval=maximum_interval,
        now_utc=now_utc,
    )

    return {
        "concept_key": lx["concept_key"],
        "kind": "lexeme",
        "skill": skill,
        "queue_bucket": queue_bucket,  # 'due', 'refresh', or 'new'
        "prompt_type": "flashcard_audio" if skill == "listening" else "flashcard_hanzi",
        "simplified": lx["simplified"],
        "traditional": lx["traditional"],
        "pinyin_num": lx["pinyin_num"],
        "pinyin_marked": lx["pinyin_marked"],
        "definitions": json.loads(lx["definitions_json"]),
        "senses": json.loads(lx["senses_json"]) if lx["senses_json"] else [],
        "sense_source": lx["sense_source"],
        "reading_rank": lx["reading_rank"],
        "reading_tier": lx["reading_tier"],
        "other_readings": other_readings,
        "pos": lx["pos"],
        "classifiers": json.loads(lx["classifiers_json"]),
        "is_separable": bool(lx["is_separable"]),
        "is_chengyu": bool(lx["is_chengyu"]),
        "badges": json.loads(lx["badges_json"]),
        "note_md": note_row["note_md"] if note_row else "",
        "state": {
            "status": state_row["status"] if state_row else "unseen",
            "fsrs_state": previews["fsrs_state"],
            "mastery_score": state_row["mastery_score"] if state_row else 0.0,
            "srs_active": bool(state_row["srs_active"]) if state_row else False,
            "prior_familiarity": prior_fam,
            "exposure_count": state_row["exposure_count"] if state_row else 0,
            "reps": card_row["reps"] if card_row else 0,
            "lapses": card_row["lapses"] if card_row else 0,
            "stability": stability,
            "effective_due_at": card_row["effective_due_at"] if card_row else None,
            "suggest_retire": bool(
                stability is not None and stability >= RETIRE_SUGGEST_STABILITY_DAYS
            ),
        },
        "button_previews": previews,
        "audio_text": lx["simplified"],
    }


def _hydrate_char_card(
    conn: sqlite3.Connection,
    concept_key: str,
    skill: str,
    queue_bucket: str,
    state_row: dict[str, Any] | None,
    card_row: dict[str, Any] | None,
    *,
    desired_retention: float = 0.9,
    maximum_interval: int = DEFAULT_MAX_INTERVAL_DAYS,
    now_utc: datetime | None = None,
) -> dict[str, Any] | None:
    cols = {r["name"] for r in conn.execute("PRAGMA ref.table_info(characters)").fetchall()}
    anat_col = "ch.anatomy_json" if "anatomy_json" in cols else "'{}' AS anatomy_json"
    ch = conn.execute(
        f"""
        SELECT ch.concept_key, ch.char, ch.readings_json, ch.trad_variants_json,
               ch.radical, ch.decomposition, ch.stroke_count, ch.etymology_json,
               {anat_col},
               c.badges_json, c.primary_pinyin,
               un.note_md AS char_note_md
        FROM ref.characters ch
        JOIN ref.concepts c ON c.concept_key = ch.concept_key
        LEFT JOIN user_notes un ON un.concept_key = ch.concept_key
        WHERE ch.concept_key = ?
        """,
        (concept_key,),
    ).fetchone()
    if not ch:
        return None
    etym = json.loads(ch["etymology_json"])
    anatomy = hydrate_character_anatomy(conn, ch["anatomy_json"], include_sub_components=False)
    stability = card_row["stability"] if card_row else None
    prior_fam = bool(state_row["prior_familiarity"]) if state_row else False
    previews = preview_card_intervals(
        card_row,
        prior_familiarity=prior_fam,
        desired_retention=desired_retention,
        maximum_interval=maximum_interval,
        now_utc=now_utc,
    )
    return {
        "concept_key": ch["concept_key"],
        "kind": "char",
        "skill": skill,
        "queue_bucket": queue_bucket,
        "prompt_type": "stroke_guided",
        "char": ch["char"],
        "simplified": ch["char"],
        "pinyin_marked": ch["primary_pinyin"],
        "trad_variants": json.loads(ch["trad_variants_json"] or "[]"),
        "radical": ch["radical"],
        "decomposition": ch["decomposition"],
        "stroke_count": ch["stroke_count"],
        "definition": etym.get("definition", ""),
        "etymology": etym,
        "anatomy": anatomy,
        "note_md": ch["char_note_md"] or "",
        "badges": json.loads(ch["badges_json"]),
        "state": {
            "status": state_row["status"] if state_row else "unseen",
            "fsrs_state": previews["fsrs_state"],
            "mastery_score": state_row["mastery_score"] if state_row else 0.0,
            "srs_active": bool(state_row["srs_active"]) if state_row else False,
            "prior_familiarity": prior_fam,
            "exposure_count": state_row["exposure_count"] if state_row else 0,
            "reps": card_row["reps"] if card_row else 0,
            "lapses": card_row["lapses"] if card_row else 0,
            "stability": stability,
            "effective_due_at": card_row["effective_due_at"] if card_row else None,
            "suggest_retire": bool(
                stability is not None and stability >= RETIRE_SUGGEST_STABILITY_DAYS
            ),
        },
        "button_previews": previews,
        "audio_text": ch["char"],
    }


def _select_grammar_sentence(
    conn: sqlite3.Connection,
    concept_key: str,
) -> dict[str, Any] | None:
    """Pick the best non-repeating i+1 sentence for a grammar concept."""
    cand_rows = conn.execute(
        """
        SELECT rt.id, rt.seq_index, rt.raw_text, rt.pinyin, rt.en_translation,
               rtc.role, rtc.highlight, rtc.note
        FROM ref.ref_text_concepts rtc
        JOIN ref.ref_texts rt ON rt.id = rtc.text_id
        WHERE rtc.concept_key = ?
        ORDER BY (CASE WHEN rtc.role = 'primary' THEN 0 ELSE 1 END) ASC, rt.seq_index ASC
        """,
        (concept_key,),
    ).fetchall()
    if not cand_rows:
        return None

    # Recency order of previously shown sentences for this grammar concept
    hist_rows = conn.execute(
        """
        SELECT source_text_id
        FROM exposure_events
        WHERE concept_key = ? AND skill = 'grammar'
          AND source_text_id IS NOT NULL AND source_text_id != ''
          AND event_id NOT IN (
              SELECT retracted_event_id FROM exposure_events
              WHERE event_type = 'retract' AND retracted_event_id IS NOT NULL
          )
        ORDER BY occurred_at DESC, event_id DESC
        LIMIT 30
        """,
        (concept_key,),
    ).fetchall()
    recent_rank: dict[str, int] = {}
    for rank, hr in enumerate(hist_rows):
        tid = hr["source_text_id"]
        if tid not in recent_rank:
            recent_rank[tid] = rank

    scored: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for r in cand_rows:
        tid = r["id"]
        tok_rows = conn.execute(
            """
            SELECT rtt.concept_key, css.status
            FROM ref.ref_text_tokens rtt
            LEFT JOIN concept_skill_state css
                ON css.concept_key = rtt.concept_key AND css.skill = 'reading'
            WHERE rtt.text_id = ? AND rtt.token_type = 'word' AND rtt.concept_key IS NOT NULL
            """,
            (tid,),
        ).fetchall()
        total_words = len(tok_rows)
        known_score = 0.0
        known_exact = 0
        for tr in tok_rows:
            st = tr["status"] or "unseen"
            if st in ("known", "retired"):
                known_score += 1.0
                known_exact += 1
            elif st == "learning":
                known_score += 0.5
        known_ratio = (known_score / total_words) if total_words > 0 else 1.0

        # Higher recency_priority => less recently seen (never seen = 999999)
        recency_priority = recent_rank.get(tid, 999999)
        role_rank = 0 if r["role"] == "primary" else 1
        sort_key = (
            role_rank,
            -recency_priority,
            -round(known_ratio, 3),
            r["seq_index"],
        )
        scored.append(
            (
                sort_key,
                {
                    "text_id": tid,
                    "raw_text": r["raw_text"],
                    "pinyin": r["pinyin"],
                    "en_translation": r["en_translation"],
                    "highlight": r["highlight"],
                    "note": r["note"],
                    "role": r["role"],
                    "known_ratio": round(known_ratio, 3),
                    "known_word_count": known_exact,
                    "total_word_count": total_words,
                },
            )
        )

    scored.sort(key=lambda pair: pair[0])
    chosen = scored[0][1]

    # Attach secondary grammar concepts tagged on this sentence
    sec_rows = conn.execute(
        """
        SELECT gp.concept_key, gp.title, gp.pattern, gp.stage
        FROM ref.ref_text_concepts rtc
        JOIN ref.grammar_points gp ON gp.concept_key = rtc.concept_key
        WHERE rtc.text_id = ? AND rtc.concept_key != ?
        ORDER BY gp.stage ASC, gp.concept_key ASC
        """,
        (chosen["text_id"], concept_key),
    ).fetchall()
    chosen["secondary_grammar"] = [
        {
            "concept_key": sr["concept_key"],
            "title": sr["title"],
            "pattern": sr["pattern"],
            "stage": sr["stage"],
        }
        for sr in sec_rows
    ]
    return chosen


def _hydrate_grammar_card(
    conn: sqlite3.Connection,
    concept_key: str,
    skill: str,
    queue_bucket: str,
    state_row: dict[str, Any] | None,
    card_row: dict[str, Any] | None,
    *,
    desired_retention: float = 0.9,
    maximum_interval: int = DEFAULT_MAX_INTERVAL_DAYS,
    now_utc: datetime | None = None,
) -> dict[str, Any] | None:
    gp = conn.execute(
        """
        SELECT gp.concept_key, gp.slug, gp.stage, gp.category, gp.title, gp.pattern,
               gp.summary, gp.explanation_md, gp.pitfalls_json, gp.references_json,
               gp.key_lexemes_json, gp.has_full_lesson, c.badges_json
        FROM ref.grammar_points gp
        JOIN ref.concepts c ON c.concept_key = gp.concept_key
        WHERE gp.concept_key = ?
        """,
        (concept_key,),
    ).fetchone()
    if not gp:
        return None

    sentence = _select_grammar_sentence(conn, concept_key)
    if not sentence:
        return None

    note_row = conn.execute(
        "SELECT note_md FROM user_notes WHERE concept_key = ?", (concept_key,)
    ).fetchone()

    stability = card_row["stability"] if card_row else None
    prior_fam = bool(state_row["prior_familiarity"]) if state_row else False
    previews = preview_card_intervals(
        card_row,
        prior_familiarity=prior_fam,
        desired_retention=desired_retention,
        maximum_interval=maximum_interval,
        now_utc=now_utc,
    )

    return {
        "concept_key": gp["concept_key"],
        "kind": "grammar",
        "skill": skill,
        "queue_bucket": queue_bucket,
        "prompt_type": "grammar_sentence",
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
        "badges": json.loads(gp["badges_json"]),
        "sentence": sentence,
        "note_md": note_row["note_md"] if note_row else "",
        "state": {
            "status": state_row["status"] if state_row else "unseen",
            "fsrs_state": previews["fsrs_state"],
            "mastery_score": state_row["mastery_score"] if state_row else 0.0,
            "srs_active": bool(state_row["srs_active"]) if state_row else False,
            "prior_familiarity": prior_fam,
            "exposure_count": state_row["exposure_count"] if state_row else 0,
            "reps": card_row["reps"] if card_row else 0,
            "lapses": card_row["lapses"] if card_row else 0,
            "stability": stability,
            "effective_due_at": card_row["effective_due_at"] if card_row else None,
            "suggest_retire": bool(
                stability is not None and stability >= RETIRE_SUGGEST_STABILITY_DAYS
            ),
        },
        "button_previews": previews,
        "audio_text": sentence["raw_text"],
    }


def build_study_session(
    conn: sqlite3.Connection,
    *,
    skill: str = "reading",
    track_id: str | None = None,
    stage: str | None = None,
    limit: int | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build today's full study session (due reviews, refresh cards, and daily new cards)."""
    settings = get_settings(conn)
    now = now_utc or datetime.now(timezone.utc)
    now_iso = _format_utc(now)
    day_start, day_end = compute_study_day_window(
        tz_name=settings.get("timezone", "America/Los_Angeles"),
        rollover_hour=int(settings.get("day_rollover_hour", 4)),
        now_utc=now,
    )
    day_start_iso = _format_utc(day_start)
    day_end_iso = _format_utc(day_end)

    if skill == "writing":
        daily_new_limit = int(settings.get("writing_daily_new_limit", 5))
        daily_review_limit = int(
            settings.get("writing_daily_review_limit", settings.get("daily_review_limit", 100))
        )
    elif skill == "grammar":
        daily_new_limit = int(settings.get("grammar_daily_new_limit", 1))
        daily_review_limit = int(
            settings.get("grammar_daily_review_limit", 50)
        )
    else:
        daily_new_limit = int(settings.get("daily_new_limit", 20))
        daily_review_limit = int(settings.get("daily_review_limit", 100))
    desired_retention, maximum_interval = get_scheduler_params(settings, skill)

    # Count today's active reviews & newly started cards for this skill
    reviews_today = conn.execute(
        """
        SELECT COUNT(*) FROM exposure_events
        WHERE skill = ? AND event_type IN ('srs_review', 'stroke_quiz')
          AND occurred_at >= ?
          AND event_id NOT IN (
              SELECT retracted_event_id FROM exposure_events
              WHERE event_type = 'retract' AND retracted_event_id IS NOT NULL
          )
        """,
        (skill, day_start_iso),
    ).fetchone()[0]

    # Unique cards finished today (graduated to Review due after now, or retired on a card)
    completed_today = conn.execute(
        """
        SELECT COUNT(DISTINCT e.concept_key)
        FROM exposure_events e
        JOIN concept_skill_state css
            ON css.concept_key = e.concept_key AND css.skill = e.skill
        LEFT JOIN srs_cards sc
            ON sc.concept_key = e.concept_key AND sc.skill = e.skill
        WHERE e.skill = ?
          AND (
              e.event_type IN ('srs_review', 'stroke_quiz')
              OR (
                  e.event_type = 'manual_status'
                  AND e.outcome = 'retired'
                  AND e.prompt_type != 'bulk_track_action'
              )
          )
          AND e.occurred_at >= ?
          AND e.event_id NOT IN (
              SELECT retracted_event_id FROM exposure_events
              WHERE event_type = 'retract' AND retracted_event_id IS NOT NULL
          )
          AND (
              css.status = 'retired'
              OR (sc.fsrs_state = 'review' AND (sc.effective_due_at IS NULL OR sc.effective_due_at > ?))
          )
        """,
        (skill, day_start_iso, now_iso),
    ).fetchone()[0]

    new_today = conn.execute(
        """
        SELECT COUNT(DISTINCT e.concept_key) FROM exposure_events e
        WHERE e.skill = ? AND e.event_type IN ('srs_review', 'stroke_quiz')
          AND e.occurred_at >= ?
          AND e.event_id NOT IN (
              SELECT retracted_event_id FROM exposure_events
              WHERE event_type = 'retract' AND retracted_event_id IS NOT NULL
          )
          AND NOT EXISTS (
              SELECT 1 FROM exposure_events prev
              WHERE prev.concept_key = e.concept_key AND prev.skill = e.skill
                AND prev.event_type IN ('srs_review', 'stroke_quiz')
                AND prev.occurred_at < ?
                AND prev.event_id NOT IN (
                    SELECT retracted_event_id FROM exposure_events
                    WHERE event_type = 'retract' AND retracted_event_id IS NOT NULL
                )
          )
        """,
        (skill, day_start_iso, day_start_iso),
    ).fetchone()[0]

    remaining_reviews = max(0, daily_review_limit - reviews_today)
    remaining_new = max(0, daily_new_limit - new_today)
    effective_limit = min(limit, 500) if limit is not None else min(remaining_reviews + remaining_new, 500)

    # 1. Due active SRS cards (prioritize normal learning/reviews, then prior-familiarity refresh cards).
    #    Graduated Review cards scheduled anytime before the end of the current study day appear as soon
    #    as the study day starts (Anki-style rollover), while intraday Learning/Relearning steps stay on
    #    their exact timers. Requiring last_review_at < day_start prevents a 1-day card graduated in the
    #    first hour of a 25-hour DST fall-back day from re-surfacing on the same study day.
    #    Manually queued (+ SRS) cards (status='queued', prior_familiarity=0) belong at the front of the
    #    New block rather than mixed into Due reviews.
    due_clause = """(
        sc.effective_due_at IS NULL
        OR sc.effective_due_at <= ?
        OR (
            sc.fsrs_state = 'review'
            AND sc.effective_due_at < ?
            AND (sc.last_review_at IS NULL OR sc.last_review_at < ?)
        )
    )"""
    due_params = (now_iso, day_end_iso, day_start_iso)

    due_rows = conn.execute(
        f"""
        SELECT css.*, sc.fsrs_state, sc.step, sc.stability, sc.difficulty,
               sc.fsrs_due_at, sc.effective_due_at, sc.last_review_at, sc.reps, sc.lapses
        FROM concept_skill_state css
        JOIN srs_cards sc ON sc.concept_key = css.concept_key AND sc.skill = css.skill
        WHERE css.skill = ? AND css.srs_active = 1
          AND NOT (css.status = 'queued' AND COALESCE(css.prior_familiarity, 0) = 0)
          AND {due_clause}
        ORDER BY css.prior_familiarity ASC, COALESCE(sc.effective_due_at, '') ASC
        LIMIT ?
        """,
        (skill, *due_params, min(effective_limit, remaining_reviews)),
    ).fetchall()

    cards: list[dict[str, Any]] = []
    included_keys: set[str] = set()
    if skill == "writing":
        hydrate = _hydrate_char_card
    elif skill == "grammar":
        hydrate = _hydrate_grammar_card
    else:
        hydrate = _hydrate_lexeme_card

    for row in due_rows:
        rd = dict(row)
        bucket = "refresh" if rd["prior_familiarity"] else "due"
        card = hydrate(
            conn,
            rd["concept_key"],
            skill,
            bucket,
            rd,
            rd,
            desired_retention=desired_retention,
            maximum_interval=maximum_interval,
            now_utc=now,
        )
        if card:
            cards.append(card)
            included_keys.add(rd["concept_key"])

    # 2. Fill remaining new-card slots (capped by daily_new_limit - new_today):
    #    2a. Manually queued (+ SRS) cards first, in FIFO order of when queued.
    #    2b. Unseen items from the selected curriculum track for any leftover new slots.
    active_track = track_id or (
        "ref:hsk30_chars_writing"
        if skill == "writing"
        else "ref:grammar_core"
        if skill == "grammar"
        else settings.get("active_track_id", "ref:hsk30_vocab_revised")
    )
    active_stage = stage
    new_slots = min(max(0, effective_limit - len(cards)), remaining_new)
    added_new = 0

    if new_slots > 0:
        queued_rows = conn.execute(
            """
            SELECT css.*, sc.fsrs_state, sc.step, sc.stability, sc.difficulty,
                   sc.fsrs_due_at, sc.effective_due_at, sc.last_review_at, sc.reps, sc.lapses
            FROM concept_skill_state css
            LEFT JOIN srs_cards sc ON sc.concept_key = css.concept_key AND sc.skill = css.skill
            WHERE css.skill = ? AND css.srs_active = 1
              AND css.status = 'queued' AND COALESCE(css.prior_familiarity, 0) = 0
            ORDER BY COALESCE(css.last_updated_at, '') ASC, css.concept_key ASC
            LIMIT ?
            """,
            (skill, new_slots),
        ).fetchall()

        for row in queued_rows:
            if added_new >= new_slots or len(cards) >= effective_limit:
                break
            rd = dict(row)
            ckey = rd["concept_key"]
            if ckey in included_keys:
                continue
            card = hydrate(
                conn,
                ckey,
                skill,
                "new",
                rd,
                rd if rd.get("fsrs_state") is not None else None,
                desired_retention=desired_retention,
                maximum_interval=maximum_interval,
                now_utc=now,
            )
            if card:
                cards.append(card)
                included_keys.add(ckey)
                added_new += 1

    if added_new < new_slots and active_track:
        is_user_track = active_track.startswith("usr:")
        tbl = "user_track_items" if is_user_track else "ref.curriculum_items"
        params: list[Any] = [skill, active_track]
        stage_clause = ""
        if active_stage:
            stage_clause = "AND ti.stage = ?"
            params.append(active_stage)
        params.append((new_slots - added_new) + len(included_keys))

        grammar_ready_join = (
            "JOIN ref.grammar_points gp ON gp.concept_key = ti.concept_key AND gp.has_full_lesson = 1"
            if skill == "grammar"
            else ""
        )
        new_rows = conn.execute(
            f"""
            SELECT ti.concept_key
            FROM {tbl} ti
            {grammar_ready_join}
            LEFT JOIN concept_skill_state css
                ON css.concept_key = ti.concept_key AND css.skill = ?
            WHERE ti.track_id = ? {stage_clause}
              AND (css.status IS NULL OR css.status = 'unseen')
            ORDER BY CAST(ti.stage AS INTEGER) ASC, ti.stage ASC, ti.order_index ASC
            LIMIT ?
            """,
            params,
        ).fetchall()

        for r in new_rows:
            if added_new >= new_slots or len(cards) >= effective_limit:
                break
            ckey = r["concept_key"]
            if ckey in included_keys:
                continue
            card = hydrate(
                conn,
                ckey,
                skill,
                "new",
                None,
                None,
                desired_retention=desired_retention,
                maximum_interval=maximum_interval,
                now_utc=now,
            )
            if card:
                cards.append(card)
                included_keys.add(ckey)
                added_new += 1

    # 3. Pending intraday Learning / Relearning cards due later today (after `now`, before `day_end`).
    #    Returned separately so switching tabs or reloading restores waiting timers and "Learn: N"
    #    instead of hiding unfinished learning steps behind "All Done for Today".
    learning_rows = conn.execute(
        """
        SELECT css.*, sc.fsrs_state, sc.step, sc.stability, sc.difficulty,
               sc.fsrs_due_at, sc.effective_due_at, sc.last_review_at, sc.reps, sc.lapses
        FROM concept_skill_state css
        JOIN srs_cards sc ON sc.concept_key = css.concept_key AND sc.skill = css.skill
        WHERE css.skill = ? AND css.srs_active = 1
          AND sc.fsrs_state IN ('learning', 'relearning')
          AND sc.effective_due_at IS NOT NULL
          AND sc.effective_due_at > ?
          AND sc.effective_due_at < ?
        ORDER BY sc.effective_due_at ASC
        """,
        (skill, now_iso, day_end_iso),
    ).fetchall()

    learning_cards: list[dict[str, Any]] = []
    for row in learning_rows:
        rd = dict(row)
        ckey = rd["concept_key"]
        if ckey in included_keys:
            continue
        preview_now = parse_iso_utc(rd["effective_due_at"]) if rd.get("effective_due_at") else now
        card = hydrate(
            conn,
            ckey,
            skill,
            "learning",
            rd,
            rd,
            desired_retention=desired_retention,
            maximum_interval=maximum_interval,
            now_utc=preview_now,
        )
        if card:
            learning_cards.append(card)
            included_keys.add(ckey)

    # Summary stats for UI header
    total_due = conn.execute(
        f"""
        SELECT COUNT(*) FROM concept_skill_state css
        JOIN srs_cards sc ON sc.concept_key = css.concept_key AND sc.skill = css.skill
        WHERE css.skill = ? AND css.srs_active = 1
          AND NOT (css.status = 'queued' AND COALESCE(css.prior_familiarity, 0) = 0)
          AND {due_clause}
        """,
        (skill, *due_params),
    ).fetchone()[0]

    total_refresh = conn.execute(
        f"""
        SELECT COUNT(*) FROM concept_skill_state css
        JOIN srs_cards sc ON sc.concept_key = css.concept_key AND sc.skill = css.skill
        WHERE css.skill = ? AND css.srs_active = 1 AND css.prior_familiarity = 1
          AND {due_clause}
        """,
        (skill, *due_params),
    ).fetchone()[0]

    return {
        "skill": skill,
        "track_id": active_track,
        "stage": active_stage,
        "settings": {
            "show_familiar_button": bool(settings.get("show_familiar_button", True)),
        },
        "counts": {
            "due_total": total_due,
            "refresh_due": total_refresh,
            "learning_waiting": len(learning_cards),
            "reviews_today": reviews_today,
            "completed_today": completed_today,
            "new_today": new_today,
            "daily_new_limit": daily_new_limit,
            "returned": len(cards),
        },
        "cards": cards,
        "learning_cards": learning_cards,
    }
