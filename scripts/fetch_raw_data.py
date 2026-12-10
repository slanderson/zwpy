#!/usr/bin/env python3
"""Download all external raw datasets required to build zwpy's ref.db.

Populates RAW_DATA_DIR (default: ./raw_data, git-ignored) cleanly and idempotently:
  - cedict_ts.u8.gz                               (CC-CEDICT, CC-BY-SA 4.0)
  - makemeahanzi/{dictionary.txt, graphics.txt}   (Make Me a Hanzi, Arphic/LGPL)
  - hsk30/{hsk30.csv, hsk30-chars.csv, hsk30-grammar.csv}
  - complete-hsk-vocabulary/complete.json
  - kaikki/kaikki.org-dictionary-Chinese.jsonl.gz (English Wiktionary Chinese via Kaikki, CC-BY-SA 4.0)
  - subtlex/SUBTLEX-CH-WF.zip + extracted text    (SUBTLEX-CH word frequencies, Ghent Univ.)

Usage:
    uv run python scripts/fetch_raw_data.py
    uv run python scripts/fetch_raw_data.py --only kaikki subtlex
    uv run python scripts/fetch_raw_data.py --force
"""

from __future__ import annotations

import argparse
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from zwpy.config import get_raw_data_dir

USER_AGENT = "zwpy-etl/0.1 (+https://github.com/spenser/zwpy)"


@dataclass(frozen=True)
class DatasetFile:
    dataset: str
    rel_path: str
    url: str
    extract_zip_to: str | None = None


DATASET_FILES: list[DatasetFile] = [
    DatasetFile(
        dataset="cedict",
        rel_path="cedict_ts.u8.gz",
        url="https://www.mdbg.net/chinese/export/cedict/cedict_1_0_ts_utf-8_mdbg.txt.gz",
    ),
    DatasetFile(
        dataset="makemeahanzi",
        rel_path="makemeahanzi/dictionary.txt",
        url="https://raw.githubusercontent.com/skishore/makemeahanzi/master/dictionary.txt",
    ),
    DatasetFile(
        dataset="makemeahanzi",
        rel_path="makemeahanzi/graphics.txt",
        url="https://raw.githubusercontent.com/skishore/makemeahanzi/master/graphics.txt",
    ),
    DatasetFile(
        dataset="hsk30",
        rel_path="hsk30/hsk30.csv",
        url="https://raw.githubusercontent.com/ivankra/hsk30/master/hsk30.csv",
    ),
    DatasetFile(
        dataset="hsk30",
        rel_path="hsk30/hsk30-chars.csv",
        url="https://raw.githubusercontent.com/ivankra/hsk30/master/hsk30-chars.csv",
    ),
    DatasetFile(
        dataset="hsk30",
        rel_path="hsk30/hsk30-grammar.csv",
        url="https://raw.githubusercontent.com/ivankra/hsk30/master/hsk30-grammar.csv",
    ),
    DatasetFile(
        dataset="complete-hsk",
        rel_path="complete-hsk-vocabulary/complete.json",
        url="https://raw.githubusercontent.com/drkameleon/complete-hsk-vocabulary/main/complete.json",
    ),
    DatasetFile(
        dataset="kaikki",
        rel_path="kaikki/kaikki.org-dictionary-Chinese.jsonl.gz",
        url="https://kaikki.org/dictionary/Chinese/kaikki.org-dictionary-Chinese.jsonl.gz",
    ),
    DatasetFile(
        dataset="subtlex",
        rel_path="subtlex/SUBTLEX-CH-WF.zip",
        url="https://www.ugent.be/pp/experimentele-psychologie/en/research/documents/subtlexch/subtlexchwf.zip",
        extract_zip_to="subtlex",
    ),
]


def _format_mb(nbytes: int) -> str:
    return f"{nbytes / (1024 * 1024):.1f} MB"


def _download_file(url: str, dest: Path) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    written = 0
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
            total_hdr = resp.headers.get("Content-Length")
            total = int(total_hdr) if total_hdr and total_hdr.isdigit() else None
            last_report = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                written += len(chunk)
                if total and total >= 10 * 1024 * 1024 and written - last_report >= 20 * 1024 * 1024:
                    pct = written * 100.0 / total
                    print(
                        f"    ... {_format_mb(written)} / {_format_mb(total)} ({pct:.0f}%)",
                        flush=True,
                    )
                    last_report = written
        tmp.replace(dest)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    return written


def _extract_zip(zip_path: Path, out_dir: Path) -> list[str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.namelist():
            if member.endswith("/") or member.startswith("__MACOSX/"):
                continue
            target = out_dir / Path(member).name
            with zf.open(member) as src, open(target, "wb") as dst:
                dst.write(src.read())
            extracted.append(target.name)
    return extracted


def fetch_datasets(
    raw_dir: Path,
    only: set[str] | None = None,
    force: bool = False,
) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    print(f"Target raw data dir: {raw_dir}")

    for item in DATASET_FILES:
        if only and item.dataset not in only:
            continue
        dest = raw_dir / item.rel_path
        if dest.exists() and dest.stat().st_size > 0 and not force:
            print(f"[skip] {item.rel_path} ({_format_mb(dest.stat().st_size)})")
        else:
            print(f"[fetch] {item.rel_path} <- {item.url}", flush=True)
            size = _download_file(item.url, dest)
            print(f"[done]  {item.rel_path} ({_format_mb(size)})", flush=True)

        if item.extract_zip_to:
            out_dir = raw_dir / item.extract_zip_to
            extracted = _extract_zip(dest, out_dir)
            print(f"[unzip] {item.rel_path} -> {', '.join(extracted)}")


def main(argv: list[str] | None = None) -> int:
    all_names = sorted({item.dataset for item in DATASET_FILES})
    parser = argparse.ArgumentParser(description="Fetch external raw datasets for zwpy ETL.")
    parser.add_argument("--raw-dir", type=Path, default=None, help="Override raw_data/ path")
    parser.add_argument(
        "--only",
        nargs="+",
        choices=all_names,
        default=None,
        help="Fetch only selected dataset(s)",
    )
    parser.add_argument("--force", action="store_true", help="Re-download existing files")
    args = parser.parse_args(argv)

    raw_dir = args.raw_dir or get_raw_data_dir()
    fetch_datasets(raw_dir, only=set(args.only) if args.only else None, force=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
