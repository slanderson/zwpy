"""AGY-orchestrated prepare / ingest / finalize / status helper for character anatomy curation.

Supports two sequential stages orchestrated via `scripts/agy_curate_characters_workflow.py`:
  1. `components` -> `etl_data/curated_components.jsonl`
     Curates the frozen Canonical Component Catalog (~250-500 recurring components, including
     standalone blocks, compressed variants, bound semantic radicals, bound phonetic blocks,
     and explicitly disambiguated double-duty shapes like 月#moon/月#flesh and 阝#left/阝#right).
  2. `characters` -> `etl_data/curated_characters.jsonl`
     Curates grounded character anatomy & structured mnemonics strictly referencing ONLY
     frozen `component_id`s from `curated_components.jsonl`.

Run artifacts are written under git-ignored `raw_data/agy_char_curation_runs/<run_id>/`.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from zwpy.config import get_etl_data_dir, get_raw_data_dir, get_ref_db_path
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
    CharacterBundle,
    ComponentCandidate,
    SURFACE_TO_CANONICAL_ID,
    discover_candidate_components,
    load_target_characters,
)
from zwpy.etl.curate_senses import build_dereferenced_json_schema

COMPONENT_PROMPT_VERSION = "char_comp_v1"
CHARACTER_PROMPT_VERSION = "char_anat_v1"
DEFAULT_MODEL_TAG = "gemini-4-hydrogen-agy"

ComponentKindLiteral = Literal[
    "standalone",
    "variant",
    "bound_semantic",
    "bound_phonetic",
    "simplified_mark",
]
ComponentCategoryLiteral = Literal[
    "people_body",
    "nature",
    "home_objects",
    "actions_tools",
    "animals",
    "abstract_numbers",
    "phonetic_block",
    "simplified_shorthand",
]
ArchetypeLiteral = Literal[
    "pictograph",
    "ideograph",
    "meaning_combo",
    "sound_meaning",
    "simplified",
]
LayoutLiteral = Literal[
    "single",
    "left_right",
    "top_bottom",
    "left_mid_right",
    "top_mid_bottom",
    "surround",
    "fused",
]
RoleLiteral = Literal[
    "semantic",
    "phonetic",
    "both",
    "structural",
    "shorthand",
]
PhoneticReliabilityLiteral = Literal[
    "exact",
    "tone_shift",
    "near",
    "drifted",
]


# ---------------------------------------------------------------------------
# Strict Pydantic v2 Schemas (dereferenced for AGY `finish` tool schema)
# ---------------------------------------------------------------------------


class CuratedComponent(BaseModel):
    component_id: str = Field(description="Exact component_id copied verbatim from input (e.g. 'comp:水', 'comp:月#flesh').")
    canonical_glyph: str = Field(min_length=1, max_length=2, description="Primary single glyph copied verbatim from input.")
    variants: list[str] = Field(min_length=1, max_length=6, description="Surface variant forms of this component (e.g. ['水', '氵', '氺']).")
    kind: ComponentKindLiteral = Field(description="Component type.")
    keyword: str = Field(
        default="",
        max_length=32,
        description=(
            "Canonical 1-2 word concrete English meaning anchor used across ALL character mnemonics "
            "(e.g. 'water', 'roof', 'body', 'wall/hill'). Leave empty '' ONLY for pure bound_phonetic blocks "
            "whose modern meaning is obscure (like 艮, 夬, 戋)."
        ),
    )
    sound_hint: str = Field(
        default="",
        max_length=24,
        description="Tone-marked pinyin sound anchor when this component commonly acts as a phonetic (e.g. 'qīng', 'gèn', 'bāo'); otherwise ''.",
    )
    category: ComponentCategoryLiteral = Field(description="Atlas browsing category.")
    shape_hook: str = Field(
        min_length=8,
        max_length=160,
        description="1 crisp, concrete visual sentence explaining what this shape looks like or how to recognize it.",
    )
    note: str = Field(
        default="",
        max_length=150,
        description="Optional disambiguation or positional tip (e.g. 'Left 阝 = wall/hill; right 阝 = city', or '1 dot 礻 vs 2 dots 衤'). Empty '' if unnecessary.",
    )


class BatchComponentResponse(BaseModel):
    components: list[CuratedComponent]


class CharacterComponentRef(BaseModel):
    component_id: str = Field(description="EXACT component_id from the provided FROZEN COMPONENT CATALOG.")
    surface_glyph: str = Field(min_length=1, max_length=2, description="Surface glyph as written inside this character (e.g. '氵', '讠', '月', '青').")
    role: RoleLiteral = Field(description="Functional role inside this character.")
    phonetic_reliability: PhoneticReliabilityLiteral | Literal[""] = Field(
        default="",
        description="Required when role is 'phonetic' or 'both' ('exact'|'tone_shift'|'near'|'drifted'); MUST be '' otherwise.",
    )
    ids_path: list[int] = Field(
        default_factory=list,
        description="Exact integer path from input ids_summary (e.g. [0], [1], [1, 0]) for stroke highlighting; [] if fused or unavailable.",
    )


class ConfusableItem(BaseModel):
    char: str = Field(min_length=1, max_length=1, description="A visually similar single Simplified character learners commonly confuse with this one.")
    tip: str = Field(min_length=6, max_length=110, description="Crisp 1-line contrast tip explaining how to tell them apart.")


class CuratedCharacter(BaseModel):
    char: str = Field(min_length=1, max_length=1, description="Exact Simplified character copied verbatim from input.")
    archetype: ArchetypeLiteral = Field(description="Primary construction archetype.")
    layout: LayoutLiteral = Field(description="Visual spatial layout.")
    components: list[CharacterComponentRef] = Field(
        default_factory=list,
        max_length=4,
        description="Top-level functional components in visual order. MUST be [] when layout is 'single'; 2-3 items for compounds.",
    )
    mnemonic: str = Field(
        min_length=12,
        max_length=190,
        description=(
            "1-2 vivid, natural sentences composing the canonical component keywords (bolded as **keyword**) "
            "and sound cue. Avoid robotic 'Left X gives meaning; right Y gives sound' boilerplate."
        ),
    )
    shape_hook: str = Field(
        default="",
        max_length=110,
        description=(
            "REQUIRED (no Chinese characters!) when layout is 'single' or 'fused': a concise 4-12 word visual cue "
            "for Level-1 hints (e.g. 'Tree trunk with branches above and roots below'). Leave '' for standard compounds."
        ),
    )
    trad_note: str = Field(
        default="",
        max_length=125,
        description=(
            "Optional 1-line Traditional bridge ONLY when Traditional genuinely clarifies a simplified change "
            "(e.g. 'Simplified from 愛, which held a heart (心) in the center.'). Leave '' otherwise."
        ),
    )
    confusables: list[ConfusableItem] = Field(
        default_factory=list,
        max_length=2,
        description="0-2 genuine lookalike traps (e.g. 未 vs 末, 己 vs 已, 请 vs 清/情). Leave [] if none is notable.",
    )


class BatchCharacterResponse(BaseModel):
    characters: list[CuratedCharacter]


# ---------------------------------------------------------------------------
# System Instructions (Refined from Empirical Stress Test)
# ---------------------------------------------------------------------------

COMPONENT_SYSTEM_INSTRUCTION = """You are designing the **Frozen Canonical Component Catalog** for a learner-first Simplified Chinese character learning app (`zwpy`).

Every recurring component you curate here becomes a permanent, shared anchor reused across 1,300+ character mnemonics. Clarity, concreteness, and consistency matter far more than academic pedantry.

Rules:
1. Copy every `component_id` and `canonical_glyph` VERBATIM from the input list. Return EVERY candidate in the batch.
2. **Canonical `keyword`** (1-2 short, vivid lowercase words, e.g. `"water"`, `"roof"`, `"speech"`, `"wall/hill"`, `"body"`, `"hand"`):
   - Pick ONE concrete, memorable visual keyword that works cleanly across all sample characters shown.
   - For **`bound_phonetic`** components whose classical meaning is obscure or useless to a modern learner (like `艮`, `夬`, `戋`, `肖`, `喿`, `昔`, `曼`), leave `keyword` as `""` and populate `sound_hint` (e.g. `"gèn"`, `"guài"`, `"jiān"`) + set `category: "phonetic_block"`! Learners should remember them by their sound family + visual shape, NOT a forced archaic gloss like "stubborn".
   - For **standalone characters that are also common phonetics** (like `青`, `包`, `巴`, `马`, `可`, `方`, `元`, `合`, `占`, `半`, `完`), provide BOTH a crisp `keyword` (e.g. `"blue-green"`, `"wrap"`, `"cling"`, `"horse"`, `"can"`) AND `sound_hint` (`"qīng"`, `"bāo"`, `"bā"`, `"mǎ"`, `"kě"`).
   - For `comp:又#shorthand`, set `kind: "simplified_mark"`, `keyword: "shorthand"`, `category: "simplified_shorthand"`.
3. **`kind`** enum: `standalone` (everyday/HSK writing character), `variant` (compressed form of a standalone char like `月#flesh` ← `肉`, `王#jade` ← `玉`), `bound_semantic` (real radical with no standalone everyday word like `宀`, `辶`, `艹`, `彳`, `阝#left`, `阝#right`, `疒`, `攵`, `囗`, `隹`, `纟`, `犭`), `bound_phonetic` (non-everyday sound block like `艮`, `夬`, `戋`), `simplified_mark` (`又#shorthand`).
4. **`shape_hook`**: 1 crisp, concrete sentence describing the visual shape or memory hook (starts with a capital letter, no markdown backticks).
5. **`note`**: Optional 1-line disambiguation tip for lookalikes or positional rules (e.g. `月#flesh` vs `月#moon`, `阝#left` vs `阝#right`, `礻` 1 dot vs `衤` 2 dots, `冫` 2 drops ice vs `氵` 3 drops water). Leave `""` when straightforward."""


CHARACTER_SYSTEM_INSTRUCTION = """You are curating **Structured Character Anatomy & Mnemonics** for `zwpy`, a learner-first Simplified Chinese app.

Our goal is to help learners *see the hidden visual and phonetic structure* of Chinese characters so they stick effortlessly — combining real Chinese sound+meaning logic with memorable, consistent visual mnemonics.

Strict Rules:
1. **Return EVERY character in the batch**, copying `char` verbatim.
2. **FROZEN COMPONENT CATALOG ONLY:** Every `component_id` in `components` MUST appear verbatim in the `allowed_components` list provided in this prompt. NEVER invent a new `component_id`!
   - Double-duty disambiguations: use `comp:月#flesh` for body/meat words (`胖`, `脸`, `脚`, `肚`, `脑`, `服`) and `comp:月#moon` for moon/time words (`明`, `期`, `朝`, `望`); use `comp:阝#left` on the left (`院`, `阳`, `队`) and `comp:阝#right` on the right (`都`, `那`, `邮`, `部`); use `comp:王#jade` on the left jade radical (`玩`, `现`, `球`, `理`) and `comp:王` for king; use `comp:又#shorthand` when Simplified replaced a complex Traditional piece with `又` (`汉`, `难`, `欢`, `观`, `戏`, `树`, `对`, `权`, `仅`).
3. **Bind to `ids_path` for stroke highlighting:** Look at each character's `ids_summary.top_nodes` (and `sub_nodes`) and set each component's `ids_path` (e.g. `[0]`, `[1]`, `[1, 0]`) to the matching node path so the app highlights its exact strokes!
   - If a character is a simple single pictograph/ideograph (`木`, `日`, `山`, `水`, `心`, `手`, `女`, `一`, `人`, `口`, `大`, `小`, `中`, `上`, `下`), use `layout: "single"`, `components: []`, and a vivid CJK-free `shape_hook`.
   - If strokes are genuinely fused/interlocked (`我`, `年`, `事`, `东`, `重`, `里`, `果`, `为`, `求`, `电`), you may use `layout: "fused"` with `components` (or `[]`) AND MUST supply a crisp CJK-free `shape_hook`.
   - If a compound has a `？` placeholder in `ids_summary` (like `有 = ⿸？月`, `友 = ⿸？又`, `后 = ⿸？口`, `经 = ⿰纟⿱？工`), still bind the known side to its exact `ids_path` (`[1]` for `月`, `[0]` for `纟`), and set `ids_path: []` on the remaining piece (our ETL automatically recovers its remaining strokes by complement!).
4. **Honest `role` & `phonetic_reliability`:**
   - `role`: `"semantic"` (meaning), `"phonetic"` (sound), `"both"` (meaning + sound, e.g. `相` in `想`), `"structural"` (visual piece), `"shorthand"` (simplified stand-in like `又#shorthand` in `汉` or `斤` in `听`).
   - `phonetic_reliability`: REQUIRED (`"exact"`, `"tone_shift"`, `"near"`, `"drifted"`) ONLY when `role` is `"phonetic"` or `"both"`; MUST be `""` otherwise! Be honest about sound drift (e.g. `也 yě` -> `他 tā` / `地 dì` is `"drifted"`; `青 qīng` -> `请 qǐng` is `"tone_shift"`; `半 bàn` -> `胖 pàng` is `"near"`).
5. **Punchy, Natural Structured `mnemonic` (1-2 sentences, max 190 chars):**
   - **Reuse each component's EXACT canonical `keyword`** (bolded as `**keyword**`) — or its `sound_hint` (e.g. `gèn`) when the component is a `bound_phonetic` with no keyword.
   - **NO robotic positional boilerplate!** The UI chips already show Left/Right and Meaning/Sound — DO NOT write `"Left **water** gives the meaning; right **blue-green** cues the sound."` Instead write crisp, memorable, natural bridges:
     - Good (`sound_meaning`): `"Crystal-clear **water** — sounds exactly like **blue-green** (qīng)."`
     - Good (`sound_meaning`): `"Polite **speech** ('please; invite') — sounds like **blue-green** (qīng -> qǐng)."`
     - Good (`both`): `"To **examine** (xiāng -> xiǎng) someone or an idea in your **heart** — to think, miss, or want."`
     - Good (`meaning_combo`): `"A **pig** kept under a **roof** meant a settled farming home."`
     - Good (`bound_phonetic`): `"Taking a **step** forward — paired with the gèn sound block (shifted to hěn, as in 跟/根/银)."`
     - Good (`opaque`): `"Originally 'bright target' (**white** + **ladle**, sound drifted from sháo to de) — now the everyday possessive particle."`
   - Capitalize the first word of the sentence cleanly (e.g. `"**Small** specks of **earth**..."`, NOT `"**small** specks..."`).
   - Do NOT use raw markdown backticks around Chinese glyphs (write `氵`, not `` `氵` ``).
6. **`trad_note`:** Leave `""` for most characters! Include a 1-line note ONLY when Traditional genuinely clarifies a simplified change (e.g. `听`, `爱`, `汉`, `观`, `让`, `电`, `厂`, `广`, `头`, `买`, `卖`, `开`, `关`, `书`, `长`, `东`, `车`, `马`, `门`, `飞`, `风`, `习`, `乡`, `发`, `面`, `干`).
7. **`confusables`:** Include 0-2 genuine lookalike traps learners actually confuse (e.g. `未/末`, `土/士`, `己/已`, `日/目`, `请/清/情`, `找/我`, `买/卖`, `午/牛`, `天/夫`). Keep each tip sharp and concrete. Leave `[]` if none is notable."""


# ---------------------------------------------------------------------------
# JSONL Helpers (flock-safe, canonicalized, resumable)
# ---------------------------------------------------------------------------


def _lock_path(jsonl_path: Path) -> Path:
    return jsonl_path.with_suffix(jsonl_path.suffix + ".lock")


def load_jsonl_by_key(jsonl_path: Path, key_field: str) -> dict[str, dict[str, Any]]:
    if not jsonl_path.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            k = obj.get(key_field)
            if k:
                out[k] = obj
    return out


def append_jsonl_records(jsonl_path: Path, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with open(_lock_path(jsonl_path), "w", encoding="utf-8") as lockf:
        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX)
        try:
            with open(jsonl_path, "a", encoding="utf-8") as f:
                for rec in records:
                    f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        finally:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)


def canonicalize_jsonl_by_key(jsonl_path: Path, key_field: str) -> int:
    """Deduplicate (last-write-wins) and deterministically sort a JSONL file."""
    if not jsonl_path.exists():
        return 0
    with open(_lock_path(jsonl_path), "w", encoding="utf-8") as lockf:
        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX)
        try:
            by_key = load_jsonl_by_key(jsonl_path, key_field)
            ordered = [by_key[k] for k in sorted(by_key.keys())]
            tmp = jsonl_path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                for rec in ordered:
                    f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            tmp.replace(jsonl_path)
            return len(ordered)
        finally:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Post-Processing & Validation per Batch
# ---------------------------------------------------------------------------

_BACKTICK_CJK_RE = re.compile(r"`([^`]{1,4})`")


def clean_prose(text: str) -> str:
    """Normalize punctuation, remove raw backticks around glyphs, capitalize sentence start."""
    s = (text or "").strip()
    if not s:
        return ""
    s = _BACKTICK_CJK_RE.sub(r"\1", s)
    s = re.sub(r"\s{2,}", " ", s)
    # Capitalize first alphabetic letter even if preceded by '**'
    m = re.match(r"^(\*\*)([a-z])", s)
    if m:
        s = m.group(1) + m.group(2).upper() + s[m.end() :]
    elif s and s[0].islower():
        s = s[0].upper() + s[1:]
    return s


def validate_component_batch(
    expected_candidates: list[ComponentCandidate],
    parsed: BatchComponentResponse,
    *,
    model: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    expected_by_id = {c.component_id: c for c in expected_candidates}
    records: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen: set[str] = set()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for item in parsed.components:
        cid = item.component_id.strip()
        if cid not in expected_by_id:
            warnings.append(f"Unknown component_id ignored: {cid}")
            continue
        if cid in seen:
            continue
        seen.add(cid)
        cand = expected_by_id[cid]

        kw = item.keyword.strip().lower()
        sound = item.sound_hint.strip()
        kind = item.kind
        if kind != "bound_phonetic" and not kw:
            warnings.append(f"{cid}: missing keyword for kind={kind}")
            continue
        if kind == "bound_phonetic" and not sound and not kw:
            warnings.append(f"{cid}: bound_phonetic missing both sound_hint and keyword")
            continue

        variants = []
        for v in item.variants:
            v = v.strip()
            if v and v not in variants:
                variants.append(v)
        if cand.canonical_glyph not in variants:
            variants.insert(0, cand.canonical_glyph)

        records.append(
            {
                "component_id": cid,
                "canonical_glyph": cand.canonical_glyph,
                "variants": variants,
                "kind": kind,
                "keyword": kw or None,
                "sound_hint": sound or None,
                "category": item.category,
                "shape_hook": clean_prose(item.shape_hook),
                "note": clean_prose(item.note) or None,
                "model": model,
                "prompt_version": COMPONENT_PROMPT_VERSION,
                "curated_at": now_iso,
            }
        )

    return records, warnings


def validate_character_batch(
    expected_bundles: list[CharacterBundle],
    parsed: BatchCharacterResponse,
    components_by_id: dict[str, dict[str, Any]],
    *,
    model: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    expected_by_char = {b.char: b for b in expected_bundles}
    records: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen: set[str] = set()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Build quick glyph -> component_id fallback for unambiguous surface variants
    glyph_to_id: dict[str, str] = {}
    for cid, cmeta in components_by_id.items():
        if "#" not in cid:
            glyph_to_id[cmeta["canonical_glyph"]] = cid
            for v in cmeta.get("variants") or []:
                if v not in ("月", "阝", "王", "又"):
                    glyph_to_id.setdefault(v, cid)

    for item in parsed.characters:
        ch = item.char.strip()
        if ch not in expected_by_char:
            warnings.append(f"Unknown char ignored: {ch}")
            continue
        if ch in seen:
            continue
        seen.add(ch)
        bundle = expected_by_char[ch]

        layout = item.layout
        comps_out: list[dict[str, Any]] = []
        bad_comp = False

        if layout != "single":
            for c in item.components:
                cid = c.component_id.strip()
                if cid not in components_by_id:
                    # Attempt safe canonical alias normalization if unambiguously mapped
                    alt = SURFACE_TO_CANONICAL_ID.get(c.surface_glyph) or glyph_to_id.get(c.surface_glyph)
                    if alt and alt in components_by_id:
                        warnings.append(f"{ch}: normalized unknown component_id {cid} -> {alt}")
                        cid = alt
                    else:
                        warnings.append(f"{ch}: rejected unknown component_id {cid} (glyph={c.surface_glyph})")
                        bad_comp = True
                        break

                role = c.role
                rel = (c.phonetic_reliability or "").strip() or None
                if role in ("phonetic", "both") and rel is None:
                    rel = "near"
                    warnings.append(f"{ch}: defaulted missing phonetic_reliability on {cid} to 'near'")
                elif role not in ("phonetic", "both"):
                    rel = None

                comps_out.append(
                    {
                        "component_id": cid,
                        "surface_glyph": c.surface_glyph.strip(),
                        "role": role,
                        "phonetic_reliability": rel,
                        "ids_path": [int(x) for x in c.ids_path if isinstance(x, int)],
                    }
                )
        if bad_comp:
            continue

        if layout == "single" and item.components:
            comps_out = []
        if layout not in ("single", "fused") and not comps_out:
            warnings.append(f"{ch}: compound layout={layout} had 0 components; skipped for retry")
            continue

        shape_hook = clean_prose(item.shape_hook)
        if layout in ("single", "fused"):
            if not shape_hook or contains_cjk(shape_hook):
                # Strip CJK if any slipped into shape_hook; reject only if empty after strip
                stripped = re.sub(r"[\u2e80-\u2fff\u3400-\u4dbf\u4e00-\u9fff]+", "", shape_hook).strip(" ()·—-")
                if not stripped:
                    warnings.append(f"{ch}: layout={layout} missing CJK-free shape_hook; skipped for retry")
                    continue
                shape_hook = clean_prose(stripped)
        else:
            shape_hook = ""

        mnemonic = clean_prose(item.mnemonic)
        trad_note = clean_prose(item.trad_note) or None
        confusables = [
            {"char": cf.char.strip(), "tip": clean_prose(cf.tip)}
            for cf in item.confusables
            if cf.char.strip() and cf.char.strip() != ch
        ]

        rec: dict[str, Any] = {
            "concept_key": bundle.concept_key,
            "char": ch,
            "archetype": item.archetype,
            "layout": layout,
            "components": comps_out,
            "mnemonic": mnemonic,
            "shape_hook": shape_hook or None,
            "trad_note": trad_note,
            "confusables": confusables,
            "model": model,
            "prompt_version": CHARACTER_PROMPT_VERSION,
            "curated_at": now_iso,
        }
        # Sanity-check deterministic hint_recipe & stroke resolution
        recipe = build_hint_recipe(rec, components_by_id)
        if not recipe or contains_cjk(recipe):
            warnings.append(f"{ch}: hint_recipe check warning ({recipe!r})")
        resolved_strokes = resolve_component_strokes(
            bundle.decomposition,
            bundle.matches,
            bundle.stroke_count,
            comps_out,
            layout=layout,
        )
        if comps_out and all(not r["strokes"] for r in resolved_strokes):
            warnings.append(f"{ch}: 0 component strokes resolved (decomp={bundle.decomposition})")

        records.append(rec)

    return records, warnings


# ---------------------------------------------------------------------------
# Prompt Builders
# ---------------------------------------------------------------------------


def build_component_prompt_text(batch: list[ComponentCandidate]) -> str:
    payload = []
    for c in batch:
        entry: dict[str, Any] = {
            "component_id": c.component_id,
            "canonical_glyph": c.canonical_glyph,
            "observed_variants": c.variants,
            "usage_count": c.usage_count,
            "sample_chars": c.sample_chars,
            "is_writing_char": c.is_writing_char,
        }
        if c.pinyin:
            entry["pinyin"] = c.pinyin
        if c.gloss:
            entry["gloss"] = c.gloss
        if c.hint_kind:
            entry["suggested_kind"] = c.hint_kind
        if c.hint_note:
            entry["context_note"] = c.hint_note
        if c.wiktionary_origin:
            entry["wiktionary_origin"] = c.wiktionary_origin[:260]
        payload.append(entry)

    enums = (
        "ALLOWED ENUMS:\n"
        f"- kind: {', '.join(VALID_COMPONENT_KINDS)}\n"
        f"- category: {', '.join(VALID_COMPONENT_CATEGORIES)}\n"
    )
    return (
        f"{COMPONENT_SYSTEM_INSTRUCTION}\n\n{enums}\n"
        "INPUT COMPONENT CANDIDATES JSON:\n"
        + json.dumps({"components": payload}, ensure_ascii=False, indent=2)
        + "\n"
    )


def _select_relevant_catalog_for_batch(
    batch: list[CharacterBundle],
    components_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Select all components referenced by this batch's IDS/etymology + all core high-freq components."""
    relevant_ids: set[str] = set()

    # Always include explicit disambiguated double-duty components & top semantic workhorses
    for cid, meta in components_by_id.items():
        if "#" in cid or meta.get("kind") in ("bound_semantic", "variant", "simplified_mark"):
            relevant_ids.add(cid)

    # Also match every glyph appearing in each character's IDS or Make Me a Hanzi etymology
    glyph_index: dict[str, list[str]] = {}
    for cid, meta in components_by_id.items():
        glyph_index.setdefault(meta["canonical_glyph"], []).append(cid)
        for v in meta.get("variants") or []:
            glyph_index.setdefault(v, []).append(cid)

    for b in batch:
        glyphs_seen: set[str] = set()
        for c in b.decomposition:
            glyphs_seen.add(c)
        if b.radical:
            glyphs_seen.add(b.radical)
        for k in ("semantic", "phonetic"):
            g = (b.mmah_etymology or {}).get(k)
            if g and len(g) == 1:
                glyphs_seen.add(g)
        for g in glyphs_seen:
            for cid in glyph_index.get(g, []):
                relevant_ids.add(cid)

    catalog_list = []
    for cid in sorted(relevant_ids):
        m = components_by_id[cid]
        compact: dict[str, Any] = {
            "id": cid,
            "glyph": m["canonical_glyph"],
            "vars": m["variants"],
            "kind": m["kind"],
        }
        if m.get("keyword"):
            compact["kw"] = m["keyword"]
        if m.get("sound_hint"):
            compact["sound"] = m["sound_hint"]
        if m.get("note"):
            compact["note"] = m["note"]
        catalog_list.append(compact)
    return catalog_list


def build_character_prompt_text(
    batch: list[CharacterBundle],
    components_by_id: dict[str, dict[str, Any]],
) -> str:
    catalog = _select_relevant_catalog_for_batch(batch, components_by_id)
    chars_payload = []
    for b in batch:
        entry: dict[str, Any] = {
            "char": b.char,
            "pinyin": b.pinyin,
            "gloss": b.gloss,
            "stroke_count": b.stroke_count,
            "radical": b.radical,
            "ids_summary": b.ids_summary,
        }
        if b.trad_variants:
            entry["traditional"] = b.trad_variants
        if b.mmah_etymology:
            entry["mmah_etymology"] = b.mmah_etymology
        if b.wiktionary_origin:
            entry["wiktionary_origin"] = b.wiktionary_origin[:300]
        chars_payload.append(entry)

    enums = (
        "ALLOWED ENUMS:\n"
        f"- archetype: {', '.join(VALID_ARCHETYPES)}\n"
        f"- layout: {', '.join(VALID_LAYOUTS)}\n"
        f"- role: {', '.join(VALID_ROLES)}\n"
        f"- phonetic_reliability: {', '.join(VALID_PHONETIC_RELIABILITY)} (or '' when not phonetic/both)\n"
    )
    return (
        f"{CHARACTER_SYSTEM_INSTRUCTION}\n\n{enums}\n"
        "FROZEN COMPONENT CATALOG (use ONLY these exact `id` strings for `component_id`):\n"
        + json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
        + "\n\nINPUT CHARACTERS JSON:\n"
        + json.dumps({"characters": chars_payload}, ensure_ascii=False, indent=2)
        + "\n"
    )


# ---------------------------------------------------------------------------
# CLI Commands (status, prepare, ingest, record-error, finalize)
# ---------------------------------------------------------------------------


def _runs_root() -> Path:
    return get_raw_data_dir() / "agy_char_curation_runs"


def _append_result_log(run_dir: Path, entry: dict[str, Any]) -> None:
    with open(run_dir / "results.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def cmd_status(args: argparse.Namespace) -> int:
    ref_db = args.ref_db or get_ref_db_path()
    raw_dir = args.raw_dir or get_raw_data_dir()
    etl_dir = get_etl_data_dir()
    comp_path = args.components_jsonl or (etl_dir / "curated_components.jsonl")
    char_path = args.characters_jsonl or (etl_dir / "curated_characters.jsonl")

    cands = discover_candidate_components(ref_db, raw_dir, scope=args.scope)
    existing_comps = load_jsonl_by_key(comp_path, "component_id")
    rem_comps = [c for c in cands if c.component_id not in existing_comps]

    bundles = load_target_characters(ref_db, raw_dir, scope=args.scope)
    existing_chars = load_jsonl_by_key(char_path, "char")
    rem_chars = [b for b in bundles if b.char not in existing_chars]

    print(f"=== Character Anatomy Curation Status (scope={args.scope}) ===")
    print(f"  Components: {len(cands) - len(rem_comps):4,}/{len(cands):4,} curated (remaining={len(rem_comps):,}) | file total={len(existing_comps):,}")
    print(f"  Characters: {len(bundles) - len(rem_chars):4,}/{len(bundles):4,} curated (remaining={len(rem_chars):,}) | file total={len(existing_chars):,}")
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    ref_db = args.ref_db or get_ref_db_path()
    raw_dir = args.raw_dir or get_raw_data_dir()
    etl_dir = get_etl_data_dir()
    comp_path = args.components_jsonl or (etl_dir / "curated_components.jsonl")
    char_path = args.characters_jsonl or (etl_dir / "curated_characters.jsonl")

    stage = args.stage
    run_id = args.run_id or f"{stage}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    run_dir = _runs_root() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    bs = max(1, args.batch_size)
    batches_meta: list[dict[str, Any]] = []

    if stage == "components":
        cands = discover_candidate_components(ref_db, raw_dir, scope=args.scope)
        if args.items:
            want = set(args.items)
            cands = [c for c in cands if c.component_id in want]
        existing = load_jsonl_by_key(comp_path, "component_id")
        if not args.force:
            cands = [c for c in cands if c.component_id not in existing]
        schema = build_dereferenced_json_schema(BatchComponentResponse)
        chunks = [cands[i : i + bs] for i in range(0, len(cands), bs)]
        if args.max_batches is not None:
            chunks = chunks[: max(0, args.max_batches)]
        for idx, chunk in enumerate(chunks, start=1):
            ptxt = build_component_prompt_text(chunk)
            ppath = run_dir / f"batch_{idx:03d}_prompt.txt"
            ppath.write_text(ptxt, encoding="utf-8")
            batches_meta.append(
                {
                    "batch_idx": idx,
                    "items": [c.component_id for c in chunk],
                    "prompt_path": str(ppath.resolve()),
                    "prompt_chars": len(ptxt),
                }
            )
        total_avail = len(cands)
        pver = COMPONENT_PROMPT_VERSION
    else:
        components_by_id = load_jsonl_by_key(comp_path, "component_id")
        if not components_by_id:
            raise SystemExit(f"Frozen component catalog not found or empty: {comp_path}. Run stage=components first.")
        bundles = load_target_characters(
            ref_db,
            raw_dir,
            scope=args.scope,
            only_chars=args.items,
        )
        existing = load_jsonl_by_key(char_path, "char")
        if not args.force:
            bundles = [b for b in bundles if b.char not in existing]
        schema = build_dereferenced_json_schema(BatchCharacterResponse)
        chunks = [bundles[i : i + bs] for i in range(0, len(bundles), bs)]
        if args.max_batches is not None:
            chunks = chunks[: max(0, args.max_batches)]
        for idx, chunk in enumerate(chunks, start=1):
            ptxt = build_character_prompt_text(chunk, components_by_id)
            ppath = run_dir / f"batch_{idx:03d}_prompt.txt"
            ppath.write_text(ptxt, encoding="utf-8")
            batches_meta.append(
                {
                    "batch_idx": idx,
                    "items": [b.char for b in chunk],
                    "prompt_path": str(ppath.resolve()),
                    "prompt_chars": len(ptxt),
                }
            )
        total_avail = len(bundles)
        pver = CHARACTER_PROMPT_VERSION

    schema_path = run_dir / "schema.json"
    schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    manifest = {
        "run_id": run_id,
        "stage": stage,
        "run_dir": str(run_dir.resolve()),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "prompt_version": pver,
        "scope": args.scope,
        "batch_size": bs,
        "total_targets_available": total_avail,
        "planned_items": sum(len(b["items"]) for b in batches_meta),
        "planned_batches": len(batches_meta),
        "schema_path": str(schema_path.resolve()),
        "batches": batches_meta,
    }
    manifest_path = run_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"manifest_path": str(manifest_path.resolve()), **manifest}, ensure_ascii=False))
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    stage = manifest["stage"]
    ref_db = args.ref_db or get_ref_db_path()
    raw_dir = args.raw_dir or get_raw_data_dir()
    etl_dir = get_etl_data_dir()
    comp_path = args.components_jsonl or (etl_dir / "curated_components.jsonl")
    char_path = args.characters_jsonl or (etl_dir / "curated_characters.jsonl")

    batch_entry = next((b for b in manifest["batches"] if b["batch_idx"] == args.batch_idx), None)
    if batch_entry is None:
        raise SystemExit(f"Batch {args.batch_idx} not found in {run_dir / 'manifest.json'}")
    expected_items = list(batch_entry["items"])

    raw_text = Path(args.result_json).read_text(encoding="utf-8").strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.split("\n", 1)[1].rsplit("```", 1)[0].strip()

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        if stage == "components":
            parsed_comp = BatchComponentResponse.model_validate_json(raw_text)
        else:
            parsed_char = BatchCharacterResponse.model_validate_json(raw_text)
    except (ValidationError, ValueError) as exc:
        entry = {
            "batch_idx": args.batch_idx,
            "status": "schema_error",
            "error": str(exc)[:600],
            "items_expected": expected_items,
            "items_saved": [],
            "missing_items": expected_items,
            "warnings": [],
            "model_tag": args.model_tag,
            "conversation_id": args.conversation_id or "",
            "ingested_at": now_iso,
        }
        _append_result_log(run_dir, entry)
        print(json.dumps(entry, ensure_ascii=False))
        return 0

    if stage == "components":
        cands = discover_candidate_components(ref_db, raw_dir, scope=manifest["scope"])
        cand_map = {c.component_id: c for c in cands}
        batch_cands = [cand_map[i] for i in expected_items if i in cand_map]
        records, warnings = validate_component_batch(batch_cands, parsed_comp, model=args.model_tag)
        append_jsonl_records(comp_path, records)
        saved_set = {r["component_id"] for r in records}
    else:
        components_by_id = load_jsonl_by_key(comp_path, "component_id")
        bundles = load_target_characters(ref_db, raw_dir, only_chars=expected_items)
        records, warnings = validate_character_batch(
            bundles,
            parsed_char,
            components_by_id,
            model=args.model_tag,
        )
        append_jsonl_records(char_path, records)
        saved_set = {r["char"] for r in records}

    saved_ordered = [x for x in expected_items if x in saved_set]
    missing = [x for x in expected_items if x not in saved_set]
    status = "ok" if not missing else ("partial" if saved_ordered else "empty")
    entry = {
        "batch_idx": args.batch_idx,
        "status": status,
        "items_expected": expected_items,
        "items_saved": saved_ordered,
        "missing_items": missing,
        "warnings": warnings,
        "model_tag": args.model_tag,
        "conversation_id": args.conversation_id or "",
        "ingested_at": now_iso,
    }
    _append_result_log(run_dir, entry)
    print(json.dumps(entry, ensure_ascii=False))
    return 0


def cmd_record_error(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    batch_entry = next((b for b in manifest["batches"] if b["batch_idx"] == args.batch_idx), None)
    expected = list(batch_entry["items"]) if batch_entry else []
    entry = {
        "batch_idx": args.batch_idx,
        "status": "worker_error",
        "error": (args.error or "")[:600],
        "items_expected": expected,
        "items_saved": [],
        "missing_items": expected,
        "warnings": [],
        "model_tag": args.model_tag,
        "conversation_id": args.conversation_id or "",
        "ingested_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _append_result_log(run_dir, entry)
    print(json.dumps(entry, ensure_ascii=False))
    return 0


def cmd_finalize(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    stage = manifest["stage"]
    etl_dir = get_etl_data_dir()
    if stage == "components":
        target_jsonl = args.components_jsonl or (etl_dir / "curated_components.jsonl")
        total_canonical = canonicalize_jsonl_by_key(target_jsonl, "component_id")
    else:
        target_jsonl = args.characters_jsonl or (etl_dir / "curated_characters.jsonl")
        total_canonical = canonicalize_jsonl_by_key(target_jsonl, "char")

    results_path = run_dir / "results.jsonl"
    results = [
        json.loads(line)
        for line in (results_path.read_text(encoding="utf-8").splitlines() if results_path.exists() else [])
        if line.strip()
    ]
    planned = [x for b in manifest["batches"] for x in b["items"]]
    saved: set[str] = set()
    all_warnings: list[str] = []
    for r in results:
        saved.update(r.get("items_saved") or [])
        all_warnings.extend(r.get("warnings") or [])

    still_missing = [x for x in planned if x not in saved]
    summary = {
        "run_id": manifest["run_id"],
        "stage": stage,
        "run_dir": str(run_dir.resolve()),
        "finalized_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "planned_items": len(planned),
        "saved_items": len(saved),
        "still_missing_items": still_missing,
        "canonical_total": total_canonical,
        "warning_count": len(all_warnings),
        "warnings": all_warnings[:100],
    }
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AGY-orchestrated character & component curation helper.")
    parser.add_argument("--ref-db", type=Path, default=None)
    parser.add_argument("--raw-dir", type=Path, default=None)
    parser.add_argument("--components-jsonl", type=Path, default=None)
    parser.add_argument("--characters-jsonl", type=Path, default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_stat = sub.add_parser("status")
    p_stat.add_argument("--scope", choices=("benchmark", "writing", "writing_hsk3", "writing_hsk4", "hsk1-6", "all_hsk"), default="writing_hsk4")

    p_prep = sub.add_parser("prepare")
    p_prep.add_argument("--stage", choices=("components", "characters"), required=True)
    p_prep.add_argument("--scope", choices=("benchmark", "writing", "writing_hsk3", "writing_hsk4", "hsk1-6", "all_hsk"), default="writing_hsk4")
    p_prep.add_argument("--batch-size", type=int, default=20)
    p_prep.add_argument("--max-batches", type=int, default=None)
    p_prep.add_argument("--items", nargs="+", default=None)
    p_prep.add_argument("--run-id", default=None)
    p_prep.add_argument("--force", action="store_true")

    p_ing = sub.add_parser("ingest")
    p_ing.add_argument("--run-dir", required=True)
    p_ing.add_argument("--batch-idx", type=int, required=True)
    p_ing.add_argument("--result-json", required=True)
    p_ing.add_argument("--model-tag", default=DEFAULT_MODEL_TAG)
    p_ing.add_argument("--conversation-id", default="")

    p_err = sub.add_parser("record-error")
    p_err.add_argument("--run-dir", required=True)
    p_err.add_argument("--batch-idx", type=int, required=True)
    p_err.add_argument("--error", required=True)
    p_err.add_argument("--model-tag", default=DEFAULT_MODEL_TAG)
    p_err.add_argument("--conversation-id", default="")

    p_fin = sub.add_parser("finalize")
    p_fin.add_argument("--run-dir", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "prepare":
        return cmd_prepare(args)
    if args.cmd == "ingest":
        return cmd_ingest(args)
    if args.cmd == "record-error":
        return cmd_record_error(args)
    if args.cmd == "finalize":
        return cmd_finalize(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
