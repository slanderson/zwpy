"""Shared Chinese character anatomy, IDS stroke mapping, hint recipe, and structural SRS ordering.

Used across:
  - ETL curation & validation (`char_curation_targets.py`, `agy_char_curation.py`, `validate_curated_chars.py`)
  - Deterministic `ref.db` + `hanzi_json` assembly (`build_ref.py`)
  - Runtime API hydration (`zwpy/api/routes.py`, `zwpy/engine/session.py`)
"""

from __future__ import annotations

import heapq
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

IDS_ARITY: dict[str, int] = {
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

VALID_COMPONENT_KINDS: tuple[str, ...] = (
    "standalone",
    "variant",
    "bound_semantic",
    "bound_phonetic",
    "simplified_mark",
)

VALID_COMPONENT_CATEGORIES: tuple[str, ...] = (
    "people_body",
    "nature",
    "home_objects",
    "actions_tools",
    "animals",
    "abstract_numbers",
    "phonetic_block",
    "simplified_shorthand",
)

VALID_ARCHETYPES: tuple[str, ...] = (
    "pictograph",
    "ideograph",
    "meaning_combo",
    "sound_meaning",
    "simplified",
)

VALID_LAYOUTS: tuple[str, ...] = (
    "single",
    "left_right",
    "top_bottom",
    "left_mid_right",
    "top_mid_bottom",
    "surround",
    "fused",
)

VALID_ROLES: tuple[str, ...] = (
    "semantic",
    "phonetic",
    "both",
    "structural",
    "shorthand",
)

VALID_PHONETIC_RELIABILITY: tuple[str, ...] = (
    "exact",
    "tone_shift",
    "near",
    "drifted",
)

# Equivalences between surface forms used in Make Me a Hanzi IDS and standard Unicode glyphs
SURFACE_VARIANT_EQUIV: dict[str, set[str]] = {
    "人": {"人", "亻", "𠆢"},
    "水": {"水", "氵", "氺"},
    "手": {"手", "扌", "龵"},
    "心": {"心", "忄", "⺗"},
    "火": {"火", "灬"},
    "刀": {"刀", "刂", "⺈"},
    "犬": {"犬", "犭"},
    "衣": {"衣", "衤"},
    "示": {"示", "礻"},
    "食": {"食", "饣", "飠"},
    "言": {"言", "讠"},
    "金": {"金", "钅"},
    "糸": {"糸", "纟", "糹", "丝"},
    "艸": {"艸", "艹"},
    "辵": {"辵", "辶", "⻌"},
    "阜": {"阜", "阝"},
    "邑": {"邑", "阝"},
    "肉": {"肉", "月", "⺼"},
    "月": {"月", "⺼"},
    "爪": {"爪", "爫"},
    "竹": {"竹", "⺮"},
    "玉": {"玉", "王", "𤣩"},
    "网": {"网", "罒"},
    "老": {"老", "耂"},
    "牛": {"牛", "牜"},
    "足": {"足", "⻊"},
    "襾": {"襾", "覀", "西"},
    "攴": {"攴", "攵"},
    "八": {"八", "丷"},
    "小": {"小", "⺌", "⺍"},
    "羊": {"羊", "⺶", "⺷"},
    "母": {"母", "毋"},
    "见": {"见", "見"},
    "贝": {"贝", "貝"},
    "车": {"车", "車"},
    "马": {"马", "馬"},
    "鸟": {"鸟", "鳥"},
    "鱼": {"鱼", "魚"},
    "页": {"页", "頁"},
    "风": {"风", "風"},
    "门": {"门", "門"},
    "韦": {"韦", "韋"},
    "长": {"长", "長", "镸"},
    "齿": {"齿", "齒"},
    "麦": {"麦", "麥"},
    "齐": {"齐", "齊"},
}

_LAYOUT_SLOT_LABELS: dict[str, list[str]] = {
    "left_right": ["Left", "Right"],
    "top_bottom": ["Top", "Bottom"],
    "left_mid_right": ["Left", "Middle", "Right"],
    "top_mid_bottom": ["Top", "Middle", "Bottom"],
    "surround": ["Outer", "Inner"],
}

_CJK_RE = re.compile(r"[\u2e80-\u2fff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]")


def contains_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _expand_glyph_equiv(glyph: str) -> set[str]:
    out = {glyph}
    for k, vals in SURFACE_VARIANT_EQUIV.items():
        if glyph == k or glyph in vals:
            out.add(k)
            out.update(vals)
    return out


# ---------------------------------------------------------------------------
# IDS Tree Parsing & Exact Stroke-to-Component Mapping
# ---------------------------------------------------------------------------


@dataclass
class IdsNode:
    path: list[int]
    op: str | None  # None for leaf
    text: str       # full subtree string (or single glyph for leaf)
    children: list["IdsNode"]


def parse_ids_tree(decomposition: str | None) -> IdsNode | None:
    """Parse a Make Me a Hanzi IDS string into an explicit tree with integer paths."""
    if not decomposition or decomposition == "？":
        return None
    pos = 0
    n = len(decomposition)

    def _parse(path: list[int]) -> IdsNode:
        nonlocal pos
        if pos >= n:
            return IdsNode(path=path, op=None, text="？", children=[])
        ch = decomposition[pos]
        pos += 1
        arity = IDS_ARITY.get(ch)
        if arity:
            kids = [_parse(path + [i]) for i in range(arity)]
            sub = ch + "".join(k.text for k in kids)
            return IdsNode(path=path, op=ch, text=sub, children=kids)
        return IdsNode(path=path, op=None, text=ch, children=[])

    return _parse([])


def flatten_ids_nodes(root: IdsNode | None) -> list[IdsNode]:
    if root is None:
        return []
    out: list[IdsNode] = [root]
    for child in root.children:
        out.extend(flatten_ids_nodes(child))
    return out


def ids_operator_to_layout(op: str | None) -> str:
    if not op:
        return "single"
    if op == "⿰":
        return "left_right"
    if op == "⿱":
        return "top_bottom"
    if op == "⿲":
        return "left_mid_right"
    if op == "⿳":
        return "top_mid_bottom"
    if op in ("⿴", "⿵", "⿶", "⿷", "⿸", "⿹", "⿺"):
        return "surround"
    if op == "⿻":
        return "fused"
    return "single"


def strokes_for_ids_path(matches: list[Any] | None, path: list[int]) -> list[int]:
    """Return sorted stroke indices whose Make Me a Hanzi match starts with `path`."""
    if not matches or not path:
        return []
    plen = len(path)
    return [
        idx
        for idx, m in enumerate(matches)
        if isinstance(m, list) and len(m) >= plen and m[:plen] == path
    ]


def summarize_ids_for_prompt(
    decomposition: str | None,
    matches: list[Any] | None,
    stroke_count: int,
) -> dict[str, Any]:
    """Summarize parsed IDS tree & per-node stroke counts for grounded LLM curation."""
    root = parse_ids_tree(decomposition)
    if root is None or root.op is None:
        return {
            "raw_ids": decomposition or "",
            "suggested_layout": "single",
            "top_nodes": [],
            "unmapped_strokes": stroke_count,
        }

    top_nodes: list[dict[str, Any]] = []
    mapped_all: set[int] = set()
    for child in root.children:
        s_idxs = strokes_for_ids_path(matches, child.path)
        mapped_all.update(s_idxs)
        node_info: dict[str, Any] = {
            "ids_path": child.path,
            "glyph": child.text,
            "stroke_count": len(s_idxs),
        }
        if child.children:
            node_info["sub_nodes"] = [
                {
                    "ids_path": gc.path,
                    "glyph": gc.text,
                    "stroke_count": len(strokes_for_ids_path(matches, gc.path)),
                }
                for gc in child.children
            ]
        top_nodes.append(node_info)

    unmapped = max(0, stroke_count - len(mapped_all))
    return {
        "raw_ids": decomposition or "",
        "top_operator": root.op,
        "suggested_layout": ids_operator_to_layout(root.op),
        "top_nodes": top_nodes,
        "unmapped_strokes": unmapped,
    }


def resolve_component_strokes(
    decomposition: str | None,
    matches: list[Any] | None,
    stroke_count: int,
    curated_components: list[dict[str, Any]],
    *,
    layout: str = "",
) -> list[dict[str, Any]]:
    """Map curated anatomy components to exact stroke index arrays with complement recovery.

    Returns a list of dicts:
        {"component_id": ..., "surface_glyph": ..., "role": ..., "strokes": [0, 1, ...]}
    """
    if stroke_count <= 0:
        return []

    if layout == "single" or not curated_components:
        return []

    root = parse_ids_tree(decomposition)
    all_nodes = flatten_ids_nodes(root) if root else []
    assigned_strokes: set[int] = set()
    resolved: list[dict[str, Any]] = []

    for comp in curated_components:
        cid = comp.get("component_id") or ""
        glyph = comp.get("surface_glyph") or ""
        role = comp.get("role") or "structural"
        ids_path = comp.get("ids_path")

        strokes: list[int] = []
        # 1. Exact ids_path match (primary, grounded path)
        if isinstance(ids_path, list) and ids_path and all(isinstance(x, int) for x in ids_path):
            strokes = strokes_for_ids_path(matches, ids_path)

        # 2. Fallback: match by glyph / variant equivalence against IDS tree nodes
        if not strokes and glyph and all_nodes and matches:
            equiv = _expand_glyph_equiv(glyph)
            # Prefer shallowest matching node that doesn't overlap already-assigned strokes
            candidates = [
                nd
                for nd in all_nodes
                if nd.path and (nd.text in equiv or (len(nd.text) == 1 and nd.text in equiv))
            ]
            candidates.sort(key=lambda nd: len(nd.path))
            for nd in candidates:
                cand_strokes = strokes_for_ids_path(matches, nd.path)
                if cand_strokes and not (set(cand_strokes) & assigned_strokes):
                    strokes = cand_strokes
                    break

        # Avoid double-counting overlapping strokes
        clean_strokes = sorted(s for s in strokes if 0 <= s < stroke_count and s not in assigned_strokes)
        assigned_strokes.update(clean_strokes)
        resolved.append(
            {
                "component_id": cid,
                "surface_glyph": glyph,
                "role": role,
                "strokes": clean_strokes,
            }
        )

    # 3. Complement recovery: if exactly ONE component has no strokes yet (common for partial-null
    #    IDS like 有=⿸？月, 经=⿰纟⿱？工, 友=⿸？又, 后=⿸？口), assign the remaining strokes!
    missing_entries = [r for r in resolved if not r["strokes"]]
    remaining = sorted(set(range(stroke_count)) - assigned_strokes)
    if len(missing_entries) == 1 and remaining and len(assigned_strokes) > 0:
        missing_entries[0]["strokes"] = remaining
        assigned_strokes.update(remaining)

    return resolved


# ---------------------------------------------------------------------------
# Deterministic Level-1 Hint Recipe Builder (Guaranteed Zero CJK)
# ---------------------------------------------------------------------------


def _format_component_hint_part(
    comp_entry: dict[str, Any],
    comp_meta: dict[str, Any] | None,
) -> str:
    """Format one component slot for Level-1 recipe hint without emitting any CJK glyphs."""
    role = comp_entry.get("role") or "structural"
    rel = comp_entry.get("phonetic_reliability")
    keyword = (comp_meta or {}).get("keyword") or ""
    sound = (comp_meta or {}).get("sound_hint") or ""

    if role == "phonetic":
        if sound:
            if rel == "drifted":
                return f"{sound} (drifted sound)"
            if rel == "near":
                return f"{sound} (near sound)"
            return f"{sound} (sound)"
        if keyword:
            return f"{keyword} (sound)"
        return "sound block"

    if role == "both":
        if keyword and sound:
            return f"{keyword} / {sound} (meaning + sound)"
        if keyword:
            return f"{keyword} (meaning + sound)"
        if sound:
            return f"{sound} (sound)"
        return "meaning + sound"

    if role == "shorthand":
        if keyword and keyword != "shorthand":
            return f"{keyword} (shorthand)"
        return "simplified shorthand"

    # semantic or structural
    if keyword:
        return keyword
    if sound:
        return f"{sound} block"
    return "component"


def build_hint_recipe(
    anatomy: dict[str, Any],
    components_by_id: dict[str, dict[str, Any]],
) -> str:
    """Deterministically build a CJK-free Level-1 Hint Recipe from anatomy + canonical components."""
    layout = anatomy.get("layout") or "single"
    comps = anatomy.get("components") or []
    shape_hook = (anatomy.get("shape_hook") or "").strip()

    if layout in ("single", "fused") or not comps:
        if shape_hook:
            cleaned = _CJK_RE.sub("", shape_hook).strip()
            cleaned = re.sub(r"\(\s*\)", "", cleaned)
            cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ·—-")
            if cleaned:
                return cleaned
        return "Draw as a single visual shape"

    labels = _LAYOUT_SLOT_LABELS.get(layout)
    parts: list[str] = []
    for idx, comp_entry in enumerate(comps):
        cid = comp_entry.get("component_id") or ""
        meta = components_by_id.get(cid)
        desc = _format_component_hint_part(comp_entry, meta)
        if labels and len(comps) == len(labels):
            parts.append(f"{labels[idx]}: {desc}")
        else:
            parts.append(f"Part {idx + 1}: {desc}")

    recipe = " · ".join(parts)
    # Belt-and-suspenders strip of any accidental CJK
    if contains_cjk(recipe):
        recipe = _CJK_RE.sub("", recipe)
        recipe = re.sub(r"\s{2,}", " ", recipe).strip()
    return recipe


# ---------------------------------------------------------------------------
# Structural Writing SRS Ordering (HSK Bands + >=2 Prerequisite Pull-Up)
# ---------------------------------------------------------------------------


def compute_structural_writing_order(
    writing_by_stage: dict[str, list[str]],
    curated_chars: dict[str, dict[str, Any]],
    curated_components: dict[str, dict[str, Any]],
    char_best_freq: dict[str, int],
    stroke_counts: dict[str, int],
    *,
    pull_up_threshold: int = 2,
) -> tuple[list[tuple[str, int, str, list[str]]], dict[str, Any]]:
    """Compute frequency-weighted, component-first ordering across HSK writing bands.

    Rules:
      1. Curated functional components define the prerequisite DAG (ignoring raw stroke noise).
      2. Stay anchored to HSK writing bands (1 -> 2 -> 3), pulling a later-band writing char `P`
         up into band `b` whenever `P` is a curated standalone component of >= `pull_up_threshold`
         characters in band `b`.
      3. Within each band, run a priority-weighted topological sort combining word frequency,
         productive building-block unlock bonus, and a gentle stroke-count ramp so 2-5 stroke
         building blocks naturally appear ahead of 10+ stroke compounds.

    Returns:
      - ordered_rows: list of `(stage, order_index, char, prereq_chars)`
      - report: diagnostic dict with pull-up summary & counts
    """
    stages = sorted(writing_by_stage.keys(), key=lambda s: int(s) if s.isdigit() else 999)
    writing_all: set[str] = {ch for stg in stages for ch in writing_by_stage[stg]}
    stage_of: dict[str, int] = {}
    stage_label_by_num: dict[int, str] = {}
    for stg in stages:
        snum = int(stg) if stg.isdigit() else 999
        stage_label_by_num[snum] = stg
        for ch in writing_by_stage[stg]:
            stage_of[ch] = snum

    # Map every writing character to its curated standalone writing dependencies
    def _curated_writing_deps(ch: str) -> set[str]:
        rec = curated_chars.get(ch)
        if not rec:
            return set()
        deps: set[str] = set()
        for comp in rec.get("components") or []:
            cid = comp.get("component_id") or ""
            cmeta = curated_components.get(cid)
            candidates = []
            if cmeta and cmeta.get("canonical_glyph"):
                candidates.append(cmeta["canonical_glyph"])
            if comp.get("surface_glyph"):
                candidates.append(comp["surface_glyph"])
            for g in candidates:
                if len(g) == 1 and g != ch and g in writing_all:
                    deps.add(g)
                    break
        return deps

    all_deps: dict[str, set[str]] = {ch: _curated_writing_deps(ch) for ch in writing_all}

    # Step 1: Cross-band prerequisite pull-up (earliest band first, repeat until stable)
    assigned_stage: dict[str, int] = dict(stage_of)
    pulled_meta: dict[str, dict[str, Any]] = {}

    for _pass in range(3):
        changed = False
        for stg in stages:
            snum = int(stg) if stg.isdigit() else 999
            in_band = {ch for ch, s in assigned_stage.items() if s == snum}
            later_usage: dict[str, list[str]] = defaultdict(list)
            for ch in in_band:
                for dep in all_deps[ch]:
                    if assigned_stage[dep] > snum:
                        later_usage[dep].append(ch)
            for dep, users in later_usage.items():
                if len(users) >= pull_up_threshold:
                    orig = stage_of[dep]
                    assigned_stage[dep] = snum
                    pulled_meta[dep] = {
                        "from_stage": stage_label_by_num[orig],
                        "to_stage": stg,
                        "unlocks": sorted(users, key=lambda c: char_best_freq.get(c, 999999)),
                    }
                    changed = True
        if not changed:
            break

    # Step 2: Within each band, frequency-weighted topological sort with gentle stroke ramp
    ordered_rows: list[tuple[str, int, str, list[str]]] = []
    already_scheduled: set[str] = set()

    for stg in stages:
        snum = int(stg) if stg.isdigit() else 999
        pool = {ch for ch, s in assigned_stage.items() if s == snum}

        prereqs_in_pool: dict[str, set[str]] = {}
        dependents_in_pool: dict[str, set[str]] = defaultdict(set)
        all_prior_or_band_prereqs: dict[str, list[str]] = {}

        for ch in pool:
            deps_here = {d for d in all_deps[ch] if d in pool and d != ch}
            prereqs_in_pool[ch] = deps_here
            for d in deps_here:
                dependents_in_pool[d].add(ch)
            # Record all writing prereqs that live in this band or an earlier band
            all_prior_or_band_prereqs[ch] = sorted(
                d for d in all_deps[ch] if d in pool or d in already_scheduled
            )

        in_deg = {ch: len(prereqs_in_pool[ch]) for ch in pool}

        def _priority_key(ch: str) -> tuple[float, int, str]:
            base_freq = char_best_freq.get(ch, 50000)
            # If pulled up from a later band, anchor its frequency to its earliest dependent in this band
            if ch in pulled_meta and dependents_in_pool[ch]:
                base_freq = min(char_best_freq.get(u, 50000) for u in dependents_in_pool[ch])
            sc = stroke_counts.get(ch, 8)
            # Gentle complexity ramp: favors 2-5 stroke building blocks before 10+ stroke compounds
            stroke_factor = 1.0 + 0.16 * max(0, sc - 4)
            unlock_cnt = len(dependents_in_pool[ch])
            score = (base_freq * stroke_factor) / (1.0 + 0.90 * unlock_cnt)
            return (score, sc, ch)

        heap: list[tuple[float, int, str]] = []
        for ch in pool:
            if in_deg[ch] == 0:
                heapq.heappush(heap, _priority_key(ch))

        band_ordered: list[str] = []
        seen_in_band: set[str] = set()
        while heap:
            _, _, ch = heapq.heappop(heap)
            if ch in seen_in_band:
                continue
            seen_in_band.add(ch)
            band_ordered.append(ch)
            for dep in dependents_in_pool[ch]:
                in_deg[dep] -= 1
                if in_deg[dep] == 0:
                    heapq.heappush(heap, _priority_key(dep))

        # Cycle-safe fallback for any residual mutual dependencies
        if len(seen_in_band) < len(pool):
            for ch in sorted(pool - seen_in_band, key=_priority_key):
                band_ordered.append(ch)

        for idx, ch in enumerate(band_ordered, start=1):
            ordered_rows.append((stg, idx, ch, all_prior_or_band_prereqs[ch]))
            already_scheduled.add(ch)

    report = {
        "total_chars": len(ordered_rows),
        "stage_counts": {
            stg: sum(1 for r in ordered_rows if r[0] == stg)
            for stg in stages
        },
        "pulled_count": len(pulled_meta),
        "pulled": pulled_meta,
    }
    return ordered_rows, report
