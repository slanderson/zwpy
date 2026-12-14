"""Automated quality gates & validator for curated_components.jsonl and curated_characters.jsonl.

Checks:
  1. Component catalog schema & enum integrity (non-empty keyword for non-bound_phonetic, valid kind/category)
  2. Referential integrity: 100% of `component_id`s in curated_characters.jsonl exist in curated_components.jsonl
  3. Structural hygiene: `layout == 'single'` -> empty components + CJK-free `shape_hook`; compound layouts have >= 1 component
  4. Honest phonetic_reliability: non-null iff role in ('phonetic', 'both')
  5. Deterministic `hint_recipe` check: non-empty & zero CJK characters leaked
  6. Formatting lint: sentence capitalization, no raw backticks around CJK, no robotic positional boilerplate
  7. Stroke coverage report: % of compound characters achieving full stroke mapping via `resolve_component_strokes`
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zwpy.config import get_etl_data_dir, get_raw_data_dir, get_ref_db_path
from zwpy.etl.agy_char_curation import load_jsonl_by_key
from zwpy.etl.char_anatomy import (
    VALID_ARCHETYPES,
    VALID_COMPONENT_CATEGORIES,
    VALID_COMPONENT_KINDS,
    VALID_LAYOUTS,
    VALID_PHONETIC_RELIABILITY,
    VALID_ROLES,
    build_hint_recipe,
    contains_cjk,
    resolve_component_strokes,
)
from zwpy.etl.char_curation_targets import (
    BENCHMARK_CHARS,
    load_makemeahanzi_index,
    load_target_characters,
)

_BOILERPLATE_RE = re.compile(
    r"^(Left|Right|Top|Bottom)\s+\*\*[^*]+\*\*\s+(gives|provides|signals)\s+the\s+.*meaning;\s*(left|right|top|bottom)",
    re.IGNORECASE,
)


@dataclass
class CharValidationReport:
    components_count: int = 0
    characters_count: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    flagged_chars: list[str] = field(default_factory=list)
    stroke_full_coverage: int = 0
    stroke_partial_coverage: int = 0
    stroke_compound_total: int = 0


def validate_curated_character_data(
    components_jsonl: Path,
    characters_jsonl: Path,
    *,
    raw_dir: Path | None = None,
    ref_db_path: Path | None = None,
    scope: str = "writing_hsk4",
) -> CharValidationReport:
    report = CharValidationReport()
    comps = load_jsonl_by_key(components_jsonl, "component_id")
    chars = load_jsonl_by_key(characters_jsonl, "char")
    report.components_count = len(comps)
    report.characters_count = len(chars)

    # 1. Validate components
    for cid, c in comps.items():
        if c.get("kind") not in VALID_COMPONENT_KINDS:
            report.errors.append(f"{cid}: invalid kind {c.get('kind')!r}")
        if c.get("category") not in VALID_COMPONENT_CATEGORIES:
            report.errors.append(f"{cid}: invalid category {c.get('category')!r}")
        if c.get("kind") != "bound_phonetic" and not c.get("keyword"):
            report.errors.append(f"{cid}: missing canonical keyword for kind={c.get('kind')}")
        if c.get("kind") == "bound_phonetic" and not (c.get("sound_hint") or c.get("keyword")):
            report.errors.append(f"{cid}: bound_phonetic missing both sound_hint and keyword")
        if not c.get("shape_hook"):
            report.errors.append(f"{cid}: missing shape_hook")
        if "`" in (c.get("shape_hook") or ""):
            report.warnings.append(f"{cid}: raw backtick in shape_hook")

    # Optional Make Me a Hanzi lookup for stroke coverage audit
    mmah_dict: dict[str, dict[str, Any]] = {}
    stroke_counts: dict[str, int] = {}
    if raw_dir and (raw_dir / "makemeahanzi" / "dictionary.txt").exists():
        mmah_dict, stroke_counts = load_makemeahanzi_index(raw_dir)

    flagged: set[str] = set()

    # 2. Validate characters
    for ch, rec in chars.items():
        if rec.get("archetype") not in VALID_ARCHETYPES:
            report.errors.append(f"{ch}: invalid archetype {rec.get('archetype')!r}")
        layout = rec.get("layout")
        if layout not in VALID_LAYOUTS:
            report.errors.append(f"{ch}: invalid layout {layout!r}")

        comp_refs = rec.get("components") or []
        if layout == "single" and comp_refs:
            report.errors.append(f"{ch}: layout='single' must have empty components")
        if layout not in ("single", "fused") and not comp_refs:
            report.errors.append(f"{ch}: compound layout={layout!r} has 0 components")

        for cref in comp_refs:
            cid = cref.get("component_id")
            if cid not in comps:
                report.errors.append(f"{ch}: unknown component_id {cid!r}")
            role = cref.get("role")
            if role not in VALID_ROLES:
                report.errors.append(f"{ch}: invalid role {role!r}")
            rel = cref.get("phonetic_reliability")
            if role in ("phonetic", "both"):
                if rel not in VALID_PHONETIC_RELIABILITY:
                    report.errors.append(f"{ch}: missing/invalid phonetic_reliability {rel!r} on {cid}")
            elif rel is not None:
                report.errors.append(f"{ch}: unexpected phonetic_reliability={rel!r} on non-phonetic {cid}")

        mnemonic = rec.get("mnemonic") or ""
        if not mnemonic:
            report.errors.append(f"{ch}: empty mnemonic")
        else:
            if "`" in mnemonic:
                report.warnings.append(f"{ch}: raw backtick in mnemonic")
                flagged.add(ch)
            if _BOILERPLATE_RE.search(mnemonic):
                report.warnings.append(f"{ch}: robotic positional boilerplate in mnemonic")
                flagged.add(ch)
            # Check keyword consistency (warning if canonical keyword not mentioned)
            mlow = mnemonic.lower()
            for cref in comp_refs:
                cmeta = comps.get(cref.get("component_id", ""))
                if not cmeta:
                    continue
                kw = (cmeta.get("keyword") or "").lower()
                if kw and "/" not in kw and kw not in mlow:
                    # Allow simple inflection (e.g. 'walk' -> 'walking', 'roof' -> 'roof')
                    stem = kw[:-1] if len(kw) > 4 and kw.endswith("e") else kw
                    if stem not in mlow:
                        report.warnings.append(f"{ch}: canonical keyword '{kw}' ({cref['component_id']}) not echoed in mnemonic")

        if layout in ("single", "fused"):
            sh = rec.get("shape_hook") or ""
            if not sh:
                report.errors.append(f"{ch}: layout={layout!r} missing shape_hook")
            elif contains_cjk(sh):
                report.errors.append(f"{ch}: shape_hook contains CJK: {sh!r}")

        recipe = build_hint_recipe(rec, comps)
        if not recipe or contains_cjk(recipe):
            report.errors.append(f"{ch}: invalid hint_recipe {recipe!r}")

        if comp_refs and ch in mmah_dict:
            report.stroke_compound_total += 1
            md = mmah_dict[ch]
            sc = stroke_counts.get(ch, 0)
            resolved = resolve_component_strokes(
                md.get("decomposition"),
                md.get("matches"),
                sc,
                comp_refs,
                layout=layout,
            )
            mapped_cnt = sum(len(r["strokes"]) for r in resolved)
            if sc > 0 and mapped_cnt == sc and all(r["strokes"] for r in resolved):
                report.stroke_full_coverage += 1
            elif mapped_cnt > 0:
                report.stroke_partial_coverage += 1

    # Check scope coverage if ref_db + raw_dir provided
    if ref_db_path and raw_dir and ref_db_path.exists():
        targets = load_target_characters(ref_db_path, raw_dir, scope=scope)
        missing_scope = [b.char for b in targets if b.char not in chars]
        if missing_scope:
            report.warnings.append(
                f"Scope '{scope}' missing {len(missing_scope)}/{len(targets)} chars: {''.join(missing_scope[:25])}"
            )

    report.flagged_chars = sorted(flagged)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate curated_components.jsonl and curated_characters.jsonl.")
    parser.add_argument("--scope", default="writing_hsk4")
    parser.add_argument("--show-benchmark", action="store_true")
    args = parser.parse_args(argv)

    etl_dir = get_etl_data_dir()
    comp_path = etl_dir / "curated_components.jsonl"
    char_path = etl_dir / "curated_characters.jsonl"
    raw_dir = get_raw_data_dir()
    ref_db = get_ref_db_path()

    rep = validate_curated_character_data(
        comp_path,
        char_path,
        raw_dir=raw_dir,
        ref_db_path=ref_db,
        scope=args.scope,
    )
    print(f"Components: {rep.components_count:,} | Characters: {rep.characters_count:,}")
    if rep.stroke_compound_total:
        full_pct = rep.stroke_full_coverage * 100.0 / rep.stroke_compound_total
        any_pct = (rep.stroke_full_coverage + rep.stroke_partial_coverage) * 100.0 / rep.stroke_compound_total
        print(
            f"Compound stroke mapping: full={rep.stroke_full_coverage}/{rep.stroke_compound_total} ({full_pct:.1f}%), "
            f"partial+full={rep.stroke_full_coverage + rep.stroke_partial_coverage} ({any_pct:.1f}%)"
        )
    print(f"Errors: {len(rep.errors)} | Warnings: {len(rep.warnings)}")
    for e in rep.errors[:30]:
        print(f"  [ERROR] {e}")
    for w in rep.warnings[:20]:
        print(f"  [WARN]  {w}")

    if args.show_benchmark:
        comps = load_jsonl_by_key(comp_path, "component_id")
        chars = load_jsonl_by_key(char_path, "char")
        print("\n=== Benchmark Characters ===")
        for ch in BENCHMARK_CHARS:
            rec = chars.get(ch)
            if not rec:
                print(f"  {ch}: [MISSING]")
                continue
            recipe = build_hint_recipe(rec, comps)
            c_str = " + ".join(
                f"{c['surface_glyph']}({c['component_id'].split(':',1)[1]}:{c['role']})"
                for c in rec.get("components") or []
            )
            print(f"  {ch} [{rec['archetype']}/{rec['layout']}] {c_str}")
            print(f"     Hint 1:   {recipe}")
            print(f"     Mnemonic: {rec['mnemonic']}")
            if rec.get("trad_note"):
                print(f"     Trad:     {rec['trad_note']}")
    return 1 if rep.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
