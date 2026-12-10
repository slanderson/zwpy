"""Deterministic Stage B curation target selection and grounded input bundling.

Builds the prioritized list of simplified headwords to curate from data/ref.db:
  1. Benchmark set (~50 notorious polysemous/polyphonic/edge-case words)
  2. All HSK 3.0 Revised Levels 1–9 headwords (ordered L1 -> L6 -> L7-9, by freq_rank)
  3. Top N non-HSK everyday modern Mandarin headwords from SUBTLEX-CH

Groups all active readings of each simplified headword together so Stage B LLM
curation can cleanly partition polyphone senses and assign per-reading frequency ranks.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zwpy.canon import is_hanzi
from zwpy.etl.kaikki import is_surname_only_cedict, is_variant_only_cedict

# ~50 high-signal benchmark words covering polysemy, polyphones, simplified merges,
# grammatical particles, bound morphemes, abbreviations, and variant-linked HSK entries.
BENCHMARK_HEADWORDS: tuple[str, ...] = (
    # Polysemous everyday single chars
    "花",
    "打",
    "老",
    "生",
    "就",
    "才",
    "把",
    "让",
    "叫",
    "开",
    # Major polyphones & grammatical particles
    "行",
    "还",
    "过",
    "了",
    "的",
    "得",
    "地",
    "着",
    "长",
    "乐",
    "重",
    "觉",
    "只",
    "种",
    "数",
    "好",
    "少",
    "分",
    "间",
    "空",
    "处",
    "难",
    "假",
    "当",
    "便",
    "差",
    "调",
    "没",
    "会",
    "看",
    "都",
    "和",
    "为",
    # Simplified merges of multiple Traditional characters
    "发",
    "面",
    "干",
    "后",
    # Multi-char polyphones / polysemes / edge cases
    "东西",
    "地道",
    "意思",
    "我们",
    "姓名",
    "体检",
    "下功夫",
    "纪录",
    "图书馆",
)

_STAGE_PRIORITY: dict[str, int] = {
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7-9": 7,
}


@dataclass
class ReadingInput:
    concept_key: str
    traditional: str
    pinyin_num: str
    pinyin_marked: str
    cedict_defs: list[str]
    kaikki_senses: list[dict[str, Any]]
    sense_source: str
    pos: str
    classifiers: list[str]
    is_separable: bool
    is_chengyu: bool
    hsk_badges: list[str]
    current_reading_tier: str


@dataclass
class HeadwordBundle:
    simplified: str
    hsk_level: str | None  # "1".."6", "7-9", or None (non-HSK)
    freq_rank: int | None
    is_benchmark: bool
    readings: list[ReadingInput] = field(default_factory=list)

    @property
    def is_complex(self) -> bool:
        """Return True if this headword warrants smaller batch sizes for higher accuracy."""
        if self.is_benchmark:
            return True
        if len(self.simplified) == 1:
            return True
        if len(self.readings) > 1:
            return True
        max_senses = max((len(r.kaikki_senses) for r in self.readings), default=0)
        return max_senses > 6


def _is_foreign_person_name_only(rows: list[sqlite3.Row]) -> bool:
    """Return True if all non-rare readings of a headword are foreign person-name transliterations.

    Filters Hollywood character names from SUBTLEX-CH (e.g. 杰克 'Jack (name)', 马丁 'Martin (name)')
    while keeping countries, cities, and holidays (美国, 日本, 圣诞节, 纽约).
    """
    active = [r for r in rows if r["reading_tier"] != "rare"]
    if not active:
        return True
    name_markers = ("(name)", "given name", "male name", "female name", "(person)")
    for r in active:
        defs = json.loads(r["definitions_json"])
        joined = " ; ".join(defs).lower()
        if not any(m in joined for m in name_markers):
            return False
    return True


def _canonical_def_sig(defs: list[str]) -> tuple[str, ...]:
    """Normalize CC-CEDICT glosses for orthographic doublet detection (ignoring meta-notes)."""
    meta_prefixes = ("also written ", "also pr. ", "taiwan pr. ", "see also ")
    core = [
        d.strip().lower()
        for d in defs
        if d.strip() and not d.strip().lower().startswith(meta_prefixes)
    ]
    return tuple(core or [d.strip().lower() for d in defs])


def _select_curatable_readings(raw_rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """Select active readings of a headword for Stage B curation.

    - Skips pure `#surname` / `#proper` rows and archaic orthographic variant stubs.
    - Deduplicates identical-pinyin Traditional orthographic doublets (e.g. 哪裏/哪裡
      with identical defs, or 鮮/鱻, 惡心/噁心, 糊/䊀, 復習/複習 where a canonical
      non-variant reading for the exact same (simplified, pinyin_num) already exists),
      while preserving genuine Traditional semantic splits (面/麵, 台/臺/檯/颱, 糊/餬).
    """
    candidates: list[tuple[sqlite3.Row, list[str], bool, bool]] = []
    for row in raw_rows:
        if row["sense_tag"] in ("surname", "proper"):
            continue
        defs = json.loads(row["definitions_json"])
        fake_lx = {"sense_tag": row["sense_tag"], "definitions": defs}
        if is_surname_only_cedict(fake_lx):
            continue
        badges = json.loads(row["badges_json"])
        has_hsk = any(b.startswith(("HSK3-", "HSK2-")) for b in badges)
        has_variant_gloss = is_variant_only_cedict(fake_lx) or any(
            marker in d.lower()
            for d in defs
            for marker in ("variant of ", "old variant of ", "archaic variant of ")
        )
        if is_variant_only_cedict(fake_lx) and not has_hsk:
            continue
        candidates.append((row, defs, has_variant_gloss, has_hsk))

    if not candidates:
        return raw_rows[:1]

    # Within each pinyin_num, prefer clean non-variant readings and drop duplicate
    # identical-definition or variant-gloss orthographic doublets.
    by_py: dict[str, list[tuple[sqlite3.Row, list[str], bool, bool]]] = {}
    for item in candidates:
        by_py.setdefault(item[0]["pinyin_num"], []).append(item)

    kept_keys: set[str] = set()
    for py, group in by_py.items():
        if len(group) == 1:
            kept_keys.add(group[0][0]["concept_key"])
            continue
        non_variant = [g for g in group if not g[2]]
        pool = non_variant if non_variant else group
        seen_def_sigs: set[tuple[str, ...]] = set()
        for row, defs, _is_var, _has_hsk in pool:
            sig = _canonical_def_sig(defs)
            if sig in seen_def_sigs:
                continue
            seen_def_sigs.add(sig)
            kept_keys.add(row["concept_key"])

    result = [row for row, _d, _v, _h in candidates if row["concept_key"] in kept_keys]
    return result or raw_rows[:1]


def load_target_headwords(
    ref_db_path: Path,
    *,
    scope: str = "all",
    non_hsk_limit: int = 2000,
    only_headwords: list[str] | None = None,
) -> list[HeadwordBundle]:
    """Select and bundle target headwords from ref.db in priority order.

    `scope` choices:
      - 'benchmark': ~56 benchmark headwords only
      - 'hsk1-3': HSK 3.0 Revised Levels 1–3
      - 'hsk1-6': HSK 3.0 Revised Levels 1–6
      - 'hsk1-9': All HSK 3.0 Revised Levels 1–9
      - 'all': All HSK 3.0 Revised Levels 1–9 + top `non_hsk_limit` SUBTLEX-CH words
    """
    conn = sqlite3.connect(f"file:{ref_db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        # 1. Map simplified -> earliest HSK 3.0 Revised level
        hsk_level_by_simp: dict[str, str] = {}
        for r in conn.execute(
            """
            SELECT l.simplified, ci.stage
            FROM curriculum_items ci
            JOIN lexemes l ON l.concept_key = ci.concept_key
            WHERE ci.track_id = 'ref:hsk30_vocab_revised'
            """
        ):
            simp = r["simplified"]
            stg = r["stage"]
            if simp not in hsk_level_by_simp or _STAGE_PRIORITY.get(stg, 99) < _STAGE_PRIORITY.get(
                hsk_level_by_simp[simp], 99
            ):
                hsk_level_by_simp[simp] = stg

        # 2. Map simplified -> best freq_rank (non-rare)
        freq_by_simp: dict[str, int] = {}
        for r in conn.execute(
            """
            SELECT simplified, MIN(freq_rank) AS min_freq
            FROM lexemes
            WHERE freq_rank IS NOT NULL AND reading_tier != 'rare'
            GROUP BY simplified
            """
        ):
            freq_by_simp[r["simplified"]] = int(r["min_freq"])

        # 3. Determine target simplified set according to scope
        benchmark_set = set(BENCHMARK_HEADWORDS)
        target_simps: list[str] = []
        seen: set[str] = set()

        def _add_simps(candidates: list[str]) -> None:
            for s in candidates:
                if s not in seen:
                    seen.add(s)
                    target_simps.append(s)

        if only_headwords:
            _add_simps([w.strip() for w in only_headwords if w.strip()])
        elif scope == "benchmark":
            _add_simps(list(BENCHMARK_HEADWORDS))
        else:
            # Always lead with benchmark headwords that exist in ref.db
            _add_simps(list(BENCHMARK_HEADWORDS))

            max_stage = {"hsk1-3": 3, "hsk1-5": 5, "hsk1-6": 6, "hsk1-9": 9, "all": 9}.get(scope, 9)
            hsk_candidates = [
                simp
                for simp, stg in hsk_level_by_simp.items()
                if _STAGE_PRIORITY.get(stg, 99) <= max_stage
            ]
            hsk_candidates.sort(
                key=lambda s: (
                    _STAGE_PRIORITY.get(hsk_level_by_simp[s], 99),
                    freq_by_simp.get(s, 999999),
                    len(s),
                    s,
                )
            )
            _add_simps(hsk_candidates)

            if scope == "all" and non_hsk_limit > 0:
                non_hsk_rows = conn.execute(
                    """
                    SELECT l.simplified, l.reading_tier, l.definitions_json, l.freq_rank
                    FROM lexemes l
                    WHERE l.freq_rank IS NOT NULL
                      AND l.reading_tier != 'rare'
                      AND l.sense_tag IS NULL
                      AND LENGTH(l.simplified) <= 4
                    ORDER BY l.freq_rank ASC
                    """
                ).fetchall()
                rows_by_non_hsk: dict[str, list[sqlite3.Row]] = {}
                ordered_non_hsk: list[str] = []
                for r in non_hsk_rows:
                    simp = r["simplified"]
                    if simp in seen or simp in hsk_level_by_simp:
                        continue
                    if not all(is_hanzi(ch) for ch in simp):
                        continue
                    if simp not in rows_by_non_hsk:
                        ordered_non_hsk.append(simp)
                    rows_by_non_hsk.setdefault(simp, []).append(r)

                non_hsk_added: list[str] = []
                for simp in ordered_non_hsk:
                    if _is_foreign_person_name_only(rows_by_non_hsk[simp]):
                        continue
                    non_hsk_added.append(simp)
                    if len(non_hsk_added) >= non_hsk_limit:
                        break
                _add_simps(non_hsk_added)

        if not target_simps:
            return []

        # 4. Batch-fetch all lexeme rows for target_simps in chunks of 900 (SQLite param limit)
        rows_by_simp: dict[str, list[sqlite3.Row]] = {}
        chunk_size = 900
        for i in range(0, len(target_simps), chunk_size):
            chunk = target_simps[i : i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT l.concept_key, l.simplified, l.traditional, l.pinyin_num, l.pinyin_marked,
                       l.sense_tag, l.definitions_json, l.senses_json, l.sense_source,
                       l.pos, l.classifiers_json, l.is_separable, l.is_chengyu,
                       l.reading_rank, l.reading_tier,
                       c.badges_json
                FROM lexemes l
                JOIN concepts c ON c.concept_key = l.concept_key
                WHERE l.simplified IN ({placeholders})
                ORDER BY l.reading_rank ASC, l.concept_key ASC
                """,
                chunk,
            ).fetchall()
            for r in rows:
                rows_by_simp.setdefault(r["simplified"], []).append(r)

        bundles: list[HeadwordBundle] = []
        for simp in target_simps:
            raw_rows = rows_by_simp.get(simp) or []
            if not raw_rows:
                continue
            curatable = _select_curatable_readings(raw_rows)

            reading_inputs: list[ReadingInput] = []
            for r in curatable:
                badges = [
                    b for b in json.loads(r["badges_json"]) if b.startswith(("HSK3-", "HSK2-"))
                ]
                senses = json.loads(r["senses_json"]) if r["senses_json"] else []
                # Keep top 12 senses max in prompt context so huge Wiktionary entries (e.g. 打 = 43)
                # don't blow up input tokens while preserving all core/secondary/key meanings.
                trimmed_senses = senses[:12]
                reading_inputs.append(
                    ReadingInput(
                        concept_key=r["concept_key"],
                        traditional=r["traditional"],
                        pinyin_num=r["pinyin_num"],
                        pinyin_marked=r["pinyin_marked"],
                        cedict_defs=json.loads(r["definitions_json"])[:8],
                        kaikki_senses=trimmed_senses if r["sense_source"] == "kaikki" else [],
                        sense_source=r["sense_source"],
                        pos=r["pos"],
                        classifiers=json.loads(r["classifiers_json"]),
                        is_separable=bool(r["is_separable"]),
                        is_chengyu=bool(r["is_chengyu"]),
                        hsk_badges=badges,
                        current_reading_tier=r["reading_tier"],
                    )
                )

            bundles.append(
                HeadwordBundle(
                    simplified=simp,
                    hsk_level=hsk_level_by_simp.get(simp),
                    freq_rank=freq_by_simp.get(simp),
                    is_benchmark=simp in benchmark_set,
                    readings=reading_inputs,
                )
            )
        return bundles
    finally:
        conn.close()


def partition_into_batches(
    bundles: list[HeadwordBundle],
    *,
    complex_batch_size: int = 4,
    simple_batch_size: int = 12,
) -> list[list[HeadwordBundle]]:
    """Group headword bundles into token-efficient batches while preserving priority order.

    Complex headwords (single chars, polyphones, benchmark words, >6 Stage A senses)
    use smaller batches (`complex_batch_size`) for higher accuracy; simple 2–4 char
    compounds pack up to `simple_batch_size` per API request to maximize free-tier RPD.
    """
    batches: list[list[HeadwordBundle]] = []
    cur_complex: list[HeadwordBundle] = []
    cur_simple: list[HeadwordBundle] = []

    for b in bundles:
        if b.is_complex:
            cur_complex.append(b)
            if len(cur_complex) >= complex_batch_size:
                batches.append(cur_complex)
                cur_complex = []
        else:
            cur_simple.append(b)
            if len(cur_simple) >= simple_batch_size:
                batches.append(cur_simple)
                cur_simple = []

    if cur_complex:
        batches.append(cur_complex)
    if cur_simple:
        batches.append(cur_simple)
    return batches
