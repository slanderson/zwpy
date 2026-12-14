"""Tests for Stage A dictionary enrichment, unified headword API, and sense ranking."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zwpy.etl.kaikki import (
    is_surname_only_cedict,
    is_variant_only_cedict,
    normalize_hsk_pos,
    normalize_marked_pinyin,
    strip_pinyin_tones,
)
from zwpy.main import create_app


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    real_data = Path(__file__).resolve().parent.parent / "data"
    assert (real_data / "ref.db").exists(), "Run build_ref before running dictionary tests"

    monkeypatch.setattr("zwpy.config.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.db.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.config.get_audio_cache_dir", lambda: tmp_path / "audio_cache")
    monkeypatch.setattr("zwpy.api.routes.get_audio_cache_dir", lambda: tmp_path / "audio_cache")

    app = create_app()
    with TestClient(app) as tc:
        yield tc


def test_kaikki_helpers():
    assert normalize_marked_pinyin("tú shū guǎn") == "túshūguǎn"
    assert normalize_marked_pinyin("xíng (xing²)") == "xíng"
    assert strip_pinyin_tones("túshūguǎn") == "tushuguan"
    assert strip_pinyin_tones("nǚ") == "nv"
    assert normalize_hsk_pos("v/n") == "v/n"
    assert normalize_hsk_pos("d") == "adv"
    assert normalize_hsk_pos("q") == "mw"
    assert normalize_hsk_pos("a") == "adj"
    assert is_surname_only_cedict({"sense_tag": "surname", "definitions": ["surname Hua"]})
    assert not is_surname_only_cedict({"definitions": ["surname and given name; full name"]})
    assert is_variant_only_cedict({"definitions": ["variant of 花[hua1]", "flower"]})
    assert not is_variant_only_cedict({"definitions": ["abbr. for 體格檢查|体格检查[ti3 ge2 jian3 cha2]"]})


def test_shared_variety_senses_and_common_words_not_demoted(client: TestClient):
    # 我们 & 他们 have ["Changsha", "Jin", "Mandarin", "Xiang"] in Wiktionary — must keep core gloss!
    # 姓名 & 体检 must NOT be demoted by surname/abbr heuristics and now match Kaikki cleanly.
    for w, needle in [("我们", "we"), ("他们", "they"), ("姓名", "full name"), ("体检", "exam")]:
        r = client.get(f"/api/v1/dictionary/word/{w}")
        assert r.status_code == 200
        rd = r.json()["readings"][0]
        assert rd["reading_tier"] == "core", f"{w} unexpectedly got {rd['reading_tier']}"
        glosses = " ".join(s["gloss"].lower() for s in rd["senses"])
        assert needle in glosses, f"{w} missing '{needle}' in {glosses}"


def test_unified_headword_polyphones_and_traditional_lookup(client: TestClient):
    # 还: hái (#1 core) and huán (#2 core) cleanly separated, #surname demoted to rare
    r = client.get("/api/v1/dictionary/word/还")
    assert r.status_code == 200
    data = r.json()
    assert data["simplified"] == "还"
    readings = data["readings"]
    non_rare = [rd for rd in readings if rd["reading_tier"] != "rare"]
    assert [rd["pinyin_num"] for rd in non_rare[:2]] == ["hai2", "huan2"]
    assert all(rd["senses"] for rd in non_rare)
    # Verify no cross-bleed: hái has "still", huán has "return"
    hai_glosses = " ".join(s["gloss"].lower() for s in non_rare[0]["senses"])
    huan_glosses = " ".join(s["gloss"].lower() for s in non_rare[1]["senses"])
    assert "still" in hai_glosses
    assert "return" in huan_glosses
    assert "still; yet" not in huan_glosses

    # Traditional input resolves cleanly to Simplified headword
    trad_r = client.get("/api/v1/dictionary/word/圖書館")
    assert trad_r.status_code == 200
    assert trad_r.json()["simplified"] == "图书馆"
    assert trad_r.json()["readings"][0]["pos"] == "n"


def test_simplified_merges_preserve_traditional_distinction(client: TestClient):
    # 发 merges 發 (fā) and 髮 (fà)
    r = client.get("/api/v1/dictionary/word/发")
    assert r.status_code == 200
    non_rare = [rd for rd in r.json()["readings"] if rd["reading_tier"] != "rare"]
    pairs = [(rd["pinyin_num"], rd["traditional"]) for rd in non_rare]
    assert ("fa1", "發") in pairs
    assert ("fa4", "髮") in pairs

    # 面 merges 面 and 麵 while demoting archaic variant 麪 to rare
    rm = client.get("/api/v1/dictionary/word/面")
    assert rm.status_code == 200
    by_trad = {rd["traditional"]: rd for rd in rm.json()["readings"]}
    assert by_trad["面"]["reading_tier"] != "rare"
    assert by_trad["麵"]["reading_tier"] != "rare"
    if "麪" in by_trad:
        assert by_trad["麪"]["reading_tier"] == "rare"


def test_neutral_tone_particle_does_not_inherit_full_tone_verb_senses(client: TestClient):
    r = client.get("/api/v1/dictionary/word/过")
    assert r.status_code == 200
    by_py = {rd["pinyin_num"]: rd for rd in r.json()["readings"]}
    assert "guo4" in by_py and "guo5" in by_py
    # guo5 should keep a crisp experiential-particle gloss, not inherit 21 guò verb senses
    assert len(by_py["guo5"]["senses"]) <= 3
    assert "experience" in by_py["guo5"]["senses"][0]["gloss"].lower()
    # guo1 (surname Guo) should be rare
    if "guo1" in by_py:
        assert by_py["guo1"]["reading_tier"] == "rare"


def test_search_groups_by_headword_and_highlights_matched_reading(client: TestClient):
    for q, expected_key in [("hai", "lex:还|還|hai2"), ("huan", "lex:还|還|huan2"), ("还", "lex:还|還|hai2")]:
        res = client.get("/api/v1/dictionary/search", params={"q": q}).json()["results"]
        matches = [item for item in res if item["simplified"] == "还"]
        # Unified: '还' appears only once per search response
        assert len(matches) == 1
        assert matches[0]["matched_concept_key"] == expected_key
        assert len(matches[0]["readings"]) >= 2

    # English core-gloss search: 'authentic' should surface 地道 cleanly
    en_res = client.get("/api/v1/dictionary/search", params={"q": "authentic"}).json()["results"]
    assert any(item["simplified"] == "地道" for item in en_res)


def test_tap_lookup_groups_polyphone_readings(client: TestClient):
    lk = client.post("/api/v1/dictionary/lookup", json={"text": "银行很行", "index": 1}).json()
    simps = [c["simplified"] for c in lk["candidates"]]
    assert "银行" in simps
    assert "行" in simps
    xing_cand = next(c for c in lk["candidates"] if c["simplified"] == "行")
    non_rare_pys = [rd["pinyin_num"] for rd in xing_cand["readings"] if rd["reading_tier"] != "rare"]
    assert "xing2" in non_rare_pys and "hang2" in non_rare_pys


def test_hsk15_has_no_archaic_or_variant_duplicate_flashcards(client: TestClient):
    # Ensure HSK 3.0 Revised Levels 1-5 don't quiz beginners on archaic doublets or variant stubs
    bad_keys = {
        "lex:只|秖|zhi1",
        "lex:和|龢|he2",
        "lex:里|裏|li3",
        "lex:复习|複習|fu4 xi2",
        "lex:假|叚|jia3",
        "lex:当|噹|dang1",
        "lex:鲜|鱻|xian1",
        "lex:台|台|tai2",
    }
    for stage in ("1", "2", "3", "4", "5"):
        res = client.get(
            "/api/v1/tracks/ref:hsk30_vocab_revised/items",
            params={"stage": stage, "limit": 500},
        )
        assert res.status_code == 200
        keys = {it["concept_key"] for it in res.json()["items"]}
        assert not (keys & bad_keys), f"HSK3-L{stage} unexpectedly contains {keys & bad_keys}"


def test_hsk30_revised_splits_polyphonic_readings_by_official_stage(client: TestClient):
    l1 = {
        it["concept_key"]
        for it in client.get(
            "/api/v1/tracks/ref:hsk30_vocab_revised/items",
            params={"stage": "1", "limit": 500},
        ).json()["items"]
    }
    l3 = {
        it["concept_key"]
        for it in client.get(
            "/api/v1/tracks/ref:hsk30_vocab_revised/items",
            params={"stage": "3", "limit": 500},
        ).json()["items"]
    }
    l4_p1 = client.get(
        "/api/v1/tracks/ref:hsk30_vocab_revised/items",
        params={"stage": "4", "limit": 500, "offset": 0},
    ).json()["items"]
    l4_p2 = client.get(
        "/api/v1/tracks/ref:hsk30_vocab_revised/items",
        params={"stage": "4", "limit": 500, "offset": 500},
    ).json()["items"]
    l4 = {it["concept_key"] for it in l4_p1 + l4_p2}
    # Level 1 has 好 hǎo, 分 fēn, 少 shǎo, 只 zhǐ, 喂(喂) wèi, and both 还 hái/huán
    assert "lex:好|好|hao3" in l1
    assert "lex:分|分|fen1" in l1
    assert "lex:少|少|shao3" in l1
    assert "lex:只|只|zhi3" in l1
    assert "lex:喂|喂|wei4" in l1
    assert "lex:还|還|hai2" in l1
    assert "lex:还|還|huan2" in l1

    # Higher-level or non-HSK secondary readings must NOT leak into Level 1
    assert "lex:好|好|hao4" not in l1
    assert "lex:好|好|hao4" in l4
    assert "lex:分|分|fen4" not in l1
    assert "lex:少|少|shao4" not in l1
    assert "lex:只|隻|zhi1" not in l1
    assert "lex:只|隻|zhi1" in l3
    assert "lex:喂|餵|wei4" not in l1
    assert "lex:喂|餵|wei4" in l4


def test_hsk30_tracks_ordered_by_word_frequency(client: TestClient):
    vocab_l1 = client.get(
        "/api/v1/tracks/ref:hsk30_vocab_revised/items",
        params={"stage": "1", "limit": 10},
    ).json()["items"]
    vocab_displays = [it["display"] for it in vocab_l1]
    assert vocab_displays[:5] == ["的", "是", "了", "我", "你"]

    # Writing Band 1 uses structural component-first ordering (with >=2 pull-ups)
    write_b1 = client.get(
        "/api/v1/tracks/ref:hsk30_chars_writing/items",
        params={"stage": "1", "limit": 400},
    ).json()["items"]
    write_displays = [it["display"] for it in write_b1]
    assert write_displays.index("心") < write_displays.index("想")
    assert write_displays.index("土") < write_displays.index("地")
    assert write_displays.index("女") < write_displays.index("好")
    assert write_displays.index("子") < write_displays.index("好")
    assert write_displays.index("巴") < write_displays.index("吧")


def test_session_card_includes_senses_and_other_readings(client: TestClient):
    # Queue lex:还|還|hai2 and fetch a session
    client.post(
        "/api/v1/events",
        json={
            "events": [
                {
                    "concept_key": "lex:还|還|hai2",
                    "skill": "reading",
                    "event_type": "manual_status",
                    "outcome": "queued",
                }
            ]
        },
    )
    sess = client.get("/api/v1/session", params={"skill": "reading", "limit": 5}).json()
    card = next(c for c in sess["cards"] if c["concept_key"] == "lex:还|還|hai2")
    assert len(card["senses"]) >= 1
    assert any(r["pinyin_num"] == "huan2" or r["pinyin_marked"] == "huán" for r in card["other_readings"])


def test_word_detail_and_char_detail_include_containing_words(client: TestClient):
    # 1-char word entry: 杯 should list common words containing 杯, excluding 杯 itself
    r = client.get("/api/v1/dictionary/word/杯")
    assert r.status_code == 200
    containing = r.json()["containing_words"]
    simps = [w["simplified"] for w in containing]
    assert "杯" not in simps
    assert "杯子" in simps
    assert "干杯" in simps
    beizi = next(w for w in containing if w["simplified"] == "杯子")
    assert beizi["summary"]
    assert "cup" in beizi["summary"].lower()

    # Multi-char word entry: 学生 should list longer compounds containing 学生
    r2 = client.get("/api/v1/dictionary/word/学生")
    assert r2.status_code == 200
    simps2 = [w["simplified"] for w in r2.json()["containing_words"]]
    assert "学生" not in simps2
    assert "大学生" in simps2
    assert "小学生" in simps2

    # Character detail (used from Writing study): example_words uses the same enriched list
    rc = client.get("/api/v1/concepts/char:杯")
    assert rc.status_code == 200
    ex_simps = [w["simplified"] for w in rc.json()["example_words"]]
    assert "杯" not in ex_simps
    assert "杯子" in ex_simps
    assert "干杯" in ex_simps


def test_agy_curation_prepare_ingest_finalize_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    import json
    from zwpy.etl import agy_curation

    real_ref = Path(__file__).resolve().parent.parent / "data" / "ref.db"
    assert real_ref.exists()
    monkeypatch.setattr(agy_curation, "_runs_root", lambda: tmp_path / "agy_runs")

    out_jsonl = tmp_path / "curated_senses.jsonl"
    assert (
        agy_curation.main(
            [
                "--ref-db",
                str(real_ref),
                "--out-jsonl",
                str(out_jsonl),
                "prepare",
                "--headwords",
                "懂",
                "--batch-size",
                "4",
                "--run-id",
                "test_run",
                "--force",
            ]
        )
        == 0
    )
    prep_out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    run_dir = Path(prep_out["run_dir"])
    assert prep_out["planned_headwords"] == 1
    assert (run_dir / "schema.json").exists()
    assert (run_dir / "batch_001_prompt.txt").exists()

    result_path = run_dir / "batch_001_result.json"
    result_path.write_text(
        json.dumps(
            {
                "headwords": [
                    {
                        "simplified": "懂",
                        "readings": [
                            {
                                "concept_key": "lex:懂|懂|dong3",
                                "reading_rank": 1,
                                "reading_tier": "core",
                                "classifiers": [],
                                "senses": [
                                    {
                                        "id": "1",
                                        "pos": "v",
                                        "gloss": "to understand; to comprehend",
                                        "tier": "core",
                                        "tags": [],
                                        "usage_note": "",
                                    }
                                ],
                            }
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    assert (
        agy_curation.main(
            [
                "--ref-db",
                str(real_ref),
                "--out-jsonl",
                str(out_jsonl),
                "ingest",
                "--run-dir",
                str(run_dir),
                "--batch-idx",
                "1",
                "--result-json",
                str(result_path),
                "--model-tag",
                "gemini-4-hydrogen-agy",
                "--conversation-id",
                "test-cid-123",
            ]
        )
        == 0
    )
    ing_out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert ing_out["status"] == "ok"
    assert ing_out["lexemes_saved"] == 1
    assert ing_out["conversation_id"] == "test-cid-123"

    assert (
        agy_curation.main(
            [
                "--ref-db",
                str(real_ref),
                "--out-jsonl",
                str(out_jsonl),
                "finalize",
                "--run-dir",
                str(run_dir),
            ]
        )
        == 0
    )
    fin_out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert fin_out["saved_headwords"] == 1
    assert fin_out["still_missing_headwords"] == []
    assert (run_dir / "summary.json").exists()

    # Subsequent prepare without --force should skip the already-flagship headword
    assert (
        agy_curation.main(
            [
                "--ref-db",
                str(real_ref),
                "--out-jsonl",
                str(out_jsonl),
                "prepare",
                "--headwords",
                "懂",
                "--run-id",
                "test_run_2",
            ]
        )
        == 0
    )
    prep2 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert prep2["planned_headwords"] == 0


