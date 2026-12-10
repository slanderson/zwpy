"""Automated quality validator & benchmark reviewer for Stage B / Stage C JSONL.

Checks `etl_data/curated_senses.jsonl` (and optional `etl_data/curated_examples.jsonl`)
against `data/ref.db`:
  - Schema & enum integrity (POS, tier, tags, sequential sense IDs)
  - Zero hallucinated/unknown concept_keys
  - Every non-rare reading has >= 1 `core` sense; no empty or duplicate glosses
  - HSK 3.0 Revised coverage breakdown by level
  - Stage C example validation (target word presence including separable verbs,
    plus pypinyin polyphone mismatch warnings)

Usage:
    uv run python -m zwpy.etl.validate_curated
    uv run python -m zwpy.etl.validate_curated --show-benchmark
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pypinyin import Style, pinyin as pypinyin_fn

from zwpy.canon import canon_pinyin
from zwpy.config import get_etl_data_dir, get_ref_db_path
from zwpy.etl.curate_senses import VALID_POS, VALID_TAGS, VALID_TIERS
from zwpy.etl.curation_targets import BENCHMARK_HEADWORDS

_GLOSS_STOPWORDS = frozenset(
    {
        "to",
        "a",
        "an",
        "the",
        "of",
        "in",
        "on",
        "for",
        "or",
        "and",
        "with",
        "be",
        "one",
        "sth",
        "sb",
        "someone",
        "something",
        "used",
        "by",
        "as",
        "at",
        "up",
        "out",
    }
)
_WORD_RE = re.compile(r"[a-z]{2,}")


def _gloss_tokens(gloss: str) -> set[str]:
    return {t for t in _WORD_RE.findall(gloss.lower()) if t not in _GLOSS_STOPWORDS}


@dataclass
class ValidationReport:
    total_records: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    flagged_headwords: list[str] = field(default_factory=list)
    hsk_coverage: dict[str, tuple[int, int]] = field(default_factory=dict)  # stage -> (curated, total)


def validate_curated_senses(
    jsonl_path: Path,
    ref_db_path: Path,
) -> ValidationReport:
    """Validate Stage B `curated_senses.jsonl` against `ref.db`."""
    report = ValidationReport()
    if not jsonl_path.exists():
        report.warnings.append(f"Curated senses file does not exist yet: {jsonl_path}")
        return report

    conn = sqlite3.connect(f"file:{ref_db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        valid_lexemes: dict[str, dict[str, Any]] = {
            r["concept_key"]: dict(r)
            for r in conn.execute(
                "SELECT concept_key, simplified, traditional, pinyin_num, pinyin_marked, is_chengyu FROM lexemes"
            )
        }
        hsk_by_stage: dict[str, set[str]] = defaultdict(set)
        hsk_stage_by_key: dict[str, int] = {}
        for r in conn.execute(
            "SELECT stage, concept_key FROM curriculum_items WHERE track_id = 'ref:hsk30_vocab_revised'"
        ):
            hsk_by_stage[r["stage"]].add(r["concept_key"])
            stg_num = int(r["stage"].split("-")[0])
            ck_h = r["concept_key"]
            if ck_h not in hsk_stage_by_key or stg_num < hsk_stage_by_key[ck_h]:
                hsk_stage_by_key[ck_h] = stg_num
    finally:
        conn.close()

    valid_pos_set = set(VALID_POS)
    valid_tier_set = set(VALID_TIERS)
    valid_tag_set = set(VALID_TAGS)

    seen_keys: set[str] = set()
    records_by_simp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    flagged_set: set[str] = set()

    def _flag(simp: str, msg: str) -> None:
        report.warnings.append(msg)
        flagged_set.add(simp)

    with open(jsonl_path, encoding="utf-8") as f:
        for line_no, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                report.errors.append(f"Line {line_no}: invalid JSON ({exc})")
                continue

            report.total_records += 1
            ck = obj.get("concept_key")
            if not ck or ck not in valid_lexemes:
                report.errors.append(f"Line {line_no}: unknown concept_key {ck!r}")
                continue
            if ck in seen_keys:
                report.warnings.append(f"Line {line_no}: duplicate concept_key {ck!r} (run --canonicalize-jsonl)")
            seen_keys.add(ck)

            lx = valid_lexemes[ck]
            if obj.get("simplified") and obj["simplified"] != lx["simplified"]:
                report.errors.append(
                    f"{ck}: simplified mismatch ({obj['simplified']!r} != {lx['simplified']!r})"
                )

            rtier = obj.get("reading_tier")
            if rtier not in valid_tier_set:
                report.errors.append(f"{ck}: invalid reading_tier {rtier!r}")

            rrank = obj.get("reading_rank")
            if not isinstance(rrank, int) or rrank < 1:
                report.errors.append(f"{ck}: invalid reading_rank {rrank!r}")
            else:
                records_by_simp[lx["simplified"]].append(obj)

            senses = obj.get("senses")
            if not isinstance(senses, list) or not senses:
                report.errors.append(f"{ck}: missing or empty senses list")
                continue

            seen_glosses: set[str] = set()
            has_core = False
            tier_order = {"core": 0, "secondary": 1, "rare": 2}
            max_tier_seen = -1
            for idx, s in enumerate(senses, start=1):
                if str(s.get("id")) != str(idx):
                    report.warnings.append(f"{ck}: sense #{idx} has non-sequential id {s.get('id')!r}")
                pos = s.get("pos")
                if pos not in valid_pos_set:
                    report.errors.append(f"{ck}: sense #{idx} invalid pos {pos!r}")
                tier = s.get("tier")
                if tier not in valid_tier_set:
                    report.errors.append(f"{ck}: sense #{idx} invalid tier {tier!r}")
                else:
                    t_ord = tier_order[tier]
                    if t_ord < max_tier_seen:
                        _flag(lx["simplified"], f"{ck}: out-of-order sense tiers (saw {tier} after lower tier)")
                    max_tier_seen = max(max_tier_seen, t_ord)
                if tier == "core":
                    has_core = True
                gloss = (s.get("gloss") or "").strip()
                if not gloss:
                    report.errors.append(f"{ck}: sense #{idx} empty gloss")
                elif len(gloss) > 100:
                    report.warnings.append(f"{ck}: sense #{idx} verbose gloss ({len(gloss)} chars): {gloss[:60]}...")
                if gloss.lower() in seen_glosses:
                    report.warnings.append(f"{ck}: duplicate gloss {gloss!r}")
                seen_glosses.add(gloss.lower())

                s_tags = s.get("tags") or []
                for t in s_tags:
                    if t not in valid_tag_set:
                        report.errors.append(f"{ck}: sense #{idx} invalid tag {t!r}")

                # Quality Gate: literary/archaic/obsolete/dated senses must be rare
                if tier in ("core", "secondary") and (
                    set(s_tags) & {"literary", "archaic", "obsolete", "dated"}
                ):
                    _flag(
                        lx["simplified"],
                        f"{ck}: sense #{idx} has rare tag {s_tags} but tier={tier!r}: {gloss}",
                    )
                if tier in ("core", "secondary") and any(
                    bad in gloss.lower() for bad in ("variant of ", "old variant ", "archaic variant ")
                ):
                    _flag(lx["simplified"], f"{ck}: sense #{idx} non-rare gloss looks like variant stub: {gloss}")

            if rtier != "rare" and not has_core:
                report.errors.append(f"{ck}: non-rare reading has no 'core' sense")

            # Quality Gate: classifiers only on readings with a noun/bound sense
            if obj.get("classifiers") and not any(
                s.get("tier") != "rare" and s.get("pos") in ("n", "propn", "bound") for s in senses
            ):
                _flag(
                    lx["simplified"],
                    f"{ck}: classifiers {obj['classifiers']} attached to reading with no noun sense",
                )

            # Quality Gate: chengyu should use pos='idiom'
            if lx.get("is_chengyu") and senses and senses[0].get("pos") != "idiom":
                _flag(
                    lx["simplified"],
                    f"{ck}: is_chengyu=1 but primary POS is {senses[0].get('pos')!r} (expected 'idiom')",
                )

            # Quality Gate: same-POS near-duplicate senses within the same reading
            for si in range(len(senses)):
                ti = _gloss_tokens(senses[si].get("gloss", ""))
                if len(ti) < 2:
                    continue
                for sj in range(si + 1, len(senses)):
                    if senses[si].get("pos") != senses[sj].get("pos"):
                        continue
                    tj = _gloss_tokens(senses[sj].get("gloss", ""))
                    if len(tj) < 2:
                        continue
                    union = ti | tj
                    inter = ti & tj
                    if union and len(inter) >= 2 and (len(inter) / len(union)) >= 0.70:
                        _flag(
                            lx["simplified"],
                            f"{ck}: near-duplicate same-POS ({senses[si].get('pos')}) senses "
                            f"{senses[si].get('gloss')!r} vs {senses[sj].get('gloss')!r}",
                        )
                        break

    # Headword-level Quality Gates (reading rank consistency, cross-reading bleed, HSK rank sanity)
    tier_order_hw = {"core": 0, "secondary": 1, "rare": 2}
    for simp, recs in records_by_simp.items():
        ranks = [r["reading_rank"] for r in recs]
        if len(ranks) != len(set(ranks)):
            _flag(simp, f"{simp}: duplicate reading_rank values {sorted(ranks)}")

        if len(recs) == 1 and recs[0].get("reading_tier") == "secondary":
            _flag(simp, f"{simp}: single-reading headword marked reading_tier='secondary' (expected 'core')")

        # Check HSK 1-3 reading ranked below a non-HSK reading & reading_rank/tier monotonicity
        if len(recs) > 1:
            ordered = sorted(recs, key=lambda r: r["reading_rank"])
            rt_ords = [tier_order_hw.get(r.get("reading_tier", "rare"), 2) for r in ordered]
            if rt_ords != sorted(rt_ords):
                summary = [(r["reading_rank"], r.get("reading_tier"), r["concept_key"].split("|")[-1]) for r in ordered]
                _flag(simp, f"{simp}: reading_rank/reading_tier inversion {summary}")
            top_ck = ordered[0]["concept_key"]
            top_hsk = hsk_stage_by_key.get(top_ck, 99)
            for later in ordered[1:]:
                later_ck = later["concept_key"]
                later_hsk = hsk_stage_by_key.get(later_ck, 99)
                if later_hsk <= 3 and top_hsk > 6:
                    _flag(
                        simp,
                        f"{simp}: HSK-L{later_hsk} reading {later_ck} ranked #{later['reading_rank']} "
                        f"below non-HSK/L7+ reading {top_ck}",
                    )

            # Cross-reading gloss bleed detector (flags high Jaccard overlap across different readings)
            for i in range(len(ordered)):
                for j in range(i + 1, len(ordered)):
                    r_a, r_b = ordered[i], ordered[j]
                    for sa in r_a.get("senses") or []:
                        ta = _gloss_tokens(sa.get("gloss", ""))
                        if len(ta) < 2:
                            continue
                        for sb in r_b.get("senses") or []:
                            tb = _gloss_tokens(sb.get("gloss", ""))
                            if len(tb) < 2:
                                continue
                            union = ta | tb
                            inter = ta & tb
                            if union and len(inter) >= 2 and (len(inter) / len(union)) >= 0.5:
                                _flag(
                                    simp,
                                    f"{simp}: possible polyphone bleed between {r_a['concept_key']} "
                                    f"({sa['gloss']!r}) and {r_b['concept_key']} ({sb['gloss']!r})",
                                )
                                break

    report.flagged_headwords = sorted(flagged_set)

    for stage in sorted(hsk_by_stage, key=lambda s: (int(s.split("-")[0]), s)):
        keys = hsk_by_stage[stage]
        curated_n = sum(1 for k in keys if k in seen_keys)
        report.hsk_coverage[stage] = (curated_n, len(keys))

    return report


def check_example_sentence(
    *,
    simplified: str,
    pinyin_num: str,
    sentence_zh: str,
    is_separable: bool = False,
    separable_split_idx: int | None = None,
) -> list[str]:
    """Validate a Stage C example sentence for target-word presence and polyphone reading.

    Returns a list of warning strings (empty list = clean).
    """
    issues: list[str] = []
    if not sentence_zh.strip():
        return ["empty sentence"]

    # Collect all occurrences of simplified in sentence_zh
    occurrences: list[int] = []
    start = 0
    while True:
        idx = sentence_zh.find(simplified, start)
        if idx < 0:
            break
        occurrences.append(idx)
        start = idx + 1

    if not occurrences:
        if is_separable and separable_split_idx and 0 < separable_split_idx < len(simplified):
            left = simplified[:separable_split_idx]
            right = simplified[separable_split_idx:]
            right_alts = [right]
            if right.endswith("儿") and len(right) > 1:
                right_alts.append(right[:-1])
            li = sentence_zh.find(left)
            matched_sep = li >= 0 and any(sentence_zh.find(ra, li + len(left)) >= 0 for ra in right_alts)
            if not matched_sep:
                issues.append(f"target separable word '{left}...{right}' not found in '{sentence_zh}'")
        else:
            issues.append(f"target word '{simplified}' not found in '{sentence_zh}'")
        return issues

    # Polyphone sanity check via pypinyin on the full sentence (per-char aligned)
    py_tokens = pypinyin_fn(
        sentence_zh,
        style=Style.TONE3,
        neutral_tone_with_five=True,
        errors=lambda s: list(s),
    )
    if len(py_tokens) == len(sentence_zh) and len(simplified) == 1:
        expected_py = canon_pinyin(pinyin_num)
        predicted = [canon_pinyin(py_tokens[i][0]) for i in occurrences]
        if expected_py not in predicted:
            issues.append(
                f"polyphone check: pypinyin predicted '{predicted[0]}' for '{simplified}' "
                f"(expected '{expected_py}') in '{sentence_zh}'"
            )

    if len(sentence_zh) > 35:
        issues.append(f"sentence quite long ({len(sentence_zh)} chars)")
    return issues


_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_TONE_NUM_RE = re.compile(r"\b[a-zA-Z]{1,6}[1-5]\b")


def _strip_pinyin_tones(text: str) -> str:
    norm = unicodedata.normalize("NFD", text.lower())
    no_marks = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    no_marks = no_marks.replace("ü", "v").replace("u:", "v")
    return re.sub(r"[^a-z]", "", no_marks)


def check_pinyin_alignment(sentence_zh: str, sentence_py: str) -> list[str]:
    """Detect dropped/extra syllables, tone-number leaks, or zh typos via pypinyin alignment."""
    issues: list[str] = []
    if _TONE_NUM_RE.search(sentence_py):
        issues.append(f"tone-number leak in pinyin: {sentence_py!r}")
    if re.search(r"[0-9A-Za-z]", sentence_zh):
        return issues
    zh_hanzi = "".join(_CJK_RE.findall(sentence_zh))
    if not zh_hanzi:
        return issues
    exp = "".join(x[0] for x in pypinyin_fn(zh_hanzi, style=Style.NORMAL))
    exp_u = _strip_pinyin_tones(exp).replace("er", "r").replace("v", "u")
    got_u = _strip_pinyin_tones(sentence_py).replace("er", "r").replace("v", "u")
    diff = abs(len(exp_u) - len(got_u))
    if diff >= 3:
        issues.append(
            f"pinyin/zh mismatch (len_diff={diff}): zh={sentence_zh!r} vs py={sentence_py!r}"
        )
    return issues


def validate_curated_examples(
    examples_jsonl_path: Path,
    senses_jsonl_path: Path,
    ref_db_path: Path,
) -> ValidationReport:
    """Validate Stage C `curated_examples.jsonl` against `curated_senses.jsonl` and `ref.db`."""
    report = ValidationReport()
    if not examples_jsonl_path.exists():
        report.warnings.append(f"Curated examples file does not exist yet: {examples_jsonl_path}")
        return report

    sense_index: dict[tuple[str, str], dict[str, Any]] = {}
    if senses_jsonl_path.exists():
        with open(senses_jsonl_path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                obj = json.loads(line)
                ck = obj.get("concept_key")
                for s in obj.get("senses") or []:
                    sid = str(s.get("id", ""))
                    if ck and sid:
                        sense_index[(ck, sid)] = {
                            "simplified": obj.get("simplified", ""),
                            "reading_tier": obj.get("reading_tier", "core"),
                            "sense_tier": s.get("tier", "core"),
                            "gloss": (s.get("gloss") or "").strip(),
                            "tags": list(s.get("tags") or []),
                        }

    conn = sqlite3.connect(f"file:{ref_db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        lex_meta: dict[str, dict[str, Any]] = {
            r["concept_key"]: dict(r)
            for r in conn.execute(
                "SELECT concept_key, simplified, pinyin_num, is_separable, separable_split_idx FROM lexemes"
            )
        }
        hsk_by_stage: dict[str, set[tuple[str, str]]] = defaultdict(set)
        hsk_stage_by_key: dict[str, str] = {}
        for r in conn.execute(
            "SELECT stage, concept_key FROM curriculum_items WHERE track_id = 'ref:hsk30_vocab_revised'"
        ):
            ck = r["concept_key"]
            stg = str(r["stage"])
            if ck not in hsk_stage_by_key or int(stg.split("-")[0]) < int(hsk_stage_by_key[ck].split("-")[0]):
                hsk_stage_by_key[ck] = stg
        for (ck, sid), sinfo in sense_index.items():
            if sinfo["reading_tier"] != "rare" and sinfo["sense_tier"] in ("core", "secondary"):
                stg = hsk_stage_by_key.get(ck)
                if stg:
                    hsk_by_stage[stg].add((ck, sid))
    finally:
        conn.close()

    seen_pairs: set[tuple[str, str]] = set()
    zh_by_lex: dict[str, set[str]] = defaultdict(set)
    flagged_set: set[str] = set()

    with open(examples_jsonl_path, encoding="utf-8") as f:
        for line_no, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                report.errors.append(f"Line {line_no}: invalid JSON ({exc})")
                continue

            report.total_records += 1
            ck = obj.get("concept_key")
            sid = str(obj.get("sense_id", ""))
            pair = (ck, sid)
            if not ck or ck not in lex_meta:
                report.errors.append(f"Line {line_no}: unknown concept_key {ck!r}")
                continue
            if pair in seen_pairs:
                report.warnings.append(f"Line {line_no}: duplicate example for {ck}#{sid} (run --canonicalize-jsonl)")
            seen_pairs.add(pair)

            meta = lex_meta[ck]
            simp = meta["simplified"]
            ex = obj.get("example")
            if not isinstance(ex, dict):
                report.errors.append(f"{ck}#{sid}: missing example dict")
                continue
            zh = (ex.get("zh") or "").strip()
            py = (ex.get("pinyin") or "").strip()
            en = (ex.get("en") or "").strip()
            if not zh:
                report.errors.append(f"{ck}#{sid}: empty zh")
                continue
            if not py or _CJK_RE.search(py):
                report.errors.append(f"{ck}#{sid}: invalid pinyin {py!r}")
            if not en or _CJK_RE.search(en):
                report.errors.append(f"{ck}#{sid}: invalid English {en!r}")

            sinfo = sense_index.get(pair)
            if sense_index and sinfo is None:
                report.warnings.append(f"{ck}#{sid}: orphaned example (sense no longer in curated_senses.jsonl)")
                flagged_set.add(simp)
            elif sinfo is not None:
                prev_gloss = obj.get("sense_gloss")
                if prev_gloss is not None and prev_gloss != sinfo["gloss"]:
                    report.warnings.append(
                        f"{ck}#{sid}: stale example (gloss changed from {prev_gloss!r} to {sinfo['gloss']!r})"
                    )
                    flagged_set.add(simp)

            is_sep = bool(meta.get("is_separable")) or bool(sinfo and "separable" in sinfo.get("tags", []))
            split_idx = meta.get("separable_split_idx") or (1 if is_sep and len(simp) in (2, 3) else None)
            for issue in check_example_sentence(
                simplified=simp,
                pinyin_num=meta["pinyin_num"],
                sentence_zh=zh,
                is_separable=is_sep,
                separable_split_idx=split_idx,
            ):
                if "not found" in issue or "empty" in issue:
                    report.errors.append(f"{ck}#{sid}: {issue}")
                else:
                    report.warnings.append(f"{ck}#{sid}: {issue}")
                flagged_set.add(simp)

            for py_issue in check_pinyin_alignment(zh, py):
                report.warnings.append(f"{ck}#{sid}: {py_issue}")
                flagged_set.add(simp)

            if zh in zh_by_lex[ck]:
                report.warnings.append(f"{ck}#{sid}: duplicate zh {zh!r} across sibling senses")
                flagged_set.add(simp)
            zh_by_lex[ck].add(zh)

    report.flagged_headwords = sorted(flagged_set)
    for stage in sorted(hsk_by_stage, key=lambda s: (int(s.split("-")[0]), s)):
        pairs = hsk_by_stage[stage]
        done_n = sum(1 for p in pairs if p in seen_pairs)
        report.hsk_coverage[stage] = (done_n, len(pairs))
    return report


def print_benchmark_review(jsonl_path: Path, ref_db_path: Path) -> None:
    if not jsonl_path.exists():
        print(f"No curated JSONL yet at {jsonl_path}")
        return
    by_simp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                obj = json.loads(line)
                by_simp[obj.get("simplified", "")].append(obj)

    conn = sqlite3.connect(f"file:{ref_db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        py_map = {
            r["concept_key"]: (r["pinyin_marked"], r["traditional"])
            for r in conn.execute("SELECT concept_key, pinyin_marked, traditional FROM lexemes")
        }
    finally:
        conn.close()

    print("=== Stage B Benchmark Review ===")
    shown = 0
    for w in BENCHMARK_HEADWORDS:
        recs = sorted(by_simp.get(w, []), key=lambda r: r.get("reading_rank", 99))
        if not recs:
            continue
        shown += 1
        print(f"\n[{w}]")
        for r in recs:
            py, trad = py_map.get(r["concept_key"], ("?", "?"))
            trad_s = f" ({trad})" if trad != w else ""
            cl_s = f" cl={r['classifiers']}" if r.get("classifiers") else ""
            print(f"  #{r['reading_rank']} [{r['reading_tier']}] {py}{trad_s}{cl_s}")
            for s in r["senses"]:
                tags_s = f" {s['tags']}" if s.get("tags") else ""
                note_s = f"  // {s['usage_note']}" if s.get("usage_note") else ""
                print(f"    {s['id']}. [{s['tier']}] ({s['pos']}) {s['gloss']}{tags_s}{note_s}")
    if shown == 0:
        print("  (No benchmark headwords curated yet.)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Stage B curated_senses.jsonl or Stage C curated_examples.jsonl.")
    parser.add_argument("--jsonl", type=Path, default=None)
    parser.add_argument("--examples", action="store_true", help="Validate Stage C curated_examples.jsonl instead of Stage B senses")
    parser.add_argument("--senses-jsonl", type=Path, default=None)
    parser.add_argument("--ref-db", type=Path, default=None)
    parser.add_argument("--show-benchmark", action="store_true")
    args = parser.parse_args()

    ref_db_path = args.ref_db or get_ref_db_path()
    etl_dir = get_etl_data_dir()

    if args.examples:
        examples_path = args.jsonl or (etl_dir / "curated_examples.jsonl")
        senses_path = args.senses_jsonl or (etl_dir / "curated_senses.jsonl")
        report = validate_curated_examples(examples_path, senses_path, ref_db_path)
        print(f"Validated {report.total_records:,} curated examples from {examples_path}")
        print(f"  Errors:            {len(report.errors)}")
        print(f"  Warnings:          {len(report.warnings)}")
        print(f"  Flagged headwords: {len(report.flagged_headwords)}")
        if report.hsk_coverage:
            print("\nHSK 3.0 Revised example coverage (eligible core/secondary senses):")
            for stg, (done, total) in report.hsk_coverage.items():
                pct = done * 100.0 / max(1, total)
                print(f"  L{stg:4}: {done:5,} / {total:5,} ({pct:5.1f}%)")
        for e in report.errors[:25]:
            print(f"  [ERROR] {e}")
        for w in report.warnings[:25]:
            print(f"  [WARN]  {w}")
        if report.flagged_headwords:
            print(f"\n  Flagged for review ({len(report.flagged_headwords)}): {' '.join(report.flagged_headwords[:40])}")
        return 1 if report.errors else 0

    jsonl_path = args.jsonl or (etl_dir / "curated_senses.jsonl")
    report = validate_curated_senses(jsonl_path, ref_db_path)
    print(f"Validated {report.total_records:,} curated records from {jsonl_path}")
    print(f"  Errors:            {len(report.errors)}")
    print(f"  Warnings:          {len(report.warnings)}")
    print(f"  Flagged headwords: {len(report.flagged_headwords)}")

    if report.hsk_coverage:
        print("\nHSK 3.0 Revised coverage:")
        for stg, (done, total) in report.hsk_coverage.items():
            pct = done * 100.0 / max(1, total)
            print(f"  L{stg:4}: {done:5,} / {total:5,} ({pct:5.1f}%)")

    for e in report.errors[:25]:
        print(f"  [ERROR] {e}")
    for w in report.warnings[:25]:
        print(f"  [WARN]  {w}")
    if report.flagged_headwords:
        print(f"\n  Flagged for flagship review ({len(report.flagged_headwords)}): {' '.join(report.flagged_headwords[:40])}")

    if args.show_benchmark:
        print()
        print_benchmark_review(jsonl_path, ref_db_path)

    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
