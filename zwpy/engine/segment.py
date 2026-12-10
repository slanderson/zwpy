"""CC-CEDICT longest-match prefix trie + jieba/pypinyin segmentation for tap lookup."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import jieba
from pypinyin import Style, pinyin as pypinyin_fn

from zwpy.canon import canon_pinyin, is_hanzi, make_char_key, pinyin_num_to_marked


class LexemeTrie:
    """Lightweight prefix trie over all simplified lexemes in ref.db."""

    def __init__(self) -> None:
        self._root: dict[str, Any] = {}
        self._loaded_from: str | None = None

    def load(self, conn: sqlite3.Connection, db_tag: str = "default") -> None:
        if self._loaded_from == db_tag and self._root:
            return
        root: dict[str, Any] = {}
        for (simp,) in conn.execute("SELECT DISTINCT simplified FROM ref.lexemes"):
            if not simp:
                continue
            node = root
            for ch in simp:
                nxt = node.get(ch)
                if nxt is None:
                    nxt = {}
                    node[ch] = nxt
                node = nxt
            node["$"] = True
        self._root = root
        self._loaded_from = db_tag

    def spans_covering(self, text: str, index: int, max_len: int = 8) -> list[tuple[int, int, str]]:
        """Return all dictionary spans (start, end, surface) covering `index`, longest first."""
        n = len(text)
        if index < 0 or index >= n:
            return []
        spans: list[tuple[int, int, str]] = []
        min_start = max(0, index - max_len + 1)
        for start in range(min_start, index + 1):
            node = self._root
            for end in range(start, min(n, start + max_len)):
                ch = text[end]
                node = node.get(ch)
                if node is None:
                    break
                if "$" in node and end >= index:
                    spans.append((start, end + 1, text[start : end + 1]))
        # Longest first, then starting closest to index
        spans.sort(key=lambda s: (-(s[1] - s[0]), abs(s[0] - index)))
        return spans


_TRIE = LexemeTrie()


def get_trie(conn: sqlite3.Connection, db_tag: str = "default") -> LexemeTrie:
    _TRIE.load(conn, db_tag=db_tag)
    return _TRIE


def segment_text(text: str) -> list[dict[str, Any]]:
    """Segment Chinese text into typed spans with character offsets and contextual pinyin."""
    tokens: list[dict[str, Any]] = []
    offset = 0
    for surface in jieba.cut(text, cut_all=False):
        start = offset
        end = offset + len(surface)
        offset = end
        if not surface:
            continue
        if any(is_hanzi(ch) for ch in surface):
            ttype = "word"
            py_list = pypinyin_fn(surface, style=Style.TONE3, neutral_tone_with_five=True)
            cp = canon_pinyin(" ".join(item[0] for item in py_list))
            py_marked = pinyin_num_to_marked(cp)
        elif surface.isdigit():
            ttype = "number"
            py_marked = ""
        elif surface.isascii() and any(c.isalpha() for c in surface):
            ttype = "latin"
            py_marked = ""
        else:
            ttype = "punct"
            py_marked = ""

        tokens.append(
            {
                "start": start,
                "end": end,
                "surface": surface,
                "token_type": ttype,
                "pinyin": py_marked,
            }
        )
    return tokens


def lookup_at_index(
    conn: sqlite3.Connection,
    text: str,
    index: int,
    *,
    db_tag: str = "default",
) -> dict[str, Any]:
    """Two-level tap lookup at character offset `index` inside `text`.

    Returns:
      - `tapped_char`: the single character at `index`
      - `candidates`: overlapping dictionary words covering `index` (jieba match prioritized + longest-match trie)
      - `characters`: constituent character entries for the primary matched word (or tapped char)
    """
    if not text or index < 0 or index >= len(text):
        return {"tapped_char": "", "candidates": [], "characters": []}

    tapped_char = text[index]
    trie = get_trie(conn, db_tag=db_tag)
    trie_spans = trie.spans_covering(text, index)

    # Also find the jieba token covering `index` to prioritize contextual segmentation
    jieba_span: tuple[int, int, str] | None = None
    for tok in segment_text(text):
        if tok["start"] <= index < tok["end"] and tok["token_type"] == "word":
            jieba_span = (tok["start"], tok["end"], tok["surface"])
            break

    ordered_spans: list[tuple[int, int, str]] = []
    seen_surfaces: set[str] = set()
    if jieba_span:
        ordered_spans.append(jieba_span)
        seen_surfaces.add(jieba_span[2])
    for sp in trie_spans:
        if sp[2] not in seen_surfaces:
            ordered_spans.append(sp)
            seen_surfaces.add(sp[2])
    if is_hanzi(tapped_char) and tapped_char not in seen_surfaces:
        ordered_spans.append((index, index + 1, tapped_char))

    # Fetch lexeme rows + live user mastery state for each candidate surface,
    # grouped cleanly by simplified headword so polyphones appear together.
    candidates: list[dict[str, Any]] = []
    seen_headwords: set[str] = set()
    for start, end, surface in ordered_spans[:8]:
        rows = conn.execute(
            """
            SELECT l.concept_key, l.simplified, l.traditional, l.pinyin_num, l.pinyin_marked,
                   l.definitions_json, l.senses_json, l.sense_source, l.pos, l.classifiers_json,
                   l.is_separable, l.freq_rank, l.reading_rank, l.reading_tier, l.is_chengyu,
                   c.badges_json,
                   css.status, css.mastery_score, css.srs_active, css.prior_familiarity,
                   sc.stability, sc.effective_due_at
            FROM ref.lexemes l
            JOIN ref.concepts c ON c.concept_key = l.concept_key
            LEFT JOIN concept_skill_state css
                ON css.concept_key = l.concept_key AND css.skill = 'reading'
            LEFT JOIN srs_cards sc
                ON sc.concept_key = l.concept_key AND sc.skill = 'reading'
            WHERE l.simplified = ? OR l.traditional = ?
            ORDER BY l.reading_rank ASC, (l.reading_tier = 'rare') ASC, COALESCE(l.freq_rank, 999999) ASC
            LIMIT 12
            """,
            (surface, surface),
        ).fetchall()
        if not rows:
            continue

        # Group by simplified headword (preserving reading_rank order)
        by_simp: dict[str, list[sqlite3.Row]] = {}
        for r in rows:
            by_simp.setdefault(r["simplified"], []).append(r)

        for simp, group in by_simp.items():
            if simp in seen_headwords:
                continue
            seen_headwords.add(simp)
            readings: list[dict[str, Any]] = []
            merged_badges: list[str] = []
            for r in group:
                r_badges = json.loads(r["badges_json"])
                for b in r_badges:
                    if b not in merged_badges:
                        merged_badges.append(b)
                readings.append(
                    {
                        "concept_key": r["concept_key"],
                        "simplified": r["simplified"],
                        "traditional": r["traditional"],
                        "pinyin_num": r["pinyin_num"],
                        "pinyin_marked": r["pinyin_marked"],
                        "definitions": json.loads(r["definitions_json"]),
                        "senses": json.loads(r["senses_json"]) if r["senses_json"] else [],
                        "sense_source": r["sense_source"],
                        "pos": r["pos"],
                        "classifiers": json.loads(r["classifiers_json"]),
                        "is_separable": bool(r["is_separable"]),
                        "is_chengyu": bool(r["is_chengyu"]),
                        "reading_rank": r["reading_rank"],
                        "reading_tier": r["reading_tier"],
                        "badges": r_badges,
                        "reading_state": {
                            "status": r["status"] or "unseen",
                            "mastery_score": r["mastery_score"] or 0.0,
                            "srs_active": bool(r["srs_active"]),
                            "prior_familiarity": bool(r["prior_familiarity"]),
                            "stability": r["stability"],
                            "effective_due_at": r["effective_due_at"],
                        },
                    }
                )
            primary = readings[0]
            candidates.append(
                {
                    "start": start,
                    "end": end,
                    "surface": surface,
                    "concept_key": primary["concept_key"],
                    "simplified": simp,
                    "traditional": primary["traditional"],
                    "pinyin_num": primary["pinyin_num"],
                    "pinyin_marked": primary["pinyin_marked"],
                    "definitions": primary["definitions"],
                    "senses": primary["senses"],
                    "sense_source": primary["sense_source"],
                    "pos": primary["pos"],
                    "classifiers": primary["classifiers"],
                    "is_separable": primary["is_separable"],
                    "is_chengyu": primary["is_chengyu"],
                    "reading_rank": primary["reading_rank"],
                    "reading_tier": primary["reading_tier"],
                    "badges": merged_badges,
                    "reading_state": primary["reading_state"],
                    "readings": readings,
                }
            )

    # Character breakdown for the primary candidate word (or tapped char)
    primary_surface = candidates[0]["simplified"] if candidates else tapped_char
    hanzi_chars = [ch for ch in primary_surface if is_hanzi(ch)]
    if is_hanzi(tapped_char) and tapped_char not in hanzi_chars:
        hanzi_chars.insert(0, tapped_char)

    char_entries: list[dict[str, Any]] = []
    seen_chars: set[str] = set()
    for ch in hanzi_chars:
        if ch in seen_chars:
            continue
        seen_chars.add(ch)
        ckey = make_char_key(ch)
        row = conn.execute(
            """
            SELECT ch.concept_key, ch.char, ch.readings_json, ch.trad_variants_json,
                   ch.radical, ch.decomposition, ch.stroke_count, ch.etymology_json,
                   c.badges_json,
                   w_css.status AS writing_status, w_css.mastery_score AS writing_mastery,
                   w_css.srs_active AS writing_srs_active,
                   r_css.status AS char_reading_status
            FROM ref.characters ch
            JOIN ref.concepts c ON c.concept_key = ch.concept_key
            LEFT JOIN concept_skill_state w_css
                ON w_css.concept_key = ch.concept_key AND w_css.skill = 'writing'
            LEFT JOIN concept_skill_state r_css
                ON r_css.concept_key = ch.concept_key AND r_css.skill = 'char_reading'
            WHERE ch.concept_key = ?
            """,
            (ckey,),
        ).fetchone()
        if row:
            # Derived familiarity: how many known/retired lexemes contain this character
            known_lex_count = conn.execute(
                """
                SELECT COUNT(*)
                FROM ref.word_characters wc
                JOIN concept_skill_state css
                    ON css.concept_key = wc.lexeme_key AND css.skill = 'reading'
                WHERE wc.char_key = ? AND css.status IN ('known', 'retired')
                """,
                (ckey,),
            ).fetchone()[0]
            readings = [pinyin_num_to_marked(p) for p in json.loads(row["readings_json"])]
            char_entries.append(
                {
                    "concept_key": row["concept_key"],
                    "char": row["char"],
                    "readings": readings,
                    "trad_variants": json.loads(row["trad_variants_json"]),
                    "radical": row["radical"],
                    "decomposition": row["decomposition"],
                    "stroke_count": row["stroke_count"],
                    "etymology": json.loads(row["etymology_json"]),
                    "badges": json.loads(row["badges_json"]),
                    "known_lexeme_count": known_lex_count,
                    "writing_state": {
                        "status": row["writing_status"] or "unseen",
                        "mastery_score": row["writing_mastery"] or 0.0,
                        "srs_active": bool(row["writing_srs_active"]),
                    },
                    "char_reading_status": row["char_reading_status"] or "unseen",
                }
            )

    return {
        "tapped_char": tapped_char,
        "candidates": candidates,
        "characters": char_entries,
    }
