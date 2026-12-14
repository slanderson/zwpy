"""Deterministic event-sourced replay engine for concept_skill_state & srs_cards.

Every state update flows through append-only `exposure_events`. On ingest, we
replay the non-retracted events for the affected `(concept_key, skill)` sorted
by `(occurred_at, event_id)` using FSRS with `enable_fuzzing=False`.
"""

from __future__ import annotations

import copy
import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import fsrs

from zwpy.db import get_settings, utc_now_iso
from zwpy.engine.mastery import (
    FAMILIAR_MAX_DIFFICULTY,
    FAMILIAR_STABILITY_FLOOR_DAYS,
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

_STR_TO_STATE: dict[str, fsrs.State] = {v: k for k, v in _STATE_TO_STR.items()}

DEFAULT_MAX_INTERVAL_DAYS = 36500
DEFAULT_GRAMMAR_RETENTION = 0.96
DEFAULT_GRAMMAR_MAX_INTERVAL_DAYS = 21


def get_scheduler_params(settings: dict[str, Any], skill: str) -> tuple[float, int]:
    """Return (desired_retention, maximum_interval_days) tuned for the given skill."""
    if skill == "grammar":
        ret = float(settings.get("grammar_desired_retention", DEFAULT_GRAMMAR_RETENTION))
        max_ivl = int(
            settings.get("grammar_maximum_interval", DEFAULT_GRAMMAR_MAX_INTERVAL_DAYS)
        )
        return ret, max(1, max_ivl)
    return float(settings.get("desired_retention", 0.9)), DEFAULT_MAX_INTERVAL_DAYS


def _interval_days_for_stability(scheduler: fsrs.Scheduler, stability: float) -> int:
    """Compute whole-day interval from stability respecting scheduler desired_retention."""
    next_ivl = getattr(scheduler, "_next_interval", None)
    if callable(next_ivl):
        return max(1, int(next_ivl(stability=stability)))
    return max(1, round(stability))


def format_interval_short(delta: timedelta) -> str:
    """Format a scheduling delta concisely for button labels ('1m', '10m', '8d', '2.1mo')."""
    secs = max(0.0, delta.total_seconds())
    if secs < 60:
        return "<1m"
    if secs < 3600:
        return f"{max(1, round(secs / 60))}m"
    if secs < 86400:
        return f"{max(1, round(secs / 3600))}h"
    days = secs / 86400.0
    if days < 45:
        return f"{max(1, round(days))}d"
    if days < 365:
        months = round(days / 30.0, 1)
        s = f"{months:.1f}".rstrip("0").rstrip(".")
        return f"{s}mo"
    years = round(days / 365.0, 1)
    s = f"{years:.1f}".rstrip("0").rstrip(".")
    return f"{s}y"


def _apply_review_step(
    scheduler: fsrs.Scheduler,
    card: fsrs.Card,
    outcome: str,
    occurred_dt: datetime,
    *,
    had_prior_familiarity: bool,
    duration_ms: int | None = None,
) -> tuple[fsrs.Card, fsrs.Rating, bool, bool] | None:
    """Apply one active review outcome to an fsrs.Card.

    Returns (updated_card, rating, is_familiar, clear_prior_familiarity), or None if unknown outcome.
    Shared by replay_events() and preview_card_intervals() so previews never drift.
    """
    is_familiar = outcome == "familiar"
    rating = fsrs.Rating.Good if is_familiar else _RATING_MAP.get(outcome)
    if rating is None:
        return None

    next_card, _log = scheduler.review_card(
        copy.deepcopy(card),
        rating,
        review_datetime=occurred_dt,
        review_duration=duration_ms,
    )

    clear_prior = False
    if is_familiar:
        boosted = max(next_card.stability or 0.0, FAMILIAR_STABILITY_FLOOR_DAYS)
        base_diff = (
            next_card.difficulty
            if next_card.difficulty is not None
            else FAMILIAR_MAX_DIFFICULTY
        )
        capped_diff = min(base_diff, FAMILIAR_MAX_DIFFICULTY)
        ivl_days = _interval_days_for_stability(scheduler, boosted)
        next_card = fsrs.Card(
            card_id=next_card.card_id,
            state=fsrs.State.Review,
            step=None,
            stability=boosted,
            difficulty=capped_diff,
            due=occurred_dt + timedelta(days=ivl_days),
            last_review=occurred_dt,
        )
        clear_prior = True
    elif rating in (fsrs.Rating.Again, fsrs.Rating.Hard):
        clear_prior = True
    elif had_prior_familiarity and rating in (fsrs.Rating.Good, fsrs.Rating.Easy):
        # Fast-track rusty prior-knowledge words on first successful recall!
        target_stab = (
            PRIOR_FAMILIARITY_EASY_STABILITY_DAYS
            if rating == fsrs.Rating.Easy
            else PRIOR_FAMILIARITY_GOOD_STABILITY_DAYS
        )
        boosted = max(next_card.stability or 0.0, target_stab)
        ivl_days = _interval_days_for_stability(scheduler, boosted)
        next_card = fsrs.Card(
            card_id=next_card.card_id,
            state=fsrs.State.Review,
            step=None,
            stability=boosted,
            difficulty=next_card.difficulty,
            due=occurred_dt + timedelta(days=ivl_days),
            last_review=occurred_dt,
        )
        clear_prior = True

    return (next_card, rating, is_familiar, clear_prior)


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
    maximum_interval: int = DEFAULT_MAX_INTERVAL_DAYS,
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
        maximum_interval=maximum_interval,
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
    pre_retire_state: tuple[str, int, int, float] | None = None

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
                if state.status != "retired":
                    pre_retire_state = (
                        state.status,
                        state.srs_active,
                        state.prior_familiarity,
                        state.mastery_score,
                    )
                state.status = "retired"
                state.srs_active = 0
                state.prior_familiarity = 0
                state.mastery_score = clamp_score(max(state.mastery_score, 0.95))
            elif outcome == "unretired":
                if state.status == "retired":
                    if pre_retire_state is not None:
                        (
                            state.status,
                            state.srs_active,
                            state.prior_familiarity,
                            state.mastery_score,
                        ) = pre_retire_state
                        pre_retire_state = None
                    else:
                        state.status = "unseen"
                        state.srs_active = 0
                        state.prior_familiarity = 0
                        state.mastery_score = 0.0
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
                if state.status == "unseen" and not state.srs_active:
                    state.srs_active = 1
                    state.prior_familiarity = 0
                    state.status = "queued"
                    if card is None:
                        card = fsrs.Card(due=occurred_dt)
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
            if card is None:
                card = fsrs.Card(due=occurred_dt)

            had_prior_familiarity = bool(state.prior_familiarity == 1 and reps == 0)
            was_in_review_state = card.state == fsrs.State.Review

            step_res = _apply_review_step(
                scheduler,
                card,
                outcome,
                occurred_dt,
                had_prior_familiarity=had_prior_familiarity,
                duration_ms=ev.get("duration_ms"),
            )
            if step_res is None:
                continue

            card, rating, is_familiar, clear_prior = step_res
            reps += 1

            if rating == fsrs.Rating.Again:
                state.friction_count += 1
                if was_in_review_state:
                    lapses += 1
            if clear_prior:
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
                and (reps >= KNOWN_MIN_REPS or had_prior_familiarity or is_familiar)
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


def preview_card_intervals(
    card_data: dict[str, Any] | SrsCardProjection | None,
    *,
    prior_familiarity: bool = False,
    desired_retention: float = 0.9,
    maximum_interval: int = DEFAULT_MAX_INTERVAL_DAYS,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Simulate next intervals for Again/Hard/Good/Easy/Familiar without persisting."""
    now = now_utc or datetime.now(timezone.utc)
    scheduler = fsrs.Scheduler(
        desired_retention=desired_retention,
        maximum_interval=maximum_interval,
        enable_fuzzing=False,
    )

    if card_data is None:
        fsrs_state_str = "new"
        reps = 0
        card = fsrs.Card(due=now)
    else:
        if isinstance(card_data, SrsCardProjection):
            c_state = card_data.fsrs_state
            c_step = card_data.step
            c_stab = card_data.stability
            c_diff = card_data.difficulty
            c_due = card_data.fsrs_due_at
            c_last = card_data.last_review_at
            reps = card_data.reps
        else:
            c_state = card_data.get("fsrs_state") or "new"
            c_step = card_data.get("step")
            c_stab = card_data.get("stability")
            c_diff = card_data.get("difficulty")
            c_due = card_data.get("fsrs_due_at")
            c_last = card_data.get("last_review_at")
            reps = int(card_data.get("reps") or 0)

        if reps == 0 and c_stab is None:
            fsrs_state_str = "new"
            card = fsrs.Card(due=now)
        else:
            fsrs_state_str = c_state
            st_enum = _STR_TO_STATE.get(c_state, fsrs.State.Learning)
            step_val = None if st_enum == fsrs.State.Review else (c_step if c_step is not None else 0)
            card = fsrs.Card(
                state=st_enum,
                step=step_val,
                stability=c_stab,
                difficulty=c_diff,
                due=parse_iso_utc(c_due) if c_due else now,
                last_review=parse_iso_utc(c_last) if c_last else None,
            )

    had_prior = bool(prior_familiarity and reps == 0)
    is_learning = fsrs_state_str in ("new", "learning", "relearning")

    out: dict[str, Any] = {
        "is_learning": is_learning,
        "fsrs_state": fsrs_state_str,
    }
    for outcome in ("again", "hard", "good", "easy", "familiar"):
        step_res = _apply_review_step(
            scheduler,
            card,
            outcome,
            now,
            had_prior_familiarity=had_prior,
        )
        if step_res is None:
            continue
        next_card, _rating, _is_fam, _clear = step_res
        delta = (next_card.due - now) if next_card.due else timedelta(0)
        out[outcome] = {
            "label": format_interval_short(delta),
            "seconds": max(0, int(round(delta.total_seconds()))),
            "graduates": bool(is_learning and next_card.state == fsrs.State.Review),
            "next_state": _STATE_TO_STR.get(next_card.state, "learning"),
        }
    return out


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
    maximum_interval: int | None = None,
) -> ReplayResult:
    """Load all events for (concept_key, skill), replay deterministically, and persist projections."""
    if desired_retention is None or maximum_interval is None:
        s_ret, s_max = get_scheduler_params(get_settings(conn), skill)
        if desired_retention is None:
            desired_retention = s_ret
        if maximum_interval is None:
            maximum_interval = s_max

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
        concept_key,
        skill,
        events,
        desired_retention=desired_retention,
        maximum_interval=maximum_interval,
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
    settings = get_settings(conn)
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

        results = []
        for ckey, sk in affected_pairs:
            ret, max_ivl = get_scheduler_params(settings, sk)
            results.append(
                recompute_concept_skill(
                    conn, ckey, sk, desired_retention=ret, maximum_interval=max_ivl
                )
            )

    return results


def replay_all(conn: sqlite3.Connection) -> int:
    """Recompute every (concept_key, skill) projection in user.db from scratch."""
    settings = get_settings(conn)
    pairs = conn.execute(
        "SELECT DISTINCT concept_key, skill FROM exposure_events"
    ).fetchall()
    with conn:
        conn.execute("DELETE FROM concept_skill_state")
        conn.execute("DELETE FROM srs_cards")
        for row in pairs:
            ret, max_ivl = get_scheduler_params(settings, row["skill"])
            recompute_concept_skill(
                conn,
                row["concept_key"],
                row["skill"],
                desired_retention=ret,
                maximum_interval=max_ivl,
            )
    return len(pairs)
