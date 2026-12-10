"""Stage C grounded offline LLM example-sentence curation (Gemini Free-Tier safe).

Reads Stage B curated senses from `etl_data/curated_senses.jsonl` joined with
`data/ref.db`, selects every `core` and `secondary` sense on non-`rare` readings,
and generates 1 short, natural modern Mandarin example sentence (`zh`, `pinyin`,
`en`) per sense into `etl_data/curated_examples.jsonl`.

Key safeguards (shared with Stage B `curate_senses.py`):
- Zero extra dependencies (`urllib.request` + `pydantic`).
- Shared Pacific-Time `QuotaLedger` (`raw_data/gemini_quota_ledger.json`) with
  `fcntl.flock` locking across concurrent runs / models.
- Stale-sense awareness: stores `sense_gloss` alongside each example so if Stage B
  later refines a headword and edits a sense gloss, Stage C automatically detects
  and regenerates only the changed sense(s).
- Disjoint error handling: stops cleanly on `QuotaExhaustedError` (429 daily) and
  `TransientServiceError` (persistent 5xx/network), binary-splitting batches ONLY
  on `BatchContentError` / schema validation failures.

Examples (no API key needed):
    uv run python -m zwpy.etl.curate_examples --status
    uv run python -m zwpy.etl.curate_examples --dry-run --scope hsk1-3
    uv run python -m zwpy.etl.curate_examples --inspect-prompt 花 还 过

Examples (with GEMINI_API_KEY configured):
    uv run python -m zwpy.etl.curate_examples --scope benchmark --model gemini-3.5-flash --max-rpd 19 --rpm 4
    uv run python -m zwpy.etl.curate_examples --scope all --model gemini-3.1-flash-lite --max-rpd 480 --rpm 12
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import sqlite3
import sys
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from zwpy.config import get_etl_data_dir, get_raw_data_dir, get_ref_db_path
from zwpy.etl.curate_senses import (
    BatchContentError,
    QuotaExhaustedError,
    QuotaLedger,
    TransientServiceError,
    _get_api_key,
    build_dereferenced_json_schema,
    call_gemini_structured,
    current_pacific_date,
    time_until_pacific_midnight,
)
from zwpy.etl.curation_targets import BENCHMARK_HEADWORDS
from zwpy.etl.validate_curated import check_example_sentence, check_pinyin_alignment

PROMPT_VERSION = "stage_c_v1"
DEFAULT_EXAMPLE_MODEL = "gemini-3.1-flash-lite"

_BENCHMARK_IDX: dict[str, int] = {w: i for i, w in enumerate(BENCHMARK_HEADWORDS)}
_HSK_STAGE_ORDER: dict[str, int] = {"1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7-9": 7}
_HANZI_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass
class SenseExampleTarget:
    concept_key: str
    sense_id: str
    simplified: str
    traditional: str
    pinyin_marked: str
    pinyin_num: str
    pos: str
    tier: str
    gloss: str
    tags: list[str] = field(default_factory=list)
    usage_note: str | None = None
    hsk_level: str | None = None
    is_separable: bool = False
    separable_split_idx: int | None = None


@dataclass
class LexemeExampleBundle:
    """All eligible (`core` / `secondary`) senses for a single curated lexeme."""

    concept_key: str
    simplified: str
    traditional: str
    pinyin_marked: str
    pinyin_num: str
    hsk_level: str | None
    min_freq_rank: int
    is_benchmark: bool
    is_complex: bool
    is_separable: bool
    separable_split_idx: int | None
    senses: list[SenseExampleTarget] = field(default_factory=list)

    def sort_key(self) -> tuple[int, int, int, str]:
        bench_ord = _BENCHMARK_IDX.get(self.simplified, 9999)
        hsk_ord = _HSK_STAGE_ORDER.get(self.hsk_level or "", 99)
        return (bench_ord, hsk_ord, self.min_freq_rank, self.concept_key)


class GeneratedExample(BaseModel):
    concept_key: str = Field(description="Exact concept_key copied verbatim from the input.")
    sense_id: str = Field(description="Exact sense_id (e.g. '1', '2') copied verbatim from the input.")
    zh: str = Field(
        min_length=3,
        max_length=45,
        description="Short, natural modern Simplified Mandarin sentence (6-22 Chinese characters) demonstrating this exact sense and reading.",
    )
    pinyin: str = Field(
        min_length=3,
        max_length=160,
        description="Natural word-spaced tone-marked pinyin matching `zh` (e.g. 'Wàimiàn hái zài xiàyǔ.').",
    )
    en: str = Field(
        min_length=3,
        max_length=180,
        description="Concise, natural English translation matching the requested sense.",
    )


class BatchExampleResponse(BaseModel):
    examples: list[GeneratedExample]


# ---------------------------------------------------------------------------
# Prompt Builder
# ---------------------------------------------------------------------------

EXAMPLE_SYSTEM_INSTRUCTION = """You are an expert Modern Standard Mandarin (普通话) textbook author writing short, natural dictionary example sentences for adult learners.

For each requested `(concept_key, sense_id)` in the input, write ONE natural everyday Simplified Mandarin sentence (`zh`), its tone-marked pinyin (`pinyin`), and its natural English translation (`en`).

STRICT RULES:
1. EXACT KEY FIDELITY: Return every requested `(concept_key, sense_id)` verbatim. Never drop, invent, or alter keys.
2. TARGET WORD & READING:
   - `zh` MUST literally contain the exact characters of `simplified` verbatim, using the exact `pinyin` reading and the exact requested sense (`pos` + `gloss`). NEVER substitute a synonym or related derivative (e.g. never write `感人` for `感动`, `脸色` for `颜色`, `一共` for `一起`, or `一直等到` for `直到`).
   - For polyphones (e.g. 还 hái vs huán, 行 xíng vs háng, 长 cháng vs zhǎng), the context MUST unmistakably force the requested pronunciation.
   - For bound morphemes (`pos="bound"` or `pos="affix"`), use the character naturally inside a common everyday compound word (e.g., for `生` bound "student", use `学生`; for `的` dì "target", use `目的`).
   - For separable verbs (`separable=yes` or `['separable']` tag), you may keep the word together or split it naturally with a common modifier/aspect particle (e.g. `洗了个澡` for `洗澡`).
3. NATURALNESS & LEVEL CALIBRATION:
   - Keep sentences short and idiomatic (**6 to 22 Chinese characters**).
   - Calibrate surrounding vocabulary to the word's HSK level: HSK 1–2 sentences should use simple everyday words; HSK 3–5 conversational; HSK 6+ natural modern Mandarin.
   - Never write stiff meta-definitions ("X means Y") or awkward translationese.
4. DISTINCT SIBLING SENSES:
   - When multiple senses of the same word appear together, write a clearly distinct sentence for each sense so the learner immediately sees the difference in meaning and grammar.
5. PINYIN & ENGLISH:
   - Write standard tone-marked pinyin with natural word spacing, sentence capitalization, and matching punctuation (no tone numbers like `wo3`).
   - Write concise, natural English matching the Chinese sentence cleanly."""


def _hsk_hint(hsk_level: str | None) -> str:
    if not hsk_level:
        return "everyday modern Mandarin"
    if hsk_level in ("1", "2"):
        return f"HSK {hsk_level} (keep surrounding words very simple)"
    if hsk_level in ("3", "4", "5"):
        return f"HSK {hsk_level} (natural conversational Mandarin)"
    return f"HSK {hsk_level} (natural modern Mandarin)"


def build_example_prompt(batch: list[LexemeExampleBundle]) -> str:
    lines: list[str] = [
        "Write one natural example sentence for each sense below:",
        "",
    ]
    for b in batch:
        sep_str = " | separable=yes" if b.is_separable else ""
        trad_str = f" (trad: {b.traditional})" if b.traditional != b.simplified else ""
        lines.append(
            f"### {b.simplified}{trad_str} [{b.pinyin_marked}] "
            f"| concept_key=`{b.concept_key}` | level: {_hsk_hint(b.hsk_level)}{sep_str}"
        )
        for s in b.senses:
            tags_s = f" tags={s.tags}" if s.tags else ""
            note_s = f" | note: {s.usage_note}" if s.usage_note else ""
            lines.append(
                f"  - sense_id=`{s.sense_id}` [{s.tier}] ({s.pos}) {s.gloss}{tags_s}{note_s}"
            )
        lines.append("")
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# Target Loading & Batching
# ---------------------------------------------------------------------------


def load_existing_examples(jsonl_path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Load curated_examples.jsonl keyed by (concept_key, sense_id)."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    if not jsonl_path.exists():
        return out
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            ck = obj.get("concept_key")
            sid = str(obj.get("sense_id", ""))
            if ck and sid:
                out[(ck, sid)] = obj
    return out


def _scope_allows_level(scope: str, hsk_level: str | None, is_benchmark: bool) -> bool:
    if scope == "all":
        return True
    if scope == "benchmark":
        return is_benchmark
    if is_benchmark:
        return True
    if not hsk_level:
        return False
    ord_lvl = _HSK_STAGE_ORDER.get(hsk_level, 99)
    if scope == "hsk1-3":
        return ord_lvl <= 3
    if scope == "hsk1-5":
        return ord_lvl <= 5
    if scope == "hsk1-6":
        return ord_lvl <= 6
    if scope == "hsk1-9":
        return ord_lvl <= 7
    return True


def load_example_targets(
    ref_db_path: Path,
    senses_jsonl_path: Path,
    *,
    scope: str = "all",
    headwords: list[str] | None = None,
    sense_tier: str = "all",
) -> list[LexemeExampleBundle]:
    """Build prioritized Stage C lexeme bundles from Stage B `curated_senses.jsonl` + `ref.db`."""
    if not senses_jsonl_path.exists():
        return []

    curated_rows: list[dict[str, Any]] = []
    readings_per_simp: dict[str, int] = defaultdict(int)
    with open(senses_jsonl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            curated_rows.append(obj)
            if obj.get("simplified"):
                readings_per_simp[obj["simplified"]] += 1

    conn = sqlite3.connect(f"file:{ref_db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        lex_meta: dict[str, dict[str, Any]] = {
            r["concept_key"]: dict(r)
            for r in conn.execute(
                """
                SELECT concept_key, simplified, traditional, pinyin_num, pinyin_marked,
                       is_separable, separable_split_idx, freq_rank
                FROM lexemes
                """
            )
        }
        hsk_by_key: dict[str, str] = {}
        for r in conn.execute(
            "SELECT stage, concept_key FROM curriculum_items WHERE track_id = 'ref:hsk30_vocab_revised'"
        ):
            ck = r["concept_key"]
            stg = str(r["stage"])
            if ck not in hsk_by_key or _HSK_STAGE_ORDER.get(stg, 99) < _HSK_STAGE_ORDER.get(hsk_by_key[ck], 99):
                hsk_by_key[ck] = stg
    finally:
        conn.close()

    allowed_tiers = {"core", "secondary"} if sense_tier == "all" else {sense_tier}
    hw_filter = set(headwords) if headwords else None
    bench_set = set(BENCHMARK_HEADWORDS)

    bundles: list[LexemeExampleBundle] = []
    for obj in curated_rows:
        ck = obj.get("concept_key")
        if not ck or ck not in lex_meta:
            continue
        if obj.get("reading_tier") == "rare":
            continue
        meta = lex_meta[ck]
        simp = meta["simplified"]
        if hw_filter is not None and simp not in hw_filter:
            continue
        is_bench = simp in bench_set
        hsk_lvl = hsk_by_key.get(ck)
        if hw_filter is None and not _scope_allows_level(scope, hsk_lvl, is_bench):
            continue

        is_sep = bool(meta.get("is_separable"))
        split_idx = meta.get("separable_split_idx")
        sense_targets: list[SenseExampleTarget] = []
        for s in obj.get("senses") or []:
            stier = s.get("tier")
            if stier not in allowed_tiers:
                continue
            sid = str(s.get("id", ""))
            gloss = (s.get("gloss") or "").strip()
            if not sid or not gloss:
                continue
            s_tags = list(s.get("tags") or [])
            sense_is_sep = is_sep or ("separable" in s_tags)
            sense_split = split_idx if split_idx else (1 if sense_is_sep and len(simp) in (2, 3) else None)
            sense_targets.append(
                SenseExampleTarget(
                    concept_key=ck,
                    sense_id=sid,
                    simplified=simp,
                    traditional=meta["traditional"],
                    pinyin_marked=meta["pinyin_marked"],
                    pinyin_num=meta["pinyin_num"],
                    pos=str(s.get("pos") or ""),
                    tier=stier,
                    gloss=gloss,
                    tags=s_tags,
                    usage_note=s.get("usage_note"),
                    hsk_level=hsk_lvl,
                    is_separable=sense_is_sep,
                    separable_split_idx=sense_split,
                )
            )
        if not sense_targets:
            continue

        is_complex = is_bench or len(simp) == 1 or readings_per_simp[simp] > 1
        bundles.append(
            LexemeExampleBundle(
                concept_key=ck,
                simplified=simp,
                traditional=meta["traditional"],
                pinyin_marked=meta["pinyin_marked"],
                pinyin_num=meta["pinyin_num"],
                hsk_level=hsk_lvl,
                min_freq_rank=int(meta["freq_rank"]) if meta.get("freq_rank") is not None else 999_999,
                is_benchmark=is_bench,
                is_complex=is_complex,
                is_separable=is_sep or any(st.is_separable for st in sense_targets),
                separable_split_idx=split_idx or (1 if is_sep and len(simp) == 2 else None),
                senses=sense_targets,
            )
        )

    bundles.sort(key=lambda b: b.sort_key())
    return bundles


def filter_pending_bundles(
    bundles: list[LexemeExampleBundle],
    existing: dict[tuple[str, str], dict[str, Any]],
    *,
    force: bool = False,
) -> tuple[list[LexemeExampleBundle], int, int]:
    """Filter out already-curated, up-to-date senses.

    Returns (pending_bundles, up_to_date_count, stale_count).
    """
    pending: list[LexemeExampleBundle] = []
    up_to_date = 0
    stale = 0
    for b in bundles:
        rem_senses: list[SenseExampleTarget] = []
        for s in b.senses:
            prev = existing.get((s.concept_key, s.sense_id))
            if not force and prev is not None:
                prev_gloss = prev.get("sense_gloss")
                # Up to date if gloss matches (or legacy record without sense_gloss)
                if prev_gloss is None or prev_gloss == s.gloss:
                    up_to_date += 1
                    continue
                stale += 1
            rem_senses.append(s)
        if rem_senses:
            pending.append(
                LexemeExampleBundle(
                    concept_key=b.concept_key,
                    simplified=b.simplified,
                    traditional=b.traditional,
                    pinyin_marked=b.pinyin_marked,
                    pinyin_num=b.pinyin_num,
                    hsk_level=b.hsk_level,
                    min_freq_rank=b.min_freq_rank,
                    is_benchmark=b.is_benchmark,
                    is_complex=b.is_complex,
                    is_separable=b.is_separable,
                    separable_split_idx=b.separable_split_idx,
                    senses=rem_senses,
                )
            )
    return pending, up_to_date, stale


def build_example_batches(
    bundles: list[LexemeExampleBundle],
    *,
    batch_size: int = 20,
) -> list[list[LexemeExampleBundle]]:
    """Pack lexeme bundles into batches targeting ~`batch_size` senses per request.

    Keeps all senses of a lexeme together in the same batch so the model avoids
    repeating sentences across sibling senses.
    """
    batches: list[list[LexemeExampleBundle]] = []
    cur: list[LexemeExampleBundle] = []
    cur_senses = 0
    for b in bundles:
        n = len(b.senses)
        if cur and (cur_senses + n) > batch_size:
            batches.append(cur)
            cur = []
            cur_senses = 0
        cur.append(b)
        cur_senses += n
    if cur:
        batches.append(cur)
    return batches


# ---------------------------------------------------------------------------
# Validation & JSONL Persistence
# ---------------------------------------------------------------------------


def validate_example_batch(
    batch: list[LexemeExampleBundle],
    response: BatchExampleResponse,
    *,
    model: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate generated examples and convert to JSONL record dicts."""
    expected: dict[tuple[str, str], SenseExampleTarget] = {}
    for b in batch:
        for s in b.senses:
            expected[(s.concept_key, s.sense_id)] = s

    records: list[dict[str, Any]] = []
    warnings: list[str] = []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen_pairs: set[tuple[str, str]] = set()
    seen_zh_per_lex: dict[str, set[str]] = defaultdict(set)

    for item in response.examples:
        pair = (item.concept_key.strip(), str(item.sense_id).strip())
        if pair not in expected:
            warnings.append(f"Hallucinated example key {pair}; skipping")
            continue
        if pair in seen_pairs:
            warnings.append(f"Duplicate example returned for {pair}; keeping first")
            continue
        seen_pairs.add(pair)

        target = expected[pair]
        zh = item.zh.strip()
        py = item.pinyin.strip()
        en = item.en.strip()

        hanzi_count = len(_HANZI_RE.findall(zh))
        if hanzi_count < 3 or len(zh) > 45:
            warnings.append(f"{pair[0]}#{pair[1]}: bad zh length ({hanzi_count} hanzi, {len(zh)} chars): {zh!r}; skipping")
            continue
        if not py or _HANZI_RE.search(py):
            warnings.append(f"{pair[0]}#{pair[1]}: invalid pinyin {py!r}; skipping")
            continue
        if not en or _HANZI_RE.search(en):
            warnings.append(f"{pair[0]}#{pair[1]}: invalid English translation {en!r}; skipping")
            continue

        issues = check_example_sentence(
            simplified=target.simplified,
            pinyin_num=target.pinyin_num,
            sentence_zh=zh,
            is_separable=target.is_separable,
            separable_split_idx=target.separable_split_idx,
        )
        hard_issues = [i for i in issues if "not found" in i or "empty" in i]
        py_issues = check_pinyin_alignment(zh, py)
        if hard_issues or py_issues:
            warnings.append(f"{pair[0]}#{pair[1]}: {'; '.join(hard_issues + py_issues)}; skipping")
            continue
        for soft in issues:
            warnings.append(f"{pair[0]}#{pair[1]}: [soft] {soft}")

        if zh in seen_zh_per_lex[target.concept_key]:
            warnings.append(f"{pair[0]}#{pair[1]}: duplicate zh {zh!r} across sibling senses")
        seen_zh_per_lex[target.concept_key].add(zh)

        records.append(
            {
                "concept_key": target.concept_key,
                "sense_id": target.sense_id,
                "simplified": target.simplified,
                "sense_gloss": target.gloss,
                "example": {
                    "zh": zh,
                    "pinyin": py,
                    "en": en,
                },
                "model": model,
                "prompt_version": PROMPT_VERSION,
                "curated_at": now_iso,
            }
        )

    missing = [p for p in expected if p not in seen_pairs]
    if missing:
        sample = ", ".join(f"{ck}#{sid}" for ck, sid in missing[:5])
        warnings.append(f"Missing {len(missing)} sense(s) in response: {sample}")

    return records, warnings


def append_example_records(jsonl_path: Path, records: list[dict[str, Any]]) -> None:
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = jsonl_path.with_suffix(".lock")
    with open(lock_path, "a", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            with open(jsonl_path, "a", encoding="utf-8") as f:
                for rec in records:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                f.flush()
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def append_failed_example(failures_path: Path, concept_key: str, reason: str, model: str) -> None:
    failures_path.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "concept_key": concept_key,
        "model": model,
        "reason": reason[:500],
        "failed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with open(failures_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def canonicalize_examples_jsonl(jsonl_path: Path) -> int:
    """Deduplicate (keeping latest per (concept_key, sense_id)) and sort deterministically."""
    if not jsonl_path.exists():
        return 0
    lock_path = jsonl_path.with_suffix(".lock")
    with open(lock_path, "a", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            by_pair: dict[tuple[str, str], dict[str, Any]] = {}
            with open(jsonl_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    ck = obj.get("concept_key")
                    sid = str(obj.get("sense_id", ""))
                    if ck and sid:
                        by_pair[(ck, sid)] = obj

            def _sort_key(item: tuple[tuple[str, str], dict[str, Any]]) -> tuple[str, int, str]:
                ck, sid = item[0]
                return (ck, int(sid) if sid.isdigit() else 999, sid)

            ordered = [v for _, v in sorted(by_pair.items(), key=_sort_key)]
            tmp = jsonl_path.with_suffix(".jsonl.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                for rec in ordered:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            tmp.replace(jsonl_path)
            return len(ordered)
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Status & CLI
# ---------------------------------------------------------------------------


def print_status(
    *,
    bundles: list[LexemeExampleBundle],
    existing: dict[tuple[str, str], dict[str, Any]],
    ledger: QuotaLedger,
    jsonl_path: Path,
    scope: str,
    batch_size: int,
) -> None:
    total_senses = sum(len(b.senses) for b in bundles)
    pending, up_to_date, stale = filter_pending_bundles(bundles, existing, force=False)
    rem_senses = sum(len(b.senses) for b in pending)
    batches = build_example_batches(pending, batch_size=batch_size)

    by_band: dict[str, list[int]] = {}
    for b in bundles:
        lbl = f"HSK3-L{b.hsk_level}" if b.hsk_level else "Non-HSK (SUBTLEX)"
        row = by_band.setdefault(lbl, [0, 0])
        for s in b.senses:
            row[0] += 1
            prev = existing.get((s.concept_key, s.sense_id))
            if prev is not None and (prev.get("sense_gloss") is None or prev.get("sense_gloss") == s.gloss):
                row[1] += 1

    print(f"=== Stage C Example Curation Status (scope={scope}) ===")
    print(f"  Output JSONL: {jsonl_path} ({len(existing):,} saved examples)")
    print(f"  Target lexemes: {len(bundles):,} ({total_senses:,} eligible core/secondary senses)")
    print(f"  Up-to-date: {up_to_date:,} | Stale (Stage B edited): {stale:,} | Remaining: {rem_senses:,}")
    print(f"  Estimated API requests remaining: {len(batches):,} (batch_size={batch_size} senses/req)")
    if batches and ledger.max_rpd > 0:
        days = (len(batches) + ledger.max_rpd - 1) // ledger.max_rpd
        print(f"  Estimated quota days at {ledger.max_rpd} RPD cap: ~{days} day(s)")

    print("\n  Progress by band (senses):")
    for lbl in ["HSK3-L1", "HSK3-L2", "HSK3-L3", "HSK3-L4", "HSK3-L5", "HSK3-L6", "HSK3-L7-9", "Non-HSK (SUBTLEX)"]:
        if lbl in by_band:
            tot, done = by_band[lbl]
            pct = done * 100.0 / max(1, tot)
            print(f"    {lbl:18} {done:6,} / {tot:6,} ({pct:5.1f}%)")

    day = current_pacific_date()
    bkt = ledger.today_bucket(day)
    print(f"\n=== Gemini Quota Ledger ({day} PT, model={ledger.model}) ===")
    print(f"  Requests used today: {bkt['requests']:,} / {ledger.max_rpd:,} (remaining: {ledger.remaining_rpd():,})")
    print(
        f"  Tokens used today:   {bkt['total_tokens']:,} "
        f"(prompt={bkt['prompt_tokens']:,}, output={bkt['output_tokens']:,}, thoughts={bkt['thoughts_tokens']:,})"
    )
    print(f"  Next PT reset in:    {time_until_pacific_midnight()}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage C grounded Gemini example-sentence curation.")
    parser.add_argument("--ref-db", type=Path, default=None)
    parser.add_argument("--senses-jsonl", type=Path, default=None)
    parser.add_argument("--out-jsonl", type=Path, default=None)
    parser.add_argument("--ledger", type=Path, default=None)
    parser.add_argument(
        "--scope",
        choices=("benchmark", "hsk1-3", "hsk1-5", "hsk1-6", "hsk1-9", "all"),
        default="all",
    )
    parser.add_argument("--benchmark", action="store_true", help="Shortcut for --scope benchmark")
    parser.add_argument("--headwords", nargs="+", default=None, help="Generate examples for specific simplified headword(s)")
    parser.add_argument(
        "--tier-filter",
        choices=("all", "complex", "simple"),
        default="all",
        help="Optionally target only complex (single-char/polyphone) or simple headwords",
    )
    parser.add_argument(
        "--sense-tier",
        choices=("all", "core", "secondary"),
        default="all",
        help="Generate for core+secondary (default) or a single sense tier",
    )
    parser.add_argument("--batch-size", type=int, default=20, help="Target senses per API request (default: 20)")
    parser.add_argument("--model", default=DEFAULT_EXAMPLE_MODEL)
    parser.add_argument("--max-rpd", type=int, default=480)
    parser.add_argument("--rpm", type=int, default=12)
    parser.add_argument("--tpm", type=int, default=200_000)
    parser.add_argument("--max-requests", type=int, default=None)
    parser.add_argument("--force", action="store_true", help="Regenerate even if already up to date")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--inspect-prompt", nargs="+", default=None)
    parser.add_argument("--canonicalize-jsonl", action="store_true")
    args = parser.parse_args(argv)

    ref_db_path = args.ref_db or get_ref_db_path()
    etl_dir = get_etl_data_dir()
    senses_jsonl_path = args.senses_jsonl or (etl_dir / "curated_senses.jsonl")
    out_jsonl_path = args.out_jsonl or (etl_dir / "curated_examples.jsonl")
    ledger_path = args.ledger or (get_raw_data_dir() / "gemini_quota_ledger.json")
    scope = "benchmark" if args.benchmark else args.scope

    if args.canonicalize_jsonl:
        n = canonicalize_examples_jsonl(out_jsonl_path)
        print(f"Canonicalized {out_jsonl_path}: {n:,} unique examples.")
        return 0

    if args.inspect_prompt:
        bundles = load_example_targets(
            ref_db_path,
            senses_jsonl_path,
            scope="all",
            headwords=args.inspect_prompt,
            sense_tier=args.sense_tier,
        )
        if not bundles:
            print("No matching Stage B curated lexemes found.", file=sys.stderr)
            return 1
        prompt = build_example_prompt(bundles)
        est_tok = (len(EXAMPLE_SYSTEM_INSTRUCTION) + len(prompt)) // 3
        print(f"=== SYSTEM INSTRUCTION ({len(EXAMPLE_SYSTEM_INSTRUCTION)} chars) ===")
        print(EXAMPLE_SYSTEM_INSTRUCTION)
        print(f"\n=== USER PROMPT ({len(prompt)} chars, ~{est_tok} est tokens) ===")
        print(prompt)
        return 0

    bundles = load_example_targets(
        ref_db_path,
        senses_jsonl_path,
        scope=scope,
        headwords=args.headwords,
        sense_tier=args.sense_tier,
    )
    if args.tier_filter == "complex":
        bundles = [b for b in bundles if b.is_complex]
    elif args.tier_filter == "simple":
        bundles = [b for b in bundles if not b.is_complex]

    existing = load_existing_examples(out_jsonl_path)
    ledger = QuotaLedger(
        ledger_path,
        model=args.model,
        max_rpd=args.max_rpd,
        rpm=args.rpm,
        tpm=args.tpm,
    )

    if args.status or args.dry_run:
        print_status(
            bundles=bundles,
            existing=existing,
            ledger=ledger,
            jsonl_path=out_jsonl_path,
            scope=scope,
            batch_size=args.batch_size,
        )
        if args.dry_run:
            pending, _, _ = filter_pending_bundles(bundles, existing, force=args.force)
            batches = build_example_batches(pending, batch_size=args.batch_size)
            print(f"\nFirst 5 planned batches (out of {len(batches):,}):")
            for idx, batch in enumerate(batches[:5], start=1):
                n_senses = sum(len(b.senses) for b in batch)
                prompt = build_example_prompt(batch)
                est_tok = (len(EXAMPLE_SYSTEM_INSTRUCTION) + len(prompt)) // 3
                preview = ", ".join(f"{b.simplified}[{b.pinyin_marked}]({len(b.senses)}s)" for b in batch[:8])
                if len(batch) > 8:
                    preview += f", ... (+{len(batch) - 8})"
                print(f"  Batch {idx}: [{n_senses} senses, ~{est_tok:,} prompt tok] {preview}")
        return 0

    pending, _, _ = filter_pending_bundles(bundles, existing, force=args.force)
    if not pending:
        print("All target senses already have up-to-date examples! Use --force to regenerate.")
        return 0

    batches = build_example_batches(pending, batch_size=args.batch_size)
    api_key = _get_api_key()
    response_schema = build_dereferenced_json_schema(BatchExampleResponse)
    failures_path = get_raw_data_dir() / "curate_examples_failures.jsonl"

    total_senses = sum(len(b.senses) for b in pending)
    print(
        f"Starting Stage C example curation: {total_senses:,} senses ({len(pending):,} lexemes) in "
        f"{len(batches):,} batches (model={args.model}, max_rpd={args.max_rpd}, rpm={args.rpm}, "
        f"remaining_today={ledger.remaining_rpd()})",
        flush=True,
    )

    run_requests = 0
    run_examples = 0
    run_tokens = 0
    run_failures = 0

    pending_queue: deque[list[LexemeExampleBundle]] = deque(batches)
    completed_batches = 0

    try:
        while pending_queue:
            if args.max_requests is not None and run_requests >= args.max_requests:
                print(f"\nReached --max-requests={args.max_requests}; stopping cleanly.")
                break

            batch = pending_queue.popleft()
            n_senses = sum(len(b.senses) for b in batch)
            user_prompt = build_example_prompt(batch)
            est_tokens = max(1500, (len(EXAMPLE_SYSTEM_INSTRUCTION) + len(user_prompt)) // 2)
            ledger.wait_for_slot(estimated_tokens=est_tokens)

            preview = ", ".join(b.simplified for b in batch[:6])
            if len(batch) > 6:
                preview += f", ... (+{len(batch) - 6})"
            total_planned = completed_batches + 1 + len(pending_queue)
            print(
                f"[{completed_batches + 1}/{total_planned}] Examples for {n_senses} senses "
                f"({len(batch)} lexemes): {preview} ...",
                flush=True,
            )

            try:
                parsed, usage = call_gemini_structured(
                    api_key=api_key,
                    model=args.model,
                    system_instruction=EXAMPLE_SYSTEM_INSTRUCTION,
                    user_prompt=user_prompt,
                    response_schema=response_schema,
                    response_model=BatchExampleResponse,
                    temperature=0.3,
                    ledger=ledger,
                )
            except (QuotaExhaustedError, TransientServiceError):
                raise
            except (BatchContentError, ValidationError) as exc:
                if len(batch) > 1:
                    mid = len(batch) // 2
                    print(
                        f"  [split] Batch failed ({type(exc).__name__}: {str(exc)[:140]}); "
                        f"splitting into {mid} + {len(batch) - mid} lexemes...",
                        file=sys.stderr,
                        flush=True,
                    )
                    pending_queue.appendleft(batch[mid:])
                    pending_queue.appendleft(batch[:mid])
                    continue
                failed_ck = batch[0].concept_key
                print(
                    f"  [dead-letter] Single lexeme '{failed_ck}' failed ({exc}); logged to {failures_path.name}",
                    file=sys.stderr,
                    flush=True,
                )
                append_failed_example(failures_path, failed_ck, str(exc), args.model)
                run_failures += 1
                completed_batches += 1
                continue

            records, warnings = validate_example_batch(batch, parsed, model=args.model)
            for w in warnings:
                print(f"  [warn] {w}", file=sys.stderr)

            if records:
                append_example_records(out_jsonl_path, records)

            saved_hw = len({r["simplified"] for r in records})
            ledger.record_success(
                prompt_tokens=usage["prompt_tokens"],
                output_tokens=usage["output_tokens"],
                thoughts_tokens=usage["thoughts_tokens"],
                total_tokens=usage["total_tokens"],
                headwords=saved_hw,
                lexemes=len(records),
            )
            run_requests += 1
            run_examples += len(records)
            run_tokens += usage["total_tokens"]
            completed_batches += 1

            print(
                f"  -> saved {len(records)}/{n_senses} examples | "
                f"tok={usage['total_tokens']:,} (in={usage['prompt_tokens']:,}, out={usage['output_tokens']:,}) | "
                f"today={ledger.today_bucket()['requests']}/{args.max_rpd}",
                flush=True,
            )

    except QuotaExhaustedError as exc:
        print(f"\n[quota stop] {exc}")
        print("All completed batches are saved. Re-run the exact same command after quota resets to resume.")
    except TransientServiceError as exc:
        print(f"\n[service unavailable] {exc}")
        print("Model is experiencing high demand (HTTP 503). All completed batches are saved; retry later or switch model.")
    except KeyboardInterrupt:
        print("\n[interrupted] Stopped cleanly; all completed batches are saved.")

    if out_jsonl_path.exists():
        canonicalize_examples_jsonl(out_jsonl_path)

    print(
        f"\nRun summary: {run_requests} requests, {run_examples} examples, "
        f"{run_tokens:,} total tokens, {run_failures} dead-letter failures."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
