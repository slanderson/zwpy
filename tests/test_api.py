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
    assert "cdn.jsdelivr.net" not in html_res.text
    assert "unpkg.com" not in html_res.text
    assert "/static/vendor/preact.module.js" in html_res.text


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
