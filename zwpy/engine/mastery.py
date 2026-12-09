"""Isolated, easy-to-tweak v1 mastery, retirement, and prior-familiarity heuristics.

Because concept_skill_state and srs_cards are derived by replaying append-only
exposure_events, changing any threshold here and running replay_all() recomputes
your entire mastery state cleanly without losing history.
"""

from __future__ import annotations

# Prior-knowledge ("Rusty / Refresh") fast-track stability floors (in days).
# When a concept marked with prior_familiarity gets its first successful review,
# credit the learner's years of past exposure instead of starting at a 1-day interval.
PRIOR_FAMILIARITY_GOOD_STABILITY_DAYS = 21.0
PRIOR_FAMILIARITY_EASY_STABILITY_DAYS = 60.0

# First-class "Familiar" (gentle maintenance review) button heuristics.
# Graduates the card to Review with a stability floor and low difficulty cap so
# rusty-but-familiar words stay in SRS on a slow cadence instead of fresh-learner
# pace or full retirement. Freely tunable anytime via replay_all().
FAMILIAR_STABILITY_FLOOR_DAYS = 21.0
FAMILIAR_MAX_DIFFICULTY = 3.0

# Stability & repetition thresholds for status transitions
KNOWN_MIN_STABILITY_DAYS = 30.0
KNOWN_MIN_REPS = 2
RETIRE_SUGGEST_STABILITY_DAYS = 90.0

# Re-entry stability cap when a previously retired word is flagged unknown
REENTRY_INITIAL_STABILITY_DAYS = 1.0

# Passive immersion (`context_seen`) soft-snooze rules (never modifies FSRS parameters)
PASSIVE_MASTERY_BOOST = 0.04
PASSIVE_SNOOZE_DAYS = 5.0
PASSIVE_MAX_SNOOZE_FROM_FSRS_DAYS = 14.0

# Active recall mastery score adjustments
RATING_MASTERY_TARGET = {
    "again": 0.25,
    "hard": 0.55,
    "good": 0.78,
    "easy": 0.92,
}


def clamp_score(value: float) -> float:
    return round(max(0.0, min(1.0, value)), 4)


def compute_mastery_from_stability(stability_days: float | None, fallback: float) -> float:
    """Smoothly map FSRS stability (days) to a 0..1 mastery score."""
    if stability_days is None or stability_days <= 0:
        return clamp_score(fallback)
    # ~0.5 at 5d, ~0.75 at 15d, ~0.9 at 45d, ~0.95+ at 90d+
    score = stability_days / (stability_days + 5.0)
    return clamp_score(max(score, fallback * 0.5))
