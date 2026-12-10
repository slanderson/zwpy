"""Stage A deterministic Kaikki / English Wiktionary Chinese parser & joiner.

Streams raw_data/kaikki/kaikki.org-dictionary-Chinese.jsonl.gz (CC-BY-SA 4.0)
and joins Modern Standard Mandarin POS, structured senses, usage tags, and
classifiers onto zwpy's canonical CC-CEDICT lexemes.

Key design choices discovered from real Kaikki data:
- Wiktionary hosts full definitions under Traditional headwords while Simplified
  pages are usually `soft-redirect` stubs; therefore we match primarily by
  `lexeme["traditional"]` with fallback to `lexeme["simplified"]`.
- Mandarin readings live in `sounds[].zh_pron` with `Mandarin` + `Pinyin` +
  (`Standard-Chinese` or `Standard`) tags, using concatenated tone-marked pinyin
  (e.g. `túshūguǎn`, `dōngxi`). We normalize tone-marked pinyin on both sides
  (stripping spaces/parentheticals) to disambiguate polyphones accurately.
- Regional/non-Mandarin dialect senses (Cantonese, Min Nan, Hakka, Wu, Nanjing,
  Sichuanese, etc.) and stub `form_of`/`alt_of` redirects are filtered out.
- Archaic/obsolete/literary/classical senses are preserved as `tier="rare"`
  rather than silently discarded, while everyday senses receive preliminary
  `core`/`secondary` tiers (to be refined by Stage B LLM curation on core vocab).

Run diagnostic report:
    uv run python -m zwpy.etl.kaikki --report
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zwpy.canon import extract_hanzi, is_hanzi
from zwpy.config import get_raw_data_dir

# Standardized learner POS codes mapped from Kaikki's `pos` field.
KAIKKI_POS_MAP: dict[str, str] = {
    "noun": "n",
    "verb": "v",
    "adj": "adj",
    "adv": "adv",
    "classifier": "mw",
    "prep": "prep",
    "postp": "prep",
    "conj": "conj",
    "particle": "part",
    "pron": "pron",
    "det": "det",
    "num": "num",
    "intj": "intj",
    "proverb": "idiom",
    "idiom": "idiom",
    "phrase": "phr",
    "prefix": "affix",
    "suffix": "affix",
    "affix": "affix",
    "infix": "affix",
    "name": "propn",
    "character": "",  # Single-char pages combine multiple POS; Stage B assigns per-sense POS
}

# Mapping from Chinese ICTCLAS/HSK POS abbreviations (used in hsk30.csv / complete.json)
# to our standardized learner POS taxonomy.
HSK_POS_MAP: dict[str, str] = {
    "n": "n",
    "nr": "propn",
    "ns": "propn",
    "nt": "propn",
    "nz": "propn",
    "s": "n",
    "t": "n",
    "f": "n",
    "v": "v",
    "vd": "v",
    "vn": "v",
    "a": "adj",
    "ad": "adj",
    "an": "adj",
    "b": "adj",
    "z": "adj",
    "d": "adv",
    "q": "mw",
    "mq": "mw",
    "m": "num",
    "r": "pron",
    "p": "prep",
    "c": "conj",
    "u": "part",
    "y": "part",
    "e": "intj",
    "o": "intj",
    "i": "idiom",
    "l": "phr",
    "j": "n",
    "h": "affix",
    "k": "affix",
    "g": "bound",
}


def normalize_hsk_pos(raw_pos: str) -> str:
    """Normalize Chinese HSK/ICTCLAS POS tags (e.g. 'v/n', 'd', 'q') to learner POS."""
    if not raw_pos:
        return ""
    out: list[str] = []
    for part in re.split(r"[/,、;\s]+", raw_pos.strip()):
        if not part:
            continue
        low = part.lower()
        mapped = HSK_POS_MAP.get(low)
        if not mapped and low in set(KAIKKI_POS_MAP.values()):
            mapped = low
        if mapped and mapped not in out:
            out.append(mapped)
    return "/".join(out[:2])

# Tags that indicate a sound entry is NOT Standard Modern Mandarin.
NON_STANDARD_SOUND_TAGS: frozenset[str] = frozenset(
    {
        "Chengdu",
        "Sichuanese",
        "Xi'an",
        "Guanzhong",
        "Nanjing",
        "Beijing",
        "Tianjin",
        "Dongbei",
        "Northeastern",
        "Jinan",
        "Wuhan",
        "Kunming",
        "Guiyang",
        "Lanzhou",
        "Dungan",
        "dialectal",
        "Erhua",
        "Xiao'erjing",
        "Wade-Giles",
        "Yale",
        "Gwoyeu-Romatzyh",
        "Palladius",
        "IPA",
        "Zhuyin",
        "Cantonese",
        "Hakka",
        "Min-Nan",
        "Hokkien",
        "Teochew",
        "Wu",
        "Shanghainese",
        "Gan",
        "Xiang",
        "Jin",
        "Min-Dong",
        "Min-Bei",
        "Min-Zhong",
        "Pu-Xian",
        "Hainanese",
    }
)

# Sense tags that ALWAYS indicate a stub or non-standard dialectal sense.
ALWAYS_EXCLUDE_SENSE_TAGS: frozenset[str] = frozenset(
    {
        "dialectal",
        "regional",
        "topolect",
        "no-gloss",
        "alt-of",
        "form-of",
    }
)

# Regional Mandarin sub-dialect tags (exclude even when "Mandarin" is also tagged,
# e.g. ["Mandarin", "Nanjing"] on 還).
NON_STANDARD_MANDARIN_TAGS: frozenset[str] = frozenset(
    {
        "Sichuanese",
        "Chengdu",
        "Nanjing",
        "Xi'an",
        "Guanzhong",
        "Wuhan",
        "Tianjin",
        "Northeastern-Mandarin",
        "Jilu-Mandarin",
        "Central-Plains-Mandarin",
        "Southwestern-Mandarin",
        "Lower-Yangtze-Mandarin",
        "Lanyin-Mandarin",
        "Jianghuai",
        "Dungan",
        "Beijing",
        "Malaysian",
        "Singapore",
    }
)

# Non-Mandarin Sinitic variety tags: exclude ONLY when "Mandarin" / "Standard-Chinese"
# is NOT also present (Wiktionary tags shared senses like 我們 with
# ["Changsha", "Gan", "Jin", "Mandarin", "Xiang"]).
OTHER_VARIETY_TAGS: frozenset[str] = frozenset(
    {
        "Cantonese",
        "Hong-Kong",
        "Macau",
        "Hakka",
        "Min-Nan",
        "Hokkien",
        "Teochew",
        "Min-Dong",
        "Min-Bei",
        "Min-Zhong",
        "Pu-Xian",
        "Hainanese",
        "Wu",
        "Shanghainese",
        "Suzhounese",
        "Gan",
        "Xiang",
        "Jin",
        "Pinghua",
        "Changsha",
    }
)

# Sense tags indicating archaic / literary / rare usage (kept with tier="rare").
RARE_SENSE_TAGS: frozenset[str] = frozenset(
    {
        "archaic",
        "obsolete",
        "literary",
        "Classical-Chinese",
        "historical",
        "dated",
        "rare",
        "poetic",
        "uncommon",
    }
)

# Learner-relevant usage/register tags we keep (normalized to concise lowercase labels).
KEEP_TAG_MAP: dict[str, str] = {
    "colloquial": "colloquial",
    "informal": "colloquial",
    "formal": "formal",
    "literary": "literary",
    "Classical-Chinese": "literary",
    "archaic": "archaic",
    "obsolete": "obsolete",
    "dated": "dated",
    "historical": "historical",
    "figuratively": "figurative",
    "figurative": "figurative",
    "idiomatic": "idiomatic",
    "slang": "slang",
    "humorous": "humorous",
    "euphemistic": "euphemistic",
    "derogatory": "derogatory",
    "pejorative": "derogatory",
    "vulgar": "vulgar",
    "Taiwan": "Taiwan",
    "Mainland-China": "Mainland",
    "chiefly": "",
    "transitive": "transitive",
    "intransitive": "intransitive",
    "neologism": "neologism",
    "internet-slang": "slang",
    "ACG": "slang",
}

_PAREN_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_CLASSIFIER_GLOSS_RE = re.compile(r"\s*\(Classifier:\s*([^)]+)\)\s*$")
_TONE_STRIP_MAP = str.maketrans(
    "āáǎàēéěèīíǐìōóǒòūúǔùǖǘǚǜ",
    "aaaaeeeeiiiioooouuuuüüüü",
)
_LOW_STUB_PREFIXES = (
    "simplified form of",
    "traditional form of",
    "alternative form of",
    "alternative spelling of",
    "variant of ",
    "obsolete form of",
    "archaic form of",
    "short for ",
    "abbreviation of ",
    "ellipsis of ",
    "synonym of ",
    "only used in ",
    "used in ",
)


@dataclass
class KaikkiRecord:
    word: str
    pos: str  # standardized learner POS (or "" for character)
    primary_pinyins: list[str]  # primary Standard Mandarin reading(s) (first/Mainland)
    pinyins_marked: list[str]  # all normalized compact tone-marked pinyins
    pinyins_plain: list[str]  # normalized compact toneless pinyins
    literary_only_sound: bool
    senses: list[dict[str, Any]]
    classifiers: list[str] = field(default_factory=list)


def normalize_marked_pinyin(raw: str) -> str:
    """Normalize tone-marked pinyin for compact comparison (e.g. 'tú shū guǎn' -> 'túshūguǎn')."""
    if not raw:
        return ""
    s = unicodedata.normalize("NFC", raw)
    # Strip parenthetical numbered annotations like 'xíng (xing²)' or '[Phonetic: ...]'
    s = _PAREN_RE.sub("", s)
    # Handle comma/slash-separated variants by taking only if caller splits first
    s = s.lower()
    # Remove spaces, apostrophes, hyphens, middle dots, separable markers
    s = re.sub(r"[\s'’\-·∥,;/]+", "", s)
    return s


def strip_pinyin_tones(marked: str) -> str:
    """Convert normalized tone-marked pinyin to toneless form ('túshūguǎn' -> 'tushuguan')."""
    return marked.translate(_TONE_STRIP_MAP).replace("ü", "v")


def _extract_standard_mandarin_pinyins(
    sounds: list[dict[str, Any]],
) -> tuple[list[str], list[str], bool]:
    """Return (primary_pinyins, all_pinyins, literary_only) for Standard Mandarin.

    `primary_pinyins` tracks the main (first non-Taiwan-only, non-literary) reading(s)
    so secondary literary/regional variants on one Wiktionary etymology block don't
    bleed senses into another reading's CC-CEDICT lexeme (e.g. `還` hái vs huán,
    `東西` dōngxi vs dōngxī).
    """
    primary: list[str] = []
    secondary: list[str] = []
    fallback: list[str] = []
    literary: list[str] = []

    # Collect entries with explicit Standard-Chinese tag separately so we know
    # what the head reading is (first non-literary Standard-Chinese sound).
    std_chinese_ordered: list[tuple[str, bool, bool]] = []

    for s in sounds:
        zh_pron = s.get("zh_pron")
        if not zh_pron or not isinstance(zh_pron, str):
            continue
        tags = set(s.get("tags") or [])
        raw_tags = " ".join(s.get("raw_tags") or []).lower()
        if "Mandarin" not in tags or "Pinyin" not in tags:
            continue
        if tags & NON_STANDARD_SOUND_TAGS:
            continue
        if "numbered" in raw_tags or "phonetic" in raw_tags or "erhua" in raw_tags:
            continue

        cleaned = _PAREN_RE.sub("", zh_pron)
        candidates = [c.strip() for c in re.split(r"[,;/]", cleaned) if c.strip()]
        is_std_cn = "Standard-Chinese" in tags
        is_std = is_std_cn or "Standard" in tags
        is_taiwan_only = "Taiwan" in tags and "Mainland-China" not in tags
        is_literary = (
            "literary" in raw_tags
            or "dated" in raw_tags
            or "archaic" in raw_tags
            or "obsolete" in raw_tags
            or "toneless variant" in raw_tags
        )

        for cand in candidates:
            nm = normalize_marked_pinyin(cand)
            if not nm or any(ch.isdigit() for ch in nm):
                continue
            if is_std_cn and not is_literary:
                std_chinese_ordered.append((nm, is_taiwan_only, "Mainland-China" in tags))
            if is_literary:
                if nm not in literary:
                    literary.append(nm)
            elif is_std:
                if nm not in secondary:
                    secondary.append(nm)
            else:
                if nm not in fallback:
                    fallback.append(nm)

    # Determine primary reading(s): prefer non-Taiwan-only Standard-Chinese first entry,
    # or first secondary entry if Standard-Chinese wasn't tagged.
    if std_chinese_ordered:
        non_tw = [nm for nm, is_tw, _ in std_chinese_ordered if not is_tw]
        if non_tw:
            # First unique non-Taiwan reading is the canonical primary reading
            primary.append(non_tw[0])
        else:
            primary.append(std_chinese_ordered[0][0])
    elif secondary:
        primary.append(secondary[0])
    elif fallback:
        primary.append(fallback[0])

    all_non_lit = list(dict.fromkeys(primary + secondary + fallback))
    if all_non_lit:
        return primary, all_non_lit, False
    if literary:
        return literary[:1], literary, True
    return [], [], False


def _extract_mandarin_classifiers(cl_blob: str) -> list[str]:
    """Parse Wiktionary '(Classifier: 朵 m c; 支 m c; 紮／扎 c)' -> ['朵', '支']."""
    out: list[str] = []
    for part in cl_blob.split(";"):
        part = part.strip()
        if not part:
            continue
        tokens = part.split()
        if not tokens:
            continue
        # Dialect codes follow the classifier character(s): m=Mandarin, c=Cantonese, mn=Min Nan, h=Hakka, w=Wu
        dialect_codes = {t.lower() for t in tokens[1:]}
        if dialect_codes and "m" not in dialect_codes:
            continue
        cl_form = tokens[0]
        # Format can be '個／个' (trad／simp) -> take simplified side
        if "／" in cl_form:
            cl_form = cl_form.split("／", 1)[1]
        elif "/" in cl_form:
            cl_form = cl_form.split("/", 1)[1]
        hanzi = "".join(extract_hanzi(cl_form))
        if hanzi and hanzi not in out:
            out.append(hanzi)
    return out


def _clean_kaikki_senses(raw_senses: list[dict[str, Any]], pos: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Filter and normalize Kaikki senses for Standard Modern Mandarin."""
    cleaned: list[dict[str, Any]] = []
    classifiers: list[str] = []
    seen_glosses: set[str] = set()

    for s in raw_senses:
        if s.get("form_of") or s.get("alt_of"):
            continue
        tags_list = s.get("tags") or []
        tags_set = set(tags_list)
        if tags_set & ALWAYS_EXCLUDE_SENSE_TAGS:
            continue
        has_mandarin_tag = bool(tags_set & {"Mandarin", "Standard-Chinese", "Standard"})
        if (tags_set & NON_STANDARD_MANDARIN_TAGS) and "Standard-Chinese" not in tags_set:
            continue
        if (tags_set & OTHER_VARIETY_TAGS) and not has_mandarin_tag:
            continue

        raw_tags_joined = " ".join(s.get("raw_tags") or []).lower()
        qualifier = (s.get("qualifier") or "").lower()
        # Exclude regional/dialectal qualifiers unless explicitly tagged Mandarin
        if not has_mandarin_tag and any(
            bad in raw_tags_joined or bad in qualifier
            for bad in (
                "cantonese",
                "hokkien",
                "hakka",
                "min nan",
                "teochew",
                "shanghainese",
                "sichuan",
                "nanjing",
                "dialect",
                "topolect",
            )
        ):
            continue

        glosses = s.get("glosses") or []
        if not glosses:
            continue
        # Wiktionary sub-senses put [parent_gloss, sub_gloss]; take the most specific gloss.
        gloss = glosses[-1].strip()
        if not gloss:
            continue

        # Extract embedded '(Classifier: ...)'
        m_cl = _CLASSIFIER_GLOSS_RE.search(gloss)
        if m_cl:
            for cl in _extract_mandarin_classifiers(m_cl.group(1)):
                if cl not in classifiers:
                    classifiers.append(cl)
            gloss = _CLASSIFIER_GLOSS_RE.sub("", gloss).strip()

        if not gloss:
            continue

        low = gloss.lower()
        if any(low.startswith(pref) for pref in _LOW_STUB_PREFIXES):
            continue

        # Also extract structured classifiers if present
        for cl_obj in s.get("classifiers") or []:
            cl_str = cl_obj.get("classifier") if isinstance(cl_obj, dict) else str(cl_obj)
            for ch in extract_hanzi(cl_str or ""):
                if ch not in classifiers:
                    classifiers.append(ch)

        norm_tags: list[str] = []
        for t in tags_list:
            mapped = KEEP_TAG_MAP.get(t)
            if mapped and mapped not in norm_tags:
                norm_tags.append(mapped)

        is_rare = bool(tags_set & RARE_SENSE_TAGS) or any(
            marker in qualifier or marker in raw_tags_joined
            for marker in ("obsolete", "archaic", "classical", "literary", "historical", "surname")
        ) or low.startswith("a surname") or low == "surname"

        if "surname" in low and "surname" not in norm_tags and low.startswith(("a surname", "surname")):
            norm_tags.append("surname")

        dedup_key = gloss.lower()
        if dedup_key in seen_glosses:
            continue
        seen_glosses.add(dedup_key)

        cleaned.append(
            {
                "pos": pos,
                "gloss": gloss,
                "is_rare": is_rare,
                "tags": norm_tags,
            }
        )

    return cleaned, classifiers


def load_kaikki_index(
    raw_dir: Path,
    target_words: set[str] | None = None,
) -> dict[str, list[KaikkiRecord]]:
    """Stream Kaikki Chinese JSONL.gz and index Standard Mandarin records by headword.

    If `target_words` is provided, only records whose `word` is in `target_words`
    are retained, keeping memory usage small and fast.
    """
    path = raw_dir / "kaikki" / "kaikki.org-dictionary-Chinese.jsonl.gz"
    if not path.exists():
        return {}

    index: dict[str, list[KaikkiRecord]] = defaultdict(list)

    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            # Fast pre-check: skip soft-redirects without full processing when possible
            if '"pos": "soft-redirect"' in line:
                continue
            obj = json.loads(line)
            word = obj.get("word")
            if not word:
                continue
            if target_words is not None and word not in target_words:
                continue

            raw_pos = obj.get("pos") or ""
            if raw_pos == "soft-redirect":
                continue
            pos = KAIKKI_POS_MAP.get(raw_pos, "")

            primary_pinyins, pinyins_marked, literary_only = _extract_standard_mandarin_pinyins(
                obj.get("sounds") or []
            )
            if not pinyins_marked:
                # Skip entries without Standard Mandarin pronunciation (e.g. Cantonese-only words)
                continue

            senses, classifiers = _clean_kaikki_senses(obj.get("senses") or [], pos)
            if not senses:
                continue

            pinyins_plain = list(dict.fromkeys(strip_pinyin_tones(p) for p in pinyins_marked))
            index[word].append(
                KaikkiRecord(
                    word=word,
                    pos=pos,
                    primary_pinyins=primary_pinyins,
                    pinyins_marked=pinyins_marked,
                    pinyins_plain=pinyins_plain,
                    literary_only_sound=literary_only,
                    senses=senses,
                    classifiers=classifiers,
                )
            )

    return index


_SURNAME_GLOSS_RE = re.compile(r"^surname\s+[A-Z]")


def is_surname_only_cedict(lexeme: dict[str, Any]) -> bool:
    """Return True if a CC-CEDICT lexeme is exclusively a surname entry.

    Matches capitalized 'surname Wang' / 'surname Hua', NOT 'surname and given name' (姓名).
    """
    if lexeme.get("sense_tag") == "surname":
        return True
    defs = lexeme.get("definitions") or []
    return bool(defs) and all(bool(_SURNAME_GLOSS_RE.match(d.strip())) for d in defs)


def is_variant_only_cedict(lexeme: dict[str, Any]) -> bool:
    """Return True if a CC-CEDICT lexeme is an archaic/orthographic variant stub."""
    defs = lexeme.get("definitions") or []
    if not defs:
        return True
    first_low = defs[0].strip().lower()
    if first_low.startswith(("variant of ", "old variant of ", "archaic variant of ")):
        return True
    prefixes = (
        "variant of ",
        "old variant of ",
        "archaic variant of ",
        "see ",
        "used in ",
    )
    return all(d.strip().lower().startswith(prefixes) for d in defs)


def build_cedict_fallback_senses(lexeme: dict[str, Any]) -> list[dict[str, Any]]:
    """Build structured senses directly from CC-CEDICT definitions as a clean fallback."""
    defs = lexeme.get("definitions") or []
    if not defs:
        return []

    is_surname = is_surname_only_cedict(lexeme)
    is_variant = is_variant_only_cedict(lexeme)
    is_proper = lexeme.get("sense_tag") == "proper"
    default_pos = "propn" if (is_surname or is_proper) else normalize_hsk_pos(lexeme.get("pos") or "")
    rare_prefixes = (
        "archaic ",
        "old variant ",
        "variant of ",
        "(archaic)",
        "(literary)",
        "(classical)",
        "surname ",
        "see ",
        "used in ",
    )

    senses: list[dict[str, Any]] = []
    non_rare_idx = 0
    for idx, d in enumerate(defs, start=1):
        gloss = d.strip()
        if not gloss:
            continue
        low = gloss.lower()
        tags: list[str] = []
        if is_surname or bool(_SURNAME_GLOSS_RE.match(gloss)):
            tags.append("surname")
        if "(coll.)" in low:
            tags.append("colloquial")
        if "(literary)" in low:
            tags.append("literary")
        if "(archaic)" in low:
            tags.append("archaic")
        if "(fig.)" in low:
            tags.append("figurative")
        if "(tw)" in low or "(taiwan)" in low:
            tags.append("Taiwan")

        if (
            is_surname
            or is_variant
            or is_proper
            or bool(_SURNAME_GLOSS_RE.match(gloss))
            or low.startswith(
                (
                    "archaic ",
                    "old variant ",
                    "variant of ",
                    "(archaic)",
                    "(literary)",
                    "(classical)",
                    "see ",
                    "used in ",
                )
            )
        ):
            tier = "rare"
        else:
            non_rare_idx += 1
            tier = "core" if non_rare_idx <= 3 else "secondary"

        entry: dict[str, Any] = {
            "id": str(idx),
            "pos": "propn" if "surname" in tags else default_pos,
            "gloss": gloss,
            "tier": tier,
        }
        if tags:
            entry["tags"] = tags
        senses.append(entry)

    return senses


def match_kaikki_for_lexeme(
    lexeme: dict[str, Any],
    kaikki_index: dict[str, list[KaikkiRecord]],
    sibling_pinyins_plain: set[str] | None = None,
) -> dict[str, Any] | None:
    """Match a single CC-CEDICT lexeme to its Kaikki records and produce Stage A senses.

    Returns dict with keys: `senses`, `pos`, `classifiers`, `matched_word`, `match_mode`
    or None if no Standard Mandarin Kaikki match was found.
    """
    # Never attach general common-word Kaikki senses to surname-only or pure variant stubs.
    if is_surname_only_cedict(lexeme) or is_variant_only_cedict(lexeme):
        return None

    trad = lexeme["traditional"]
    simp = lexeme["simplified"]
    lex_marked = normalize_marked_pinyin(lexeme["pinyin_marked"])
    lex_plain = strip_pinyin_tones(lex_marked)
    is_neutral_single_char = len(simp) == 1 and lexeme["pinyin_num"].endswith("5")

    # Prefer Traditional headword (Wiktionary's canonical lemma).
    records = kaikki_index.get(trad)
    matched_word = trad
    if not records and simp != trad:
        records = kaikki_index.get(simp)
        matched_word = simp
    if not records:
        return None

    # Pass 1a: match records where lex_marked is the PRIMARY Standard Mandarin reading
    matched_recs = [r for r in records if lex_marked in r.primary_pinyins]
    match_mode = "exact_primary"

    # Pass 1b: match records where lex_marked is any listed Standard Mandarin reading.
    # Guard neutral-tone single-character particles (guo5, le5, de5, zhe5) from inheriting
    # a full-tone character entry's verb/noun senses (e.g. `過 guò` bleeding into `guo5`).
    if not matched_recs and not is_neutral_single_char:
        matched_recs = [r for r in records if lex_marked in r.pinyins_marked]
        match_mode = "exact_secondary"

    # Pass 2: toneless match (handles neutral-tone differences like túshuguǎn vs túshūguǎn)
    # Only allow when toneless form does not collide with another tone variant in CC-CEDICT.
    if not matched_recs and len(extract_hanzi(simp)) >= 2:
        has_tone_sibling = sibling_pinyins_plain is not None and lex_plain in sibling_pinyins_plain
        if not has_tone_sibling:
            matched_recs = [r for r in records if lex_plain in r.pinyins_plain]
            match_mode = "toneless_multi"

    if not matched_recs:
        return None

    # Merge senses across matched records (e.g. noun + verb records for the same reading)
    merged_senses: list[dict[str, Any]] = []
    seen_glosses: set[str] = set()
    classifiers: list[str] = []
    pos_counts: dict[str, int] = defaultdict(int)

    # Non-literary sound records first, then literary-only sound records
    ordered_recs = sorted(matched_recs, key=lambda r: (r.literary_only_sound,))
    for rec in ordered_recs:
        for cl in rec.classifiers:
            if cl not in classifiers:
                classifiers.append(cl)
        for s in rec.senses:
            dk = (s["pos"], s["gloss"].lower())
            if dk in seen_glosses:
                continue
            seen_glosses.add(dk)
            is_rare = s["is_rare"] or rec.literary_only_sound
            if s["pos"] and not is_rare:
                pos_counts[s["pos"]] += 1
            merged_senses.append(
                {
                    "pos": s["pos"],
                    "gloss": s["gloss"],
                    "is_rare": is_rare,
                    "tags": s["tags"],
                }
            )

    if not merged_senses:
        return None

    # Order non-rare senses before rare senses, preserving Wiktionary order within each bucket
    non_rare = [s for s in merged_senses if not s["is_rare"]]
    rare = [s for s in merged_senses if s["is_rare"]]

    final_senses: list[dict[str, Any]] = []
    for i, s in enumerate(non_rare, start=1):
        tier = "core" if i <= 3 else "secondary"
        entry: dict[str, Any] = {
            "id": str(i),
            "pos": s["pos"],
            "gloss": s["gloss"],
            "tier": tier,
        }
        if s["tags"]:
            entry["tags"] = s["tags"]
        final_senses.append(entry)

    start_idx = len(final_senses) + 1
    for offset, s in enumerate(rare):
        entry = {
            "id": str(start_idx + offset),
            "pos": s["pos"],
            "gloss": s["gloss"],
            "tier": "rare",
        }
        if s["tags"]:
            entry["tags"] = s["tags"]
        final_senses.append(entry)

    # Determine dominant POS for the lexeme
    dominant_pos = ""
    if pos_counts:
        dominant_pos = "/".join(
            p for p, _ in sorted(pos_counts.items(), key=lambda kv: -kv[1])[:2]
        )

    return {
        "senses": final_senses,
        "pos": dominant_pos,
        "classifiers": classifiers,
        "matched_word": matched_word,
        "match_mode": match_mode,
    }


def run_diagnostic_report(raw_dir: Path) -> None:
    """Run Stage A join over CC-CEDICT + HSK + SUBTLEX-CH and print detailed stats."""
    from zwpy.etl.build_ref import _load_cedict
    from zwpy.etl.frequency import load_subtlex_ch

    print("Loading CC-CEDICT...", flush=True)
    lexemes = _load_cedict(raw_dir)
    print(f"  CC-CEDICT lexemes: {len(lexemes):,}")

    print("Loading SUBTLEX-CH...", flush=True)
    subtlex = load_subtlex_ch(raw_dir)
    print(f"  SUBTLEX-CH entries: {len(subtlex):,}")

    # Load HSK 3.0 Revised simplified set
    complete_path = raw_dir / "complete-hsk-vocabulary" / "complete.json"
    hsk_revised_simps: dict[str, str] = {}
    with open(complete_path, encoding="utf-8") as f:
        for item in json.load(f):
            simp = item["simplified"].strip()
            for lvl in item.get("level") or []:
                if lvl.startswith("newest-"):
                    if simp not in hsk_revised_simps:
                        hsk_revised_simps[simp] = lvl[len("newest-") :]
    print(f"  HSK 3.0 Revised unique simplified headwords: {len(hsk_revised_simps):,}")

    # Collect target words (all traditional + simplified forms in CC-CEDICT)
    target_words: set[str] = set()
    # Track tone-colliding siblings per (simplified, plain_pinyin)
    plain_counts: dict[tuple[str, str], int] = defaultdict(int)
    for lx in lexemes.values():
        target_words.add(lx["traditional"])
        target_words.add(lx["simplified"])
        plain = strip_pinyin_tones(normalize_marked_pinyin(lx["pinyin_marked"]))
        plain_counts[(lx["simplified"], plain)] += 1

    print(f"Streaming Kaikki JSONL for {len(target_words):,} target forms...", flush=True)
    kaikki_index = load_kaikki_index(raw_dir, target_words=target_words)
    print(f"  Matched Kaikki headwords: {len(kaikki_index):,}")

    # Evaluate join coverage
    matched_total = 0
    matched_exact = 0
    matched_toneless = 0
    hsk_lex_total = 0
    hsk_lex_matched = 0
    hsk_headwords_matched: set[str] = set()
    subtlex_covered_lex = 0

    sample_words = ["花", "行", "还", "发", "东西", "老", "打", "面", "过", "图书馆", "意思", "地道"]
    samples_out: dict[str, list[tuple[str, dict[str, Any], dict[str, Any] | None]]] = defaultdict(list)

    for k, lx in lexemes.items():
        simp = lx["simplified"]
        plain = strip_pinyin_tones(normalize_marked_pinyin(lx["pinyin_marked"]))
        colliding = {plain} if plain_counts[(simp, plain)] > 1 else set()
        m = match_kaikki_for_lexeme(lx, kaikki_index, sibling_pinyins_plain=colliding)
        if simp in subtlex:
            subtlex_covered_lex += 1
        if m:
            matched_total += 1
            if m["match_mode"].startswith("exact_"):
                matched_exact += 1
            else:
                matched_toneless += 1
        if simp in hsk_revised_simps and not lx["sense_tag"]:
            hsk_lex_total += 1
            if m:
                hsk_lex_matched += 1
                hsk_headwords_matched.add(simp)
        if simp in sample_words:
            samples_out[simp].append((k, lx, m))

    print("\n=== Stage A Coverage Summary ===")
    print(
        f"  All CC-CEDICT lexemes matched to Kaikki: {matched_total:,} / {len(lexemes):,} "
        f"({matched_total * 100.0 / len(lexemes):.1f}%) "
        f"[exact={matched_exact:,}, toneless_multi={matched_toneless:,}]"
    )
    print(
        f"  HSK 3.0 Revised headwords w/ >=1 Kaikki match: {len(hsk_headwords_matched):,} / "
        f"{len(hsk_revised_simps):,} ({len(hsk_headwords_matched) * 100.0 / len(hsk_revised_simps):.1f}%)"
    )
    print(
        f"  HSK 3.0 Revised non-proper lexemes matched: {hsk_lex_matched:,} / {hsk_lex_total:,} "
        f"({hsk_lex_matched * 100.0 / max(1, hsk_lex_total):.1f}%)"
    )
    print(
        f"  CC-CEDICT lexemes covered by SUBTLEX-CH: {subtlex_covered_lex:,} / {len(lexemes):,} "
        f"({subtlex_covered_lex * 100.0 / len(lexemes):.1f}%)"
    )

    # Top non-HSK frequent words in SUBTLEX-CH that are in CC-CEDICT (non-proper)
    cedict_non_proper_simps = {
        lx["simplified"]
        for lx in lexemes.values()
        if not lx["sense_tag"] and not lx["raw_is_proper"] and all(is_hanzi(c) for c in lx["simplified"])
    }
    non_hsk_freq = [
        entry
        for w, entry in subtlex.items()
        if w not in hsk_revised_simps and w in cedict_non_proper_simps and len(w) <= 4
    ]
    non_hsk_freq.sort(key=lambda e: e.rank)
    print(f"\n=== Non-HSK Words in SUBTLEX-CH & CC-CEDICT: {len(non_hsk_freq):,} total ===")
    print("  Top 40 by contextual diversity (W-CD):")
    top_preview = [f"{e.word}(#{e.rank},cd={e.w_cd})" for e in non_hsk_freq[:40]]
    for i in range(0, len(top_preview), 5):
        print("    " + "  ".join(top_preview[i : i + 5]))

    print("\n=== Sample Enriched Headwords (Stage A) ===")
    for w in sample_words:
        entries = samples_out.get(w, [])
        sub = subtlex.get(w)
        sub_str = f"SUBTLEX #{sub.rank} (CD={sub.w_cd})" if sub else "no SUBTLEX"
        print(f"\n[{w}] ({len(entries)} CC-CEDICT readings, {sub_str})")
        for k, lx, m in entries:
            print(f"  {lx['pinyin_marked']} ({lx['traditional']}) [{k}]")
            print(f"    CEDICT: {' | '.join(lx['definitions'][:4])}")
            if m:
                print(
                    f"    KAIKKI ({m['match_mode']}, pos={m['pos'] or '-'}, cl={m['classifiers']}): "
                    f"{len(m['senses'])} senses"
                )
                for s in m["senses"][:5]:
                    tags_s = f" {s['tags']}" if s.get("tags") else ""
                    print(f"      [{s['tier']}] ({s['pos'] or '-'}) {s['gloss']}{tags_s}")
            else:
                print("    KAIKKI: (no match)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage A Kaikki/Wiktionary joiner & diagnostic report.")
    parser.add_argument("--raw-dir", type=Path, default=None)
    parser.add_argument("--report", action="store_true", help="Run diagnostic coverage report")
    args = parser.parse_args()
    raw_dir = args.raw_dir or get_raw_data_dir()
    if args.report:
        run_diagnostic_report(raw_dir)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
