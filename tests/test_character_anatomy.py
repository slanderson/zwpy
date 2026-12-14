"""Unit & API integration tests for character anatomy, stroke mapping, and structural SRS ordering."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zwpy.etl.char_anatomy import (
    build_hint_recipe,
    compute_structural_writing_order,
    contains_cjk,
    resolve_component_strokes,
)


def test_resolve_component_strokes_with_complement_recovery():
    # Standard clean split: 清 = ⿰氵青 (11 strokes: 0-2 water, 3-10 qing)
    matches_clean = [[0], [0], [0], [1], [1], [1], [1], [1], [1], [1], [1]]
    res = resolve_component_strokes(
        "⿰氵青",
        matches_clean,
        11,
        [
            {"component_id": "comp:水", "surface_glyph": "氵", "role": "semantic", "ids_path": [0]},
            {"component_id": "comp:青", "surface_glyph": "青", "role": "phonetic", "ids_path": [1]},
        ],
        layout="left_right",
    )
    assert res[0]["strokes"] == [0, 1, 2]
    assert res[1]["strokes"] == [3, 4, 5, 6, 7, 8, 9, 10]

    # Partial null / '？' complement recovery: 有 = ⿸？月 (strokes 0,1 = null, 2..5 = [1])
    matches_partial = [None, None, [1], [1], [1], [1]]
    res2 = resolve_component_strokes(
        "⿸？月",
        matches_partial,
        6,
        [
            {"component_id": "comp:手", "surface_glyph": "𠂇", "role": "semantic", "ids_path": []},
            {"component_id": "comp:月#flesh", "surface_glyph": "月", "role": "semantic", "ids_path": [1]},
        ],
        layout="surround",
    )
    assert res2[0]["strokes"] == [0, 1]
    assert res2[1]["strokes"] == [2, 3, 4, 5]


def test_build_hint_recipe_is_deterministic_and_cjk_free():
    comps = {
        "comp:水": {"keyword": "water", "sound_hint": None},
        "comp:青": {"keyword": "blue-green", "sound_hint": "qīng"},
        "comp:宀": {"keyword": "roof", "sound_hint": None},
        "comp:豕": {"keyword": "pig", "sound_hint": None},
        "comp:彳": {"keyword": "step", "sound_hint": None},
        "comp:艮": {"keyword": None, "sound_hint": "gèn"},
    }
    r_qing = build_hint_recipe(
        {
            "layout": "left_right",
            "components": [
                {"component_id": "comp:水", "role": "semantic"},
                {"component_id": "comp:青", "role": "phonetic", "phonetic_reliability": "exact"},
            ],
        },
        comps,
    )
    assert r_qing == "Left: water · Right: qīng (sound)"
    assert not contains_cjk(r_qing)

    r_hen = build_hint_recipe(
        {
            "layout": "left_right",
            "components": [
                {"component_id": "comp:彳", "role": "semantic"},
                {"component_id": "comp:艮", "role": "phonetic", "phonetic_reliability": "near"},
            ],
        },
        comps,
    )
    assert r_hen == "Left: step · Right: gèn (near sound)"
    assert not contains_cjk(r_hen)

    r_single = build_hint_recipe(
        {
            "layout": "single",
            "components": [],
            "shape_hook": "Three jagged vertical peaks rising from a flat base (山)",
        },
        comps,
    )
    assert "Three jagged" in r_single
    assert not contains_cjk(r_single)


def test_compute_structural_writing_order_pulls_up_threshold_2_and_respects_dag():
    writing_by_stage = {
        "1": ["想", "忘", "好", "女", "子"],
        "2": ["心", "相", "木", "目"],
    }
    curated_components = {
        "comp:心": {"canonical_glyph": "心"},
        "comp:相": {"canonical_glyph": "相"},
        "comp:木": {"canonical_glyph": "木"},
        "comp:目": {"canonical_glyph": "目"},
        "comp:女": {"canonical_glyph": "女"},
        "comp:子": {"canonical_glyph": "子"},
    }
    curated_chars = {
        "想": {"components": [{"component_id": "comp:相"}, {"component_id": "comp:心"}]},
        "忘": {"components": [{"component_id": "comp:心"}]},
        "好": {"components": [{"component_id": "comp:女"}, {"component_id": "comp:子"}]},
        "相": {"components": [{"component_id": "comp:木"}, {"component_id": "comp:目"}]},
        "心": {"components": []},
        "女": {"components": []},
        "子": {"components": []},
        "木": {"components": []},
        "目": {"components": []},
    }
    freqs = {"想": 10, "好": 15, "忘": 80, "心": 300, "女": 200, "子": 180, "相": 400, "木": 500, "目": 600}
    strokes = {"想": 13, "忘": 7, "好": 6, "心": 4, "女": 3, "子": 3, "相": 9, "木": 4, "目": 5}

    ordered, report = compute_structural_writing_order(
        writing_by_stage,
        curated_chars,
        curated_components,
        freqs,
        strokes,
        pull_up_threshold=2,
    )

    # 心 unlocks 2 Band 1 chars (想, 忘) -> pulled up into Band 1!
    # 相 only unlocks 1 Band 1 char (想) -> stays in Band 2!
    assert "心" in report["pulled"]
    assert "相" not in report["pulled"]

    b1 = [ch for stg, _idx, ch, _pre in ordered if stg == "1"]
    b2 = [ch for stg, _idx, ch, _pre in ordered if stg == "2"]

    assert b1.index("心") < b1.index("想")
    assert b1.index("心") < b1.index("忘")
    assert b1.index("女") < b1.index("好")
    assert b1.index("子") < b1.index("好")
    assert b2.index("木") < b2.index("相")
    assert b2.index("目") < b2.index("相")


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    real_data = Path(__file__).resolve().parent.parent / "data"
    assert (real_data / "ref.db").exists(), "Run build_ref before running API tests"
    monkeypatch.setenv("ZWPY_DATA_DIR", str(real_data))
    monkeypatch.setenv("ZWPY_AUTH_ENABLED", "0")
    monkeypatch.setattr("zwpy.config.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.db.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.api.routes.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.config.get_audio_cache_dir", lambda: tmp_path / "audio_cache")
    monkeypatch.setattr("zwpy.api.routes.get_audio_cache_dir", lambda: tmp_path / "audio_cache")

    from zwpy.main import create_app

    app = create_app()
    with TestClient(app) as tc:
        yield tc


def test_character_and_component_api_endpoints(client: TestClient):
    # Building-Block Atlas list
    atlas = client.get("/api/v1/components", params={"min_chars": 3}).json()
    assert atlas["total"] > 100
    assert len(atlas["categories"]) >= 5

    # Disambiguated component profiles (月#flesh vs 月#moon, 阝#left vs 阝#right)
    flesh = client.get("/api/v1/components/detail", params={"id": "comp:月#flesh"}).json()
    assert flesh["component_id"] == "comp:月#flesh"
    assert flesh["char_count"] >= 5

    left_ear = client.get("/api/v1/components/detail", params={"id": "comp:阝#left"}).json()
    assert left_ear["component_id"] == "comp:阝#left"
    assert left_ear["char_count"] >= 3

    # Character Anatomy detail + recursive components + families + separate personal mnemonic
    detail = client.get("/api/v1/characters/想").json()
    assert detail["char"] == "想"
    assert detail["anatomy"]["archetype"] in ("sound_meaning", "meaning_combo")
    assert detail["anatomy"]["hint_recipe"]
    assert not contains_cjk(detail["anatomy"]["hint_recipe"])
    assert any(c["component_id"] == "comp:心" for c in detail["anatomy"]["components"])
    assert any(c.get("sub_components") for c in detail["anatomy"]["components"])

    # Save a personal character mnemonic on char:想 and confirm it doesn't collide with lex:想|想|xiang3
    r_save = client.put("/api/v1/concepts/char:想/note", json={"note_md": "My custom想 hook"})
    assert r_save.status_code == 200
    detail2 = client.get("/api/v1/characters/想").json()
    assert detail2["note_md"] == "My custom想 hook"

    # Writing session cards include hydrated anatomy & note_md
    sess = client.get("/api/v1/session", params={"skill": "writing", "limit": 5}).json()
    assert len(sess["cards"]) == 5
    first = sess["cards"][0]
    assert first["anatomy"] is not None
    assert first["anatomy"]["hint_recipe"]
    assert not contains_cjk(first["anatomy"]["hint_recipe"])

    # Local hanzi JSON includes componentStrokes for compound characters
    hz = client.get("/static/hanzi/清.json").json()
    assert "componentStrokes" in hz
    all_mapped = sorted(s for cs in hz["componentStrokes"] for s in cs["strokes"])
    assert all_mapped == list(range(len(hz["strokes"])))
