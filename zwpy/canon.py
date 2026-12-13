"""Single source of truth for concept_key & pinyin canonicalization.

Used across ETL, tokenizer/segmentation, replay engine, and HTTP API so keys
never drift between ref.db and user.db.
"""

from __future__ import annotations

import re
import unicodedata

# Matches ASCII pinyin syllable ending with tone digit 1-5
_TONE_SYLLABLE_RE = re.compile(r"^([a-z]+)([1-5])$")

# Tone mark lookup table by vowel and tone 1..4
_TONE_MARKS: dict[str, tuple[str, str, str, str]] = {
    "a": ("ā", "á", "ǎ", "à"),
    "e": ("ē", "é", "ě", "è"),
    "i": ("ī", "í", "ǐ", "ì"),
    "o": ("ō", "ó", "ǒ", "ò"),
    "u": ("ū", "ú", "ǔ", "ù"),
    "ü": ("ǖ", "ǘ", "ǚ", "ǜ"),
}

_MARKED_TO_BASE_TONE: dict[str, tuple[str, int]] = {}
for _base, _marks in _TONE_MARKS.items():
    for _idx, _ch in enumerate(_marks, start=1):
        _MARKED_TO_BASE_TONE[_ch] = (_base, _idx)


def is_hanzi(ch: str) -> bool:
    """Return True if single character is a CJK Unified Ideograph."""
    if len(ch) != 1:
        return False
    cp = ord(ch)
    return (
        0x4E00 <= cp <= 0x9FFF
        or 0x3400 <= cp <= 0x4DBF
        or 0xF900 <= cp <= 0xFAFF
        or 0x20000 <= cp <= 0x2EBE0
    )


def extract_hanzi(text: str) -> list[str]:
    """Return all Hanzi characters from text in order."""
    return [ch for ch in text if is_hanzi(ch)]


def _normalize_single_token(token: str) -> str:
    """Canonicalize a single whitespace-delimited pinyin/mixed token.

    Rules:
    - Lowercase
    - Replace 'u:' and 'ü' with 'v'
    - If tone-marked Unicode pinyin (e.g. 'nǚ'), convert to numbered ('nv3')
    - Preserve explicit neutral tone '5'; do not crash on digits/Latin ('3d', '·')
    """
    t = unicodedata.normalize("NFC", token.strip())
    if not t:
        return ""
    # Strip separators like middle dots or commas that sometimes cling to tokens
    t = t.replace("∥", "").replace("·", "").strip()
    if not t:
        return ""

    t_low = t.lower().replace("u:", "v")

    # Check if token contains tone-marked vowels
    found_tone = 0
    out_chars: list[str] = []
    for ch in t_low:
        if ch in _MARKED_TO_BASE_TONE:
            base, tone = _MARKED_TO_BASE_TONE[ch]
            found_tone = tone
            out_chars.append("v" if base == "ü" else base)
        elif ch == "ü":
            out_chars.append("v")
        else:
            out_chars.append(ch)
    cleaned = "".join(out_chars)

    if found_tone and not cleaned[-1:].isdigit():
        return f"{cleaned}{found_tone}"
    return cleaned


def canon_pinyin(raw: str) -> str:
    """Canonicalize a numbered or tone-marked pinyin string.

    Examples:
        'nu:3' -> 'nv3'
        'nü3' -> 'nv3'
        'Dong1 xi5' -> 'dong1 xi5'
        'san1 D da3 yin4' -> 'san1 d da3 yin4'
        'r5' -> 'r5'
    """
    if not raw:
        return ""
    # Replace interpuncts/separable markers with space before splitting
    prepared = raw.replace("∥", " ").replace("·", " ")
    tokens = [_normalize_single_token(tok) for tok in prepared.split()]
    return " ".join(tok for tok in tokens if tok)


def _mark_syllable(syllable: str) -> str:
    """Convert a single canonical syllable like 'nv3' -> 'nǚ', 'xi5' -> 'xi'."""
    m = _TONE_SYLLABLE_RE.match(syllable)
    if not m:
        return syllable
    letters, tone_str = m.groups()
    tone = int(tone_str)
    # Restore ü display from canonical 'v'
    display = letters.replace("v", "ü")
    if tone == 5:
        return display

    # Standard pinyin tone placement: a or e -> mark it; 'ou' -> mark 'o'; else last vowel
    idx = -1
    if "a" in display:
        idx = display.index("a")
    elif "e" in display:
        idx = display.index("e")
    elif "ou" in display:
        idx = display.index("o")
    else:
        for i in range(len(display) - 1, -1, -1):
            if display[i] in _TONE_MARKS:
                idx = i
                break

    if idx < 0:
        return display
    vowel = display[idx]
    marked = _TONE_MARKS[vowel][tone - 1]
    return display[:idx] + marked + display[idx + 1 :]


def pinyin_num_to_marked(canon: str) -> str:
    """Convert canonical numbered pinyin ('lv4 cha2') to tone-marked ('lǜ chá')."""
    if not canon:
        return ""
    return " ".join(_mark_syllable(tok) for tok in canon.split())


def pinyin_plain_and_spaced(canon: str) -> tuple[str, str]:
    """Return (pinyin_plain, pinyin_spaced) for toneless search indexing.

    Examples:
        'tu2 shu1 guan3' -> ('tushuguan', 'tu shu guan')
        'nv3 ren2' -> ('nvren', 'nv ren')
    """
    if not canon:
        return ("", "")
    parts: list[str] = []
    for tok in canon.split():
        m = _TONE_SYLLABLE_RE.match(tok)
        parts.append(m.group(1) if m else tok)
    spaced = " ".join(parts)
    plain = "".join(parts)
    return (plain, spaced)


def make_char_key(ch: str) -> str:
    """Canonical character concept key: 'char:爱'."""
    if not ch or len(ch) != 1:
        raise ValueError(f"Expected single character, got {ch!r}")
    return f"char:{ch}"


def make_lex_key(
    simplified: str,
    traditional: str,
    raw_pinyin: str,
    sense_tag: str | None = None,
) -> str:
    """Canonical lexeme concept key: 'lex:<simp>|<trad>|<canon_pinyin>[#<sense_tag>]'."""
    simp = simplified.strip()
    trad = traditional.strip() or simp
    cp = canon_pinyin(raw_pinyin)
    base = f"lex:{simp}|{trad}|{cp}"
    if sense_tag:
        return f"{base}#{sense_tag.strip().lower()}"
    return base


def make_grammar_key(slug: str) -> str:
    """Canonical source-agnostic grammar concept key: 'gram:<slug>'."""
    cleaned = re.sub(r"[^a-z0-9-]+", "-", slug.strip().lower()).strip("-")
    if not cleaned:
        raise ValueError(f"Invalid grammar slug: {slug!r}")
    return f"gram:{cleaned}"


def make_gram_key(hsk_level: str, number: int, sub: str | None = None) -> str:
    """Legacy HSK 3.0 syllabus key helper: 'gram:hsk30-L1-002'."""
    lvl = hsk_level.strip().replace(" ", "")
    base = f"gram:hsk30-L{lvl}-{number:03d}"
    if sub:
        return f"{base}{sub}"
    return base


def has_uppercase_pinyin(raw_pinyin: str) -> bool:
    """Return True if any syllable in CC-CEDICT pinyin starts with an uppercase letter."""
    return any(tok and tok[0].isupper() and tok[0].isalpha() for tok in raw_pinyin.split())


def detect_proper_sense_tag(raw_pinyin: str, definitions: list[str]) -> str | None:
    """Return 'surname' or 'proper' for capitalized CC-CEDICT collision entries."""
    if not has_uppercase_pinyin(raw_pinyin):
        return None
    joined = " ; ".join(definitions).lower()
    if "surname " in joined:
        return "surname"
    return "proper"
