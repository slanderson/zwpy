"""End-to-end API tests against real ref.db + isolated temporary user.db."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zwpy.db import backup_user_db, check_orphan_concepts, open_user_db
from zwpy.main import create_app


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Use real built ref.db and hanzi_json, but isolate user.db & audio_cache in tmp_path
    real_data = Path(__file__).resolve().parent.parent / "data"
    assert (real_data / "ref.db").exists(), "Run build_ref before running API tests"

    monkeypatch.setattr("zwpy.config.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.db.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.api.routes.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.config.get_audio_cache_dir", lambda: tmp_path / "audio_cache")
    monkeypatch.setattr("zwpy.api.routes.get_audio_cache_dir", lambda: tmp_path / "audio_cache")

    app = create_app()
    with TestClient(app) as tc:
        yield tc, tmp_path


def test_health_and_frontend_no_cdn(client):
    tc, _ = client
    r = tc.get("/api/v1/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["ref_concepts"] > 100_000

    html_res = tc.get("/")
    assert html_res.status_code == 200
    assert html_res.headers.get("cache-control") == "no-cache"
    assert "cdn.jsdelivr.net" not in html_res.text
    assert "unpkg.com" not in html_res.text
    assert "/static/vendor/preact.module.js" in html_res.text

    js_res = tc.get("/static/js/app.js")
    assert js_res.status_code == 200
    assert js_res.headers.get("cache-control") == "no-cache"


def test_dictionary_search_and_neutral_tap_lookup(client):
    tc, _ = client
    s = tc.get("/api/v1/dictionary/search", params={"q": "tushuguan"})
    assert s.status_code == 200
    results = s.json()["results"]
    assert any(r["simplified"] == "图书馆" for r in results)

    lk = tc.post("/api/v1/dictionary/lookup", json={"text": "我在图书馆看书", "index": 3})
    assert lk.status_code == 200
    data = lk.json()
    assert data["tapped_char"] == "书"
    assert data["candidates"][0]["simplified"] == "图书馆"
    assert [c["char"] for c in data["characters"]] == ["图", "书", "馆"]

    # Verify tap lookup did not create any exposure events
    h = tc.get("/api/v1/health").json()
    assert h["user_events"] == 0


def test_hsk20_bulk_refresh_and_retire_workflow(client):
    tc, tmp_path = client
    # 1. Inspect tracks and verify both HSK 2.0 and revised HSK 3.0 exist
    tracks = tc.get("/api/v1/tracks").json()["tracks"]
    track_ids = {t["track_id"] for t in tracks}
    assert "ref:hsk20_vocab" in track_ids
    assert "ref:hsk30_vocab_revised" in track_ids
    assert "ref:hsk30_chars_writing" in track_ids

    # 2. Bulk queue HSK 2.0 Level 1 for prior-knowledge Refresh
    bulk = tc.post(
        "/api/v1/tracks/ref:hsk20_vocab/bulk-action",
        json={"stage": "1", "skill": "reading", "action": "refresh", "only_unseen": True},
    )
    assert bulk.status_code == 200
    assert bulk.json()["affected"] > 100

    # 3. Study session surfaces refresh cards with prior_familiarity=True
    sess = tc.get("/api/v1/session", params={"skill": "reading", "limit": 5}).json()
    assert sess["counts"]["refresh_due"] > 100
    first = sess["cards"][0]
    assert first["queue_bucket"] == "refresh"
    assert first["state"]["prior_familiarity"] is True

    # 4. Reviewing 'easy' fast-tracks stability >= 60d
    ev_res = tc.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "concept_key": first["concept_key"],
                    "skill": "reading",
                    "event_type": "srs_review",
                    "outcome": "easy",
                }
            ]
        },
    ).json()
    assert ev_res["updated"][0]["card"]["stability"] >= 60.0

    # 5. Save a note & read concept detail
    note_res = tc.put(
        f"/api/v1/concepts/{first['concept_key']}/note",
        json={"note_md": "Remember this from HSK 2.0"},
    )
    assert note_res.status_code == 200
    detail = tc.get(f"/api/v1/concepts/{first['concept_key']}").json()
    assert detail["note_md"] == "Remember this from HSK 2.0"

    # 6. Verify WAL-safe online backup & zero orphans
    bak = backup_user_db(tmp_path / "user.db", tmp_path / "backup.db")
    assert bak.exists() and bak.stat().st_size > 0
    conn = open_user_db(tmp_path / "user.db", attach_ref=True)
    try:
        assert check_orphan_concepts(conn) == []
    finally:
        conn.close()


def test_local_hanzi_json_endpoint_serves_rad_strokes(client):
    tc, _ = client
    r = tc.get("/static/hanzi/爱.json")
    assert r.status_code == 200
    assert "immutable" in r.headers.get("cache-control", "")
    data = r.json()
    assert len(data["strokes"]) == 10
    assert len(data["medians"]) == 10
    assert data["radStrokes"] == [0, 1, 2, 3]


def test_session_button_previews_familiar_and_writing_stage_filter(client):
    tc, _ = client
    sess = tc.get("/api/v1/session", params={"skill": "reading", "limit": 3}).json()
    assert sess["settings"]["show_familiar_button"] is True
    card = sess["cards"][0]
    previews = card["button_previews"]
    assert previews["is_learning"] is True
    assert previews["easy"]["graduates"] is True
    assert previews["familiar"]["label"] == "21d"

    # Grading 'again' returns learning state + updated step button_previews for in-session re-queueing
    again_res = tc.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "concept_key": card["concept_key"],
                    "skill": "reading",
                    "event_type": "srs_review",
                    "outcome": "again",
                }
            ]
        },
    ).json()
    updated = again_res["updated"][0]
    assert updated["card"]["fsrs_state"] == "learning"
    assert updated["card"]["effective_due_at"] is not None
    assert updated["button_previews"]["good"]["label"] == "10m"

    # Grading 'familiar' graduates card to Review with >= 21d stability
    fam_res = tc.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "concept_key": card["concept_key"],
                    "skill": "reading",
                    "event_type": "srs_review",
                    "outcome": "familiar",
                }
            ]
        },
    ).json()
    fam_updated = fam_res["updated"][0]
    assert fam_updated["state"]["status"] == "learning"  # 21d Studying until >= 30d Known
    assert fam_updated["card"]["fsrs_state"] == "review"
    assert fam_updated["card"]["stability"] >= 21.0

    # Writing session respects stage filter (Band 1 vs Band 2 return distinct characters)
    w1 = tc.get(
        "/api/v1/session",
        params={"skill": "writing", "track_id": "ref:hsk30_chars_writing", "stage": "1", "limit": 5},
    ).json()
    w2 = tc.get(
        "/api/v1/session",
        params={"skill": "writing", "track_id": "ref:hsk30_chars_writing", "stage": "2", "limit": 5},
    ).json()
    assert len(w1["cards"]) == 5 and len(w2["cards"]) == 5
    assert {c["char"] for c in w1["cards"]}.isdisjoint({c["char"] for c in w2["cards"]})
    # Writing cards also carry full FSRS button_previews
    assert w1["cards"][0]["button_previews"]["familiar"]["label"] == "21d"


def test_full_day_session_defaults_20_reading_and_5_writing(client):
    tc, _ = client
    # Omitting limit returns the entire day's allowance: 20 new reading, 5 new writing
    r_sess = tc.get("/api/v1/session", params={"skill": "reading"}).json()
    assert r_sess["counts"]["daily_new_limit"] == 20
    assert len(r_sess["cards"]) == 20

    w_sess = tc.get("/api/v1/session", params={"skill": "writing"}).json()
    assert w_sess["counts"]["daily_new_limit"] == 5
    assert len(w_sess["cards"]) == 5

    # Limits are configurable via PATCH /api/v1/settings
    patch = tc.patch("/api/v1/settings", json={"updates": {"writing_daily_new_limit": 8}})
    assert patch.status_code == 200
    w_sess2 = tc.get("/api/v1/session", params={"skill": "writing"}).json()
    assert w_sess2["counts"]["daily_new_limit"] == 8
    assert len(w_sess2["cards"]) == 8

    # Regression: due cards must NEVER inflate the number of new cards returned
    # Give 2 chars a past review so they are genuinely due (not counted as new_today) -> new cards must still equal 8
    tc.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "concept_key": "char:爱",
                    "skill": "writing",
                    "event_type": "stroke_quiz",
                    "outcome": "again",
                    "occurred_at": "2026-01-01T08:00:00Z",
                },
                {
                    "concept_key": "char:八",
                    "skill": "writing",
                    "event_type": "stroke_quiz",
                    "outcome": "again",
                    "occurred_at": "2026-01-01T08:05:00Z",
                },
            ]
        },
    )
    w_sess3 = tc.get("/api/v1/session", params={"skill": "writing"}).json()
    due_cards = [c for c in w_sess3["cards"] if c["queue_bucket"] != "new"]
    new_cards = [c for c in w_sess3["cards"] if c["queue_bucket"] == "new"]
    assert len(due_cards) == 2
    assert len(new_cards) == 8


def test_queued_plus_srs_cards_appear_at_front_of_new_and_respect_limit(client):
    tc, _ = client
    # Pick 3 distinct words from the reading track (use ones further down so they aren't already #1/#2)
    track_items = tc.get(
        "/api/v1/tracks/ref:hsk30_vocab_revised/items",
        params={"skill": "reading", "stage": "1", "limit": 60},
    ).json()["items"]
    due_key = track_items[30]["concept_key"]
    queued_1 = track_items[40]["concept_key"]
    queued_2 = track_items[45]["concept_key"]

    # Create 1 genuinely due review card (newer timestamp) and 2 manually queued (+ SRS) cards (older timestamps)
    tc.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "concept_key": due_key,
                    "skill": "reading",
                    "event_type": "srs_review",
                    "outcome": "again",
                    "occurred_at": "2026-01-05T08:00:00Z",
                },
                {
                    "concept_key": queued_1,
                    "skill": "reading",
                    "event_type": "manual_status",
                    "outcome": "queued",
                    "occurred_at": "2026-01-01T08:00:00Z",
                },
                {
                    "concept_key": queued_2,
                    "skill": "reading",
                    "event_type": "manual_status",
                    "outcome": "queued",
                    "occurred_at": "2026-01-02T08:00:00Z",
                },
            ]
        },
    )

    sess = tc.get("/api/v1/session", params={"skill": "reading"}).json()
    # Queued (+ SRS) cards must NOT count as due
    assert sess["counts"]["due_total"] == 1
    due_cards = [c for c in sess["cards"] if c["queue_bucket"] != "new"]
    new_cards = [c for c in sess["cards"] if c["queue_bucket"] == "new"]
    assert [c["concept_key"] for c in due_cards] == [due_key]
    # Total new cards must respect daily_new_limit (20), with queued cards strictly at the front in FIFO order
    assert len(new_cards) == 20
    assert [new_cards[0]["concept_key"], new_cards[1]["concept_key"]] == [queued_1, queued_2]
    assert new_cards[0]["state"]["status"] == "queued"
    assert new_cards[0]["button_previews"]["is_learning"] is True

    # Studying the first queued card consumes 1 new slot for today
    tc.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "concept_key": queued_1,
                    "skill": "reading",
                    "event_type": "srs_review",
                    "outcome": "easy",
                }
            ]
        },
    )
    sess_after = tc.get("/api/v1/session", params={"skill": "reading"}).json()
    new_after = [c for c in sess_after["cards"] if c["queue_bucket"] == "new"]
    assert sess_after["counts"]["new_today"] == 1
    assert len(new_after) == 19
    assert new_after[0]["concept_key"] == queued_2


def test_completed_today_only_counts_finished_cards(client):
    tc, _ = client
    sess = tc.get("/api/v1/session", params={"skill": "reading"}).json()
    c1, c2 = sess["cards"][0]["concept_key"], sess["cards"][1]["concept_key"]
    assert sess["counts"]["completed_today"] == 0

    # 1st Good on new card stays in Learning (10m) -> NOT counted as finished today
    tc.post(
        "/api/v1/events",
        json={"events": [{"concept_key": c1, "skill": "reading", "event_type": "srs_review", "outcome": "good"}]},
    )
    assert tc.get("/api/v1/session", params={"skill": "reading"}).json()["counts"]["completed_today"] == 0

    # 2nd Good graduates c1 to Review (2d) -> now counts as 1 finished card (not 2!)
    tc.post(
        "/api/v1/events",
        json={"events": [{"concept_key": c1, "skill": "reading", "event_type": "srs_review", "outcome": "good"}]},
    )
    assert tc.get("/api/v1/session", params={"skill": "reading"}).json()["counts"]["completed_today"] == 1

    # Retiring c2 directly on a card counts as finished -> 2
    tc.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "concept_key": c2,
                    "skill": "reading",
                    "event_type": "manual_status",
                    "prompt_type": "flashcard_hanzi",
                    "outcome": "retired",
                }
            ]
        },
    )
    assert tc.get("/api/v1/session", params={"skill": "reading"}).json()["counts"]["completed_today"] == 2

    # Lapsing c1 (Again -> Relearning) drops it out of finished until Relearning concludes
    tc.post(
        "/api/v1/events",
        json={"events": [{"concept_key": c1, "skill": "reading", "event_type": "srs_review", "outcome": "again"}]},
    )
    assert tc.get("/api/v1/session", params={"skill": "reading"}).json()["counts"]["completed_today"] == 1

    # Passing Relearning (Good -> Review) brings it back to 2
    tc.post(
        "/api/v1/events",
        json={"events": [{"concept_key": c1, "skill": "reading", "event_type": "srs_review", "outcome": "good"}]},
    )
    assert tc.get("/api/v1/session", params={"skill": "reading"}).json()["counts"]["completed_today"] == 2

    # Retiring a new card does NOT consume daily_new_limit (so a replacement new card is offered),
    # and retracting an srs_review does not consume daily_new_limit either.
    sess_after = tc.get("/api/v1/session", params={"skill": "reading"}).json()
    assert sess_after["counts"]["new_today"] == 1  # only c1 counted; retired c2 did not burn new budget
    new_keys = [c["concept_key"] for c in sess_after["cards"] if c["queue_bucket"] == "new"]
    assert len(new_keys) == 19  # 20 daily_new_limit - 1 (c1) = 19 replacements remaining
    assert c2 not in new_keys

    # Retracting a new card's review restores its daily_new_limit slot
    c3 = new_keys[0]
    tc.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "event_id": "ev-c3-review",
                    "concept_key": c3,
                    "skill": "reading",
                    "event_type": "srs_review",
                    "outcome": "easy",
                }
            ]
        },
    )
    assert tc.get("/api/v1/session", params={"skill": "reading"}).json()["counts"]["new_today"] == 2
    tc.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "concept_key": c3,
                    "skill": "reading",
                    "event_type": "retract",
                    "retracted_event_id": "ev-c3-review",
                    "outcome": "undo",
                }
            ]
        },
    )
    assert tc.get("/api/v1/session", params={"skill": "reading"}).json()["counts"]["new_today"] == 1


def test_audio_concurrent_synthesis_deduplicated_by_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import asyncio
    from zwpy import audio

    calls = 0

    class FakeCommunicate:
        def __init__(self, text: str, voice: str, rate: str):
            self.text = text

        async def save(self, out_file: str) -> None:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            Path(out_file).write_bytes(b"FAKE-MP3-DATA")

    monkeypatch.setattr(audio.edge_tts, "Communicate", FakeCommunicate)

    async def run_concurrent():
        return await asyncio.gather(
            *[
                audio.ensure_audio_file_async("图书馆", cache_dir=tmp_path)
                for _ in range(5)
            ]
        )

    paths = asyncio.run(run_concurrent())
    assert calls == 1
    assert len(set(paths)) == 1
    assert paths[0].exists() and paths[0].read_bytes() == b"FAKE-MP3-DATA"


def test_backup_export_streams_valid_sqlite_snapshot(client):
    tc, tmp_path = client
    # Trigger DB creation via health
    assert tc.get("/api/v1/health").status_code == 200

    res = tc.get("/api/v1/backup/export")
    assert res.status_code == 200
    assert res.headers.get("cache-control") == "no-store"
    assert res.content.startswith(b"SQLite format 3\x00")

    downloaded = tmp_path / "exported.db"
    downloaded.write_bytes(res.content)
    conn = open_user_db(downloaded, attach_ref=False)
    try:
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
    finally:
        conn.close()
