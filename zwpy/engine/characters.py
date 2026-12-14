"""Character anatomy, component catalog, and family queries against ref.db + user.db."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from typing import Any

from zwpy.canon import is_hanzi, make_char_key, pinyin_num_to_marked


def _has_components_table(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM ref.sqlite_master WHERE type='table' AND name='components'"
    ).fetchone()
    return row is not None


def _fetch_components_map(
    conn: sqlite3.Connection,
    component_ids: list[str],
) -> dict[str, dict[str, Any]]:
    if not component_ids or not _has_components_table(conn):
        return {}
    uniq = list(dict.fromkeys(component_ids))
    placeholders = ",".join("?" for _ in uniq)
    rows = conn.execute(
        f"""
        SELECT component_id, canonical_glyph, variants_json, kind, keyword,
               sound_hint, category, shape_hook, note, char_count, hsk_char_count
        FROM ref.components
        WHERE component_id IN ({placeholders})
        """,
        uniq,
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        out[r["component_id"]] = {
            "component_id": r["component_id"],
            "canonical_glyph": r["canonical_glyph"],
            "variants": json.loads(r["variants_json"] or "[]"),
            "kind": r["kind"],
            "keyword": r["keyword"],
            "sound_hint": r["sound_hint"],
            "category": r["category"],
            "shape_hook": r["shape_hook"],
            "note": r["note"],
            "char_count": int(r["char_count"] or 0),
            "hsk_char_count": int(r["hsk_char_count"] or 0),
        }
    return out


def hydrate_character_anatomy(
    conn: sqlite3.Connection,
    anatomy_json_str: str | None,
    *,
    include_sub_components: bool = False,
) -> dict[str, Any] | None:
    """Parse `characters.anatomy_json` and enrich component slots with canonical metadata."""
    if not anatomy_json_str:
        return None
    try:
        raw = json.loads(anatomy_json_str)
    except Exception:
        return None
    if not isinstance(raw, dict) or not raw.get("archetype"):
        return None

    raw_comps = raw.get("components") or []
    cids = [c.get("component_id") for c in raw_comps if c.get("component_id")]
    comp_map = _fetch_components_map(conn, cids)

    enriched_comps: list[dict[str, Any]] = []
    for c in raw_comps:
        cid = c.get("component_id") or ""
        meta = comp_map.get(cid)
        item: dict[str, Any] = {
            "component_id": cid,
            "surface_glyph": c.get("surface_glyph") or (meta["canonical_glyph"] if meta else ""),
            "role": c.get("role") or "structural",
            "phonetic_reliability": c.get("phonetic_reliability"),
            "ids_path": c.get("ids_path") or [],
            "canonical_glyph": meta["canonical_glyph"] if meta else (c.get("surface_glyph") or ""),
            "variants": meta["variants"] if meta else [],
            "kind": meta["kind"] if meta else "standalone",
            "keyword": meta["keyword"] if meta else None,
            "sound_hint": meta["sound_hint"] if meta else None,
            "category": meta["category"] if meta else "",
            "shape_hook": meta["shape_hook"] if meta else "",
            "note": meta["note"] if meta else None,
            "char_count": meta["char_count"] if meta else 0,
        }
        if include_sub_components and meta and len(meta["canonical_glyph"]) == 1:
            sub_row = conn.execute(
                "SELECT anatomy_json FROM ref.characters WHERE char = ?",
                (meta["canonical_glyph"],),
            ).fetchone()
            if sub_row and sub_row["anatomy_json"]:
                sub_anat = hydrate_character_anatomy(
                    conn, sub_row["anatomy_json"], include_sub_components=False
                )
                if sub_anat and sub_anat.get("components"):
                    item["sub_layout"] = sub_anat["layout"]
                    item["sub_components"] = sub_anat["components"]
        enriched_comps.append(item)

    return {
        "archetype": raw.get("archetype") or "",
        "layout": raw.get("layout") or "single",
        "components": enriched_comps,
        "mnemonic": raw.get("mnemonic") or "",
        "shape_hook": raw.get("shape_hook"),
        "hint_recipe": raw.get("hint_recipe") or "",
        "trad_note": raw.get("trad_note"),
        "confusables": raw.get("confusables") or [],
        "pulled_meta": raw.get("pulled_meta"),
    }


def _fetch_family_chars_for_component(
    conn: sqlite3.Connection,
    component_id: str,
    *,
    roles: tuple[str, ...] | None = None,
    exclude_char: str = "",
    limit: int = 24,
) -> list[dict[str, Any]]:
    if not _has_components_table(conn):
        return []
    where = ["cc.component_id = ?"]
    params: list[Any] = [component_id]
    if roles:
        placeholders = ",".join("?" for _ in roles)
        where.append(f"cc.role IN ({placeholders})")
        params.extend(roles)
    if exclude_char:
        where.append("ch.char != ?")
        params.append(exclude_char)
    params.append(limit)
    rows = conn.execute(
        f"""
        SELECT DISTINCT ch.concept_key, ch.char, ch.stroke_count, ch.etymology_json,
               ch.anatomy_json, c.primary_pinyin, c.badges_json, c.sort_rank,
               cc.role, cc.phonetic_reliability, cc.surface_glyph,
               w_css.status AS writing_status, w_css.mastery_score AS writing_mastery
        FROM ref.character_components cc
        JOIN ref.characters ch ON ch.concept_key = cc.char_key
        JOIN ref.concepts c ON c.concept_key = ch.concept_key
        LEFT JOIN concept_skill_state w_css
            ON w_css.concept_key = ch.concept_key AND w_css.skill = 'writing'
        WHERE {' AND '.join(where)}
        ORDER BY c.sort_rank ASC, ch.stroke_count ASC
        LIMIT ?
        """,
        params,
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        etym = json.loads(r["etymology_json"] or "{}")
        anat = json.loads(r["anatomy_json"] or "{}")
        out.append(
            {
                "concept_key": r["concept_key"],
                "char": r["char"],
                "pinyin": r["primary_pinyin"] or "",
                "definition": etym.get("definition", ""),
                "stroke_count": int(r["stroke_count"] or 0),
                "archetype": anat.get("archetype") or "",
                "role": r["role"],
                "phonetic_reliability": r["phonetic_reliability"],
                "surface_glyph": r["surface_glyph"],
                "badges": json.loads(r["badges_json"] or "[]"),
                "writing_status": r["writing_status"] or "unseen",
                "writing_mastery": float(r["writing_mastery"] or 0.0),
            }
        )
    return out


def get_character_anatomy_detail(
    conn: sqlite3.Connection,
    char_or_key: str,
) -> dict[str, Any] | None:
    """Return full Character Anatomy detail (components, families, confusables, personal mnemonic)."""
    ch_str = char_or_key[5:] if char_or_key.startswith("char:") else char_or_key.strip()
    if len(ch_str) != 1 or not is_hanzi(ch_str):
        return None
    ckey = make_char_key(ch_str)

    # Guard against older ref.db lacking anatomy_json
    cols = {r["name"] for r in conn.execute("PRAGMA ref.table_info(characters)").fetchall()}
    anat_col = "ch.anatomy_json" if "anatomy_json" in cols else "'{}' AS anatomy_json"

    row = conn.execute(
        f"""
        SELECT ch.concept_key, ch.char, ch.readings_json, ch.trad_variants_json,
               ch.radical, ch.decomposition, ch.stroke_count, ch.etymology_json,
               {anat_col},
               c.primary_pinyin, c.badges_json,
               w_css.status AS writing_status, w_css.mastery_score AS writing_mastery,
               w_css.srs_active AS writing_srs_active, w_css.prior_familiarity AS writing_prior_fam,
               w_sc.stability AS writing_stability, w_sc.reps AS writing_reps,
               un.note_md AS char_note_md
        FROM ref.characters ch
        JOIN ref.concepts c ON c.concept_key = ch.concept_key
        LEFT JOIN concept_skill_state w_css
            ON w_css.concept_key = ch.concept_key AND w_css.skill = 'writing'
        LEFT JOIN srs_cards w_sc
            ON w_sc.concept_key = ch.concept_key AND w_sc.skill = 'writing'
        LEFT JOIN user_notes un
            ON un.concept_key = ch.concept_key
        WHERE ch.concept_key = ?
        """,
        (ckey,),
    ).fetchone()
    if not row:
        return None

    etym = json.loads(row["etymology_json"] or "{}")
    anatomy = hydrate_character_anatomy(
        conn, row["anatomy_json"], include_sub_components=True
    )

    # Phonetic & semantic sibling families based on this character's curated components
    phonetic_families: list[dict[str, Any]] = []
    semantic_families: list[dict[str, Any]] = []
    if anatomy:
        for comp in anatomy["components"]:
            cid = comp["component_id"]
            if comp["role"] in ("phonetic", "both"):
                sibs = _fetch_family_chars_for_component(
                    conn, cid, roles=("phonetic", "both"), exclude_char=ch_str, limit=18
                )
                if sibs:
                    phonetic_families.append(
                        {
                            "component_id": cid,
                            "canonical_glyph": comp["canonical_glyph"],
                            "keyword": comp["keyword"],
                            "sound_hint": comp["sound_hint"],
                            "chars": sibs,
                        }
                    )
            elif comp["role"] == "semantic":
                sibs = _fetch_family_chars_for_component(
                    conn, cid, roles=("semantic", "both"), exclude_char=ch_str, limit=16
                )
                if sibs:
                    semantic_families.append(
                        {
                            "component_id": cid,
                            "canonical_glyph": comp["canonical_glyph"],
                            "keyword": comp["keyword"],
                            "chars": sibs,
                        }
                    )

    # Characters where THIS character itself serves as a component ("Used as a building block in...")
    used_in: list[dict[str, Any]] = []
    if _has_components_table(conn):
        matching_cids = [
            r["component_id"]
            for r in conn.execute(
                "SELECT component_id FROM ref.components WHERE canonical_glyph = ?",
                (ch_str,),
            ).fetchall()
        ]
        seen_used: set[str] = set()
        for cid in matching_cids:
            for item in _fetch_family_chars_for_component(conn, cid, exclude_char=ch_str, limit=24):
                if item["char"] not in seen_used:
                    seen_used.add(item["char"])
                    used_in.append(item)

    # Enrich confusables with pinyin & definition & writing status
    enriched_confusables: list[dict[str, Any]] = []
    if anatomy and anatomy.get("confusables"):
        for cf in anatomy["confusables"]:
            c_ch = cf.get("char") or ""
            if len(c_ch) != 1:
                continue
            cf_row = conn.execute(
                """
                SELECT ch.concept_key, ch.char, ch.etymology_json, c.primary_pinyin,
                       w_css.status AS writing_status
                FROM ref.characters ch
                JOIN ref.concepts c ON c.concept_key = ch.concept_key
                LEFT JOIN concept_skill_state w_css
                    ON w_css.concept_key = ch.concept_key AND w_css.skill = 'writing'
                WHERE ch.char = ?
                """,
                (c_ch,),
            ).fetchone()
            cf_etym = json.loads(cf_row["etymology_json"] or "{}") if cf_row else {}
            enriched_confusables.append(
                {
                    "char": c_ch,
                    "tip": cf.get("tip") or "",
                    "pinyin": cf_row["primary_pinyin"] if cf_row else "",
                    "definition": cf_etym.get("definition", ""),
                    "writing_status": (cf_row["writing_status"] if cf_row else None) or "unseen",
                }
            )

    # Primary definition from single-char lexeme if cleaner than Make Me a Hanzi
    lex_row = conn.execute(
        """
        SELECT senses_json, definitions_json
        FROM ref.lexemes
        WHERE simplified = ?
        ORDER BY reading_rank ASC, COALESCE(freq_rank, 999999) ASC
        LIMIT 1
        """,
        (ch_str,),
    ).fetchone()
    lex_gloss = ""
    if lex_row:
        senses = json.loads(lex_row["senses_json"] or "[]")
        core = [s["gloss"] for s in senses if s.get("tier") == "core" and s.get("gloss")]
        if core:
            lex_gloss = " · ".join(core[:2])
        else:
            defs = json.loads(lex_row["definitions_json"] or "[]")
            if defs:
                lex_gloss = " · ".join(defs[:2])

    return {
        "concept_key": ckey,
        "char": ch_str,
        "pinyin_marked": row["primary_pinyin"] or "",
        "readings": [pinyin_num_to_marked(p) for p in json.loads(row["readings_json"] or "[]")],
        "trad_variants": json.loads(row["trad_variants_json"] or "[]"),
        "radical": row["radical"] or "",
        "decomposition": row["decomposition"] or "",
        "stroke_count": int(row["stroke_count"] or 0),
        "definition": lex_gloss or etym.get("definition", ""),
        "etymology": etym,
        "badges": json.loads(row["badges_json"] or "[]"),
        "anatomy": anatomy,
        "confusables": enriched_confusables,
        "note_md": row["char_note_md"] or "",
        "writing_state": {
            "status": row["writing_status"] or "unseen",
            "mastery_score": float(row["writing_mastery"] or 0.0),
            "srs_active": bool(row["writing_srs_active"]),
            "prior_familiarity": bool(row["writing_prior_fam"]),
            "stability": row["writing_stability"],
            "reps": int(row["writing_reps"] or 0),
        },
        "phonetic_families": phonetic_families,
        "semantic_families": semantic_families,
        "used_in": used_in,
    }


def list_components_atlas(
    conn: sqlite3.Connection,
    *,
    category: str = "",
    kind: str = "",
    q: str = "",
    min_chars: int = 0,
    sort: str = "usage",
) -> dict[str, Any]:
    """Return browsable Building-Block Atlas with live user writing mastery coverage per component."""
    if not _has_components_table(conn):
        return {"components": [], "categories": [], "total": 0}

    where = ["1=1"]
    params: list[Any] = []
    if category.strip():
        where.append("comp.category = ?")
        params.append(category.strip())
    if kind.strip():
        where.append("comp.kind = ?")
        params.append(kind.strip())
    if min_chars > 0:
        where.append("comp.char_count >= ?")
        params.append(min_chars)
    query = q.strip()
    if query:
        like = f"%{query}%"
        where.append(
            "(comp.canonical_glyph LIKE ? OR comp.variants_json LIKE ? OR "
            "COALESCE(comp.keyword, '') LIKE ? OR COALESCE(comp.sound_hint, '') LIKE ? OR "
            "comp.shape_hook LIKE ?)"
        )
        params.extend([like, like, like, like, like])

    order_sql = "comp.char_count DESC, comp.component_id ASC"
    if sort == "alpha":
        order_sql = "COALESCE(comp.keyword, comp.sound_hint, comp.canonical_glyph) ASC"
    elif sort == "mastery":
        order_sql = "known_count DESC, comp.char_count DESC"

    rows = conn.execute(
        f"""
        SELECT comp.component_id, comp.canonical_glyph, comp.variants_json, comp.kind,
               comp.keyword, comp.sound_hint, comp.category, comp.shape_hook, comp.note,
               comp.char_count, comp.hsk_char_count,
               COUNT(DISTINCT CASE WHEN w_css.status IN ('known', 'retired') THEN cc.char_key END) AS known_count,
               COUNT(DISTINCT CASE WHEN w_css.status IN ('learning', 'queued') THEN cc.char_key END) AS learning_count,
               COUNT(DISTINCT CASE WHEN cc.role IN ('phonetic', 'both') THEN cc.char_key END) AS phonetic_count,
               COUNT(DISTINCT CASE WHEN cc.role IN ('semantic', 'both') THEN cc.char_key END) AS semantic_count
        FROM ref.components comp
        LEFT JOIN ref.character_components cc ON cc.component_id = comp.component_id
        LEFT JOIN concept_skill_state w_css
            ON w_css.concept_key = cc.char_key AND w_css.skill = 'writing'
        WHERE {' AND '.join(where)}
        GROUP BY comp.component_id
        ORDER BY {order_sql}
        """,
        params,
    ).fetchall()

    items = [
        {
            "component_id": r["component_id"],
            "canonical_glyph": r["canonical_glyph"],
            "variants": json.loads(r["variants_json"] or "[]"),
            "kind": r["kind"],
            "keyword": r["keyword"],
            "sound_hint": r["sound_hint"],
            "category": r["category"],
            "shape_hook": r["shape_hook"],
            "note": r["note"],
            "char_count": int(r["char_count"] or 0),
            "hsk_char_count": int(r["hsk_char_count"] or 0),
            "known_count": int(r["known_count"] or 0),
            "learning_count": int(r["learning_count"] or 0),
            "phonetic_count": int(r["phonetic_count"] or 0),
            "semantic_count": int(r["semantic_count"] or 0),
        }
        for r in rows
    ]

    cat_rows = conn.execute(
        "SELECT category, COUNT(*) AS cnt FROM ref.components WHERE char_count > 0 GROUP BY category ORDER BY cnt DESC"
    ).fetchall()
    categories = [{"category": r["category"], "count": int(r["cnt"])} for r in cat_rows]

    return {
        "components": items,
        "categories": categories,
        "total": len(items),
    }


def get_component_profile(
    conn: sqlite3.Connection,
    component_id: str,
) -> dict[str, Any] | None:
    """Return full Component Profile with all characters using it grouped by role."""
    if not _has_components_table(conn):
        return None
    cid = component_id if component_id.startswith("comp:") else f"comp:{component_id}"
    r = conn.execute(
        """
        SELECT component_id, canonical_glyph, variants_json, kind, keyword,
               sound_hint, category, shape_hook, note, char_count, hsk_char_count
        FROM ref.components
        WHERE component_id = ?
        """,
        (cid,),
    ).fetchone()
    if not r:
        return None

    all_chars = _fetch_family_chars_for_component(conn, cid, limit=120)
    by_role: dict[str, list[dict[str, Any]]] = defaultdict(list)
    known_cnt = 0
    learning_cnt = 0
    for ch in all_chars:
        by_role[ch["role"]].append(ch)
        if ch["writing_status"] in ("known", "retired"):
            known_cnt += 1
        elif ch["writing_status"] in ("learning", "queued"):
            learning_cnt += 1

    # Check if this component is itself a standalone character in ref.characters
    standalone_row = conn.execute(
        """
        SELECT ch.concept_key, ch.char, ch.stroke_count, c.primary_pinyin,
               w_css.status AS writing_status
        FROM ref.characters ch
        JOIN ref.concepts c ON c.concept_key = ch.concept_key
        LEFT JOIN concept_skill_state w_css
            ON w_css.concept_key = ch.concept_key AND w_css.skill = 'writing'
        WHERE ch.char = ?
        """,
        (r["canonical_glyph"],),
    ).fetchone()

    return {
        "component_id": r["component_id"],
        "canonical_glyph": r["canonical_glyph"],
        "variants": json.loads(r["variants_json"] or "[]"),
        "kind": r["kind"],
        "keyword": r["keyword"],
        "sound_hint": r["sound_hint"],
        "category": r["category"],
        "shape_hook": r["shape_hook"],
        "note": r["note"],
        "char_count": int(r["char_count"] or 0),
        "hsk_char_count": int(r["hsk_char_count"] or 0),
        "known_count": known_cnt,
        "learning_count": learning_cnt,
        "standalone_char": (
            {
                "concept_key": standalone_row["concept_key"],
                "char": standalone_row["char"],
                "pinyin": standalone_row["primary_pinyin"] or "",
                "stroke_count": int(standalone_row["stroke_count"] or 0),
                "writing_status": standalone_row["writing_status"] or "unseen",
            }
            if standalone_row
            else None
        ),
        "characters": all_chars,
        "by_role": dict(by_role),
    }
