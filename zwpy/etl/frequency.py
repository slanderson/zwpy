"""Word frequency loaders for zwpy ETL (SUBTLEX-CH + fallback corpus signals).

Reads SUBTLEX-CH-WF (Cai & Brysbaert, 2010) from raw_data/subtlex/SUBTLEX-CH-WF.
Ranks words by Contextual Diversity (W-CD: number of distinct films/shows containing
the word, out of 6,243), breaking ties by raw word count (WCount). Contextual
diversity avoids inflating movie-specific proper nouns or jargon.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SubtlexEntry:
    word: str
    rank: int
    w_count: int
    w_per_million: float
    w_cd: int
    w_cd_pct: float


def load_subtlex_ch(raw_dir: Path) -> dict[str, SubtlexEntry]:
    """Load SUBTLEX-CH-WF and return a mapping simplified_word -> SubtlexEntry.

    Returns an empty dict if the file is not present.
    """
    path = raw_dir / "subtlex" / "SUBTLEX-CH-WF"
    if not path.exists():
        return {}

    rows: list[tuple[str, int, float, int, float]] = []
    with open(path, encoding="gb18030", errors="replace") as f:
        header_seen = False
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            if not header_seen:
                if line.startswith("Word\t"):
                    header_seen = True
                continue
            parts = line.split("\t")
            if len(parts) < 6:
                continue
            word = parts[0].strip()
            if not word:
                continue
            try:
                w_count = int(parts[1])
                w_million = float(parts[2])
                w_cd = int(parts[4])
                w_cd_pct = float(parts[5])
            except ValueError:
                continue
            rows.append((word, w_count, w_million, w_cd, w_cd_pct))

    # Rank by contextual diversity (W-CD) descending, then raw WCount descending.
    rows.sort(key=lambda r: (-r[3], -r[1], r[0]))

    result: dict[str, SubtlexEntry] = {}
    for rank, (word, w_count, w_million, w_cd, w_cd_pct) in enumerate(rows, start=1):
        if word not in result:
            result[word] = SubtlexEntry(
                word=word,
                rank=rank,
                w_count=w_count,
                w_per_million=w_million,
                w_cd=w_cd,
                w_cd_pct=w_cd_pct,
            )
    return result
