"""Tests for deterministic event replay, FSRS isolation, undo, and prior-familiarity."""

from datetime import datetime, timezone
from pathlib import Path

from zwpy.db import open_user_db
from zwpy.engine.mastery import (
    FAMILIAR_MAX_DIFFICULTY,
    FAMILIAR_STABILITY_FLOOR_DAYS,
    PRIOR_FAMILIARITY_EASY_STABILITY_DAYS,
    PRIOR_FAMILIARITY_GOOD_STABILITY_DAYS,
    REENTRY_INITIAL_STABILITY_DAYS,
)
from zwpy.engine.replay import (
    ingest_events_batch,
    preview_card_intervals,
    replay_all,
    replay_events,
)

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
    assert res_good.state.status == "learning"  # 21d < 30d Known threshold until confirmed
    assert res_good.state.prior_familiarity == 0

    # Easy -> jumps to >= 60d (>= 30d Known threshold)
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
    assert res_easy.state.status == "known"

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


def test_familiar_action_graduates_with_floor_and_cap_and_is_retractable():
    # Brand-new card marked Familiar -> Review state, S >= 21d, D <= 3.0;
    # stays in Studying ('learning') until confirmed past the 30d Known threshold
    res_new = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "f1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "familiar",
                "occurred_at": "2026-12-01T08:00:00Z",
            }
        ],
    )
    assert res_new.state.status == "learning"
    assert res_new.state.srs_active == 1
    assert res_new.card is not None
    assert res_new.card.fsrs_state == "review"
    assert (res_new.card.stability or 0.0) >= FAMILIAR_STABILITY_FLOOR_DAYS
    assert (res_new.card.difficulty or 99.0) <= FAMILIAR_MAX_DIFFICULTY

    # Confirming that Familiar card 21 days later promotes it to Known (S >= 30d)
    res_confirmed = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "f1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "familiar",
                "occurred_at": "2026-12-01T08:00:00Z",
            },
            {
                "event_id": "f2",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "good",
                "occurred_at": "2026-12-22T08:00:00Z",
            },
        ],
    )
    assert res_confirmed.state.status == "known"
    assert res_confirmed.card is not None
    assert (res_confirmed.card.stability or 0.0) >= 30.0

    # Card reviewed normally first (Learning), then marked Familiar -> still graduates cleanly
    res_after_learning = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "e1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "again",
                "occurred_at": "2026-12-01T08:00:00Z",
            },
            {
                "event_id": "e2",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "familiar",
                "occurred_at": "2026-12-01T08:05:00Z",
            },
        ],
    )
    assert res_after_learning.state.status == "learning"
    assert res_after_learning.card is not None
    assert res_after_learning.card.fsrs_state == "review"
    assert (res_after_learning.card.stability or 0.0) >= FAMILIAR_STABILITY_FLOOR_DAYS
    assert (res_after_learning.card.difficulty or 99.0) <= FAMILIAR_MAX_DIFFICULTY

    # Retracting the familiar event cleanly restores the prior Learning state
    res_undone = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "e1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "again",
                "occurred_at": "2026-12-01T08:00:00Z",
            },
            {
                "event_id": "e2",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "familiar",
                "occurred_at": "2026-12-01T08:05:00Z",
            },
            {
                "event_id": "e3",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "retract",
                "retracted_event_id": "e2",
                "outcome": "undo",
                "occurred_at": "2026-12-01T08:06:00Z",
            },
        ],
    )
    assert res_undone.state.status == "learning"
    assert res_undone.card is not None
    assert res_undone.card.fsrs_state == "learning"
    assert res_undone.card.reps == 1


def test_lapses_only_count_post_graduation_again():
    # Again during initial Learning should NOT count as a lapse
    res_learning = replay_events(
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
                "event_type": "srs_review",
                "outcome": "again",
                "occurred_at": "2026-12-01T08:10:00Z",
            },
        ],
    )
    assert res_learning.card is not None
    assert res_learning.card.lapses == 0

    # Graduating to Review, then hitting Again -> counts 1 lapse
    res_lapsed = replay_events(
        KEY,
        "reading",
        [
            {
                "event_id": "e1",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "easy",
                "occurred_at": "2026-12-01T08:00:00Z",
            },
            {
                "event_id": "e2",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "srs_review",
                "outcome": "again",
                "occurred_at": "2026-12-09T08:00:00Z",
            },
        ],
    )
    assert res_lapsed.card is not None
    assert res_lapsed.card.lapses == 1
    assert res_lapsed.card.fsrs_state == "relearning"


def test_preview_card_intervals_for_new_and_review_cards():
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    new_prev = preview_card_intervals(None, desired_retention=0.9, now_utc=t0)
    assert new_prev["is_learning"] is True
    assert new_prev["again"]["label"] == "1m"
    assert new_prev["good"]["label"] == "10m"
    assert new_prev["good"]["graduates"] is False
    assert new_prev["easy"]["label"] == "8d"
    assert new_prev["easy"]["graduates"] is True
    assert new_prev["familiar"]["label"] == "21d"
    assert new_prev["familiar"]["graduates"] is True

    # Review card S=10d, D=5.0 reviewed 10d later
    t1 = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
    rev_prev = preview_card_intervals(
        {
            "fsrs_state": "review",
            "step": None,
            "stability": 10.0,
            "difficulty": 5.0,
            "fsrs_due_at": "2026-12-11T08:00:00.000000Z",
            "last_review_at": "2026-12-01T08:00:00.000000Z",
            "reps": 3,
        },
        desired_retention=0.9,
        now_utc=t1,
    )
    assert rev_prev["is_learning"] is False
    assert rev_prev["again"]["label"] == "10m"
    assert rev_prev["hard"]["label"] == "23d"
    assert rev_prev["good"]["label"] == "32d"
    assert rev_prev["easy"]["label"] == "1.7mo"
    # Familiar on a card whose Good is already 32d must never shrink it below 32d
    assert rev_prev["familiar"]["label"] == "32d"


def test_unretire_restores_previous_state_and_queued_only_activates_unseen():
    # 1. Unseen -> Retired -> Un-retired restores Unseen (eligible for normal track progression)
    res_unseen = replay_events(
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
                "event_type": "manual_status",
                "outcome": "unretired",
                "occurred_at": "2026-01-10T08:00:00Z",
            },
        ],
    )
    assert res_unseen.state.status == "unseen"
    assert res_unseen.state.srs_active == 0
    assert res_unseen.state.mastery_score == 0.0
    assert res_unseen.card is None

    # 2. Active Known card (srs_active=1, stability >= 30d):
    #    - manual_status='queued' is a no-op (does not hijack it)
    #    - retired -> unretired restores exact Known status + SRS card schedule
    base_events = [
        {
            "event_id": "e1",
            "concept_key": KEY,
            "skill": "reading",
            "event_type": "srs_review",
            "outcome": "familiar",
            "occurred_at": "2026-01-01T08:00:00Z",
        },
        {
            "event_id": "e2",
            "concept_key": KEY,
            "skill": "reading",
            "event_type": "srs_review",
            "outcome": "good",
            "occurred_at": "2026-01-22T08:00:00Z",
        },
    ]
    res_known = replay_events(KEY, "reading", base_events)
    assert res_known.state.status == "known"
    assert res_known.state.srs_active == 1
    assert res_known.card is not None

    res_after_queued = replay_events(
        KEY,
        "reading",
        base_events
        + [
            {
                "event_id": "e3",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "manual_status",
                "outcome": "queued",
                "occurred_at": "2026-01-25T08:00:00Z",
            }
        ],
    )
    assert res_after_queued.state.status == "known"
    assert res_after_queued.card is not None
    assert res_after_queued.card.effective_due_at == res_known.card.effective_due_at

    res_retire_unretire = replay_events(
        KEY,
        "reading",
        base_events
        + [
            {
                "event_id": "e3",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "manual_status",
                "outcome": "retired",
                "occurred_at": "2026-01-25T08:00:00Z",
            },
            {
                "event_id": "e4",
                "concept_key": KEY,
                "skill": "reading",
                "event_type": "manual_status",
                "outcome": "unretired",
                "occurred_at": "2026-01-28T08:00:00Z",
            },
        ],
    )
    assert res_retire_unretire.state.status == "known"
    assert res_retire_unretire.state.srs_active == 1
    assert res_retire_unretire.state.mastery_score == res_known.state.mastery_score
    assert res_retire_unretire.card is not None
    assert res_retire_unretire.card.stability == res_known.card.stability
    assert res_retire_unretire.card.effective_due_at == res_known.card.effective_due_at

    # 3. Retired card cannot be directly queued (+ SRS); it must be un-retired first
    res_retired_queued = replay_events(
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
                "event_type": "manual_status",
                "outcome": "queued",
                "occurred_at": "2026-01-10T08:00:00Z",
            },
        ],
    )
    assert res_retired_queued.state.status == "retired"
    assert res_retired_queued.state.srs_active == 0
