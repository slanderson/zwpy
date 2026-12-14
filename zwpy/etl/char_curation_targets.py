"""Target character & candidate component discovery for grounded character anatomy curation.

Reads:
  - data/ref.db              (HSK 3.0 Writing Bands 1-3, Vocab L1-L9, curated senses, freq ranks)
  - raw_data/makemeahanzi/   (dictionary.txt + graphics.txt: IDS, matches, etymology, stroke counts)
  - raw_data/kaikki/         (kaikki.org-dictionary-Chinese.jsonl.gz: English Wiktionary Glyph Origin)

Caches extracted single-character Wiktionary glyph origins to git-ignored
`raw_data/kaikki_glyph_origins_cache.json` so subsequent prepare runs take <100ms.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zwpy.canon import is_hanzi
from zwpy.etl.char_anatomy import (
    IDS_ARITY,
    parse_ids_tree,
    summarize_ids_for_prompt,
)

# 40 diverse high-signal characters covering every archetype, disambiguation, fused/partial-null IDS,
# bound semantic radical, bound phonetic family, and simplified re-build.
BENCHMARK_CHARS: tuple[str, ...] = (
    # Single pictographs & ideographs
    "木", "日", "山", "水", "心", "手", "本", "末", "上",
    # Clean phonetic series (青)
    "青", "清", "请", "晴", "情",
    # Layered multi-level compounds
    "想", "相", "树", "做", "谢",
    # Bound semantic radicals (no standalone modern word)
    "家", "安", "这", "花", "病", "冷", "国", "放",
    # Bound phonetic blocks (艮, 夬, 戋)
    "很", "跟", "快", "钱",
    # Disambiguated double-duty shapes (月 moon/flesh, 阝 left/right, 王/jade, 礻/衤)
    "明", "胖", "院", "都", "玩", "礼", "裤",
    # Simplified re-builds (Traditional clarifies vs self-explanatory)
    "听", "爱", "汉", "观", "尘", "灭",
    # Opaque / grammatical / fused / partial-null IDS
    "的", "我", "有", "经", "那", "不", "年",
)

# Map surface IDS glyphs to their canonical component_id (handling variant merges cleanly).
# Note: 月, 阝, 王, 又 are disambiguated contextually at character curation time!
SURFACE_TO_CANONICAL_ID: dict[str, str] = {
    "氵": "comp:水",
    "氺": "comp:水",
    "扌": "comp:手",
    "龵": "comp:手",
    "亻": "comp:人",
    "𠆢": "comp:人",
    "忄": "comp:心",
    "⺗": "comp:心",
    "灬": "comp:火",
    "刂": "comp:刀",
    "⺈": "comp:刀",
    "讠": "comp:言",
    "钅": "comp:金",
    "饣": "comp:食",
    "飠": "comp:食",
    "纟": "comp:纟",
    "糸": "comp:纟",
    "糹": "comp:纟",
    "衤": "comp:衣",
    "礻": "comp:示",
    "犭": "comp:犭",
    "犬": "comp:犭",
    "⺮": "comp:竹",
    "⻊": "comp:足",
    "牜": "comp:牛",
    "爫": "comp:爪",
    "罒": "comp:网",
    "耂": "comp:老",
    "艹": "comp:艹",
    "艸": "comp:艹",
    "辶": "comp:辶",
    "⻌": "comp:辶",
    "辵": "comp:辶",
    "攵": "comp:攵",
    "攴": "comp:攵",
    "⺼": "comp:月#flesh",
    "肉": "comp:月#flesh",
    "𤣩": "comp:王#jade",
    "覀": "comp:西",
    "襾": "comp:西",
    "⺌": "comp:小",
    "⺍": "comp:小",
    "丷": "comp:八",
    "⺶": "comp:羊",
    "⺷": "comp:羊",
    "镸": "comp:长",
}

# Explicit double-duty / foundational components always seeded into the canonical catalog
DISAMBIGUATED_SEEDS: list[dict[str, Any]] = [
    {
        "component_id": "comp:月#moon",
        "canonical_glyph": "月",
        "variants": ["月"],
        "hint_kind": "standalone",
        "hint_note": "Moon / month / time (in 明, 期, 朝, 望). Distinct from comp:月#flesh (body/meat).",
    },
    {
        "component_id": "comp:月#flesh",
        "canonical_glyph": "月",
        "variants": ["⺼", "月", "肉"],
        "hint_kind": "variant",
        "hint_note": "Compressed form of 肉 (flesh/body) on left or bottom of body words (胖, 脸, 脚, 肚, 脑, 服, 朋).",
    },
    {
        "component_id": "comp:阝#left",
        "canonical_glyph": "阝",
        "variants": ["阝", "阜"],
        "hint_kind": "bound_semantic",
        "hint_note": "LEFT side only (from 阜): hill, wall, steps, terrain (院, 阳, 阴, 队, 防, 除, 际).",
    },
    {
        "component_id": "comp:阝#right",
        "canonical_glyph": "阝",
        "variants": ["阝", "邑"],
        "hint_kind": "bound_semantic",
        "hint_note": "RIGHT side only (from 邑): city, town, district, place (都, 那, 邮, 部, 邻, 郊, 邦).",
    },
    {
        "component_id": "comp:王",
        "canonical_glyph": "王",
        "variants": ["王"],
        "hint_kind": "standalone",
        "hint_note": "King / ruler (standalone or phonetic wáng, e.g. 望, 往, 皇).",
    },
    {
        "component_id": "comp:王#jade",
        "canonical_glyph": "王",
        "variants": ["王", "玉", "𤣩"],
        "hint_kind": "variant",
        "hint_note": "Compressed form of 玉 (jade/gem) on the left side — drops the dot (玩, 现, 球, 珠, 班, 理, 环).",
    },
    {
        "component_id": "comp:又",
        "canonical_glyph": "又",
        "variants": ["又"],
        "hint_kind": "standalone",
        "hint_note": "Right hand / again (in 友, 取, 双, 受, 反, 支).",
    },
    {
        "component_id": "comp:又#shorthand",
        "canonical_glyph": "又",
        "variants": ["又"],
        "hint_kind": "simplified_mark",
        "hint_note": "Simplified Chinese shorthand replacing complex Traditional components (汉, 难, 欢, 观, 戏, 树, 对, 权, 仅).",
    },
    {
        "component_id": "comp:水",
        "canonical_glyph": "水",
        "variants": ["水", "氵", "氺"],
        "hint_kind": "standalone",
        "hint_note": "Water / liquid (standalone 水, left 氵, bottom 氺).",
    },
    {
        "component_id": "comp:手",
        "canonical_glyph": "手",
        "variants": ["手", "扌", "龵"],
        "hint_kind": "standalone",
        "hint_note": "Hand / manual action (standalone 手, left 扌).",
    },
    {
        "component_id": "comp:人",
        "canonical_glyph": "人",
        "variants": ["人", "亻", "𠆢"],
        "hint_kind": "standalone",
        "hint_note": "Person (standalone 人, left 亻, top 𠆢).",
    },
    {
        "component_id": "comp:心",
        "canonical_glyph": "心",
        "variants": ["心", "忄", "⺗"],
        "hint_kind": "standalone",
        "hint_note": "Heart / mind / emotion (standalone/bottom 心, left 忄, bottom ⺗).",
    },
    {
        "component_id": "comp:火",
        "canonical_glyph": "火",
        "variants": ["火", "灬"],
        "hint_kind": "standalone",
        "hint_note": "Fire / heat (standalone/left 火, bottom four dots 灬).",
    },
    {
        "component_id": "comp:刀",
        "canonical_glyph": "刀",
        "variants": ["刀", "刂", "⺈"],
        "hint_kind": "standalone",
        "hint_note": "Knife / cut (standalone 刀, right standing knife 刂, top ⺈).",
    },
    {
        "component_id": "comp:言",
        "canonical_glyph": "言",
        "variants": ["言", "讠"],
        "hint_kind": "standalone",
        "hint_note": "Speech / words / language (standalone 言, simplified left 讠).",
    },
    {
        "component_id": "comp:金",
        "canonical_glyph": "金",
        "variants": ["金", "钅"],
        "hint_kind": "standalone",
        "hint_note": "Metal / gold / money (standalone 金, simplified left 钅).",
    },
    {
        "component_id": "comp:食",
        "canonical_glyph": "食",
        "variants": ["食", "饣", "飠"],
        "hint_kind": "standalone",
        "hint_note": "Food / eat (standalone 食, simplified left 饣).",
    },
    {
        "component_id": "comp:纟",
        "canonical_glyph": "纟",
        "variants": ["纟", "糸", "丝"],
        "hint_kind": "bound_semantic",
        "hint_note": "Silk / thread / tie / textile (left 纟, bottom 糸).",
    },
    {
        "component_id": "comp:衣",
        "canonical_glyph": "衣",
        "variants": ["衣", "衤"],
        "hint_kind": "standalone",
        "hint_note": "Clothing (standalone 衣, left 衤 with TWO dots — contrast with 礻 spirit which has ONE dot).",
    },
    {
        "component_id": "comp:示",
        "canonical_glyph": "示",
        "variants": ["示", "礻"],
        "hint_kind": "standalone",
        "hint_note": "Spirit / altar / ritual (standalone 示, left 礻 with ONE dot — contrast with 衤 clothing which has TWO dots).",
    },
    {
        "component_id": "comp:犭",
        "canonical_glyph": "犭",
        "variants": ["犭", "犬"],
        "hint_kind": "bound_semantic",
        "hint_note": "Animal / dog / beast (left 犭, literary standalone 犬).",
    },
    {
        "component_id": "comp:竹",
        "canonical_glyph": "竹",
        "variants": ["竹", "⺮"],
        "hint_kind": "standalone",
        "hint_note": "Bamboo (standalone 竹, top ⺮).",
    },
    {
        "component_id": "comp:足",
        "canonical_glyph": "足",
        "variants": ["足", "⻊"],
        "hint_kind": "standalone",
        "hint_note": "Foot / leg / movement (standalone/bottom 足, left ⻊).",
    },
    {
        "component_id": "comp:牛",
        "canonical_glyph": "牛",
        "variants": ["牛", "牜"],
        "hint_kind": "standalone",
        "hint_note": "Cow / ox (standalone 牛, left 牜).",
    },
    {
        "component_id": "comp:爪",
        "canonical_glyph": "爪",
        "variants": ["爪", "爫"],
        "hint_kind": "standalone",
        "hint_note": "Claw / reaching hand from above (standalone 爪, top 爫).",
    },
    {
        "component_id": "comp:网",
        "canonical_glyph": "网",
        "variants": ["网", "罒"],
        "hint_kind": "standalone",
        "hint_note": "Net / mesh (standalone 网, compressed top 罒).",
    },
    {
        "component_id": "comp:老",
        "canonical_glyph": "老",
        "variants": ["老", "耂"],
        "hint_kind": "standalone",
        "hint_note": "Old / elder (standalone 老, top 耂).",
    },
    {
        "component_id": "comp:艹",
        "canonical_glyph": "艹",
        "variants": ["艹", "艸"],
        "hint_kind": "bound_semantic",
        "hint_note": "Grass / plant / herb (top 艹).",
    },
    {
        "component_id": "comp:辶",
        "canonical_glyph": "辶",
        "variants": ["辶", "⻌", "辵"],
        "hint_kind": "bound_semantic",
        "hint_note": "Walk / road / motion (bottom-left wrap 辶).",
    },
    {
        "component_id": "comp:攵",
        "canonical_glyph": "攵",
        "variants": ["攵", "攴"],
        "hint_kind": "bound_semantic",
        "hint_note": "Tap / hand with stick / action (right 攵 in 放, 教, 改, 收, 故, 数).",
    },
    {
        "component_id": "comp:宀",
        "canonical_glyph": "宀",
        "variants": ["宀"],
        "hint_kind": "bound_semantic",
        "hint_note": "Roof / house (top 宀 in 家, 安, 定, 室, 客, 字, 完).",
    },
    {
        "component_id": "comp:冖",
        "canonical_glyph": "冖",
        "variants": ["冖"],
        "hint_kind": "bound_semantic",
        "hint_note": "Cover / lid (top 冖 without chimney dot, in 写, 军, 爱, 农).",
    },
    {
        "component_id": "comp:冫",
        "canonical_glyph": "冫",
        "variants": ["冫"],
        "hint_kind": "bound_semantic",
        "hint_note": "Ice / cold (two drops on left, contrast with 氵 three drops water).",
    },
    {
        "component_id": "comp:彳",
        "canonical_glyph": "彳",
        "variants": ["彳"],
        "hint_kind": "bound_semantic",
        "hint_note": "Step / street (double-person left side, contrast with 亻 single person).",
    },
    {
        "component_id": "comp:囗",
        "canonical_glyph": "囗",
        "variants": ["囗"],
        "hint_kind": "bound_semantic",
        "hint_note": "Enclosure / border (large outer box surrounding components: 国, 园, 图, 因, 回).",
    },
    {
        "component_id": "comp:疒",
        "canonical_glyph": "疒",
        "variants": ["疒"],
        "hint_kind": "bound_semantic",
        "hint_note": "Sickness / bed (sick radical in 病, 疼, 痛, 瘦, 疲).",
    },
    {
        "component_id": "comp:勹",
        "canonical_glyph": "勹",
        "variants": ["勹"],
        "hint_kind": "bound_semantic",
        "hint_note": "Wrap / embrace (top-right wrap in 包, 句, 勺, 匀).",
    },
    {
        "component_id": "comp:廴",
        "canonical_glyph": "廴",
        "variants": ["廴"],
        "hint_kind": "bound_semantic",
        "hint_note": "Long stride (bottom-left wrap in 建, 延 — contrast with 辶).",
    },
    {
        "component_id": "comp:彡",
        "canonical_glyph": "彡",
        "variants": ["彡"],
        "hint_kind": "bound_semantic",
        "hint_note": "Rays / hair / pattern (three slanted strokes in 影, 彩, 形, 须, 衫).",
    },
    {
        "component_id": "comp:广",
        "canonical_glyph": "广",
        "variants": ["广"],
        "hint_kind": "standalone",
        "hint_note": "Shelter / building (as top-left radical in 店, 床, 座, 庭, 府, 底); also standalone 'wide'.",
    },
    {
        "component_id": "comp:厂",
        "canonical_glyph": "厂",
        "variants": ["厂"],
        "hint_kind": "standalone",
        "hint_note": "Cliff / overhang (top-left without roof dot, contrast with 广 shelter); also standalone 'factory'.",
    },
    {
        "component_id": "comp:尸",
        "canonical_glyph": "尸",
        "variants": ["尸"],
        "hint_kind": "bound_semantic",
        "hint_note": "Body / shelter (in 居, 层, 屋, 尾, 展, 尿, 局).",
    },
    {
        "component_id": "comp:户",
        "canonical_glyph": "户",
        "variants": ["户"],
        "hint_kind": "standalone",
        "hint_note": "Door / household (single-leaf door in 房, 所, 扇).",
    },
    {
        "component_id": "comp:门",
        "canonical_glyph": "门",
        "variants": ["门", "門"],
        "hint_kind": "standalone",
        "hint_note": "Gate / double door (in 问, 间, 闻, 闪, 闭, 闲, 闹).",
    },
    {
        "component_id": "comp:隹",
        "canonical_glyph": "隹",
        "variants": ["隹"],
        "hint_kind": "bound_semantic",
        "hint_note": "Short-tailed bird (in 难, 准, 谁, 推, 集, 进, 售, 雄).",
    },
]

# Raw single-stroke fragments that should NOT become standalone canonical components
_RAW_STROKE_EXCLUDES: frozenset[str] = frozenset(
    {"丨", "丿", "丶", "乛", "𠃌", "𠃍", "𠃋", "𠂇", "𠂉", "𠂊", "𠄌", "乚", "乙", "？"}
)


@dataclass
class CharacterBundle:
    char: str
    concept_key: str
    pinyin: str
    gloss: str
    trad_variants: list[str]
    writing_band: str | None
    vocab_level: str | None
    freq_rank: int | None
    stroke_count: int
    radical: str
    decomposition: str
    matches: list[Any] | None
    ids_summary: dict[str, Any]
    mmah_etymology: dict[str, Any]
    wiktionary_origin: str


@dataclass
class ComponentCandidate:
    component_id: str
    canonical_glyph: str
    variants: list[str]
    usage_count: int
    sample_chars: list[str]
    is_writing_char: bool
    pinyin: str = ""
    gloss: str = ""
    mmah_etymology: dict[str, Any] = field(default_factory=dict)
    wiktionary_origin: str = ""
    hint_kind: str = ""
    hint_note: str = ""


def load_makemeahanzi_index(raw_dir: Path) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    mmah_dir = raw_dir / "makemeahanzi"
    mmah_dict: dict[str, dict[str, Any]] = {}
    with open(mmah_dir / "dictionary.txt", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                obj = json.loads(line)
                mmah_dict[obj["character"]] = obj

    stroke_counts: dict[str, int] = {}
    with open(mmah_dir / "graphics.txt", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                obj = json.loads(line)
                stroke_counts[obj["character"]] = len(obj.get("strokes", []))

    return mmah_dict, stroke_counts


def load_kaikki_glyph_origins(raw_dir: Path, needed_chars: set[str]) -> dict[str, str]:
    """Load English Wiktionary Glyph Origin prose for single Hanzi, with fast disk cache."""
    cache_path = raw_dir / "kaikki_glyph_origins_cache.json"
    cached: dict[str, str] = {}
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            cached = {}

    already_full = bool(cached.get("__scanned_full__"))
    missing = set() if already_full else (needed_chars - set(cached.keys()))
    kaikki_path = raw_dir / "kaikki" / "kaikki.org-dictionary-Chinese.jsonl.gz"
    if missing and kaikki_path.exists():
        # Scan once and cache ALL single-Hanzi glyph origins so we never rescan the 149MB gzip
        extracted: dict[str, Any] = dict(cached)
        with gzip.open(kaikki_path, "rt", encoding="utf-8") as f:
            for line in f:
                if '"word":' not in line:
                    continue
                obj = json.loads(line)
                w = obj.get("word", "")
                if len(w) != 1 or not is_hanzi(w):
                    continue
                etext = (obj.get("etymology_text") or "").strip()
                if not etext:
                    continue
                # Keep the longest informative glyph origin entry per character
                prev = extracted.get(w, "")
                if isinstance(prev, str) and len(etext) > len(prev):
                    extracted[w] = etext[:500]
        extracted["__scanned_full__"] = True
        cache_path.write_text(
            json.dumps(extracted, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        cached = extracted

    return {ch: cached[ch] for ch in needed_chars if isinstance(cached.get(ch), str) and cached.get(ch)}


def _load_ref_character_metadata(ref_db_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{ref_db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        writing_band: dict[str, str] = {}
        for row in conn.execute(
            """
            SELECT ci.stage, ch.char
            FROM curriculum_items ci
            JOIN characters ch ON ch.concept_key = ci.concept_key
            WHERE ci.track_id = 'ref:hsk30_chars_writing'
            """
        ):
            writing_band[row["char"]] = row["stage"]

        reading_chars: set[str] = {
            row["char"]
            for row in conn.execute(
                """
                SELECT ch.char
                FROM curriculum_items ci
                JOIN characters ch ON ch.concept_key = ci.concept_key
                WHERE ci.track_id = 'ref:hsk30_chars_reading'
                """
            )
        }

        vocab_stage_order = {"1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7-9": 7}
        vocab_min_level: dict[str, str] = {}
        vocab_chars_by_stage: dict[str, set[str]] = defaultdict(set)
        for row in conn.execute(
            """
            SELECT ci.stage, l.simplified
            FROM curriculum_items ci
            JOIN lexemes l ON l.concept_key = ci.concept_key
            WHERE ci.track_id = 'ref:hsk30_vocab_revised'
            """
        ):
            stg = row["stage"]
            s_ord = vocab_stage_order.get(stg, 99)
            for c in row["simplified"]:
                if is_hanzi(c):
                    vocab_chars_by_stage[stg].add(c)
                    prev = vocab_min_level.get(c)
                    if prev is None or s_ord < vocab_stage_order.get(prev, 99):
                        vocab_min_level[c] = stg

        char_rows: dict[str, dict[str, Any]] = {}
        for row in conn.execute(
            """
            SELECT ch.concept_key, ch.char, ch.readings_json, ch.trad_variants_json,
                   ch.radical, ch.decomposition, ch.stroke_count, ch.etymology_json,
                   c.primary_pinyin
            FROM characters ch
            LEFT JOIN concepts c ON c.concept_key = ch.concept_key
            """
        ):
            char_rows[row["char"]] = {
                "concept_key": row["concept_key"],
                "primary_pinyin": row["primary_pinyin"] or "",
                "readings": json.loads(row["readings_json"] or "[]"),
                "trad_variants": json.loads(row["trad_variants_json"] or "[]"),
                "radical": row["radical"] or "",
                "decomposition": row["decomposition"] or "",
                "stroke_count": int(row["stroke_count"] or 0),
                "etymology": json.loads(row["etymology_json"] or "{}"),
            }

        # Best curated gloss + frequency rank for each single character
        single_char_gloss: dict[str, str] = {}
        single_char_pinyin: dict[str, str] = {}
        char_best_freq: dict[str, int] = {}
        for row in conn.execute(
            """
            SELECT simplified, pinyin_marked, senses_json, definitions_json, reading_rank, freq_rank
            FROM lexemes
            ORDER BY reading_rank ASC, COALESCE(freq_rank, 999999) ASC
            """
        ):
            simp = row["simplified"]
            fr = row["freq_rank"]
            if fr is not None:
                for c in simp:
                    if is_hanzi(c) and fr < char_best_freq.get(c, 999999):
                        char_best_freq[c] = fr
            if len(simp) == 1 and simp not in single_char_gloss:
                senses = json.loads(row["senses_json"] or "[]")
                core = [s["gloss"] for s in senses if s.get("tier") == "core" and s.get("gloss")]
                pool = core or [s["gloss"] for s in senses if s.get("gloss")]
                if pool:
                    single_char_gloss[simp] = "; ".join(pool[:2])
                else:
                    defs = json.loads(row["definitions_json"] or "[]")
                    if defs:
                        single_char_gloss[simp] = "; ".join(defs[:2])
                if row["pinyin_marked"]:
                    single_char_pinyin[simp] = row["pinyin_marked"]
    finally:
        conn.close()

    return {
        "writing_band": writing_band,
        "reading_chars": reading_chars,
        "vocab_min_level": vocab_min_level,
        "vocab_chars_by_stage": vocab_chars_by_stage,
        "char_rows": char_rows,
        "single_char_gloss": single_char_gloss,
        "single_char_pinyin": single_char_pinyin,
        "char_best_freq": char_best_freq,
    }


def select_scope_chars(meta: dict[str, Any], scope: str) -> set[str]:
    writing = set(meta["writing_band"].keys())
    v_by_s = meta["vocab_chars_by_stage"]
    if scope == "benchmark":
        return set(BENCHMARK_CHARS)
    if scope == "writing":
        return writing
    if scope == "writing_hsk3":
        return writing | v_by_s["1"] | v_by_s["2"] | v_by_s["3"]
    if scope == "writing_hsk4":
        return writing | v_by_s["1"] | v_by_s["2"] | v_by_s["3"] | v_by_s["4"]
    if scope == "hsk1-6":
        out = set(writing)
        for s in ("1", "2", "3", "4", "5", "6"):
            out |= v_by_s[s]
        return out
    if scope == "all_hsk":
        out = set(writing) | set(meta["reading_chars"])
        for s in ("1", "2", "3", "4", "5", "6", "7-9"):
            out |= v_by_s[s]
        return out
    raise ValueError(f"Unknown character curation scope: {scope}")


def load_target_characters(
    ref_db_path: Path,
    raw_dir: Path,
    *,
    scope: str = "writing_hsk4",
    only_chars: list[str] | None = None,
) -> list[CharacterBundle]:
    """Load grounded CharacterBundles for the selected scope, deterministically ordered."""
    meta = _load_ref_character_metadata(ref_db_path)
    mmah_dict, stroke_counts = load_makemeahanzi_index(raw_dir)

    if only_chars:
        target_chars = {c for c in only_chars if len(c) == 1 and is_hanzi(c)}
    else:
        target_chars = select_scope_chars(meta, scope)

    # Filter to characters present in ref.db/mmah
    target_chars = {c for c in target_chars if c in meta["char_rows"] or c in mmah_dict}

    # Collect Simplified + Traditional glyphs to fetch Wiktionary glyph origins
    needed_wiki: set[str] = set(target_chars)
    for ch in target_chars:
        crow = meta["char_rows"].get(ch, {})
        for tc in crow.get("trad_variants", []):
            if is_hanzi(tc):
                needed_wiki.add(tc)
    wiki_origins = load_kaikki_glyph_origins(raw_dir, needed_wiki)

    bundles: list[CharacterBundle] = []
    for ch in target_chars:
        crow = meta["char_rows"].get(ch, {})
        md = mmah_dict.get(ch, {})
        trads = list(crow.get("trad_variants", []))
        decomp = md.get("decomposition") or crow.get("decomposition") or ""
        matches = md.get("matches")
        sc = stroke_counts.get(ch, crow.get("stroke_count", 0))
        etym = md.get("etymology") or {}
        if md.get("definition"):
            etym = {**etym, "definition": md["definition"]}

        pinyin = (
            meta["single_char_pinyin"].get(ch)
            or crow.get("primary_pinyin")
            or ((md.get("pinyin") or [""])[0])
        )
        gloss = (
            meta["single_char_gloss"].get(ch)
            or md.get("definition")
            or (crow.get("etymology") or {}).get("definition", "")
        )
        worigin = wiki_origins.get(ch, "")
        if not worigin:
            for tc in trads:
                if wiki_origins.get(tc):
                    worigin = f"[via Traditional {tc}] {wiki_origins[tc]}"
                    break

        bundles.append(
            CharacterBundle(
                char=ch,
                concept_key=f"char:{ch}",
                pinyin=pinyin,
                gloss=gloss,
                trad_variants=trads,
                writing_band=meta["writing_band"].get(ch),
                vocab_level=meta["vocab_min_level"].get(ch),
                freq_rank=meta["char_best_freq"].get(ch),
                stroke_count=sc,
                radical=md.get("radical") or crow.get("radical") or "",
                decomposition=decomp,
                matches=matches,
                ids_summary=summarize_ids_for_prompt(decomp, matches, sc),
                mmah_etymology=etym,
                wiktionary_origin=worigin,
            )
        )

    # Sort deterministically: Writing Band 1 -> 2 -> 3 -> Vocab extras, then frequency
    def _sort_key(b: CharacterBundle) -> tuple[int, int, int, str]:
        wb = int(b.writing_band) if b.writing_band and b.writing_band.isdigit() else 9
        vl_map = {"1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7-9": 7}
        vl = vl_map.get(b.vocab_level or "", 99)
        fr = b.freq_rank if b.freq_rank is not None else 999999
        return (wb, vl, fr, b.char)

    bundles.sort(key=_sort_key)
    return bundles


def discover_candidate_components(
    ref_db_path: Path,
    raw_dir: Path,
    *,
    scope: str = "writing_hsk4",
) -> list[ComponentCandidate]:
    """Discover all recurring & direct components across the target character scope.

    Guarantees:
      - Every explicit double-duty seed (月#moon vs 月#flesh, 阝#left vs 阝#right, 王 vs 王#jade, 又 vs 又#shorthand)
      - Every canonicalized direct child / recurring leaf appearing in the target scope
      - Every Make Me a Hanzi semantic/phonetic component appearing in the target scope
    """
    meta = _load_ref_character_metadata(ref_db_path)
    mmah_dict, _ = load_makemeahanzi_index(raw_dir)
    writing_all = set(meta["writing_band"].keys())
    target_chars = select_scope_chars(meta, scope)

    # Track component_id -> set of target chars using it, and observed surface glyphs
    usage_chars: dict[str, list[str]] = defaultdict(list)
    observed_variants: dict[str, set[str]] = defaultdict(set)
    seed_by_id: dict[str, dict[str, Any]] = {s["component_id"]: s for s in DISAMBIGUATED_SEEDS}

    def _record(cid: str, glyph: str, parent_char: str) -> None:
        if parent_char not in usage_chars[cid]:
            usage_chars[cid].append(parent_char)
        if glyph:
            observed_variants[cid].add(glyph)

    for ch in sorted(target_chars, key=lambda c: meta["char_best_freq"].get(c, 999999)):
        md = mmah_dict.get(ch)
        if not md:
            continue
        decomp = md.get("decomposition") or ""
        root = parse_ids_tree(decomp)
        etym = md.get("etymology") or {}

        # Collect direct top-level children + immediate children of compound subtrees
        glyph_slots: list[tuple[str, int]] = []  # (glyph, top_slot_idx)
        if root and root.children:
            for idx, child in enumerate(root.children):
                if len(child.text) == 1:
                    glyph_slots.append((child.text, idx))
                elif child.children:
                    # Also inspect nested leaves if the compound child isn't a standalone HSK char
                    for gc in child.children:
                        if len(gc.text) == 1:
                            glyph_slots.append((gc.text, idx))

        # Also add Make Me a Hanzi semantic/phonetic single-glyph hints
        for k in ("semantic", "phonetic"):
            g = etym.get(k)
            if g and len(g) == 1:
                glyph_slots.append((g, -1))

        seen_here: set[str] = set()
        for glyph, slot_idx in glyph_slots:
            if not glyph or glyph in _RAW_STROKE_EXCLUDES or glyph in IDS_ARITY:
                continue
            if glyph == "阝":
                cid = "comp:阝#left" if slot_idx == 0 else "comp:阝#right"
            elif glyph == "月":
                # Keep 月#moon if standalone/moon; ⺼ already maps to 月#flesh
                cid = "comp:月#moon"
            elif glyph == "王":
                cid = "comp:王#jade" if (slot_idx == 0 and root and root.op == "⿰") else "comp:王"
            elif glyph == "又":
                cid = "comp:又"
            else:
                cid = SURFACE_TO_CANONICAL_ID.get(glyph, f"comp:{glyph}")

            if cid not in seen_here:
                seen_here.add(cid)
                _record(cid, glyph, ch)

    # Ensure all explicit seeds are present
    all_ids: set[str] = set(seed_by_id.keys()) | set(usage_chars.keys())

    # Collect glyphs for Wiktionary lookup
    needed_wiki: set[str] = set()
    for cid in all_ids:
        seed = seed_by_id.get(cid)
        cg = seed["canonical_glyph"] if seed else cid.split(":", 1)[1].split("#", 1)[0]
        if is_hanzi(cg):
            needed_wiki.add(cg)
    wiki_origins = load_kaikki_glyph_origins(raw_dir, needed_wiki)

    candidates: list[ComponentCandidate] = []
    for cid in all_ids:
        seed = seed_by_id.get(cid)
        cg = seed["canonical_glyph"] if seed else cid.split(":", 1)[1].split("#", 1)[0]
        vars_ordered: list[str] = []
        if seed:
            for v in seed["variants"]:
                if v not in vars_ordered:
                    vars_ordered.append(v)
        if cg not in vars_ordered:
            vars_ordered.insert(0, cg)
        for v in sorted(observed_variants.get(cid, set())):
            if v not in vars_ordered:
                vars_ordered.append(v)

        md = mmah_dict.get(cg, {})
        etym = md.get("etymology") or {}
        if md.get("definition"):
            etym = {**etym, "definition": md["definition"]}

        pinyin = (
            meta["single_char_pinyin"].get(cg)
            or (meta["char_rows"].get(cg) or {}).get("primary_pinyin")
            or ((md.get("pinyin") or [""])[0])
        )
        gloss = (
            meta["single_char_gloss"].get(cg)
            or md.get("definition")
            or ""
        )
        users = usage_chars.get(cid, [])
        candidates.append(
            ComponentCandidate(
                component_id=cid,
                canonical_glyph=cg,
                variants=vars_ordered,
                usage_count=len(users),
                sample_chars=users[:12],
                is_writing_char=cg in writing_all,
                pinyin=pinyin,
                gloss=gloss,
                mmah_etymology=etym,
                wiktionary_origin=wiki_origins.get(cg, ""),
                hint_kind=(seed or {}).get("hint_kind", ""),
                hint_note=(seed or {}).get("hint_note", ""),
            )
        )

    candidates.sort(key=lambda c: (-c.usage_count, c.component_id))
    return candidates
