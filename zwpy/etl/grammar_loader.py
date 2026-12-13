"""Loader and validator for committed curated Mandarin grammar catalog & lessons."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from zwpy.canon import make_grammar_key

GRAMMAR_DATA_DIR = Path(__file__).resolve().parent / "grammar_data"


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
            if highlight and highlight not in raw_text:
                raise ValueError(
                    f"Highlight {highlight!r} not found in sentence {raw_text!r} ({slug} #{s_idx})"
                )

            sec_keys: list[str] = []
            for sec_slug in s.get("secondary", []):
                if sec_slug not in slug_to_key:
                    raise ValueError(f"Unknown secondary grammar slug {sec_slug!r} in {slug} #{s_idx}")
                if sec_slug != slug:
                    sec_keys.append(slug_to_key[sec_slug])

            sentences_out.append(
                {
                    "text_id": f"ref:gram:{slug}:{s_idx:02d}",
                    "media_id": "ref:grammar_examples",
                    "seq_index": len(sentences_out) + 1,
                    "primary_concept_key": gkey,
                    "secondary_concept_keys": sec_keys,
                    "raw_text": raw_text,
                    "en_translation": s["en"].strip(),
                    "highlight": highlight,
                    "note": s.get("note", "").strip(),
                }
            )

    return concepts_out, sentences_out
