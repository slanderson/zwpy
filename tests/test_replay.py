"""Tests for deterministic event replay, FSRS isolation, undo, and prior-familiarity."""

from pathlib import Path

from zwpy.db import open_user_db
from zwpy.engine.mastery import (
    PRIOR_FAMILIARITY_EASY_STABILITY_DAYS,
    PRIOR_FAMILIARITY_GOOD_STABILITY_DAYS,
    REENTRY_INITIAL_STABILITY_DAYS,
)
from zwpy.engine.replay import ingest_events_batch, replay_all, replay_events

KEY = "lex:图书馆|圖書館|tu2 shu1 guan3"


def test_dict_lookup_is_strictly_neutral():
    events = [
        {
            "event_id": "e1",
            "concept_key": KEY,
            "skill": "reading",
            "event_type": "dict_lookup",
            "outcome": "",
            "occurred_at": "2026-12-04T08:00:00Z",
        }
    ]
    res = replay_events(KEY, "reading", events)
    assert res.state.status == "unseen"
    assert res.state.mastery_score == 0.0
    assert res.state.friction_count == 0
    assert res.state.exposure_count == 0
    assert res.card is None


def test_idempotent_ingest_and_out_of_order_determinism(tmp_path: Path):
    conn1 = open_user_db(tmp_path / "u1.db", attach_ref=False)
    conn2 = open_user_db(tmp_path / "u2.db", attach_ref=False)

    ev_a = {
        "event_id": "ev-a",
        "concept_key": KEY,
        "skill": "reading",
        "event_type": "srs_review",
        "outcome": "good",
        "occurred_at": "2026-12-01T08:00:00Z",
    }
    ev_b = {
        "event_id": "ev-b",
        "concept_key": KEY,
        "skill": "reading",
        "event_type": "srs_review",
        "outcome": "easy",
        "occurred_at": "2026-12-03T08:00:00Z",
    }

    # In-order + duplicate retry
    r1 = ingest_events_batch(conn1, [ev_a, ev_b, ev_a])[0]
    # Out-of-order arrival
    r2 = ingest_events_batch(conn2, [ev_b, ev_a])[0]

    assert r1.state.status == r2.state.status
    assert r1.state.mastery_score == r2.state.mastery_score
    assert r1.card is not None and r2.card is not None
    assert r1.card.stability == r2.card.stability
    assert r1.card.difficulty == r2.card.difficulty
    assert r1.card.fsrs_due_at == r2.card.fsrs_due_at
    assert r1.card.reps == 2

    # Full replay_all reproduces identical projection
    assert replay_all(conn1) == 1
    row = conn1.execute(
        "SELECT stability, fsrs_due_at, reps FROM srs_cards WHERE concept_key = ?", (KEY,)
    ).fetchone()
    assert row["stability"] == r1.card.stability
    assert row["fsrs_due_at"] == r1.card.fsrs_due_at
    assert row["reps"] == 2
    conn1.close()
    conn2.close()


def test_undo_via_retract_restores_previous_state(tmp_path: Path):
    conn = open_user_db(tmp_path / "undo.db", attach_ref=False)
    r_before = ingest_events_batch(
        conn,
        [
            {
                "event_id": "e1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "good",
                "occurred_at": "2026-12-01T08:00:00Z",
            }
        ],
    )[0]

    ingest_events_batch(
        conn,
        [
            {
                "event_id": "e2",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "again",
                "occurred_at": "2026-12-02T08:00:00Z",
            }
        ],
    )
    r_after_undo = ingest_events_batch(
        conn,
        [
            {
                "event_id": "e3",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "retract",
                "retracted_event_id": "e2",
                "outcome": "undo",
                "occurred_at": "2026-12-02T08:01:00Z",
            }
        ],
    )[0]

    assert r_after_undo.card is not None and r_before.card is not None
    assert r_after_undo.card.reps == 1
    assert r_after_undo.card.lapses == 0
    assert r_after_undo.card.stability == r_before.card.stability
    assert r_after_undo.state.friction_count == 0
    conn.close()


def test_prior_familiarity_fast_tracks_good_and_easy_but_not_again():
    # Good -> jumps to >= 21d
    res_good = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "e1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "manual_status",
                "outcome": "refresh",
                "meta_json": '{"prior_familiarity": true}',
                "occurred_at": "2026-12-01T08:00:00Z",
            },
            {
                "event_id": "e2",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "good",
                "occurred_at": "2026-12-01T08:05:00Z",
            },
        ],
    )
    assert res_good.card is not None
    assert res_good.card.stability >= PRIOR_FAMILIARITY_GOOD_STABILITY_DAYS
    assert res_good.state.status == "known"
    assert res_good.state.prior_familiarity == 0

    # Easy -> jumps to >= 60d
    res_easy = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "e1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "manual_status",
                "outcome": "refresh",
                "occurred_at": "2026-12-01T08:00:00Z",
            },
            {
                "event_id": "e2",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "easy",
                "occurred_at": "2026-12-01T08:05:00Z",
            },
        ],
    )
    assert res_easy.card is not None
    assert res_easy.card.stability >= PRIOR_FAMILIARITY_EASY_STABILITY_DAYS

    # Again -> normal learning, no fast-track
    res_again = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "e1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "manual_status",
                "outcome": "refresh",
                "occurred_at": "2026-12-01T08:00:00Z",
            },
            {
                "event_id": "e2",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "again",
                "occurred_at": "2026-12-01T08:05:00Z",
            },
        ],
    )
    assert res_again.state.status == "learning"
    assert res_again.card is not None
    assert (res_again.card.stability or 0.0) < 5.0


def test_retired_reentry_and_passive_context_seen_isolation():
    # Retire, then flag unknown 200 days later -> relearning, no huge overdue jump
    res_reentry = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "e1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "manual_status",
                "outcome": "retired",
                "occurred_at": "2026-01-01T08:00:00Z",
            },
            {
                "event_id": "e2",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "flagged_unknown",
                "outcome": "unknown",
                "occurred_at": "2026-08-01T08:00:00Z",
            },
        ],
    )
    assert res_reentry.state.srs_active == 1
    assert res_reentry.state.status == "learning"
    assert res_reentry.card is not None
    assert res_reentry.card.fsrs_state == "relearning"
    assert res_reentry.card.stability == REENTRY_INITIAL_STABILITY_DAYS

    # Passive context_seen soft-snoozes effective_due_at without altering FSRS stability/due
    base = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "e1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "good",
                "occurred_at": "2026-12-01T08:00:00Z",
            }
        ],
    )
    with_passive = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "e1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "good",
                "occurred_at": "2026-12-01T08:00:00Z",
            },
            {
                "event_id": "e2",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "context_seen",
                "source_text_id": "usr:passage-1",
                "occurred_at": "2026-12-01T12:00:00Z",
            },
            # Duplicate in same passage should be deduplicated
            {
                "event_id": "e3",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "context_seen",
                "source_text_id": "usr:passage-1",
                "occurred_at": "2026-12-01T12:01:00Z",
            },
        ],
    )
    assert base.card is not None and with_passive.card is not None
    assert with_passive.card.stability == base.card.stability
    assert with_passive.card.fsrs_due_at == base.card.fsrs_due_at
    assert with_passive.card.effective_due_at > base.card.effective_due_at
    assert with_passive.state.exposure_count == 2  # 1 review + 1 deduplicated passive
