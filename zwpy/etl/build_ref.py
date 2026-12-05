"""Reproducible ETL pipeline that builds data/ref.db and data/hanzi_json/*.json.

Reads raw open-source datasets from RAW_DATA_DIR (default: agent_workspace/data_eval):
  - cedict_ts.u8.gz
  - makemeahanzi/{dictionary.txt, graphics.txt}
  - hsk30/{hsk30.csv, hsk30-chars.csv, hsk30-grammar.csv}
  - complete-hsk-vocabulary/complete.json

Run with:
    .venv/bin/python -m zwpy.etl.build_ref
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
    get_hanzi_json_dir,
    get_raw_data_dir,
    get_ref_db_path,
    get_ref_manifest_path,
)
from zwpy.etl.overrides import (
    PREFERRED_HSK_READINGS,
    SECONDARY_GLOSS_MARKERS,
    SYNTHETIC_LEXEMES,
)

REF_SCHEMA_VERSION = "1"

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
            etymology_json TEXT NOT NULL DEFAULT '{}'
        );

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
            pos TEXT NOT NULL DEFAULT '',
            classifiers_json TEXT NOT NULL DEFAULT '[]',
            is_separable INTEGER NOT NULL DEFAULT 0,
            separable_split_idx INTEGER,
            freq_rank INTEGER,
            is_chengyu INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_lexemes_simplified ON lexemes(simplified);
        CREATE INDEX idx_lexemes_traditional ON lexemes(traditional);
        CREATE INDEX idx_lexemes_pinyin_plain ON lexemes(pinyin_plain);

        CREATE VIRTUAL TABLE lexemes_fts USING fts5(
            concept_key UNINDEXED,
            simplified,
            traditional,
            pinyin_plain,
            pinyin_spaced,
            pinyin_num,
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
            parent_key TEXT,
            hsk_level TEXT NOT NULL,
            group_name TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            details TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            english_notes TEXT NOT NULL DEFAULT ''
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
                "pos": "",
                "classifiers": classifiers,
                "is_separable": 0,
                "separable_split_idx": None,
                "freq_rank": None,
                "is_chengyu": is_chengyu,
                "raw_is_proper": has_uppercase_pinyin(raw_py),
            }

    return lexemes


def _load_makemeahanzi(
    raw_dir: Path,
    hanzi_out_dir: Path,
    write_hanzi_json: bool = True,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str, str, str]]]:
    """Load Make Me a Hanzi dictionary + graphics, export local stroke JSONs."""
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
        rad_strokes = _extract_rad_strokes(decomp, radical, d.get("matches"))

        if write_hanzi_json and strokes:
            payload: dict[str, Any] = {
                "strokes": strokes,
                "medians": medians,
            }
            if rad_strokes:
                payload["radStrokes"] = rad_strokes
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
            "pos": pos,
            "classifiers": [],
            "is_separable": 0,
            "separable_split_idx": None,
            "freq_rank": None,
            "is_chengyu": 0,
            "raw_is_proper": False,
        }
    return key


def build_ref_db(
    raw_dir: Path | None = None,
    ref_db_path: Path | None = None,
    hanzi_out_dir: Path | None = None,
    manifest_path: Path | None = None,
    write_hanzi_json: bool = True,
    allow_removals: bool = False,
) -> dict[str, int]:
    """Build ref.db atomically and return summary counts."""
    raw_dir = raw_dir or get_raw_data_dir()
    ref_db_path = ref_db_path or get_ref_db_path()
    hanzi_out_dir = hanzi_out_dir or get_hanzi_json_dir()
    manifest_path = manifest_path or get_ref_manifest_path()

    ref_db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db_path = ref_db_path.with_suffix(".db.tmp")
    if tmp_db_path.exists():
        tmp_db_path.unlink()

    # 1. Load CC-CEDICT
    lexemes = _load_cedict(raw_dir)
    lexemes_by_simp: dict[str, list[str]] = defaultdict(list)
    for k, lx in lexemes.items():
        lexemes_by_simp[lx["simplified"]].append(k)

    # 2. Load Make Me a Hanzi + export stroke JSONs
    characters, relations = _load_makemeahanzi(
        raw_dir, hanzi_out_dir, write_hanzi_json=write_hanzi_json
    )

    # 3. Load ivankra/hsk30 (vocab 2021, chars, grammar)
    hsk30_dir = raw_dir / "hsk30"
    # Track explicit HSK30 readings by simplified headword for complete.json disambiguation
    hsk30_keys_by_simp: dict[str, list[str]] = defaultdict(list)
    curriculum_items: list[tuple[str, str, int, str, str, str]] = []

    with open(hsk30_dir / "hsk30.csv", encoding="utf-8") as f:
        hsk30_rows = list(csv.DictReader(f))

    stage_counters: dict[tuple[str, str], int] = defaultdict(int)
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
            lx["pos"] = pos
        if is_sep:
            lx["is_separable"] = 1
            lx["separable_split_idx"] = split_idx

        if matched_key not in hsk30_keys_by_simp[simp]:
            hsk30_keys_by_simp[simp].append(matched_key)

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

        # Disambiguate which form(s) belong to the HSK track entry
        if len(form_keys) == 1:
            return [form_keys[0][0]]

        if len(form_keys) > 1:
            # Rule 1: Explicit PREFERRED_HSK_READINGS override
            if simp in PREFERRED_HSK_READINGS:
                allowed = PREFERRED_HSK_READINGS[simp]
                pref = [k for k, _ in form_keys if lexemes[k]["pinyin_num"] in allowed]
                if pref:
                    return list(dict.fromkeys(pref))

            # Rule 2: Intersect with hsk30.csv verified keys for this simplified form
            if simp in hsk30_keys_by_simp:
                hsk30_set = set(hsk30_keys_by_simp[simp])
                matched = [k for k, _ in form_keys if k in hsk30_set]
                if matched:
                    return list(dict.fromkeys(matched))

            # Rule 3: Filter out proper nouns & archaic/variant-only glosses
            primary = [
                k
                for k, _ in form_keys
                if not lexemes[k]["sense_tag"]
                and not lexemes[k]["raw_is_proper"]
                and not _is_secondary_only(lexemes[k]["definitions"])
            ]
            if primary:
                return list(dict.fromkeys(primary))

            return [form_keys[0][0]]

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
                dedup_sig = (track_id, stage, rk)
                if dedup_sig in seen_track_entries:
                    continue
                seen_track_entries.add(dedup_sig)
                stage_counters[(track_id, stage)] += 1
                curriculum_items.append(
                    (
                        track_id,
                        stage,
                        stage_counters[(track_id, stage)],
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

    # 6. Load hsk30-grammar.csv (573 grammar points)
    grammar_rows: list[dict[str, Any]] = []
    with open(hsk30_dir / "hsk30-grammar.csv", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            lvl = row["Level"].strip()
            num = int(row["No"].strip())
            gkey = make_gram_key(lvl, num)
            grammar_rows.append(
                {
                    "concept_key": gkey,
                    "parent_key": None,
                    "hsk_level": lvl,
                    "group_name": row.get("Group", "").strip(),
                    "category": row.get("Category", "").strip(),
                    "details": row.get("Details", "").strip(),
                    "content": row.get("Content", "").strip(),
                    "english_notes": "",
                }
            )
            stage_counters[("ref:hsk30_grammar", lvl)] += 1
            curriculum_items.append(
                (
                    "ref:hsk30_grammar",
                    lvl,
                    stage_counters[("ref:hsk30_grammar", lvl)],
                    gkey,
                    "grammar",
                    "[]",
                )
            )

    # 7. Compute lightweight UI badges per concept from curriculum_items
    badges_map: dict[str, list[str]] = defaultdict(list)
    min_stage_rank: dict[str, int] = {}
    badge_prefix = {
        "ref:hsk30_vocab_revised": "HSK3",
        "ref:hsk20_vocab": "HSK2",
        "ref:hsk30_chars_reading": "Char",
        "ref:hsk30_chars_writing": "Write",
        "ref:hsk30_grammar": "Gram",
    }
    for track_id, stage, _order, ckey, _skill, _prereq in curriculum_items:
        pref = badge_prefix.get(track_id)
        if pref:
            tag = f"{pref}-L{stage}"
            if tag not in badges_map[ckey]:
                badges_map[ckey].append(tag)
        sr = _stage_sort_key(stage)[0]
        if ckey not in min_stage_rank or sr < min_stage_rank[ckey]:
            min_stage_rank[ckey] = sr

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
                    "ref:hsk30_grammar",
                    "HSK 3.0 Grammar Syllabus",
                    "573 HSK 3.0 grammar points",
                    "ivankra/hsk30 (hsk30-grammar.csv)",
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
                    )
                )

            conn.executemany(
                "INSERT INTO concepts (concept_key, kind, display, primary_pinyin, badges_json, sort_rank) VALUES (?, ?, ?, ?, ?, ?)",
                char_concepts_batch,
            )
            conn.executemany(
                """
                INSERT INTO characters
                    (concept_key, char, readings_json, trad_variants_json, radical, decomposition, stroke_count, etymology_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                char_rows_batch,
            )

            # Lexemes + concepts + FTS5 + word_characters + classifier relations
            lex_concepts_batch = []
            lex_rows_batch = []
            fts_rows_batch = []
            word_char_batch = []

            for k, lx in lexemes.items():
                freq = lx["freq_rank"]
                stage_r = min_stage_rank.get(k, 99)
                sort_rank = freq if freq is not None else (50000 + stage_r * 1000)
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
                        lx["pos"],
                        json.dumps(lx["classifiers"], ensure_ascii=False),
                        lx["is_separable"],
                        lx["separable_split_idx"],
                        freq,
                        lx["is_chengyu"],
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
                        " ; ".join(lx["definitions"]),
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
                     pinyin_plain, pinyin_spaced, sense_tag, definitions_json, pos,
                     classifiers_json, is_separable, separable_split_idx, freq_rank, is_chengyu)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                lex_rows_batch,
            )
            conn.executemany(
                """
                INSERT INTO lexemes_fts
                    (concept_key, simplified, traditional, pinyin_plain, pinyin_spaced, pinyin_num, definitions)
                VALUES (?, ?, ?, ?, ?, ?, ?)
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

            # Grammar points + concepts
            gram_concepts_batch = []
            gram_rows_batch = []
            for g in grammar_rows:
                gkey = g["concept_key"]
                display = g["details"] or g["category"] or g["content"][:24]
                gram_concepts_batch.append(
                    (
                        gkey,
                        "grammar",
                        display,
                        "",
                        json.dumps(badges_map.get(gkey, []), ensure_ascii=False),
                        _stage_sort_key(g["hsk_level"])[0] * 1000,
                    )
                )
                gram_rows_batch.append(
                    (
                        gkey,
                        g["parent_key"],
                        g["hsk_level"],
                        g["group_name"],
                        g["category"],
                        g["details"],
                        g["content"],
                        g["english_notes"],
                    )
                )
            conn.executemany(
                "INSERT INTO concepts (concept_key, kind, display, primary_pinyin, badges_json, sort_rank) VALUES (?, ?, ?, ?, ?, ?)",
                gram_concepts_batch,
            )
            conn.executemany(
                """
                INSERT INTO grammar_points
                    (concept_key, parent_key, hsk_level, group_name, category, details, content, english_notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                gram_rows_batch,
            )

            # Curriculum items (deduplicated by PK via INSERT OR IGNORE)
            conn.executemany(
                """
                INSERT OR IGNORE INTO curriculum_items
                    (track_id, stage, order_index, concept_key, target_skill, prereq_keys_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                curriculum_items,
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
                            "cedict": "cedict_ts.u8.gz",
                            "makemeahanzi": "local",
                            "hsk30": "ivankra/hsk30",
                            "complete_hsk": "drkameleon/complete-hsk-vocabulary",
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
            "lexemes": conn.execute("SELECT COUNT(*) FROM lexemes").fetchone()[0],
            "grammar_points": conn.execute("SELECT COUNT(*) FROM grammar_points").fetchone()[0],
            "curriculum_items": conn.execute("SELECT COUNT(*) FROM curriculum_items").fetchone()[0],
            "word_characters": conn.execute("SELECT COUNT(*) FROM word_characters").fetchone()[0],
            "concept_relations": conn.execute("SELECT COUNT(*) FROM concept_relations").fetchone()[0],
        }
        # Optimize FTS and compact DB before finalizing
        conn.execute("INSERT INTO lexemes_fts(lexemes_fts) VALUES('optimize')")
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
    parser.add_argument("--out-db", type=Path, default=None)
    parser.add_argument("--hanzi-dir", type=Path, default=None)
    parser.add_argument("--skip-hanzi-json", action="store_true")
    parser.add_argument("--allow-removals", action="store_true")
    args = parser.parse_args()

    counts = build_ref_db(
        raw_dir=args.raw_dir,
        ref_db_path=args.out_db,
        hanzi_out_dir=args.hanzi_dir,
        write_hanzi_json=not args.skip_hanzi_json,
        allow_removals=args.allow_removals,
    )
    print("Built ref.db successfully:")
    for k, v in counts.items():
        print(f"  {k}: {v:,}")


if __name__ == "__main__":
    main()
