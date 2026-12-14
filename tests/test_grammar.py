"""Tests for curated Mandarin grammar ontology, reference API, bidirectional links, and i+1 sentence SRS."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zwpy.canon import make_grammar_key
from zwpy.db import open_user_db
from zwpy.engine.session import _select_grammar_sentence
from zwpy.etl.grammar_loader import load_grammar_bundle
from zwpy.main import create_app


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    real_data = Path(__file__).resolve().parent.parent / "data"
    assert (real_data / "ref.db").exists(), "Run build_ref before running grammar tests"

    monkeypatch.setattr("zwpy.config.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.db.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.api.routes.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.config.get_audio_cache_dir", lambda: tmp_path / "audio_cache")
    monkeypatch.setattr("zwpy.api.routes.get_audio_cache_dir", lambda: tmp_path / "audio_cache")

    app = create_app()
    with TestClient(app) as tc:
        yield tc, tmp_path


def test_grammar_loader_ontology_integrity():
    concepts, sentences = load_grammar_bundle()
    assert len(concepts) == 202
    assert len(sentences) == 385
    stages = {c["stage"] for c in concepts}
    assert stages == {1, 2, 3, 4, 5, 6, 7}
    ready = [c for c in concepts if c["has_full_lesson"]]
    assert len(ready) == 77
    assert {c["stage"] for c in ready} == {1, 2}
    assert make_grammar_key("bi-comparison-basic") == "gram:bi-comparison-basic"


def test_grammar_browse_search_and_facets(client):
    tc, _ = client

    all_res = tc.get("/api/v1/grammar")
    assert all_res.status_code == 200
    body = all_res.json()
    assert body["total"] == 202
    assert len(body["stages"]) == 7
    assert len(body["categories"]) == 12

    ready_res = tc.get("/api/v1/grammar", params={"ready_only": "true"})
    assert ready_res.status_code == 200
    assert ready_res.json()["total"] == 77

    q_res = tc.get("/api/v1/grammar", params={"q": "比"})
    assert q_res.status_code == 200
    keys = [it["concept_key"] for it in q_res.json()["items"]]
    assert "gram:bi-comparison-basic" in keys

    cat_res = tc.get("/api/v1/grammar", params={"stage": 4, "category": "Complements"})
    assert cat_res.status_code == 200
    s4_comp_keys = {it["concept_key"] for it in cat_res.json()["items"]}
    assert s4_comp_keys == {
        "gram:complement-dir-qilai",
        "gram:complement-dir-xiaqu-xialai",
        "gram:complement-dir-chulai-guolai-shang",
    }


def test_grammar_detail_and_bidirectional_dictionary_links(client):
    tc, _ = client

    # 1. Grammar -> Lexeme & Contrasts & Spoken Examples
    g_res = tc.get("/api/v1/concepts/gram:bi-comparison-basic")
    assert g_res.status_code == 200
    g = g_res.json()
    assert g["kind"] == "grammar"
    assert g["grammar"]["stage"] == 1
    assert g["grammar"]["has_full_lesson"] is True
    assert len(g["grammar"]["pitfalls"]) >= 2
    primary_examples = [ex for ex in g["examples"] if ex["role"] == "primary"]
    assert len(primary_examples) == 5
    for ex in primary_examples:
        assert ex["raw_text"]
        assert ex["pinyin"]
        assert ex["en_translation"]
        assert ex["audio_url"].startswith("/api/v1/audio/")
        for piece in ex["highlight"].split("|"):
            assert piece in ex["raw_text"]

    lex_surfaces = {lx["simplified"]: lx["concept_key"] for lx in g["linked_lexemes"]}
    assert "比" in lex_surfaces
    contrast_keys = {ct["concept_key"] for ct in g["contrasts"]}
    assert "gram:meiyou-comparison" in contrast_keys

    # Linked grammatical words must be deduplicated per written word (no variant/rare duplicates)
    shi_res = tc.get("/api/v1/concepts/gram:shi-copula")
    assert shi_res.status_code == 200
    shi_lex = shi_res.json()["linked_lexemes"]
    shi_simps = [lx["simplified"] for lx in shi_lex]
    assert len(shi_simps) == len(set(shi_simps))
    assert shi_simps.count("是") == 1
    assert shi_simps.count("不是") == 1
    for lx in shi_lex:
        assert not any("variant of" in d.lower() for d in lx["definitions"])

    # 2. Dictionary Lexeme & Unified Headword -> Related Grammar
    bi_key = lex_surfaces["比"]
    lex_res = tc.get(f"/api/v1/concepts/{bi_key}")
    assert lex_res.status_code == 200
    rel_gram_keys = {rg["concept_key"] for rg in lex_res.json()["related_grammar"]}
    assert "gram:bi-comparison-basic" in rel_gram_keys

    word_res = tc.get("/api/v1/dictionary/word/比")
    assert word_res.status_code == 200
    word_gram_keys = {rg["concept_key"] for rg in word_res.json()["related_grammar"]}
    assert "gram:bi-comparison-basic" in word_gram_keys

    # 3. Global dictionary search surfaces both words and grammar patterns
    s_zh = tc.get("/api/v1/dictionary/search", params={"q": "比"})
    assert s_zh.status_code == 200
    assert any(it["simplified"] == "比" for it in s_zh.json()["results"])
    assert any(it["concept_key"] == "gram:bi-comparison-basic" for it in s_zh.json()["grammar_results"])

    s_en = tc.get("/api/v1/dictionary/search", params={"q": "comparison"})
    assert s_en.status_code == 200
    assert len(s_en.json()["grammar_results"]) >= 1


def test_grammar_session_sentence_rotation_and_i_plus_1(client):
    tc, tmp_path = client

    # Default grammar session caps at 1 new pattern/day with tighter FSRS cadence
    sess = tc.get("/api/v1/session", params={"skill": "grammar"})
    assert sess.status_code == 200
    data = sess.json()
    assert data["track_id"] == "ref:grammar_core"
    assert data["counts"]["daily_new_limit"] == 1
    assert len(data["cards"]) == 1

    first = data["cards"][0]
    assert first["kind"] == "grammar"
    assert first["prompt_type"] == "grammar_sentence"
    assert first["audio_url"].startswith("/api/v1/audio/")
    assert first["sentence"]["text_id"].startswith("ref:gram:")
    assert first["sentence"]["raw_text"]
    assert first["sentence"]["en_translation"]
    assert first["button_previews"]["good"]["label"]
    # Tighter grammar FSRS defaults (retention=0.96, max_interval=21d):
    # new Easy = 3d (vs ~5d at 0.90), Familiar = 6d (vs 21d at 0.90)
    assert first["button_previews"]["easy"]["label"] == "3d"
    assert first["button_previews"]["familiar"]["label"] == "6d"

    # Stage 2 lessons are authored and ready for sentence drills
    s2 = tc.get("/api/v1/session", params={"skill": "grammar", "stage": "2"})
    assert s2.status_code == 200
    assert len(s2.json()["cards"]) == 1
    assert s2.json()["cards"][0]["stage"] == 2

    # Stage 3 outline concepts (no authored lessons yet) must NOT produce empty drill cards
    s3 = tc.get("/api/v1/session", params={"skill": "grammar", "stage": "3"})
    assert s3.status_code == 200
    assert s3.json()["cards"] == []

    # Verify Stage 2 multi-span '|' highlight entry loads cleanly via concepts API
    s2_det = tc.get("/api/v1/concepts/gram:suiran-danshi")
    assert s2_det.status_code == 200
    assert s2_det.json()["grammar"]["has_full_lesson"] is True
    s2_primary = [ex for ex in s2_det.json()["examples"] if ex["role"] == "primary"]
    assert len(s2_primary) == 5
    assert any("|" in ex["highlight"] for ex in s2_primary)

    # Submit a review with source_text_id and verify rotation picks a DIFFERENT sentence next time
    first_ck = first["concept_key"]
    first_tid = first["sentence"]["text_id"]
    past_iso = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    ev_res = tc.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "concept_key": first_ck,
                    "skill": "grammar",
                    "event_type": "srs_review",
                    "prompt_type": "grammar_sentence",
                    "outcome": "again",
                    "source_text_id": first_tid,
                    "occurred_at": past_iso,
                }
            ]
        },
    )
    assert ev_res.status_code == 200

    conn = open_user_db(tmp_path / "user.db")
    try:
        rotated = _select_grammar_sentence(conn, first_ck)
        assert rotated is not None
        assert rotated["text_id"] != first_tid

        # Test i+1 preference: mark all words of sentence #5 of gram:bi-comparison-basic as 'known'
        target_ck = "gram:bi-comparison-basic"
        target_tid = "ref:gram:bi-comparison-basic:05"
        tok_keys = [
            r[0]
            for r in conn.execute(
                """
                SELECT DISTINCT concept_key FROM ref.ref_text_tokens
                WHERE text_id = ? AND token_type = 'word' AND concept_key IS NOT NULL
                """,
                (target_tid,),
            ).fetchall()
        ]
        assert len(tok_keys) >= 3
        with conn:
            for tk in tok_keys:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO concept_skill_state
                        (concept_key, skill, status, mastery_score, srs_active,
                         prior_familiarity, exposure_count, friction_count, last_updated_at)
                    VALUES (?, 'reading', 'known', 0.9, 1, 0, 5, 0, ?)
                    """,
                    (tk, past_iso),
                )
        best = _select_grammar_sentence(conn, target_ck)
        assert best is not None
        assert best["text_id"] == target_tid
        assert best["known_ratio"] == 1.0
    finally:
        conn.close()


def test_grammar_track_and_frontend_assets(client):
    tc, _ = client

    tracks_res = tc.get("/api/v1/tracks")
    assert tracks_res.status_code == 200
    tracks = {t["track_id"]: t for t in tracks_res.json()["tracks"]}
    assert "ref:grammar_core" in tracks
    assert len(tracks["ref:grammar_core"]["stages"]) == 7

    items_res = tc.get("/api/v1/tracks/ref:grammar_core/items", params={"stage": "1"})
    assert items_res.status_code == 200
    assert items_res.json()["total"] == 35
    first_item = items_res.json()["items"][0]
    assert first_item["kind"] == "grammar"
    assert first_item["grammar_pattern"]
    assert first_item["has_full_lesson"] is True

    js_res = tc.get("/static/js/components/GrammarView.js")
    assert js_res.status_code == 200
    assert "GrammarView" in js_res.text


def test_ref_lexicon_segmentation(client):
    """ref.db-backed tokenizer decomposes transparent phrases into tracked words."""
    _, tmp_path = client
    from zwpy.db import open_user_db
    from zwpy.engine.segment import TOKENIZER_VERSION, get_tokenizer, segment_text

    conn = open_user_db(tmp_path / "user.db")
    try:
        tok_engine = get_tokenizer(conn, db_tag="test-ref-seg")

        def words(txt: str) -> list[str]:
            return [
                t["surface"]
                for t in segment_text(txt, tokenizer=tok_engine)
                if t["token_type"] == "word"
            ]

        assert words("我明天在家做饭。") == ["我", "明天", "在", "家", "做饭"]
        assert words("我买了两本中文书和三支笔。") == ["我", "买", "了", "两", "本", "中文", "书", "和", "三", "支", "笔"]
        assert words("时间不早了，我们回家吧。") == ["时间", "不", "早", "了", "我们", "回家", "吧"]

        # Verify ref_text_tokens in ref.db were built with the v2 ref-lexicon tokenizer
        row = conn.execute(
            "SELECT tokenizer_version FROM ref.ref_texts WHERE id = 'ref:gram:svo-word-order:01'"
        ).fetchone()
        assert row is not None
        assert row["tokenizer_version"] == TOKENIZER_VERSION

        svo_toks = [
            (r["surface"], r["concept_key"])
            for r in conn.execute(
                """
                SELECT surface, concept_key FROM ref.ref_text_tokens
                WHERE text_id = 'ref:gram:svo-word-order:01' AND token_type = 'word'
                ORDER BY token_idx
                """
            ).fetchall()
        ]
        assert [s for s, _ in svo_toks] == ["我", "明天", "在", "家", "做饭"]
        assert all(ck is not None for _, ck in svo_toks)

        # Verify authored contextual pinyin overrides & erhua normalization in ref.db
        py_checks = {
            "ref:gram:de-adverbial-manner:01": "nài xīn de huí dá",
            "ref:gram:complement-state-de:01": "qǐ de hěn zǎo",
            "ref:gram:modals-yinggai-bixu-dei:03": "wǒ děi xiān zǒu le",
            "ref:gram:budan-erqie:01": "tán de hǎo",
            "ref:gram:adj-reduplication:05": "liǎng zhī dà dà de",
            "ref:gram:particle-ne:02": "zhèr",
        }
        for tid, expected_sub in py_checks.items():
            py_row = conn.execute(
                "SELECT pinyin FROM ref.ref_texts WHERE id = ?", (tid,)
            ).fetchone()
            assert py_row is not None
            assert expected_sub in py_row["pinyin"], (tid, py_row["pinyin"])

        # Verify zero unresolved key_lexemes across all 202 grammar concepts
        unresolved = conn.execute(
            """
            SELECT gp.slug, je.value
            FROM ref.grammar_points gp, json_each(gp.key_lexemes_json) je
            WHERE NOT EXISTS (
                SELECT 1 FROM ref.lexemes l WHERE l.simplified = je.value
            )
            """
        ).fetchall()
        assert unresolved == []
    finally:
        conn.close()
