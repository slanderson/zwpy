"""Unit tests for study-day rollover due-card visibility and session building."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from zwpy.db import open_user_db, update_settings
from zwpy.engine.replay import ingest_events_batch
from zwpy.engine.session import build_study_session
from zwpy.etl.build_ref import _create_schema

LA = ZoneInfo("America/Los_Angeles")


def _make_test_db(tmp_path: Path) -> sqlite3.Connection:
    ref_path = tmp_path / "ref.db"
    ref_conn = sqlite3.connect(str(ref_path))
    _create_schema(ref_conn)

    lexemes = [
        ("lex:今天|今天|jin1 tian1", "今天", "今天", "jin1 tian1", "jīntiān", "today"),
        ("lex:明天|明天|ming2 tian1", "明天", "明天", "ming2 tian1", "míngtiān", "tomorrow"),
        ("lex:昨天|昨天|zuo2 tian1", "昨天", "昨天", "zuo2 tian1", "zuótiān", "yesterday"),
        ("lex:学习|學習|xue2 xi2", "学习", "學習", "xue2 xi2", "xuéxí", "to study"),
    ]
    for idx, (ckey, simp, trad, pnum, pmark, gloss) in enumerate(lexemes, start=1):
        ref_conn.execute(
            "INSERT INTO concepts (concept_key, kind, display, primary_pinyin, badges_json, sort_rank) "
            "VALUES (?, 'lexeme', ?, ?, '[]', ?)",
            (ckey, simp, pmark, idx),
        )
        ref_conn.execute(
            """
            INSERT INTO lexemes
                (concept_key, simplified, traditional, pinyin_num, pinyin_marked,
                 pinyin_plain, pinyin_spaced, definitions_json, senses_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]')
            """,
            (ckey, simp, trad, pnum, pmark, pnum, pnum, json.dumps([gloss])),
        )
        ref_conn.execute(
            "INSERT INTO curriculum_items (track_id, stage, order_index, concept_key, target_skill) "
            "VALUES ('ref:hsk30_vocab_revised', '1', ?, ?, 'reading')",
            (idx, ckey),
        )

    ref_conn.execute(
        "INSERT INTO concepts (concept_key, kind, display, primary_pinyin, badges_json, sort_rank) "
        "VALUES ('char:日', 'char', '日', 'rì', '[]', 1)"
    )
    ref_conn.execute(
        "INSERT INTO characters (concept_key, char, stroke_count, etymology_json) "
        "VALUES ('char:日', '日', 4, ?)",
        (json.dumps({"definition": "sun; day"}),),
    )
    ref_conn.execute(
        "INSERT INTO curriculum_items (track_id, stage, order_index, concept_key, target_skill) "
        "VALUES ('ref:hsk30_chars_writing', '1', 1, 'char:日', 'writing')"
    )

    ref_conn.commit()
    ref_conn.close()

    conn = open_user_db(tmp_path / "user.db", attach_ref=True, ref_path=ref_path)
    update_settings(conn, {"timezone": "America/Los_Angeles", "day_rollover_hour": 4, "daily_new_limit": 0})
    return conn


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=LA).astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_review_card_due_later_today_appears_at_day_start(tmp_path: Path):
    conn = _make_test_db(tmp_path)
    k_today_evening = "lex:今天|今天|jin1 tian1"
    k_tomorrow_morning = "lex:明天|明天|ming2 tian1"

    # Seed two graduated Review cards reviewed on Dec 12 at 21:00 LA:
    # - k_today_evening due Dec 14 at 21:00 LA (later on the Dec 14 study day)
    # - k_tomorrow_morning due Dec 15 at 04:00 LA (exactly next study day's rollover -> NOT due Dec 14)
    for ckey, due_dt in [
        (k_today_evening, _utc(2026, 12, 14, 21, 0)),
        (k_tomorrow_morning, _utc(2026, 12, 15, 4, 0)),
    ]:
        last_rev = _iso(_utc(2026, 12, 12, 21, 0))
        due_iso = _iso(due_dt)
        conn.execute(
            """
            INSERT INTO concept_skill_state
                (concept_key, skill, status, mastery_score, srs_active, prior_familiarity,
                 exposure_count, friction_count, last_exposed_at, last_updated_at)
            VALUES (?, 'reading', 'learning', 0.5, 1, 0, 2, 0, ?, ?)
            """,
            (ckey, last_rev, last_rev),
        )
        conn.execute(
            """
            INSERT INTO srs_cards
                (concept_key, skill, fsrs_state, step, stability, difficulty,
                 fsrs_due_at, effective_due_at, last_review_at, reps, lapses)
            VALUES (?, 'reading', 'review', NULL, 2.0, 5.0, ?, ?, ?, 2, 0)
            """,
            (ckey, due_iso, due_iso, last_rev),
        )
    conn.commit()

    # Dec 14 at 03:59 LA is STILL the Dec 13 study day (day_end = Dec 14 04:00 LA) -> neither due
    sess_before_rollover = build_study_session(conn, skill="reading", now_utc=_utc(2026, 12, 14, 3, 59))
    assert sess_before_rollover["counts"]["due_total"] == 0
    assert sess_before_rollover["cards"] == []

    # Dec 14 at 04:00 LA (study day starts!) -> k_today_evening appears immediately, k_tomorrow_morning does not
    sess_day_start = build_study_session(conn, skill="reading", now_utc=_utc(2026, 12, 14, 4, 0))
    assert sess_day_start["counts"]["due_total"] == 1
    assert [c["concept_key"] for c in sess_day_start["cards"]] == [k_today_evening]

    # Dec 14 at 08:00 LA (morning study) -> still due; once reviewed Good, it leaves today's queue
    review_time = _utc(2026, 12, 14, 8, 0)
    ingest_events_batch(
        conn,
        [
            {
                "event_id": "rev-1",
                "concept_key": k_today_evening,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "good",
                "occurred_at": _iso(_utc(2026, 12, 12, 20, 50)),
            },
            {
                "event_id": "rev-2",
                "concept_key": k_today_evening,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "good",
                "occurred_at": _iso(_utc(2026, 12, 12, 21, 0)),
            },
            {
                "event_id": "rev-3",
                "concept_key": k_today_evening,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "good",
                "occurred_at": _iso(review_time),
            },
        ],
    )

    sess_after_review = build_study_session(conn, skill="reading", now_utc=_utc(2026, 12, 14, 8, 5))
    assert sess_after_review["counts"]["due_total"] == 0
    assert sess_after_review["counts"]["completed_today"] == 1
    assert sess_after_review["cards"] == []

    # Dec 15 at 04:00 LA -> k_tomorrow_morning (due exactly at 04:00 LA) is now due!
    sess_next_day = build_study_session(conn, skill="reading", now_utc=_utc(2026, 12, 15, 4, 0))
    assert sess_next_day["counts"]["due_total"] == 1
    assert [c["concept_key"] for c in sess_next_day["cards"]] == [k_tomorrow_morning]
    conn.close()


def test_intraday_learning_cards_still_respect_exact_due_time(tmp_path: Path):
    conn = _make_test_db(tmp_path)
    ckey = "lex:学习|學習|xue2 xi2"

    # First Good on a new card at 08:00 LA -> Learning state, due at 08:10 LA
    ingest_events_batch(
        conn,
        [
            {
                "event_id": "learn-1",
                "concept_key": ckey,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "good",
                "occurred_at": _iso(_utc(2026, 12, 14, 8, 0)),
            }
        ],
    )

    # At 08:01 LA, the 10-minute learning card must NOT be pulled early into `cards` (due queue),
    # but MUST be returned in `learning_cards` so tab switches / reloads restore its countdown timer.
    sess_early = build_study_session(conn, skill="reading", now_utc=_utc(2026, 12, 14, 8, 1))
    assert sess_early["counts"]["due_total"] == 0
    assert sess_early["cards"] == []
    assert sess_early["counts"]["learning_waiting"] == 1
    assert [c["concept_key"] for c in sess_early["learning_cards"]] == [ckey]
    assert sess_early["learning_cards"][0]["queue_bucket"] == "learning"
    assert sess_early["learning_cards"][0]["state"]["effective_due_at"] == _iso(
        _utc(2026, 12, 14, 8, 10)
    )

    # At 08:10 LA, once the 10-minute step elapses, it IS due in `cards` (not waiting)
    sess_ready = build_study_session(conn, skill="reading", now_utc=_utc(2026, 12, 14, 8, 10))
    assert sess_ready["counts"]["due_total"] == 1
    assert [c["concept_key"] for c in sess_ready["cards"]] == [ckey]
    assert sess_ready["counts"]["learning_waiting"] == 0
    assert sess_ready["learning_cards"] == []
    conn.close()


def test_dst_fallback_25_hour_day_does_not_resurface_same_day_1d_card(tmp_path: Path):
    """On a 25-hour DST fall-back day (2026-10-31 04:00 PDT -> 2026-11-01 04:00 PST),
    a 1-day review card graduated at 04:30 PDT has due = 2026-11-01 03:30 PST (< day_end).
    It must NOT reappear on the Oct 31 study day, and MUST appear after Nov 1 04:00 PST.
    """
    conn = _make_test_db(tmp_path)
    ckey = "lex:昨天|昨天|zuo2 tian1"

    # 2026-10-31 04:30 PDT is 11:30 UTC; +24h = 2026-11-01 11:30 UTC = 2026-11-01 03:30 PST
    last_rev_utc = datetime(2026, 10, 31, 11, 30, tzinfo=timezone.utc)
    due_utc = datetime(2026, 11, 1, 11, 30, tzinfo=timezone.utc)
    conn.execute(
        """
        INSERT INTO concept_skill_state
            (concept_key, skill, status, mastery_score, srs_active, prior_familiarity,
             exposure_count, friction_count, last_exposed_at, last_updated_at)
        VALUES (?, 'reading', 'learning', 0.5, 1, 0, 2, 0, ?, ?)
        """,
        (ckey, _iso(last_rev_utc), _iso(last_rev_utc)),
    )
    conn.execute(
        """
        INSERT INTO srs_cards
            (concept_key, skill, fsrs_state, step, stability, difficulty,
             fsrs_due_at, effective_due_at, last_review_at, reps, lapses)
        VALUES (?, 'reading', 'review', NULL, 1.0, 5.0, ?, ?, ?, 2, 0)
        """,
        (ckey, _iso(due_utc), _iso(due_utc), _iso(last_rev_utc)),
    )
    conn.commit()

    # Same study day (Oct 31 05:00 PDT = 12:00 UTC): must NOT reappear
    sess_same_day = build_study_session(
        conn, skill="reading", now_utc=datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)
    )
    assert sess_same_day["counts"]["due_total"] == 0
    assert sess_same_day["cards"] == []

    # Next study day (Nov 1 04:00 PST = 12:00 UTC): MUST appear
    sess_next_day = build_study_session(
        conn, skill="reading", now_utc=datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    )
    assert sess_next_day["counts"]["due_total"] == 1
    assert [c["concept_key"] for c in sess_next_day["cards"]] == [ckey]
    conn.close()


def test_writing_skill_also_uses_study_day_rollover_for_due_cards(tmp_path: Path):
    conn = _make_test_db(tmp_path)
    update_settings(conn, {"writing_daily_new_limit": 0})
    ckey = "char:日"

    last_rev = _iso(_utc(2026, 12, 12, 22, 0))
    due_iso = _iso(_utc(2026, 12, 14, 22, 0))
    conn.execute(
        """
        INSERT INTO concept_skill_state
            (concept_key, skill, status, mastery_score, srs_active, prior_familiarity,
             exposure_count, friction_count, last_exposed_at, last_updated_at)
        VALUES (?, 'writing', 'learning', 0.5, 1, 0, 2, 0, ?, ?)
        """,
        (ckey, last_rev, last_rev),
    )
    conn.execute(
        """
        INSERT INTO srs_cards
            (concept_key, skill, fsrs_state, step, stability, difficulty,
             fsrs_due_at, effective_due_at, last_review_at, reps, lapses)
        VALUES (?, 'writing', 'review', NULL, 2.0, 5.0, ?, ?, ?, 2, 0)
        """,
        (ckey, due_iso, due_iso, last_rev),
    )
    conn.commit()

    sess_morning = build_study_session(conn, skill="writing", now_utc=_utc(2026, 12, 14, 7, 30))
    assert sess_morning["counts"]["due_total"] == 1
    assert [c["concept_key"] for c in sess_morning["cards"]] == [ckey]
    conn.close()
