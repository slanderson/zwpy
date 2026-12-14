"""Reproducible ETL pipeline that builds data/ref.db and data/hanzi_json/*.json.

Reads raw open-source datasets from RAW_DATA_DIR (default: raw_data/):
  - cedict_ts.u8.gz
  - makemeahanzi/{dictionary.txt, graphics.txt}
  - hsk30/{hsk30.csv, hsk30-chars.csv, hsk30-grammar.csv}
  - complete-hsk-vocabulary/complete.json
  - kaikki/kaikki.org-dictionary-Chinese.jsonl.gz  (optional Stage A enrichment)
  - subtlex/SUBTLEX-CH-WF                          (optional spoken frequency ranks)

Optionally overlays committed Stage B / Stage C curated JSONL from ETL_DATA_DIR
(default: etl_data/):
  - curated_senses.jsonl
  - curated_examples.jsonl

Run with:
    uv run python -m zwpy.etl.build_ref
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from zwpy.canon import (
    canon_pinyin,
    detect_proper_sense_tag,
    extract_hanzi,
    has_uppercase_pinyin,
    is_hanzi,
    make_char_key,
    make_gram_key,
    make_lex_key,
    pinyin_num_to_marked,
    pinyin_plain_and_spaced,
)
from zwpy.config import (
    get_etl_data_dir,
    get_hanzi_json_dir,
    get_raw_data_dir,
    get_ref_db_path,
    get_ref_manifest_path,
)
from zwpy.engine.segment import TOKENIZER_VERSION, build_ref_tokenizer, segment_text
from zwpy.etl.char_anatomy import (
    build_hint_recipe,
    compute_structural_writing_order,
    resolve_component_strokes,
)
from zwpy.etl.frequency import load_subtlex_ch
from zwpy.etl.grammar_loader import load_grammar_bundle
from zwpy.etl.kaikki import (
    build_cedict_fallback_senses,
    is_surname_only_cedict,
    is_variant_only_cedict,
    load_kaikki_index,
    match_kaikki_for_lexeme,
    normalize_hsk_pos,
    normalize_marked_pinyin,
    strip_pinyin_tones,
)
from zwpy.etl.overrides import (
    CURATED_SENSE_OVERRIDES,
    PREFERRED_HSK_READINGS,
    SECONDARY_GLOSS_MARKERS,
    SYNTHETIC_LEXEMES,
)

REF_SCHEMA_VERSION = "2"

_CEDICT_LINE_RE = re.compile(r"^(\S+)\s+(\S+)\s+\[([^\]]+)\]\s+/(.+)/\s*$")
_CEDICT_KEY_RE = re.compile(r"^([^|\[]+)\|([^\[]+)\[([^\]]+)\]$")
_CL_RE = re.compile(r"^CL:(.+)$")

# IDS operators and their arity (Unicode Ideographic Description Characters)
_IDS_ARITY: dict[str, int] = {
    "⿰": 2,
    "⿱": 2,
    "⿲": 3,
    "⿳": 3,
    "⿴": 2,
    "⿵": 2,
    "⿶": 2,
    "⿷": 2,
    "⿸": 2,
    "⿹": 2,
    "⿺": 2,
    "⿻": 2,
}

# Common Kangxi radical <-> simplified/variant component equivalences for IDS matching
_RADICAL_EQUIV: dict[str, set[str]] = {
    "人": {"人", "亻"},
    "水": {"水", "氵"},
    "手": {"手", "扌"},
    "心": {"心", "忄", "⺗"},
    "火": {"火", "灬"},
    "刀": {"刀", "刂"},
    "犬": {"犬", "犭"},
    "衣": {"衣", "衤"},
    "示": {"示", "礻"},
    "食": {"食", "饣", "飠"},
    "言": {"言", "讠"},
    "金": {"金", "钅"},
    "糸": {"糸", "纟", "糹"},
    "艸": {"艸", "艹"},
    "辵": {"辵", "辶", "⻌"},
    "阜": {"阜", "阝"},
    "邑": {"邑", "阝"},
    "肉": {"肉", "月"},
    "爪": {"爪", "爫"},
    "竹": {"竹", "⺮"},
    "玉": {"玉", "王"},
    "网": {"网", "罒"},
    "老": {"老", "耂"},
    "牛": {"牛", "牜"},
    "足": {"足", "⻊"},
    "襾": {"襾", "覀", "西"},
}


def _extract_rad_strokes(
    decomposition: str | None,
    radical: str | None,
    matches: list[Any] | None,
) -> list[int]:
    """Compute stroke indices belonging to the radical from Make Me a Hanzi IDS + matches."""
    if not decomposition or not radical or not matches:
        return []

    # Parse IDS tree into (leaf_char, path) pairs
    pos = 0
    leaf_paths: list[tuple[str, list[int]]] = []

    def parse(path: list[int]) -> None:
        nonlocal pos
        if pos >= len(decomposition):
            return
        ch = decomposition[pos]
        pos += 1
        arity = _IDS_ARITY.get(ch)
        if arity:
            for idx in range(arity):
                parse(path + [idx])
        else:
            leaf_paths.append((ch, path))

    parse([])

    targets = _RADICAL_EQUIV.get(radical, {radical})
    rad_path: list[int] | None = None
    for leaf, path in leaf_paths:
        if leaf in targets and path:
            rad_path = path
            break
    if rad_path is None:
        return []

    rad_strokes: list[int] = []
    plen = len(rad_path)
    for stroke_idx, m in enumerate(matches):
        if isinstance(m, list) and len(m) >= plen and m[:plen] == rad_path:
            rad_strokes.append(stroke_idx)
    return rad_strokes


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE ref_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE concepts (
            concept_key TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            display TEXT NOT NULL,
            primary_pinyin TEXT NOT NULL DEFAULT '',
            badges_json TEXT NOT NULL DEFAULT '[]',
            sort_rank INTEGER NOT NULL DEFAULT 999999
        );
        CREATE INDEX idx_concepts_kind ON concepts(kind);

        CREATE TABLE concept_aliases (
            alias_key TEXT PRIMARY KEY,
            canonical_key TEXT NOT NULL
        );

        CREATE TABLE characters (
            concept_key TEXT PRIMARY KEY,
            char TEXT NOT NULL UNIQUE,
            readings_json TEXT NOT NULL DEFAULT '[]',
            trad_variants_json TEXT NOT NULL DEFAULT '[]',
            radical TEXT NOT NULL DEFAULT '',
            decomposition TEXT NOT NULL DEFAULT '',
            stroke_count INTEGER NOT NULL DEFAULT 0,
            etymology_json TEXT NOT NULL DEFAULT '{}',
            anatomy_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE components (
            component_id TEXT PRIMARY KEY,
            canonical_glyph TEXT NOT NULL,
            variants_json TEXT NOT NULL DEFAULT '[]',
            kind TEXT NOT NULL,
            keyword TEXT,
            sound_hint TEXT,
            category TEXT NOT NULL DEFAULT '',
            shape_hook TEXT NOT NULL DEFAULT '',
            note TEXT,
            char_count INTEGER NOT NULL DEFAULT 0,
            hsk_char_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_components_category ON components(category);
        CREATE INDEX idx_components_glyph ON components(canonical_glyph);

        CREATE TABLE character_components (
            char_key TEXT NOT NULL,
            position INTEGER NOT NULL,
            component_id TEXT NOT NULL,
            surface_glyph TEXT NOT NULL,
            role TEXT NOT NULL,
            phonetic_reliability TEXT,
            PRIMARY KEY (char_key, position)
        );
        CREATE INDEX idx_char_comp_component ON character_components(component_id, role);

        CREATE TABLE lexemes (
            concept_key TEXT PRIMARY KEY,
            simplified TEXT NOT NULL,
            traditional TEXT NOT NULL,
            pinyin_num TEXT NOT NULL,
            pinyin_marked TEXT NOT NULL,
            pinyin_plain TEXT NOT NULL,
            pinyin_spaced TEXT NOT NULL,
            sense_tag TEXT,
            definitions_json TEXT NOT NULL,
            senses_json TEXT NOT NULL DEFAULT '[]',
            sense_source TEXT NOT NULL DEFAULT 'cedict',
            pos TEXT NOT NULL DEFAULT '',
            classifiers_json TEXT NOT NULL DEFAULT '[]',
            is_separable INTEGER NOT NULL DEFAULT 0,
            separable_split_idx INTEGER,
            freq_rank INTEGER,
            reading_rank INTEGER NOT NULL DEFAULT 99,
            reading_tier TEXT NOT NULL DEFAULT 'core',
            is_chengyu INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_lexemes_simplified ON lexemes(simplified);
        CREATE INDEX idx_lexemes_simp_rank ON lexemes(simplified, reading_rank);
        CREATE INDEX idx_lexemes_traditional ON lexemes(traditional);
        CREATE INDEX idx_lexemes_pinyin_plain ON lexemes(pinyin_plain);

        CREATE VIRTUAL TABLE lexemes_fts USING fts5(
            concept_key UNINDEXED,
            simplified,
            traditional,
            pinyin_plain,
            pinyin_spaced,
            pinyin_num,
            core_glosses,
            definitions
        );

        CREATE TABLE word_characters (
            lexeme_key TEXT NOT NULL,
            position INTEGER NOT NULL,
            char_key TEXT NOT NULL,
            contextual_pinyin TEXT NOT NULL DEFAULT '',
            contextual_trad TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (lexeme_key, position)
        );
        CREATE INDEX idx_word_characters_char ON word_characters(char_key);

        CREATE TABLE concept_relations (
            src_key TEXT NOT NULL,
            rel_type TEXT NOT NULL,
            dst_key TEXT NOT NULL,
            meta_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (src_key, rel_type, dst_key)
        );
        CREATE INDEX idx_concept_relations_src ON concept_relations(src_key, rel_type);
        CREATE INDEX idx_concept_relations_dst ON concept_relations(dst_key, rel_type);

        CREATE TABLE grammar_points (
            concept_key TEXT PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            stage INTEGER NOT NULL,
            category TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            pattern TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            explanation_md TEXT NOT NULL DEFAULT '',
            pitfalls_json TEXT NOT NULL DEFAULT '[]',
            references_json TEXT NOT NULL DEFAULT '[]',
            key_lexemes_json TEXT NOT NULL DEFAULT '[]',
            has_full_lesson INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_grammar_points_stage ON grammar_points(stage, category);

        CREATE VIRTUAL TABLE grammar_fts USING fts5(
            concept_key UNINDEXED,
            title,
            pattern,
            category,
            summary,
            explanation_md,
            key_lexemes
        );

        CREATE TABLE curriculum_tracks (
            track_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE curriculum_items (
            track_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            order_index INTEGER NOT NULL,
            concept_key TEXT NOT NULL,
            target_skill TEXT NOT NULL,
            prereq_keys_json TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (track_id, stage, concept_key, target_skill)
        );
        CREATE INDEX idx_curriculum_items_concept ON curriculum_items(concept_key);
        CREATE INDEX idx_curriculum_items_order ON curriculum_items(track_id, stage, order_index);

        CREATE TABLE ref_media_sources (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            meta_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE ref_texts (
            id TEXT PRIMARY KEY,
            media_id TEXT NOT NULL,
            seq_index INTEGER NOT NULL,
            target_concept_key TEXT,
            raw_text TEXT NOT NULL,
            pinyin TEXT NOT NULL DEFAULT '',
            en_translation TEXT NOT NULL DEFAULT '',
            tokenizer_version TEXT NOT NULL DEFAULT 'v1'
        );
        CREATE INDEX idx_ref_texts_target ON ref_texts(target_concept_key);

        CREATE TABLE ref_text_tokens (
            text_id TEXT NOT NULL,
            token_idx INTEGER NOT NULL,
            start_idx INTEGER NOT NULL,
            end_idx INTEGER NOT NULL,
            surface TEXT NOT NULL,
            token_type TEXT NOT NULL,
            pinyin TEXT NOT NULL DEFAULT '',
            concept_key TEXT,
            PRIMARY KEY (text_id, token_idx)
        );
        CREATE INDEX idx_ref_text_tokens_concept ON ref_text_tokens(concept_key);

        CREATE TABLE ref_text_concepts (
            text_id TEXT NOT NULL,
            concept_key TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'uses',
            highlight TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (text_id, concept_key)
        );
        CREATE INDEX idx_ref_text_concepts_concept ON ref_text_concepts(concept_key, role);
        """
    )


def _extract_classifiers_from_defs(defs: list[str]) -> tuple[list[str], list[str]]:
    """Split CC-CEDICT definitions into (clean_defs, classifiers)."""
    clean: list[str] = []
    classifiers: list[str] = []
    for d in defs:
        m = _CL_RE.match(d.strip())
        if m:
            raw_cls = m.group(1)
            for part in raw_cls.split(","):
                # e.g. "個|个[ge4]" -> extract simplified Hanzi
                cl_str = part.strip()
                if "|" in cl_str:
                    cl_str = cl_str.split("|", 1)[1]
                cl_str = cl_str.split("[", 1)[0].strip()
                if cl_str and cl_str not in classifiers:
                    classifiers.append(cl_str)
        else:
            clean.append(d.strip())
    return (clean or defs, classifiers)


def _is_secondary_only(definitions: list[str]) -> bool:
    """Return True if all glosses look like archaic/variant/surname/cross-ref entries."""
    if not definitions:
        return True
    for d in definitions:
        low = d.strip().lower()
        if not any(low.startswith(marker) for marker in SECONDARY_GLOSS_MARKERS):
            return False
    return True


def _stage_sort_key(stage: str) -> tuple[int, str]:
    """Order stages like '1', '2', ..., '6', '7-9' cleanly."""
    m = re.match(r"^(\d+)", stage)
    return (int(m.group(1)) if m else 999, stage)


def _parse_separable_split(web_pinyin: str) -> tuple[int, int | None]:
    """Parse 'bāng∥máng' -> (1, 1) (split after 1st syllable)."""
    if "∥" not in web_pinyin:
        return (0, None)
    left = web_pinyin.split("∥", 1)[0]
    # Count syllables in left portion by splitting on spaces/apostrophes or vowel clusters
    # In hsk30.csv, most separable verbs are 2-char words like 'bāng∥máng' (split_idx=1)
    # Use pypinyin-free heuristic: count tone-marked vowel groups or syllables
    left_clean = left.replace("·", " ").replace("'", " ").strip()
    if not left_clean:
        return (1, 1)
    # Count vowel clusters in left_clean (exact for single-word pinyin without spaces)
    vowel_groups = re.findall(r"[aeiouüāáǎàēéěèīíǐìōóǒòūúǔùǖǘǚǜ]+", left_clean.lower())
    split_idx = max(1, len(vowel_groups))
    return (1, split_idx)


def _load_cedict(raw_dir: Path) -> dict[str, dict[str, Any]]:
    """Parse CC-CEDICT into canonicalized lexeme dicts keyed by concept_key."""
    raw_rows: list[tuple[str, str, str, list[str]]] = []
    # Track which (simp, trad, canon_py) tuples have a lowercase entry
    has_lowercase_sibling: set[tuple[str, str, str]] = set()

    with gzip.open(raw_dir / "cedict_ts.u8.gz", "rt", encoding="utf-8") as f:
        for line in f:
            if line.startswith("#") or not line.strip():
                continue
            m = _CEDICT_LINE_RE.match(line)
            if not m:
                continue
            trad, simp, raw_py, defs_str = m.groups()
            cp = canon_pinyin(raw_py)
            if not cp:
                continue
            defs = [d for d in defs_str.split("/") if d.strip()]
            raw_rows.append((trad, simp, raw_py, defs))
            if not has_uppercase_pinyin(raw_py):
                has_lowercase_sibling.add((simp, trad, cp))

    lexemes: dict[str, dict[str, Any]] = {}
    for trad, simp, raw_py, defs in raw_rows:
        cp = canon_pinyin(raw_py)
        sense_tag: str | None = None
        if (simp, trad, cp) in has_lowercase_sibling and has_uppercase_pinyin(raw_py):
            sense_tag = detect_proper_sense_tag(raw_py, defs)

        key = make_lex_key(simp, trad, cp, sense_tag=sense_tag)
        clean_defs, classifiers = _extract_classifiers_from_defs(defs)
        hanzi_chars = extract_hanzi(simp)
        is_chengyu = 1 if (
            len(hanzi_chars) == 4
            and len(simp) == 4
            and any("(idiom)" in d.lower() for d in clean_defs)
        ) else 0

        if key in lexemes:
            # Merge duplicate definitions cleanly without losing glosses
            existing = lexemes[key]
            for d in clean_defs:
                if d not in existing["definitions"]:
                    existing["definitions"].append(d)
            for cl in classifiers:
                if cl not in existing["classifiers"]:
                    existing["classifiers"].append(cl)
            existing["is_chengyu"] = max(existing["is_chengyu"], is_chengyu)
        else:
            plain, spaced = pinyin_plain_and_spaced(cp)
            lexemes[key] = {
                "concept_key": key,
                "simplified": simp,
                "traditional": trad,
                "pinyin_num": cp,
                "pinyin_marked": pinyin_num_to_marked(cp),
                "pinyin_plain": plain,
                "pinyin_spaced": spaced,
                "sense_tag": sense_tag,
                "definitions": clean_defs,
                "senses": [],
                "sense_source": "cedict",
                "pos": "",
                "classifiers": classifiers,
                "is_separable": 0,
                "separable_split_idx": None,
                "freq_rank": None,
                "reading_rank": 99,
                "reading_tier": "core",
                "kaikki_match_mode": "",
                "curated_reading_rank": None,
                "curated_reading_tier": None,
                "is_chengyu": is_chengyu,
                "raw_is_proper": has_uppercase_pinyin(raw_py),
            }

    return lexemes


def _load_curated_components(etl_dir: Path) -> dict[str, dict[str, Any]]:
    """Load committed canonical component catalog (`etl_data/curated_components.jsonl`)."""
    path = etl_dir / "curated_components.jsonl"
    if not path.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            cid = obj.get("component_id")
            if cid:
                out[cid] = obj
    return out


def _load_curated_characters(etl_dir: Path) -> dict[str, dict[str, Any]]:
    """Load committed character anatomy & mnemonics (`etl_data/curated_characters.jsonl`)."""
    path = etl_dir / "curated_characters.jsonl"
    if not path.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            ch = obj.get("char")
            if ch:
                out[ch] = obj
    return out


def _load_makemeahanzi(
    raw_dir: Path,
    hanzi_out_dir: Path,
    write_hanzi_json: bool = True,
    curated_chars: dict[str, dict[str, Any]] | None = None,
    curated_components: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str, str, str]]]:
    """Load Make Me a Hanzi dictionary + graphics, export local stroke JSONs."""
    curated_chars = curated_chars or {}
    curated_components = curated_components or {}
    mmah_dir = raw_dir / "makemeahanzi"
    mmah_dict: dict[str, dict[str, Any]] = {}
    with open(mmah_dir / "dictionary.txt", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                obj = json.loads(line)
                mmah_dict[obj["character"]] = obj

    mmah_graphics: dict[str, dict[str, Any]] = {}
    with open(mmah_dir / "graphics.txt", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                obj = json.loads(line)
                mmah_graphics[obj["character"]] = obj

    if write_hanzi_json:
        hanzi_out_dir.mkdir(parents=True, exist_ok=True)

    characters: dict[str, dict[str, Any]] = {}
    relations: list[tuple[str, str, str, str]] = []

    for ch, d in mmah_dict.items():
        if not is_hanzi(ch):
            continue
        ckey = make_char_key(ch)
        gfx = mmah_graphics.get(ch)
        strokes = gfx.get("strokes", []) if gfx else []
        medians = gfx.get("medians", []) if gfx else []
        radical = d.get("radical") or ""
        decomp = d.get("decomposition") or ""
        matches = d.get("matches")
        rad_strokes = _extract_rad_strokes(decomp, radical, matches)

        cur = curated_chars.get(ch)
        anatomy: dict[str, Any] = {}
        comp_strokes: list[dict[str, Any]] = []
        if cur:
            cur_comps = cur.get("components") or []
            comp_strokes = resolve_component_strokes(
                decomp,
                matches,
                len(strokes),
                cur_comps,
                layout=cur.get("layout") or "",
            )
            hint_recipe = build_hint_recipe(cur, curated_components)
            anatomy = {
                "archetype": cur.get("archetype") or "",
                "layout": cur.get("layout") or "single",
                "components": cur_comps,
                "mnemonic": cur.get("mnemonic") or "",
                "shape_hook": cur.get("shape_hook"),
                "hint_recipe": hint_recipe,
                "trad_note": cur.get("trad_note"),
                "confusables": cur.get("confusables") or [],
            }
            if not rad_strokes:
                sem_strokes = next(
                    (cs["strokes"] for cs in comp_strokes if cs["role"] in ("semantic", "both") and cs["strokes"]),
                    [],
                )
                if sem_strokes:
                    rad_strokes = sem_strokes

        if write_hanzi_json and strokes:
            payload: dict[str, Any] = {
                "strokes": strokes,
                "medians": medians,
            }
            if rad_strokes:
                payload["radStrokes"] = rad_strokes
            if comp_strokes and any(cs["strokes"] for cs in comp_strokes):
                payload["componentStrokes"] = comp_strokes
            out_path = hanzi_out_dir / f"{ch}.json"
            out_path.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )

        readings = [canon_pinyin(p) for p in d.get("pinyin", []) if p]
        etym = d.get("etymology") or {}
        if d.get("definition"):
            etym = {**etym, "definition": d["definition"]}

        characters[ckey] = {
            "concept_key": ckey,
            "char": ch,
            "readings": readings,
            "trad_variants": [],
            "radical": radical,
            "decomposition": decomp,
            "stroke_count": len(strokes),
            "etymology": etym,
            "anatomy": anatomy,
        }

        # Populate character component graph relations
        if radical and is_hanzi(radical) and radical != ch:
            relations.append((make_char_key(radical), "radical_of", ckey, "{}"))
        phon = etym.get("phonetic")
        if phon and len(phon) == 1 and is_hanzi(phon) and phon != ch:
            relations.append((make_char_key(phon), "phonetic_of", ckey, "{}"))
        sem = etym.get("semantic")
        if sem and len(sem) == 1 and is_hanzi(sem) and sem != ch:
            relations.append((make_char_key(sem), "semantic_of", ckey, "{}"))

    return characters, relations


def _ensure_synthetic_lexeme(
    lexemes: dict[str, dict[str, Any]],
    simp: str,
    trad: str,
    raw_pinyin: str,
    definitions: list[str],
    pos: str = "",
) -> str:
    cp = canon_pinyin(raw_pinyin)
    key = make_lex_key(simp, trad or simp, cp)
    if key not in lexemes:
        plain, spaced = pinyin_plain_and_spaced(cp)
        lexemes[key] = {
            "concept_key": key,
            "simplified": simp,
            "traditional": trad or simp,
            "pinyin_num": cp,
            "pinyin_marked": pinyin_num_to_marked(cp),
            "pinyin_plain": plain,
            "pinyin_spaced": spaced,
            "sense_tag": None,
            "definitions": definitions,
            "senses": [],
            "sense_source": "cedict",
            "pos": normalize_hsk_pos(pos),
            "classifiers": [],
            "is_separable": 0,
            "separable_split_idx": None,
            "freq_rank": None,
            "reading_rank": 99,
            "reading_tier": "core",
            "kaikki_match_mode": "",
            "curated_reading_rank": None,
            "curated_reading_tier": None,
            "is_chengyu": 0,
            "raw_is_proper": False,
        }
    return key


def _load_curated_senses_jsonl(etl_dir: Path) -> dict[str, dict[str, Any]]:
    """Load Stage B curated senses JSONL keyed by concept_key if present."""
    path = etl_dir / "curated_senses.jsonl"
    if not path.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            ck = obj.get("concept_key")
            if ck:
                out[ck] = obj
    return out


def _load_curated_examples_jsonl(etl_dir: Path) -> dict[tuple[str, str], tuple[str, dict[str, str]]]:
    """Load Stage C curated examples JSONL keyed by (concept_key, sense_id) if present."""
    path = etl_dir / "curated_examples.jsonl"
    if not path.exists():
        return {}
    out: dict[tuple[str, str], tuple[str, dict[str, str]]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            ck = obj.get("concept_key")
            sid = str(obj.get("sense_id", ""))
            ex = obj.get("example")
            sense_gloss = str(obj.get("sense_gloss") or "").strip()
            if ck and sid and isinstance(ex, dict) and ex.get("zh"):
                out[(ck, sid)] = (
                    sense_gloss,
                    {
                        "zh": str(ex["zh"]).strip(),
                        "pinyin": str(ex.get("pinyin") or "").strip(),
                        "en": str(ex.get("en") or "").strip(),
                    },
                )
    return out


def build_ref_db(
    raw_dir: Path | None = None,
    ref_db_path: Path | None = None,
    hanzi_out_dir: Path | None = None,
    manifest_path: Path | None = None,
    etl_dir: Path | None = None,
    write_hanzi_json: bool = True,
    allow_removals: bool = False,
    skip_kaikki: bool = False,
) -> dict[str, int]:
    """Build ref.db atomically and return summary counts."""
    raw_dir = raw_dir or get_raw_data_dir()
    ref_db_path = ref_db_path or get_ref_db_path()
    hanzi_out_dir = hanzi_out_dir or get_hanzi_json_dir()
    manifest_path = manifest_path or get_ref_manifest_path()
    etl_dir = etl_dir or get_etl_data_dir()

    ref_db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db_path = ref_db_path.with_suffix(".db.tmp")
    if tmp_db_path.exists():
        tmp_db_path.unlink()

    # 1. Load CC-CEDICT
    lexemes = _load_cedict(raw_dir)
    lexemes_by_simp: dict[str, list[str]] = defaultdict(list)
    for k, lx in lexemes.items():
        lexemes_by_simp[lx["simplified"]].append(k)

    # 1b. Load curated character component catalog & character anatomy (optional)
    curated_components = _load_curated_components(etl_dir)
    curated_chars = _load_curated_characters(etl_dir)

    # 2. Load Make Me a Hanzi + export stroke JSONs (with per-component stroke maps)
    characters, relations = _load_makemeahanzi(
        raw_dir,
        hanzi_out_dir,
        write_hanzi_json=write_hanzi_json,
        curated_chars=curated_chars,
        curated_components=curated_components,
    )

    # 3. Load ivankra/hsk30 (vocab 2021, chars, grammar)
    hsk30_dir = raw_dir / "hsk30"
    # Track explicit HSK30 readings by simplified headword for complete.json disambiguation
    hsk30_keys_by_simp: dict[str, list[str]] = defaultdict(list)
    curriculum_items: list[tuple[str, str, int, str, str, str]] = []

    with open(hsk30_dir / "hsk30.csv", encoding="utf-8") as f:
        hsk30_rows = list(csv.DictReader(f))

    stage_counters: dict[tuple[str, str], int] = defaultdict(int)
    hsk30_key_min_stage: dict[str, str] = {}
    for row in hsk30_rows:
        simp = row["Simplified"].strip()
        trad = (row.get("Traditional") or simp).strip()
        level = row["Level"].strip()
        pos = (row.get("POS") or "").strip()
        web_py = (row.get("WebPinyin") or "").strip()
        cedict_ref = (row.get("CEDICT") or "").strip()
        is_sep, split_idx = _parse_separable_split(web_py)

        matched_key: str | None = None
        if cedict_ref:
            m = _CEDICT_KEY_RE.match(cedict_ref)
            if m:
                c_trad, c_simp, c_py = m.groups()
                cand = make_lex_key(c_simp, c_trad, c_py)
                if cand in lexemes:
                    matched_key = cand
                else:
                    # Try proper/surname variant if exact lowercase wasn't found
                    for suffix in ("#proper", "#surname"):
                        if cand + suffix in lexemes:
                            matched_key = cand + suffix
                            break

        if not matched_key:
            # Fallback: match by simplified + canon pinyin from row['Pinyin']
            row_cp = canon_pinyin(row.get("Pinyin", ""))
            for k in lexemes_by_simp.get(simp, []):
                if lexemes[k]["pinyin_num"].replace(" ", "") == row_cp.replace(" ", ""):
                    matched_key = k
                    break

        if not matched_key and simp in lexemes_by_simp:
            # Pick first non-proper entry
            cands = [k for k in lexemes_by_simp[simp] if not lexemes[k]["sense_tag"]]
            matched_key = cands[0] if cands else lexemes_by_simp[simp][0]

        if not matched_key:
            if simp in SYNTHETIC_LEXEMES:
                s_trad, s_py, s_defs, s_pos = SYNTHETIC_LEXEMES[simp]
                matched_key = _ensure_synthetic_lexeme(
                    lexemes, simp, s_trad, s_py, s_defs, pos or s_pos
                )
            else:
                matched_key = _ensure_synthetic_lexeme(
                    lexemes,
                    simp,
                    trad,
                    row.get("Pinyin", ""),
                    [f"(HSK {level} phrase: {simp})"],
                    pos,
                )
            lexemes_by_simp[simp].append(matched_key)

        lx = lexemes[matched_key]
        if pos and not lx["pos"]:
            lx["pos"] = normalize_hsk_pos(pos)
        if is_sep:
            lx["is_separable"] = 1
            lx["separable_split_idx"] = split_idx

        if matched_key not in hsk30_keys_by_simp[simp]:
            hsk30_keys_by_simp[simp].append(matched_key)
        if (
            matched_key not in hsk30_key_min_stage
            or _stage_sort_key(level) < _stage_sort_key(hsk30_key_min_stage[matched_key])
        ):
            hsk30_key_min_stage[matched_key] = level

        stage_counters[("ref:hsk30_vocab_2021", level)] += 1
        curriculum_items.append(
            (
                "ref:hsk30_vocab_2021",
                level,
                stage_counters[("ref:hsk30_vocab_2021", level)],
                matched_key,
                "reading",
                "[]",
            )
        )

    # 4. Load drkameleon/complete-hsk-vocabulary (newest-* revised HSK 3.0 & old-* HSK 2.0)
    with open(raw_dir / "complete-hsk-vocabulary/complete.json", encoding="utf-8") as f:
        complete_data: list[dict[str, Any]] = json.load(f)

    def _resolve_complete_item(item: dict[str, Any]) -> list[str]:
        simp = item["simplified"].strip()
        forms = item.get("forms", [])
        freq = item.get("frequency")
        pos_list = item.get("pos") or []

        # Enrich matching CC-CEDICT lexemes with frequency & classifiers from complete.json
        form_keys: list[tuple[str, dict[str, Any]]] = []
        for form in forms:
            f_trad = (form.get("traditional") or simp).strip()
            f_num = form.get("transcriptions", {}).get("numeric", "")
            cp = canon_pinyin(f_num)
            if not cp:
                continue
            cand = make_lex_key(simp, f_trad, cp)
            resolved: str | None = None
            if cand in lexemes:
                resolved = cand
            else:
                for suffix in ("#proper", "#surname"):
                    if cand + suffix in lexemes:
                        resolved = cand + suffix
                        break
            if resolved:
                lx = lexemes[resolved]
                if isinstance(freq, int) and (lx["freq_rank"] is None or freq < lx["freq_rank"]):
                    lx["freq_rank"] = freq
                for cl in form.get("classifiers") or []:
                    cl_clean = cl.strip()
                    if cl_clean and cl_clean not in lx["classifiers"]:
                        lx["classifiers"].append(cl_clean)
                if "i" in pos_list and len(extract_hanzi(simp)) == 4 and len(simp) == 4:
                    lx["is_chengyu"] = 1
                form_keys.append((resolved, form))

        def _canonicalize_non_variant(k: str) -> str:
            """If k is a CC-CEDICT 'variant of ...' stub, prefer a non-variant sibling with the same (simp, pinyin)."""
            lx_k = lexemes[k]
            if not is_variant_only_cedict(lx_k):
                return k
            for cand_k in lexemes_by_simp.get(lx_k["simplified"], []):
                if cand_k == k:
                    continue
                cand_lx = lexemes[cand_k]
                if (
                    cand_lx["pinyin_num"] == lx_k["pinyin_num"]
                    and not cand_lx["sense_tag"]
                    and not is_variant_only_cedict(cand_lx)
                    and not is_surname_only_cedict(cand_lx)
                ):
                    return cand_k
            return k

        def _is_archaic_hsk_doublet(k: str, peers: list[str]) -> bool:
            """Return True if k is an archaic/onomatopoeia/variant Traditional doublet when a clean peer exists."""
            lx_k = lexemes[k]
            defs_low = [d.strip().lower() for d in lx_k["definitions"]]
            joined = " ; ".join(defs_low)
            has_same_py_peer = any(
                p != k and lexemes[p]["pinyin_num"] == lx_k["pinyin_num"] for p in peers
            )
            if not has_same_py_peer:
                return False
            if is_variant_only_cedict(lx_k) or any(
                m in joined for m in ("variant of ", "old variant of ", "archaic variant of ")
            ):
                return True
            if defs_low and defs_low[0].startswith(("(classical)", "(literary)", "(archaic)", "(onom.)")):
                return True
            # Explicit archaic character doublets in HSK 1-5 that share simplified+pinyin with a common word
            if lx_k["traditional"] in ("秖", "龢", "叚", "噹", "鱻"):
                return True
            return False

        # Disambiguate which form(s) belong to the HSK track entry
        if len(form_keys) == 1:
            return [_canonicalize_non_variant(form_keys[0][0])]

        if len(form_keys) > 1:
            # Rule 1: Intersect with hsk30.csv verified per-reading keys for this simplified form
            # (prevents non-HSK bound readings like 分 fèn / 少 shào from entering HSK tracks).
            if simp in hsk30_keys_by_simp:
                hsk30_set = set(hsk30_keys_by_simp[simp])
                matched = [_canonicalize_non_variant(k) for k, _ in form_keys if k in hsk30_set]
                matched = list(dict.fromkeys(matched))
                matched_clean = [k for k in matched if not _is_archaic_hsk_doublet(k, matched)]
                if matched_clean:
                    return matched_clean
                if matched:
                    return matched

            # Rule 2: Explicit PREFERRED_HSK_READINGS fallback for headwords not in hsk30.csv
            if simp in PREFERRED_HSK_READINGS:
                allowed = PREFERRED_HSK_READINGS[simp]
                pref_all = [
                    _canonicalize_non_variant(k)
                    for k, _ in form_keys
                    if lexemes[k]["pinyin_num"] in allowed
                ]
                pref_all = list(dict.fromkeys(pref_all))
                pref_clean = [
                    k
                    for k in pref_all
                    if not lexemes[k]["sense_tag"]
                    and not is_variant_only_cedict(lexemes[k])
                    and not is_surname_only_cedict(lexemes[k])
                    and not _is_archaic_hsk_doublet(k, pref_all)
                ]
                pref = pref_clean or pref_all
                if pref:
                    return list(dict.fromkeys(pref))

            # Rule 3: Filter out proper nouns & archaic/variant-only glosses
            all_canon = list(dict.fromkeys(_canonicalize_non_variant(k) for k, _ in form_keys))
            primary = [
                k
                for k in all_canon
                if not lexemes[k]["sense_tag"]
                and not lexemes[k]["raw_is_proper"]
                and not is_variant_only_cedict(lexemes[k])
                and not is_surname_only_cedict(lexemes[k])
                and not _is_secondary_only(lexemes[k]["definitions"])
                and not _is_archaic_hsk_doublet(k, all_canon)
            ]
            if primary:
                return list(dict.fromkeys(primary))

            return [all_canon[0]]

        # No form matched CC-CEDICT: check hsk30_keys_by_simp or synthetic overrides
        if simp in hsk30_keys_by_simp:
            return [hsk30_keys_by_simp[simp][0]]

        if simp in SYNTHETIC_LEXEMES:
            s_trad, s_py, s_defs, s_pos = SYNTHETIC_LEXEMES[simp]
            k = _ensure_synthetic_lexeme(lexemes, simp, s_trad, s_py, s_defs, s_pos)
            lexemes_by_simp[simp].append(k)
            if isinstance(freq, int):
                lexemes[k]["freq_rank"] = freq
            return [k]

        if forms:
            f0 = forms[0]
            f_trad = (f0.get("traditional") or simp).strip()
            f_num = f0.get("transcriptions", {}).get("numeric", "")
            f_defs = f0.get("meanings") or [simp]
            k = _ensure_synthetic_lexeme(
                lexemes, simp, f_trad, f_num, f_defs, "/".join(pos_list[:2])
            )
            lexemes_by_simp[simp].append(k)
            if isinstance(freq, int):
                lexemes[k]["freq_rank"] = freq
            return [k]

        return []

    seen_track_entries: set[tuple[str, str, str]] = set()
    for item in complete_data:
        # Deduplicate repeated level tags (e.g. ['old-2', 'old-2'])
        raw_levels = list(dict.fromkeys(item.get("level") or []))
        resolved_keys = _resolve_complete_item(item)
        if not resolved_keys:
            continue

        # complete.json tags levels by bare simplified headword (earliest level only).
        # When a polyphonic headword has readings introduced at different levels in official
        # hsk30.csv (e.g. 好 hǎo in L1 vs 好 hào in L4), keep higher-level secondary readings
        # at their official HSK 3.0 stage instead of dumping them into Level 1.
        known_2021_ranks = [
            _stage_sort_key(hsk30_key_min_stage[rk])
            for rk in resolved_keys
            if rk in hsk30_key_min_stage
        ]
        min_2021_rank = min(known_2021_ranks) if known_2021_ranks else None
        old_level_count = sum(1 for lv in raw_levels if lv.startswith("old-"))

        for lvl in raw_levels:
            track_id: str | None = None
            stage: str | None = None
            if lvl.startswith("newest-"):
                track_id = "ref:hsk30_vocab_revised"
                stage = lvl[len("newest-") :]
                if stage == "7":
                    stage = "7-9"
            elif lvl.startswith("old-"):
                track_id = "ref:hsk20_vocab"
                stage = lvl[len("old-") :]

            if not track_id or not stage:
                continue

            for rk in resolved_keys:
                target_stage = stage
                if min_2021_rank is not None and rk in hsk30_key_min_stage:
                    k_stage = hsk30_key_min_stage[rk]
                    k_rank = _stage_sort_key(k_stage)
                    if k_rank > min_2021_rank:
                        if track_id == "ref:hsk30_vocab_revised":
                            if k_rank > _stage_sort_key(stage):
                                target_stage = k_stage
                        elif track_id == "ref:hsk20_vocab" and old_level_count == 1:
                            # Don't drag a later-level reading (e.g. 好 hào) into an earlier HSK 2.0 level
                            continue

                dedup_sig = (track_id, target_stage, rk)
                if dedup_sig in seen_track_entries:
                    continue
                seen_track_entries.add(dedup_sig)
                stage_counters[(track_id, target_stage)] += 1
                curriculum_items.append(
                    (
                        track_id,
                        target_stage,
                        stage_counters[(track_id, target_stage)],
                        rk,
                        "reading",
                        "[]",
                    )
                )

    # 5. Load hsk30-chars.csv (3,000 reading chars + 1,200 writing chars)
    with open(hsk30_dir / "hsk30-chars.csv", encoding="utf-8") as f:
        char_rows = list(csv.DictReader(f))

    for row in char_rows:
        ch = row["Hanzi"].strip()
        if not is_hanzi(ch):
            continue
        ckey = make_char_key(ch)
        trad_val = (row.get("Traditional") or "").strip()
        if ckey in characters and trad_val and trad_val != ch:
            for tc in trad_val.split():
                if tc and tc not in characters[ckey]["trad_variants"]:
                    characters[ckey]["trad_variants"].append(tc)

        lvl = row["Level"].strip()
        if lvl:
            stage_counters[("ref:hsk30_chars_reading", lvl)] += 1
            curriculum_items.append(
                (
                    "ref:hsk30_chars_reading",
                    lvl,
                    stage_counters[("ref:hsk30_chars_reading", lvl)],
                    ckey,
                    "char_reading",
                    "[]",
                )
            )
        wlvl = (row.get("WritingLevel") or "").strip()
        if wlvl:
            stage_counters[("ref:hsk30_chars_writing", wlvl)] += 1
            curriculum_items.append(
                (
                    "ref:hsk30_chars_writing",
                    wlvl,
                    stage_counters[("ref:hsk30_chars_writing", wlvl)],
                    ckey,
                    "writing",
                    "[]",
                )
            )

    # 6. Load curated grammar ontology & staged lessons (202 source-agnostic concepts + spoken sentences)
    grammar_rows, grammar_sentences = load_grammar_bundle()

    def _resolve_lexemes_for_surface(surface: str, max_hits: int = 2) -> list[str]:
        """Resolve a simplified headword to its canonical lexeme key(s) in ref.db."""
        cands = lexemes_by_simp.get(surface, [])
        if not cands:
            return []
        # Prefer HSK 3.0 primary readings, then non-proper entries sorted by frequency
        hsk_pref = set(hsk30_keys_by_simp.get(surface, []))
        ranked = sorted(
            cands,
            key=lambda k: (
                0 if k in hsk_pref else 1,
                1 if lexemes[k].get("sense_tag") else 0,
                lexemes[k].get("freq_rank") or 999999,
            ),
        )
        # Keep non-proper readings (or first entry if all tagged)
        non_proper = [k for k in ranked if not lexemes[k].get("sense_tag")]
        chosen = non_proper[:max_hits] if non_proper else ranked[:1]
        return chosen

    for g in grammar_rows:
        gkey = g["concept_key"]
        stage_str = str(g["stage"])
        stage_counters[("ref:grammar_core", stage_str)] += 1
        curriculum_items.append(
            (
                "ref:grammar_core",
                stage_str,
                stage_counters[("ref:grammar_core", stage_str)],
                gkey,
                "grammar",
                "[]",
            )
        )
        # Bidirectional contrast links
        for other_gkey in g.get("contrast_keys", []):
            relations.append((gkey, "contrasts_with", other_gkey, "{}"))
            relations.append((other_gkey, "contrasts_with", gkey, "{}"))
        # Key lexeme links (grammar -> lexeme, queried in both directions)
        for surface in g.get("key_lexemes", []):
            for lkey in _resolve_lexemes_for_surface(surface, max_hits=2):
                relations.append(
                    (gkey, "uses_lexeme", lkey, json.dumps({"surface": surface}, ensure_ascii=False))
                )

    # 7. Compute lightweight UI badges & curriculum membership per concept
    badges_map: dict[str, list[str]] = defaultdict(list)
    min_stage_rank: dict[str, int] = {}
    hsk_vocab_keys: set[str] = set()
    badge_prefix = {
        "ref:hsk30_vocab_revised": "HSK3",
        "ref:hsk20_vocab": "HSK2",
        "ref:hsk30_chars_reading": "Char",
        "ref:hsk30_chars_writing": "Write",
        "ref:grammar_core": "Gram",
    }
    for track_id, stage, _order, ckey, _skill, _prereq in curriculum_items:
        pref = badge_prefix.get(track_id)
        if pref:
            tag = f"{pref}-L{stage}"
            if tag not in badges_map[ckey]:
                badges_map[ckey].append(tag)
        if track_id in ("ref:hsk30_vocab_revised", "ref:hsk30_vocab_2021", "ref:hsk20_vocab"):
            hsk_vocab_keys.add(ckey)
        sr = _stage_sort_key(stage)[0]
        if ckey not in min_stage_rank or sr < min_stage_rank[ckey]:
            min_stage_rank[ckey] = sr

    # 7b. Stage A — SUBTLEX-CH frequencies & Kaikki/Wiktionary join
    subtlex = load_subtlex_ch(raw_dir)
    subtlex_applied = 0
    for k, lx in lexemes.items():
        # Never assign common-word frequency rank to surname/proper/variant stubs
        if (
            lx["sense_tag"] in ("surname", "proper")
            or is_surname_only_cedict(lx)
            or is_variant_only_cedict(lx)
        ):
            lx["freq_rank"] = None
            continue
        sub = subtlex.get(lx["simplified"])
        if sub is not None:
            lx["freq_rank"] = sub.rank
            subtlex_applied += 1

    kaikki_matched = 0
    kaikki_path = raw_dir / "kaikki" / "kaikki.org-dictionary-Chinese.jsonl.gz"
    if not skip_kaikki and kaikki_path.exists():
        target_words: set[str] = set()
        plain_counts: dict[tuple[str, str], int] = defaultdict(int)
        for lx in lexemes.values():
            target_words.add(lx["traditional"])
            target_words.add(lx["simplified"])
            plain = strip_pinyin_tones(normalize_marked_pinyin(lx["pinyin_marked"]))
            plain_counts[(lx["simplified"], plain)] += 1

        kaikki_index = load_kaikki_index(raw_dir, target_words=target_words)
        for k, lx in lexemes.items():
            plain = strip_pinyin_tones(normalize_marked_pinyin(lx["pinyin_marked"]))
            colliding = {plain} if plain_counts[(lx["simplified"], plain)] > 1 else set()
            matched = match_kaikki_for_lexeme(lx, kaikki_index, sibling_pinyins_plain=colliding)
            if matched:
                lx["senses"] = matched["senses"]
                lx["sense_source"] = "kaikki"
                lx["kaikki_match_mode"] = matched["match_mode"]
                if matched["pos"]:
                    lx["pos"] = matched["pos"]
                for cl in matched["classifiers"]:
                    if cl not in lx["classifiers"]:
                        lx["classifiers"].append(cl)
                kaikki_matched += 1

    # Populate clean structured fallback senses for any lexeme without Kaikki match
    for lx in lexemes.values():
        if not lx["senses"]:
            lx["senses"] = build_cedict_fallback_senses(lx)
            lx["sense_source"] = "cedict"
        if lx["pos"]:
            lx["pos"] = normalize_hsk_pos(lx["pos"])

    # 7c. Stage B — Grounded LLM curated senses JSONL + manual overrides
    curated_senses = _load_curated_senses_jsonl(etl_dir)
    curated_applied = 0
    curated_by_simp_py: dict[tuple[str, str], dict[str, Any]] = {}
    for k, cur in curated_senses.items():
        if k not in lexemes:
            continue
        lx = lexemes[k]
        senses = cur.get("senses")
        if isinstance(senses, list) and senses:
            lx["senses"] = senses
            lx["sense_source"] = "curated"
            curated_applied += 1
            curated_by_simp_py.setdefault((lx["simplified"], lx["pinyin_num"]), cur)
        if cur.get("pos"):
            lx["pos"] = normalize_hsk_pos(str(cur["pos"]))
        elif isinstance(senses, list) and senses:
            pos_list = list(dict.fromkeys(s.get("pos", "") for s in senses if s.get("pos") and s.get("tier") != "rare"))
            if pos_list:
                lx["pos"] = "/".join(pos_list[:2])
        for cl in cur.get("classifiers") or []:
            if cl and cl not in lx["classifiers"]:
                lx["classifiers"].append(cl)
        if cur.get("reading_rank") is not None:
            lx["curated_reading_rank"] = int(cur["reading_rank"])
        if cur.get("reading_tier") in ("core", "secondary", "rare"):
            lx["curated_reading_tier"] = cur["reading_tier"]

    # Propagate curated senses to HSK-tracked orthographic variant doublets (e.g. 复习|複習)
    # and demote non-HSK orthographic doublets (e.g. 哪裡/哪裏, 鮮/鱻, 惡心/噁心) to rare so
    # the dictionary UI never shows duplicate identical-reading entries.
    for simp, keys in lexemes_by_simp.items():
        by_py: dict[str, list[str]] = defaultdict(list)
        for k in keys:
            by_py[lexemes[k]["pinyin_num"]].append(k)
        for py, group in by_py.items():
            if len(group) <= 1:
                continue
            cur_parent = curated_by_simp_py.get((simp, py))
            # Check for identical-definition or variant-gloss doublets
            def _def_sig(defs_list: list[str]) -> tuple[str, ...]:
                meta = ("also written ", "also pr. ", "taiwan pr. ", "see also ")
                cleaned = [d.strip().lower() for d in defs_list if d.strip() and not d.strip().lower().startswith(meta)]
                return tuple(cleaned or [d.strip().lower() for d in defs_list])

            # Prefer curated and HSK-tracked canonical keys first so identical-def
            # doublets (e.g. 仿佛 彷彿 vs 仿佛) keep the HSK-tracked entry non-rare.
            ordered_group = sorted(
                group,
                key=lambda k: (
                    0 if lexemes[k]["sense_source"] == "curated" else 1,
                    0 if k in hsk_vocab_keys else 1,
                    1 if is_variant_only_cedict(lexemes[k]) else 0,
                    k,
                ),
            )
            non_var_keys = [
                k
                for k in ordered_group
                if not lexemes[k]["sense_tag"]
                and not is_variant_only_cedict(lexemes[k])
            ]
            seen_def_sigs: set[tuple[str, ...]] = set()
            for k in ordered_group:
                lx = lexemes[k]
                if lx["sense_source"] == "curated":
                    seen_def_sigs.add(_def_sig(lx["definitions"]))
                    continue
                sig = _def_sig(lx["definitions"])
                has_var = is_variant_only_cedict(lx)
                is_dup = (sig in seen_def_sigs) or (has_var and bool(non_var_keys))
                if not is_dup:
                    seen_def_sigs.add(sig)
                    continue
                if cur_parent and k in hsk_vocab_keys:
                    lx["senses"] = cur_parent["senses"]
                    lx["sense_source"] = "curated"
                    if cur_parent.get("pos"):
                        lx["pos"] = normalize_hsk_pos(str(cur_parent["pos"]))
                if k not in hsk_vocab_keys:
                    lx["curated_reading_tier"] = "rare"

    # Manual overrides always take highest precedence
    override_applied = 0
    for k, ov in CURATED_SENSE_OVERRIDES.items():
        if k not in lexemes:
            continue
        lx = lexemes[k]
        if ov.get("senses"):
            lx["senses"] = ov["senses"]
            lx["sense_source"] = "override"
            override_applied += 1
        if ov.get("pos"):
            lx["pos"] = normalize_hsk_pos(str(ov["pos"]))
        if ov.get("reading_rank") is not None:
            lx["curated_reading_rank"] = int(ov["reading_rank"])
        if ov.get("reading_tier") in ("core", "secondary", "rare"):
            lx["curated_reading_tier"] = ov["reading_tier"]

    # 7d. Stage C — Curated example sentences JSONL
    curated_examples = _load_curated_examples_jsonl(etl_dir)
    examples_attached = 0
    for k, lx in lexemes.items():
        for s in lx["senses"]:
            sid = str(s.get("id", ""))
            rec = curated_examples.get((k, sid))
            if not rec:
                continue
            ex_gloss, ex = rec
            if ex_gloss and ex_gloss != str(s.get("gloss") or "").strip():
                continue
            s["example"] = ex
            examples_attached += 1

    # 7e. Compute reading_tier & reading_rank per simplified headword
    tier_order = {"core": 0, "secondary": 1, "rare": 2}
    for simp, keys in lexemes_by_simp.items():
        pref_tuple = PREFERRED_HSK_READINGS.get(simp, ())

        # Identify whether a headword has at least one non-rare reading
        non_rare_flags: dict[str, bool] = {}
        for k in keys:
            lx = lexemes[k]
            is_stub = (
                lx["sense_tag"] in ("surname", "proper")
                or is_surname_only_cedict(lx)
                or is_variant_only_cedict(lx)
            )
            all_senses_rare = bool(lx["senses"]) and all(s.get("tier") == "rare" for s in lx["senses"])
            # Keep HSK-tracked non-stub words (e.g. formal/literary 之, 此) non-rare
            is_stub_rare = is_stub or (all_senses_rare and k not in hsk_vocab_keys)
            non_rare_flags[k] = not is_stub_rare

        non_rare_count = sum(1 for v in non_rare_flags.values() if v)

        for k in keys:
            lx = lexemes[k]
            if lx["curated_reading_tier"] is not None:
                lx["reading_tier"] = lx["curated_reading_tier"]
            elif not non_rare_flags[k]:
                lx["reading_tier"] = "rare"
            elif (
                non_rare_count == 1
                or k in hsk_vocab_keys
                or lx["pinyin_num"] in pref_tuple
            ):
                lx["reading_tier"] = "core"
            else:
                lx["reading_tier"] = "secondary"

        def _reading_sort_key(k: str) -> tuple[Any, ...]:
            lx = lexemes[k]
            cur_rank = lx["curated_reading_rank"] if lx["curated_reading_rank"] is not None else 999
            t_ord = tier_order.get(lx["reading_tier"], 2)
            pref_idx = pref_tuple.index(lx["pinyin_num"]) if lx["pinyin_num"] in pref_tuple else 99
            stage_r = min_stage_rank.get(k, 99)
            kaikki_pri = 0 if lx["kaikki_match_mode"] == "exact_primary" else (1 if lx["kaikki_match_mode"] else 2)
            non_rare_senses = sum(1 for s in lx["senses"] if s.get("tier") != "rare")
            return (cur_rank, t_ord, pref_idx, stage_r, kaikki_pri, -non_rare_senses, k)

        ordered_keys = sorted(keys, key=_reading_sort_key)
        for rank_idx, k in enumerate(ordered_keys, start=1):
            lexemes[k]["reading_rank"] = rank_idx

    # 7f. Order characters.readings_json by lexeme reading_rank when single-char lexemes exist
    for ckey, c in characters.items():
        ch = c["char"]
        char_lex_keys = lexemes_by_simp.get(ch)
        if not char_lex_keys:
            continue
        ranked_lex = sorted(
            (lexemes[k] for k in char_lex_keys if lexemes[k]["reading_tier"] != "rare"),
            key=lambda lx: lx["reading_rank"],
        )
        ordered_py: list[str] = []
        for lx in ranked_lex:
            if lx["pinyin_num"] and lx["pinyin_num"] not in ordered_py:
                ordered_py.append(lx["pinyin_num"])
        for old_py in c["readings"]:
            if old_py and old_py not in ordered_py:
                ordered_py.append(old_py)
        if ordered_py:
            c["readings"] = ordered_py

    # 7g. Order HSK vocabulary and character track stages by spoken word frequency (SUBTLEX-CH).
    # Tracks impose their own order via order_index; grammar and custom tracks preserve syllabus order.
    char_best_freq: dict[str, int] = {}
    for lx in lexemes.values():
        fr = lx["freq_rank"]
        if fr is None:
            continue
        for ch in extract_hanzi(lx["simplified"]):
            prev = char_best_freq.get(ch)
            if prev is None or fr < prev:
                char_best_freq[ch] = fr

    freq_vocab_tracks = {
        "ref:hsk30_vocab_revised",
        "ref:hsk30_vocab_2021",
        "ref:hsk20_vocab",
    }
    freq_char_tracks = {
        "ref:hsk30_chars_writing",
        "ref:hsk30_chars_reading",
    }
    grouped_items: dict[tuple[str, str], list[tuple[str, str, int, str, str, str]]] = defaultdict(list)
    for row_tuple in curriculum_items:
        grouped_items[(row_tuple[0], row_tuple[1])].append(row_tuple)

    reordered_curriculum_items: list[tuple[str, str, int, str, str, str]] = []
    writing_structural_report: dict[str, Any] = {}
    writing_by_stage_raw: dict[str, list[str]] = defaultdict(list)

    for (tid, stg), group in grouped_items.items():
        if tid == "ref:hsk30_chars_writing" and curated_chars:
            for r in group:
                if r[3] in characters:
                    writing_by_stage_raw[stg].append(characters[r[3]]["char"])
            continue
        if tid in freq_vocab_tracks:
            group.sort(
                key=lambda r: (
                    lexemes[r[3]]["freq_rank"]
                    if r[3] in lexemes and lexemes[r[3]]["freq_rank"] is not None
                    else 999999,
                    lexemes[r[3]]["reading_rank"] if r[3] in lexemes else 999,
                    r[2],
                )
            )
            for idx, r in enumerate(group, start=1):
                reordered_curriculum_items.append((r[0], r[1], idx, r[3], r[4], r[5]))
        elif tid in freq_char_tracks:
            group.sort(
                key=lambda r: (
                    char_best_freq.get(characters[r[3]]["char"], 999999)
                    if r[3] in characters
                    else 999999,
                    characters[r[3]]["stroke_count"] if r[3] in characters else 999,
                    r[2],
                )
            )
            for idx, r in enumerate(group, start=1):
                reordered_curriculum_items.append((r[0], r[1], idx, r[3], r[4], r[5]))
        else:
            reordered_curriculum_items.extend(group)

    if writing_by_stage_raw:
        stroke_counts_by_char = {c["char"]: c["stroke_count"] for c in characters.values()}
        ordered_writing, writing_structural_report = compute_structural_writing_order(
            writing_by_stage_raw,
            curated_chars,
            curated_components,
            char_best_freq,
            stroke_counts_by_char,
            pull_up_threshold=2,
        )
        pulled_info = writing_structural_report.get("pulled") or {}
        for stg, idx, ch, prereq_chars in ordered_writing:
            ckey = make_char_key(ch)
            prereq_keys = [make_char_key(p) for p in prereq_chars]
            reordered_curriculum_items.append(
                (
                    "ref:hsk30_chars_writing",
                    stg,
                    idx,
                    ckey,
                    "writing",
                    json.dumps(prereq_keys, ensure_ascii=False),
                )
            )
            if ch in pulled_info and ckey in characters and characters[ckey].get("anatomy"):
                characters[ckey]["anatomy"]["pulled_meta"] = pulled_info[ch]

    curriculum_items = reordered_curriculum_items

    # 8. Write everything into tmp_db_path inside a single transaction
    conn = sqlite3.connect(tmp_db_path)
    try:
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA journal_mode=MEMORY")
        _create_schema(conn)

        with conn:
            # Curriculum tracks
            tracks = [
                (
                    "ref:hsk30_vocab_revised",
                    "HSK 3.0 Vocabulary (Revised)",
                    "Revised HSK 3.0 vocabulary syllabus (Levels 1–9)",
                    "drkameleon/complete-hsk-vocabulary (newest-*)",
                ),
                (
                    "ref:hsk20_vocab",
                    "HSK 2.0 Vocabulary (Classic)",
                    "Classic 6-level HSK 2.0 vocabulary syllabus (Levels 1–6)",
                    "drkameleon/complete-hsk-vocabulary (old-*)",
                ),
                (
                    "ref:hsk30_vocab_2021",
                    "HSK 3.0 Vocabulary (2021)",
                    "Original 2021 HSK 3.0 vocabulary syllabus (Levels 1–9)",
                    "ivankra/hsk30 (hsk30.csv)",
                ),
                (
                    "ref:hsk30_chars_reading",
                    "HSK 3.0 Characters (Reading)",
                    "3,000 HSK 3.0 reading characters",
                    "ivankra/hsk30 (hsk30-chars.csv)",
                ),
                (
                    "ref:hsk30_chars_writing",
                    "HSK 3.0 Characters (Writing)",
                    "1,200 HSK 3.0 handwritten characters",
                    "ivankra/hsk30 (hsk30-chars.csv)",
                ),
                (
                    "ref:grammar_core",
                    "Mandarin Grammar Curriculum",
                    "202 curated learner-oriented Mandarin grammar concepts (Stages 1–7)",
                    "zwpy curated (HSK 3.0, AllSet, Yufa!, Ross & Ma, Li & Thompson, Liu Yuehua)",
                ),
            ]
            conn.executemany(
                "INSERT INTO curriculum_tracks (track_id, name, description, source) VALUES (?, ?, ?, ?)",
                tracks,
            )

            # Characters + concepts
            char_concepts_batch = []
            char_rows_batch = []
            for ckey, c in characters.items():
                primary_py = pinyin_num_to_marked(c["readings"][0]) if c["readings"] else ""
                sort_rank = min_stage_rank.get(ckey, 99) * 10000 + c["stroke_count"]
                char_concepts_batch.append(
                    (
                        ckey,
                        "char",
                        c["char"],
                        primary_py,
                        json.dumps(badges_map.get(ckey, []), ensure_ascii=False),
                        sort_rank,
                    )
                )
                char_rows_batch.append(
                    (
                        ckey,
                        c["char"],
                        json.dumps(c["readings"], ensure_ascii=False),
                        json.dumps(c["trad_variants"], ensure_ascii=False),
                        c["radical"],
                        c["decomposition"],
                        c["stroke_count"],
                        json.dumps(c["etymology"], ensure_ascii=False),
                        json.dumps(c.get("anatomy") or {}, ensure_ascii=False),
                    )
                )

            conn.executemany(
                "INSERT INTO concepts (concept_key, kind, display, primary_pinyin, badges_json, sort_rank) VALUES (?, ?, ?, ?, ?, ?)",
                char_concepts_batch,
            )
            conn.executemany(
                """
                INSERT INTO characters
                    (concept_key, char, readings_json, trad_variants_json, radical, decomposition, stroke_count, etymology_json, anatomy_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                char_rows_batch,
            )

            # Curated components + character_components join table
            if curated_components:
                comp_char_counts: dict[str, set[str]] = defaultdict(set)
                comp_hsk_counts: dict[str, set[str]] = defaultdict(set)
                char_comp_batch: list[tuple[str, int, str, str, str, str | None]] = []

                for ckey, c in characters.items():
                    anat = c.get("anatomy") or {}
                    comps_list = anat.get("components") or []
                    is_hsk_char = bool(badges_map.get(ckey))
                    for pos_idx, cref in enumerate(comps_list):
                        cid = cref.get("component_id")
                        if not cid or cid not in curated_components:
                            continue
                        comp_char_counts[cid].add(ckey)
                        if is_hsk_char:
                            comp_hsk_counts[cid].add(ckey)
                        char_comp_batch.append(
                            (
                                ckey,
                                pos_idx,
                                cid,
                                cref.get("surface_glyph") or "",
                                cref.get("role") or "structural",
                                cref.get("phonetic_reliability"),
                            )
                        )

                comp_rows_batch = []
                for cid in sorted(curated_components.keys()):
                    cm = curated_components[cid]
                    comp_rows_batch.append(
                        (
                            cid,
                            cm["canonical_glyph"],
                            json.dumps(cm.get("variants") or [cm["canonical_glyph"]], ensure_ascii=False),
                            cm["kind"],
                            cm.get("keyword"),
                            cm.get("sound_hint"),
                            cm.get("category") or "",
                            cm.get("shape_hook") or "",
                            cm.get("note"),
                            len(comp_char_counts.get(cid, set())),
                            len(comp_hsk_counts.get(cid, set())),
                        )
                    )
                conn.executemany(
                    """
                    INSERT INTO components
                        (component_id, canonical_glyph, variants_json, kind, keyword, sound_hint,
                         category, shape_hook, note, char_count, hsk_char_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    comp_rows_batch,
                )
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO character_components
                        (char_key, position, component_id, surface_glyph, role, phonetic_reliability)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    char_comp_batch,
                )

            # Lexemes + concepts + FTS5 + word_characters + classifier relations + ref_texts
            lex_concepts_batch = []
            lex_rows_batch = []
            fts_rows_batch = []
            word_char_batch = []
            dict_ref_texts_batch = []
            dict_ref_tokens_batch = []
            example_seq = 0

            for k, lx in lexemes.items():
                freq = lx["freq_rank"]
                stage_r = min_stage_rank.get(k, 99)
                base_rank = freq if freq is not None else (120000 + stage_r * 1000)
                if lx["reading_tier"] == "rare":
                    sort_rank = 500000 + base_rank
                else:
                    sort_rank = base_rank * 10 + min(lx["reading_rank"], 9)
                lex_concepts_batch.append(
                    (
                        k,
                        "lexeme",
                        lx["simplified"],
                        lx["pinyin_marked"],
                        json.dumps(badges_map.get(k, []), ensure_ascii=False),
                        sort_rank,
                    )
                )
                defs_json = json.dumps(lx["definitions"], ensure_ascii=False)
                senses_json = json.dumps(lx["senses"], ensure_ascii=False)
                lex_rows_batch.append(
                    (
                        k,
                        lx["simplified"],
                        lx["traditional"],
                        lx["pinyin_num"],
                        lx["pinyin_marked"],
                        lx["pinyin_plain"],
                        lx["pinyin_spaced"],
                        lx["sense_tag"],
                        defs_json,
                        senses_json,
                        lx["sense_source"],
                        lx["pos"],
                        json.dumps(lx["classifiers"], ensure_ascii=False),
                        lx["is_separable"],
                        lx["separable_split_idx"],
                        freq,
                        lx["reading_rank"],
                        lx["reading_tier"],
                        lx["is_chengyu"],
                    )
                )

                # Index core glosses separately from full definitions for cleaner English ranking
                core_gloss_list = [
                    s["gloss"] for s in lx["senses"] if s.get("tier") == "core" and s.get("gloss")
                ]
                if not core_gloss_list:
                    core_gloss_list = [
                        s["gloss"] for s in lx["senses"] if s.get("tier") == "secondary" and s.get("gloss")
                    ]
                all_gloss_list = list(
                    dict.fromkeys(
                        [s["gloss"] for s in lx["senses"] if s.get("gloss")] + lx["definitions"]
                    )
                )
                fts_rows_batch.append(
                    (
                        k,
                        lx["simplified"],
                        lx["traditional"],
                        lx["pinyin_plain"],
                        lx["pinyin_spaced"],
                        lx["pinyin_num"],
                        " ; ".join(core_gloss_list),
                        " ; ".join(all_gloss_list),
                    )
                )

                # Materialize any curated sense examples into ref_texts
                for s in lx["senses"]:
                    ex = s.get("example")
                    if isinstance(ex, dict) and ex.get("zh"):
                        example_seq += 1
                        sid = str(s.get("id", example_seq))
                        ex_hash = hashlib.sha1(f"{k}:{sid}:{ex['zh']}".encode("utf-8")).hexdigest()[:12]
                        tid = f"ref:ex:{ex_hash}"
                        dict_ref_texts_batch.append(
                            (
                                tid,
                                "ref:dict_examples",
                                example_seq,
                                k,
                                ex["zh"],
                                ex.get("en", ""),
                                TOKENIZER_VERSION,
                            )
                        )

                # Link constituent Hanzi characters only (skip digits/Latin/middle dots)
                simp = lx["simplified"]
                trad = lx["traditional"]
                py_tokens = lx["pinyin_num"].split()
                same_len_trad = len(simp) == len(trad)
                same_len_py = len(simp) == len(py_tokens)
                pos_idx = 0
                for i, ch in enumerate(simp):
                    if not is_hanzi(ch):
                        continue
                    word_char_batch.append(
                        (
                            k,
                            pos_idx,
                            make_char_key(ch),
                            py_tokens[i] if same_len_py else "",
                            trad[i] if same_len_trad else "",
                        )
                    )
                    pos_idx += 1

                # Classifier relations
                for cl in lx["classifiers"]:
                    if len(cl) == 1 and is_hanzi(cl):
                        relations.append((make_char_key(cl), "classifier_for", k, "{}"))

            conn.executemany(
                "INSERT INTO concepts (concept_key, kind, display, primary_pinyin, badges_json, sort_rank) VALUES (?, ?, ?, ?, ?, ?)",
                lex_concepts_batch,
            )
            conn.executemany(
                """
                INSERT INTO lexemes
                    (concept_key, simplified, traditional, pinyin_num, pinyin_marked,
                     pinyin_plain, pinyin_spaced, sense_tag, definitions_json, senses_json,
                     sense_source, pos, classifiers_json, is_separable, separable_split_idx,
                     freq_rank, reading_rank, reading_tier, is_chengyu)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                lex_rows_batch,
            )
            conn.executemany(
                """
                INSERT INTO lexemes_fts
                    (concept_key, simplified, traditional, pinyin_plain, pinyin_spaced,
                     pinyin_num, core_glosses, definitions)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                fts_rows_batch,
            )
            conn.executemany(
                """
                INSERT OR IGNORE INTO word_characters
                    (lexeme_key, position, char_key, contextual_pinyin, contextual_trad)
                VALUES (?, ?, ?, ?, ?)
                """,
                word_char_batch,
            )

            # Grammar points + concepts + FTS
            gram_concepts_batch = []
            gram_rows_batch = []
            gram_fts_batch = []
            for g in grammar_rows:
                gkey = g["concept_key"]
                key_lex_list = g.get("key_lexemes", [])
                gram_concepts_batch.append(
                    (
                        gkey,
                        "grammar",
                        g["title"],
                        g["pattern"],
                        json.dumps(badges_map.get(gkey, []), ensure_ascii=False),
                        g["stage"] * 1000 + g["order_in_catalog"],
                    )
                )
                gram_rows_batch.append(
                    (
                        gkey,
                        g["slug"],
                        g["stage"],
                        g["category"],
                        g["title"],
                        g["pattern"],
                        g["summary"],
                        g["explanation_md"],
                        json.dumps(g.get("pitfalls", []), ensure_ascii=False),
                        json.dumps(g.get("references", []), ensure_ascii=False),
                        json.dumps(key_lex_list, ensure_ascii=False),
                        1 if g.get("has_full_lesson") else 0,
                    )
                )
                gram_fts_batch.append(
                    (
                        gkey,
                        g["title"],
                        g["pattern"],
                        g["category"],
                        g["summary"],
                        g["explanation_md"],
                        " ".join(key_lex_list),
                    )
                )
            conn.executemany(
                "INSERT INTO concepts (concept_key, kind, display, primary_pinyin, badges_json, sort_rank) VALUES (?, ?, ?, ?, ?, ?)",
                gram_concepts_batch,
            )
            conn.executemany(
                """
                INSERT INTO grammar_points (
                    concept_key, slug, stage, category, title, pattern, summary,
                    explanation_md, pitfalls_json, references_json, key_lexemes_json,
                    has_full_lesson
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                gram_rows_batch,
            )
            conn.executemany(
                """
                INSERT INTO grammar_fts (
                    concept_key, title, pattern, category, summary, explanation_md, key_lexemes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                gram_fts_batch,
            )

            # Curriculum items (deduplicated by PK via INSERT OR IGNORE)
            # Inserted before text segmentation so build_ref_tokenizer can use HSK stages.
            conn.executemany(
                """
                INSERT OR IGNORE INTO curriculum_items
                    (track_id, stage, order_index, concept_key, target_skill, prereq_keys_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                curriculum_items,
            )

            ref_tokenizer = build_ref_tokenizer(conn, schema_prefix="")

            if dict_ref_texts_batch:
                conn.execute(
                    "INSERT INTO ref_media_sources (id, kind, title, meta_json) VALUES (?, ?, ?, ?)",
                    (
                        "ref:dict_examples",
                        "dictionary_examples",
                        "Dictionary Sense Examples",
                        json.dumps({"tokenizer_version": TOKENIZER_VERSION}),
                    ),
                )
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO ref_texts
                        (id, media_id, seq_index, target_concept_key, raw_text, en_translation, tokenizer_version)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    dict_ref_texts_batch,
                )
                for tid, _mid, _seq, _ck, raw_text, _en, _tv in dict_ref_texts_batch:
                    for t_idx, tok in enumerate(segment_text(raw_text, tokenizer=ref_tokenizer)):
                        tok_ckey = None
                        if tok["token_type"] == "word":
                            resolved = _resolve_lexemes_for_surface(tok["surface"], max_hits=1)
                            tok_ckey = resolved[0] if resolved else None
                        dict_ref_tokens_batch.append(
                            (
                                tid,
                                t_idx,
                                tok["start"],
                                tok["end"],
                                tok["surface"],
                                tok["token_type"],
                                tok["pinyin"],
                                tok_ckey,
                            )
                        )
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO ref_text_tokens
                        (text_id, token_idx, start_idx, end_idx, surface, token_type, pinyin, concept_key)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    dict_ref_tokens_batch,
                )

            # Curated grammar example sentences -> ref_media_sources, ref_texts, ref_text_tokens, ref_text_concepts
            if grammar_sentences:
                conn.execute(
                    """
                    INSERT INTO ref_media_sources (id, kind, title, meta_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        "ref:grammar_examples",
                        "grammar_sentences",
                        "Curated Grammar Example Sentences",
                        json.dumps({"tokenizer_version": TOKENIZER_VERSION}),
                    ),
                )
                ref_texts_batch = []
                ref_tokens_batch = []
                ref_text_concepts_batch = []
                def _fallback_sentence_pinyin(raw_text: str, toks: list[dict[str, Any]]) -> str:
                    parts: list[str] = []
                    for idx_t, tok in enumerate(toks):
                        py = tok["pinyin"]
                        if not py:
                            continue
                        surf = tok["surface"]
                        # Collapse standalone erhua 儿 onto preceding syllable (e.g. zhè ér -> zhèr)
                        if (
                            surf == "儿"
                            and parts
                            and not (
                                idx_t + 1 < len(toks)
                                and toks[idx_t + 1]["surface"].startswith(("子", "童", "歌", "科"))
                            )
                            and not (idx_t > 0 and toks[idx_t - 1]["surface"].endswith(("女", "幼", "孤", "胎")))
                        ):
                            parts[-1] = parts[-1] + "r"
                            continue
                        # Collapse trailing erhua inside multi-char token (e.g. diǎn ér / huì er)
                        if (
                            len(surf) >= 2
                            and surf.endswith("儿")
                            and not surf.endswith(("女儿", "孤儿", "幼儿", "胎儿"))
                            and (py.endswith(" ér") or py.endswith(" er"))
                        ):
                            py = py.rsplit(" ", 1)[0] + "r"
                        parts.append(py)
                    return " ".join(parts).strip()

                for s in grammar_sentences:
                    toks = segment_text(s["raw_text"], tokenizer=ref_tokenizer)
                    sent_pinyin = (
                        s["pinyin"]
                        if s.get("pinyin")
                        else _fallback_sentence_pinyin(s["raw_text"], toks)
                    )
                    ref_texts_batch.append(
                        (
                            s["text_id"],
                            s["media_id"],
                            s["seq_index"],
                            s["primary_concept_key"],
                            s["raw_text"],
                            sent_pinyin,
                            s["en_translation"],
                            TOKENIZER_VERSION,
                        )
                    )
                    for tok_idx, tok in enumerate(toks):
                        tok_ckey = None
                        if tok["token_type"] == "word":
                            resolved = _resolve_lexemes_for_surface(tok["surface"], max_hits=1)
                            tok_ckey = resolved[0] if resolved else None
                        ref_tokens_batch.append(
                            (
                                s["text_id"],
                                tok_idx,
                                tok["start"],
                                tok["end"],
                                tok["surface"],
                                tok["token_type"],
                                tok["pinyin"],
                                tok_ckey,
                            )
                        )
                    ref_text_concepts_batch.append(
                        (
                            s["text_id"],
                            s["primary_concept_key"],
                            "primary",
                            s["highlight"],
                            s["note"],
                        )
                    )
                    for sec_key in s.get("secondary_concept_keys", []):
                        ref_text_concepts_batch.append(
                            (s["text_id"], sec_key, "uses", "", "")
                        )

                conn.executemany(
                    """
                    INSERT INTO ref_texts (
                        id, media_id, seq_index, target_concept_key, raw_text,
                        pinyin, en_translation, tokenizer_version
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ref_texts_batch,
                )
                conn.executemany(
                    """
                    INSERT INTO ref_text_tokens (
                        text_id, token_idx, start_idx, end_idx, surface,
                        token_type, pinyin, concept_key
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ref_tokens_batch,
                )
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO ref_text_concepts (
                        text_id, concept_key, role, highlight, note
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    ref_text_concepts_batch,
                )

            # Concept relations (deduplicated via INSERT OR IGNORE)
            conn.executemany(
                """
                INSERT OR IGNORE INTO concept_relations (src_key, rel_type, dst_key, meta_json)
                VALUES (?, ?, ?, ?)
                """,
                relations,
            )

            # Metadata
            built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            meta_rows = [
                ("schema_version", REF_SCHEMA_VERSION),
                ("built_at", built_at),
                (
                    "dataset_versions_json",
                    json.dumps(
                        {
                            "cedict": "cedict_ts.u8.gz (CC-BY-SA 4.0)",
                            "makemeahanzi": "local",
                            "hsk30": "ivankra/hsk30",
                            "complete_hsk": "drkameleon/complete-hsk-vocabulary",
                            "kaikki_wiktionary": (
                                f"kaikki.org Chinese (CC-BY-SA 4.0, matched={kaikki_matched})"
                                if kaikki_matched
                                else "skipped"
                            ),
                            "subtlex_ch": (
                                f"SUBTLEX-CH-WF (applied={subtlex_applied})"
                                if subtlex_applied
                                else "absent"
                            ),
                            "curated_senses": curated_applied,
                            "curated_examples": examples_attached,
                            "curated_components": len(curated_components),
                            "curated_characters": len(curated_chars),
                            "writing_pulled_prereqs": writing_structural_report.get("pulled_count", 0),
                            "manual_overrides": override_applied,
                        }
                    ),
                ),
            ]
            conn.executemany("INSERT INTO ref_meta (key, value) VALUES (?, ?)", meta_rows)

        # Drift protection check against previous manifest
        all_keys = sorted(
            row[0] for row in conn.execute("SELECT concept_key FROM concepts").fetchall()
        )
        aliases = {
            row[0] for row in conn.execute("SELECT alias_key FROM concept_aliases").fetchall()
        }
        if manifest_path.exists() and not allow_removals:
            prev = json.loads(manifest_path.read_text(encoding="utf-8"))
            prev_keys = set(prev.get("concept_keys", []))
            curr_keys = set(all_keys)
            removed = sorted((prev_keys - curr_keys) - aliases)
            if removed:
                raise RuntimeError(
                    f"ETL key drift detected: {len(removed)} concept_keys removed without aliases "
                    f"(sample: {removed[:10]}). Re-run with --allow-removals if intentional."
                )

        counts = {
            "concepts": conn.execute("SELECT COUNT(*) FROM concepts").fetchone()[0],
            "characters": conn.execute("SELECT COUNT(*) FROM characters").fetchone()[0],
            "components": conn.execute("SELECT COUNT(*) FROM components").fetchone()[0],
            "character_components": conn.execute("SELECT COUNT(*) FROM character_components").fetchone()[0],
            "curated_characters": len(curated_chars),
            "lexemes": conn.execute("SELECT COUNT(*) FROM lexemes").fetchone()[0],
            "kaikki_enriched": kaikki_matched,
            "subtlex_ranked": subtlex_applied,
            "curated_senses": curated_applied,
            "ref_texts": conn.execute("SELECT COUNT(*) FROM ref_texts").fetchone()[0],
            "grammar_points": conn.execute("SELECT COUNT(*) FROM grammar_points").fetchone()[0],
            "ref_texts": conn.execute("SELECT COUNT(*) FROM ref_texts").fetchone()[0],
            "ref_text_concepts": conn.execute("SELECT COUNT(*) FROM ref_text_concepts").fetchone()[0],
            "curriculum_items": conn.execute("SELECT COUNT(*) FROM curriculum_items").fetchone()[0],
            "word_characters": conn.execute("SELECT COUNT(*) FROM word_characters").fetchone()[0],
            "concept_relations": conn.execute("SELECT COUNT(*) FROM concept_relations").fetchone()[0],
        }
        # Optimize FTS and compact DB before finalizing
        conn.execute("INSERT INTO lexemes_fts(lexemes_fts) VALUES('optimize')")
        conn.execute("INSERT INTO grammar_fts(grammar_fts) VALUES('optimize')")
        conn.commit()
    finally:
        conn.close()

    # Atomic swap
    tmp_db_path.replace(ref_db_path)

    # Write manifest
    digest = hashlib.sha256("\n".join(all_keys).encode("utf-8")).hexdigest()
    manifest_payload = {
        "schema_version": REF_SCHEMA_VERSION,
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "counts": counts,
        "keys_sha256": digest,
        "concept_keys": all_keys,
    }
    manifest_path.write_text(
        json.dumps(manifest_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Build zwpy ref.db and local hanzi-writer JSONs.")
    parser.add_argument("--raw-dir", type=Path, default=None)
    parser.add_argument("--etl-dir", type=Path, default=None)
    parser.add_argument("--out-db", type=Path, default=None)
    parser.add_argument("--hanzi-dir", type=Path, default=None)
    parser.add_argument("--skip-hanzi-json", action="store_true")
    parser.add_argument("--skip-kaikki", action="store_true")
    parser.add_argument("--allow-removals", action="store_true")
    args = parser.parse_args()

    counts = build_ref_db(
        raw_dir=args.raw_dir,
        etl_dir=args.etl_dir,
        ref_db_path=args.out_db,
        hanzi_out_dir=args.hanzi_dir,
        write_hanzi_json=not args.skip_hanzi_json,
        allow_removals=args.allow_removals,
        skip_kaikki=args.skip_kaikki,
    )
    print("Built ref.db successfully:")
    for k, v in counts.items():
        print(f"  {k}: {v:,}")


if __name__ == "__main__":
    main()
