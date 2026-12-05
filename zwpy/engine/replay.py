"""Deterministic event-sourced replay engine for concept_skill_state & srs_cards.

Every state update flows through append-only `exposure_events`. On ingest, we
replay the non-retracted events for the affected `(concept_key, skill)` sorted
by `(occurred_at, event_id)` using FSRS with `enable_fuzzing=False`.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import fsrs

from zwpy.db import get_settings, utc_now_iso
from zwpy.engine.mastery import (
    KNOWN_MIN_REPS,
    KNOWN_MIN_STABILITY_DAYS,
    PASSIVE_MASTERY_BOOST,
    PASSIVE_MAX_SNOOZE_FROM_FSRS_DAYS,
    PASSIVE_SNOOZE_DAYS,
    PRIOR_FAMILIARITY_EASY_STABILITY_DAYS,
    PRIOR_FAMILIARITY_GOOD_STABILITY_DAYS,
    RATING_MASTERY_TARGET,
    REENTRY_INITIAL_STABILITY_DAYS,
    clamp_score,
    compute_mastery_from_stability,
)

# Canonical valid values (validated in Python rather than brittle SQLite CHECKs)
VALID_SKILLS = {"reading", "listening", "writing", "recall", "grammar", "char_reading"}
VALID_EVENT_TYPES = {
    "srs_review",
    "stroke_quiz",
    "context_seen",
    "flagged_unknown",
    "manual_status",
    "retract",
    "dict_lookup",
}

_RATING_MAP: dict[str, fsrs.Rating] = {
    "again": fsrs.Rating.Again,
    "1": fsrs.Rating.Again,
    "fail": fsrs.Rating.Again,
    "hard": fsrs.Rating.Hard,
    "2": fsrs.Rating.Hard,
    "pass_hints": fsrs.Rating.Hard,
    "good": fsrs.Rating.Good,
    "3": fsrs.Rating.Good,
    "pass": fsrs.Rating.Good,
    "easy": fsrs.Rating.Easy,
    "4": fsrs.Rating.Easy,
    "pass_clean": fsrs.Rating.Easy,
}

_STATE_TO_STR: dict[fsrs.State, str] = {
    fsrs.State.Learning: "learning",
    fsrs.State.Review: "review",
    fsrs.State.Relearning: "relearning",
}


def parse_iso_utc(ts: str) -> datetime:
    """Parse ISO-8601 UTC string ('...Z' or '+00:00') into aware UTC datetime."""
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class SkillStateProjection:
    concept_key: str
    skill: str
    status: str = "unseen"
    mastery_score: float = 0.0
    srs_active: int = 0
    prior_familiarity: int = 0
    exposure_count: int = 0
    friction_count: int = 0
    last_exposed_at: str | None = None
    last_updated_at: str = ""


@dataclass
class SrsCardProjection:
    concept_key: str
    skill: str
    fsrs_state: str = "new"
    step: int | None = 0
    stability: float | None = None
    difficulty: float | None = None
    fsrs_due_at: str | None = None
    effective_due_at: str | None = None
    last_review_at: str | None = None
    reps: int = 0
    lapses: int = 0


@dataclass
class ReplayResult:
    state: SkillStateProjection
    card: SrsCardProjection | None


def replay_events(
    concept_key: str,
    skill: str,
    events: list[dict[str, Any]],
    *,
    desired_retention: float = 0.9,
) -> ReplayResult:
    """Pure, deterministic replay of raw events for one (concept_key, skill)."""
    # 1. Identify retracted events (support retracting a retract cleanly in order)
    ordered = sorted(events, key=lambda e: (e["occurred_at"], e["event_id"]))
    retracted_ids: set[str] = set()
    for ev in ordered:
        if ev["event_type"] == "retract" and ev.get("retracted_event_id"):
            retracted_ids.add(ev["retracted_event_id"])

    active_events = [
        ev
        for ev in ordered
        if ev["event_type"] != "retract" and ev["event_id"] not in retracted_ids
    ]

    scheduler = fsrs.Scheduler(
        desired_retention=desired_retention,
        enable_fuzzing=False,
    )

    state = SkillStateProjection(
        concept_key=concept_key,
        skill=skill,
        last_updated_at=utc_now_iso(),
    )

    card: fsrs.Card | None = None
    effective_due: datetime | None = None
    reps = 0
    lapses = 0
    seen_passive_contexts: set[str] = set()

    for ev in active_events:
        etype = ev["event_type"]
        outcome = (ev.get("outcome") or "").strip().lower()
        occurred_str = ev["occurred_at"]
        occurred_dt = parse_iso_utc(occurred_str)
        raw_meta = ev.get("meta_json") or "{}"
        meta = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})

        # Rule: Dictionary lookups are strictly neutral (weight 0).
        if etype == "dict_lookup":
            continue

        if etype == "manual_status":
            if outcome == "retired":
                state.status = "retired"
                state.srs_active = 0
                state.prior_familiarity = 0
                state.mastery_score = clamp_score(max(state.mastery_score, 0.95))
            elif outcome == "known":
                state.status = "known"
                state.srs_active = 0
                state.prior_familiarity = 0
                state.mastery_score = clamp_score(max(state.mastery_score, 0.85))
            elif outcome == "refresh" or meta.get("prior_familiarity"):
                state.prior_familiarity = 1
                state.srs_active = 1
                if state.status in ("unseen", "retired", "known"):
                    state.status = "queued"
                state.mastery_score = clamp_score(max(state.mastery_score, 0.55))
                if card is None:
                    card = fsrs.Card(due=occurred_dt)
                effective_due = occurred_dt
            elif outcome == "queued":
                state.srs_active = 1
                if state.status in ("unseen", "retired", "known"):
                    state.status = "queued"
                if card is None:
                    card = fsrs.Card(due=occurred_dt)
                if effective_due is None or state.status == "queued":
                    effective_due = occurred_dt
            elif outcome == "unseen":
                state.status = "unseen"
                state.srs_active = 0
                state.prior_familiarity = 0
            state.last_updated_at = occurred_str
            continue

        if etype == "flagged_unknown":
            was_retired = state.status in ("retired", "known") and state.srs_active == 0
            state.friction_count += 1
            state.srs_active = 1
            state.prior_familiarity = 0
            state.status = "learning"
            state.last_exposed_at = occurred_str
            state.last_updated_at = occurred_str
            state.mastery_score = clamp_score(min(state.mastery_score, 0.35))

            if was_retired or card is not None:
                # Re-entry rule: treat retired -> flagged_unknown as relearning lapse,
                # never feeding a massive overdue interval into FSRS.
                lapses += 1
                prev_diff = card.difficulty if (card and card.difficulty is not None) else 5.0
                card = fsrs.Card(
                    state=fsrs.State.Relearning,
                    step=0,
                    stability=REENTRY_INITIAL_STABILITY_DAYS,
                    difficulty=min(10.0, prev_diff + 0.5),
                    due=occurred_dt,
                    last_review=occurred_dt,
                )
            else:
                card = fsrs.Card(due=occurred_dt)
            effective_due = occurred_dt
            continue

        if etype == "context_seen":
            dedup_key = ev.get("source_text_id") or occurred_str[:10]
            if dedup_key in seen_passive_contexts:
                continue
            seen_passive_contexts.add(dedup_key)
            state.exposure_count += 1
            state.last_exposed_at = occurred_str
            state.last_updated_at = occurred_str
            state.mastery_score = clamp_score(state.mastery_score + PASSIVE_MASTERY_BOOST)
            # Soft-snooze effective_due_at WITHOUT touching FSRS card parameters
            if state.srs_active == 1 and card is not None and card.due is not None:
                base_due = effective_due or card.due
                snoozed = max(base_due, occurred_dt) + timedelta(days=PASSIVE_SNOOZE_DAYS)
                max_due = card.due + timedelta(days=PASSIVE_MAX_SNOOZE_FROM_FSRS_DAYS)
                effective_due = min(snoozed, max_due)
            continue

        if etype in ("srs_review", "stroke_quiz"):
            rating = _RATING_MAP.get(outcome)
            if rating is None:
                continue

            if card is None:
                card = fsrs.Card(due=occurred_dt)

            had_prior_familiarity = bool(state.prior_familiarity == 1 and reps == 0)
            was_review_before = reps > 0

            # Run deterministic FSRS step
            card, _log = scheduler.review_card(
                card,
                rating,
                review_datetime=occurred_dt,
                review_duration=ev.get("duration_ms"),
            )
            reps += 1

            if rating == fsrs.Rating.Again:
                state.friction_count += 1
                if was_review_before:
                    lapses += 1
                state.prior_familiarity = 0
            elif rating == fsrs.Rating.Hard:
                state.prior_familiarity = 0
            elif had_prior_familiarity and rating in (fsrs.Rating.Good, fsrs.Rating.Easy):
                # Fast-track rusty prior-knowledge words on first successful recall!
                target_stab = (
                    PRIOR_FAMILIARITY_EASY_STABILITY_DAYS
                    if rating == fsrs.Rating.Easy
                    else PRIOR_FAMILIARITY_GOOD_STABILITY_DAYS
                )
                boosted = max(card.stability or 0.0, target_stab)
                card = fsrs.Card(
                    card_id=card.card_id,
                    state=fsrs.State.Review,
                    step=None,
                    stability=boosted,
                    difficulty=card.difficulty,
                    due=occurred_dt + timedelta(days=round(boosted)),
                    last_review=occurred_dt,
                )
                state.prior_familiarity = 0

            state.srs_active = 1
            state.exposure_count += 1
            state.last_exposed_at = occurred_str
            state.last_updated_at = occurred_str
            effective_due = card.due

            # Update mastery_score and learning -> known status
            fallback_target = RATING_MASTERY_TARGET.get(
                rating.name.lower(), state.mastery_score
            )
            state.mastery_score = compute_mastery_from_stability(
                card.stability, fallback_target
            )

            if (
                rating in (fsrs.Rating.Good, fsrs.Rating.Easy)
                and (card.stability or 0.0) >= KNOWN_MIN_STABILITY_DAYS
                and (reps >= KNOWN_MIN_REPS or had_prior_familiarity)
            ):
                state.status = "known"
            else:
                state.status = "learning"

    card_proj: SrsCardProjection | None = None
    if card is not None:
        card_proj = SrsCardProjection(
            concept_key=concept_key,
            skill=skill,
            fsrs_state=_STATE_TO_STR.get(card.state, "learning"),
            step=card.step,
            stability=card.stability,
            difficulty=card.difficulty,
            fsrs_due_at=format_iso_utc(card.due),
            effective_due_at=format_iso_utc(effective_due or card.due),
            last_review_at=format_iso_utc(card.last_review),
            reps=reps,
            lapses=lapses,
        )

    return ReplayResult(state=state, card=card_proj)


def _save_projection(conn: sqlite3.Connection, result: ReplayResult) -> None:
    st = result.state
    if (
        st.status == "unseen"
        and st.srs_active == 0
        and st.exposure_count == 0
        and st.friction_count == 0
        and result.card is None
    ):
        conn.execute(
            "DELETE FROM concept_skill_state WHERE concept_key = ? AND skill = ?",
            (st.concept_key, st.skill),
        )
        conn.execute(
            "DELETE FROM srs_cards WHERE concept_key = ? AND skill = ?",
            (st.concept_key, st.skill),
        )
        return

    conn.execute(
        """
        INSERT INTO concept_skill_state
            (concept_key, skill, status, mastery_score, srs_active, prior_familiarity,
             exposure_count, friction_count, last_exposed_at, last_updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(concept_key, skill) DO UPDATE SET
            status = excluded.status,
            mastery_score = excluded.mastery_score,
            srs_active = excluded.srs_active,
            prior_familiarity = excluded.prior_familiarity,
            exposure_count = excluded.exposure_count,
            friction_count = excluded.friction_count,
            last_exposed_at = excluded.last_exposed_at,
            last_updated_at = excluded.last_updated_at
        """,
        (
            st.concept_key,
            st.skill,
            st.status,
            st.mastery_score,
            st.srs_active,
            st.prior_familiarity,
            st.exposure_count,
            st.friction_count,
            st.last_exposed_at,
            st.last_updated_at,
        ),
    )

    if result.card is not None:
        c = result.card
        conn.execute(
            """
            INSERT INTO srs_cards
                (concept_key, skill, fsrs_state, step, stability, difficulty,
                 fsrs_due_at, effective_due_at, last_review_at, reps, lapses)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(concept_key, skill) DO UPDATE SET
                fsrs_state = excluded.fsrs_state,
                step = excluded.step,
                stability = excluded.stability,
                difficulty = excluded.difficulty,
                fsrs_due_at = excluded.fsrs_due_at,
                effective_due_at = excluded.effective_due_at,
                last_review_at = excluded.last_review_at,
                reps = excluded.reps,
                lapses = excluded.lapses
            """,
            (
                c.concept_key,
                c.skill,
                c.fsrs_state,
                c.step,
                c.stability,
                c.difficulty,
                c.fsrs_due_at,
                c.effective_due_at,
                c.last_review_at,
                c.reps,
                c.lapses,
            ),
        )
    else:
        conn.execute(
            "DELETE FROM srs_cards WHERE concept_key = ? AND skill = ?",
            (st.concept_key, st.skill),
        )


def recompute_concept_skill(
    conn: sqlite3.Connection,
    concept_key: str,
    skill: str,
    *,
    desired_retention: float | None = None,
) -> ReplayResult:
    """Load all events for (concept_key, skill), replay deterministically, and persist projections."""
    if desired_retention is None:
        desired_retention = float(get_settings(conn).get("desired_retention", 0.9))

    rows = conn.execute(
        """
        SELECT event_id, concept_key, skill, event_type, prompt_type, outcome,
               source_text_id, duration_ms, retracted_event_id, meta_json, occurred_at
        FROM exposure_events
        WHERE concept_key = ? AND skill = ?
        ORDER BY occurred_at ASC, event_id ASC
        """,
        (concept_key, skill),
    ).fetchall()
    events = [dict(r) for r in rows]
    result = replay_events(
        concept_key, skill, events, desired_retention=desired_retention
    )
    _save_projection(conn, result)
    return result


def ingest_events_batch(
    conn: sqlite3.Connection,
    events: list[dict[str, Any]],
) -> list[ReplayResult]:
    """Idempotently insert exposure_events (INSERT OR IGNORE) and recompute affected pairs."""
    if not events:
        return []

    now = utc_now_iso()
    desired_retention = float(get_settings(conn).get("desired_retention", 0.9))
    affected_pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()

    with conn:
        for ev in events:
            event_id = ev.get("event_id") or str(uuid.uuid4())
            concept_key = ev["concept_key"]
            skill = ev["skill"]
            event_type = ev["event_type"]
            if skill not in VALID_SKILLS:
                raise ValueError(f"Invalid skill: {skill!r}")
            if event_type not in VALID_EVENT_TYPES:
                raise ValueError(f"Invalid event_type: {event_type!r}")

            meta = ev.get("meta")
            if meta is None:
                meta_json = ev.get("meta_json") or "{}"
            else:
                meta_json = json.dumps(meta, ensure_ascii=False)

            occurred_at = ev.get("occurred_at") or now
            conn.execute(
                """
                INSERT OR IGNORE INTO exposure_events
                    (event_id, concept_key, skill, event_type, prompt_type, outcome,
                     source_text_id, duration_ms, retracted_event_id, meta_json, occurred_at, received_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    concept_key,
                    skill,
                    event_type,
                    ev.get("prompt_type") or "",
                    ev.get("outcome") or "",
                    ev.get("source_text_id"),
                    ev.get("duration_ms"),
                    ev.get("retracted_event_id"),
                    meta_json,
                    occurred_at,
                    now,
                ),
            )
            pair = (concept_key, skill)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                affected_pairs.append(pair)

        results = [
            recompute_concept_skill(
                conn, ckey, sk, desired_retention=desired_retention
            )
            for ckey, sk in affected_pairs
        ]

    return results


def replay_all(conn: sqlite3.Connection) -> int:
    """Recompute every (concept_key, skill) projection in user.db from scratch."""
    desired_retention = float(get_settings(conn).get("desired_retention", 0.9))
    pairs = conn.execute(
        "SELECT DISTINCT concept_key, skill FROM exposure_events"
    ).fetchall()
    with conn:
        conn.execute("DELETE FROM concept_skill_state")
        conn.execute("DELETE FROM srs_cards")
        for row in pairs:
            recompute_concept_skill(
                conn, row["concept_key"], row["skill"], desired_retention=desired_retention
            )
    return len(pairs)
