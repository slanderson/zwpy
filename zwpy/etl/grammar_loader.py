"""Loader and validator for committed curated Mandarin grammar catalog & lessons."""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from pypinyin import Style, pinyin as pypinyin_fn

from zwpy.canon import is_hanzi, make_grammar_key

GRAMMAR_DATA_DIR = Path(__file__).resolve().parent / "grammar_data"


def _strip_tone_marks(s: str) -> str:
    """Convert tone-marked pinyin to lowercase plain ASCII ('ü' -> 'v')."""
    out: list[str] = []
    for ch in s.lower():
        if ch in ("ü", "ǖ", "ǘ", "ǚ", "ǜ"):
            out.append("v")
            continue
        decomposed = unicodedata.normalize("NFD", ch)
        for c in decomposed:
            if not unicodedata.combining(c) and c.isalpha():
                out.append(c)
    return "".join(out)


def _validate_authored_pinyin(raw_text: str, pinyin_str: str, ctx: str) -> None:
    """Verify authored sentence pinyin aligns cleanly with the sentence's Hanzi."""
    hanzi = [ch for ch in raw_text if is_hanzi(ch)]
    if not hanzi:
        return
    # Flatten authored pinyin into letters only (handles both syllable-spaced and word-grouped pinyin)
    got_plain = _strip_tone_marks(pinyin_str)
    if not got_plain:
        raise ValueError(f"Empty authored pinyin for {ctx}")

    # Build valid plain-ASCII alternatives per Hanzi via character-level pypinyin heteronyms
    # (Calling pypinyin per-char avoids phrase-dict overrides like 心地 -> ['di'] only.)
    choices: list[set[str]] = []
    for idx, ch in enumerate(hanzi):
        opts = pypinyin_fn(ch, style=Style.NORMAL, heteronym=True)[0]
        cset = {_strip_tone_marks(o) for o in opts if o}
        if ch == "儿" and idx > 0:
            cset.update({"r", "er"})
        if ch == "嗯":
            cset.update({"ng", "n", "en"})
        choices.append(cset)

    # DP match: can got_plain be formed by concatenating one valid reading per Hanzi?
    reachable = {0}
    n = len(got_plain)
    for cset in choices:
        nxt: set[int] = set()
        for pos in reachable:
            for opt in cset:
                end = pos + len(opt)
                if end <= n and got_plain[pos:end] == opt:
                    nxt.add(end)
        if not nxt:
            raise ValueError(
                f"Authored pinyin {pinyin_str!r} does not align with Hanzi {raw_text!r} ({ctx})"
            )
        reachable = nxt
    if n not in reachable:
        raise ValueError(
            f"Authored pinyin {pinyin_str!r} has extra trailing letters for {raw_text!r} ({ctx})"
        )


def load_grammar_bundle(
    data_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load and validate catalog.json + all stage_*_lessons.json files.

    Returns (grammar_concepts, sentences):
      - grammar_concepts: list of normalized concept dicts ready for ref.db
      - sentences: list of normalized sentence dicts with primary & secondary concept keys
    """
    base = data_dir or GRAMMAR_DATA_DIR
    catalog_path = base / "catalog.json"
    if not catalog_path.exists():
        raise FileNotFoundError(f"Grammar catalog not found at {catalog_path}")

    raw_catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    raw_concepts: list[dict[str, Any]] = raw_catalog.get("concepts", [])

    # Load all lesson files (stage_1_lessons.json, stage_2_lessons.json, ...)
    lessons_by_slug: dict[str, dict[str, Any]] = {}
    for lesson_file in sorted(base.glob("stage_*_lessons.json")):
        payload = json.loads(lesson_file.read_text(encoding="utf-8"))
        for slug, lesson in payload.get("lessons", {}).items():
            if slug in lessons_by_slug:
                raise ValueError(f"Duplicate lesson entry for slug {slug!r} in {lesson_file.name}")
            lessons_by_slug[slug] = lesson

    slug_to_key: dict[str, str] = {}
    for c in raw_concepts:
        slug = c["slug"].strip()
        if slug in slug_to_key:
            raise ValueError(f"Duplicate grammar slug in catalog: {slug!r}")
        slug_to_key[slug] = make_grammar_key(slug)

    for slug in lessons_by_slug:
        if slug not in slug_to_key:
            raise ValueError(f"Lesson slug {slug!r} not found in catalog.json")

    concepts_out: list[dict[str, Any]] = []
    sentences_out: list[dict[str, Any]] = []
    seen_texts: set[str] = set()

    for idx, c in enumerate(raw_concepts, start=1):
        slug = c["slug"].strip()
        gkey = slug_to_key[slug]
        lesson = lessons_by_slug.get(slug)

        contrasts_keys: list[str] = []
        for other_slug in c.get("contrasts", []):
            if other_slug not in slug_to_key:
                raise ValueError(f"Unknown contrast slug {other_slug!r} in {slug!r}")
            contrasts_keys.append(slug_to_key[other_slug])

        explanation_md = (lesson.get("explanation_md", "") if lesson else "").strip()
        pitfalls = list(lesson.get("pitfalls", [])) if lesson else []
        raw_sents = list(lesson.get("sentences", [])) if lesson else []
        has_full = bool(explanation_md and raw_sents)

        concepts_out.append(
            {
                "concept_key": gkey,
                "slug": slug,
                "stage": int(c["stage"]),
                "order_in_catalog": idx,
                "category": c["category"].strip(),
                "title": c["title"].strip(),
                "pattern": c["pattern"].strip(),
                "summary": c.get("summary", "").strip(),
                "explanation_md": explanation_md,
                "pitfalls": pitfalls,
                "references": c.get("references", []),
                "key_lexemes": c.get("key_lexemes", []),
                "contrast_keys": contrasts_keys,
                "has_full_lesson": has_full,
            }
        )

        for s_idx, s in enumerate(raw_sents, start=1):
            raw_text = s["text"].strip()
            if not raw_text:
                raise ValueError(f"Empty sentence text in {slug} #{s_idx}")
            if raw_text in seen_texts:
                raise ValueError(f"Duplicate sentence text: {raw_text!r}")
            seen_texts.add(raw_text)

            highlight = s.get("highlight", "").strip()
            if highlight:
                cursor = 0
                for piece in (p.strip() for p in highlight.split("|") if p.strip()):
                    pos = raw_text.find(piece, cursor)
                    if pos < 0:
                        raise ValueError(
                            f"Highlight piece {piece!r} (from {highlight!r}) not found in order in sentence {raw_text!r} ({slug} #{s_idx})"
                        )
                    cursor = pos + len(piece)

            sec_keys: list[str] = []
            for sec_slug in s.get("secondary", []):
                if sec_slug not in slug_to_key:
                    raise ValueError(f"Unknown secondary grammar slug {sec_slug!r} in {slug} #{s_idx}")
                if sec_slug != slug:
                    sec_keys.append(slug_to_key[sec_slug])

            authored_pinyin = s.get("pinyin", "").strip()
            if authored_pinyin:
                _validate_authored_pinyin(raw_text, authored_pinyin, f"{slug} #{s_idx}")

            sentences_out.append(
                {
                    "text_id": f"ref:gram:{slug}:{s_idx:02d}",
                    "media_id": "ref:grammar_examples",
                    "seq_index": len(sentences_out) + 1,
                    "primary_concept_key": gkey,
                    "secondary_concept_keys": sec_keys,
                    "raw_text": raw_text,
                    "pinyin": authored_pinyin,
                    "en_translation": s["en"].strip(),
                    "highlight": highlight,
                    "note": s.get("note", "").strip(),
                }
            )

    return concepts_out, sentences_out
