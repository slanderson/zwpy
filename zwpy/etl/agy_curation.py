"""Deterministic prepare / ingest / status helper for AGY-orchestrated Stage B curation.

Pairs with `scripts/agy_curate_stage_b_workflow.py` (Antigravity `run_workflow`) so
high-throughput flagship Stage B curation can run on Antigravity worker models
(e.g. `Model="flash"` -> `gemini-4-hydrogen-tiered-high`) while preserving the
exact same grounded prompts, Pydantic schema validation, deterministic
post-processing, JSONL locking, and provenance tracking as `zwpy.etl.curate_senses`.

All run artifacts (prompts, raw worker outputs, per-batch validation results,
worker conversation IDs, and summary reports) are persisted under git-ignored
`raw_data/agy_curation_runs/<run_id>/` for debugging and post-mortems.

Examples:
    uv run python -m zwpy.etl.agy_curation status --scope all
    uv run python -m zwpy.etl.agy_curation prepare --scope hsk1-5 --tier complex --batch-size 16
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from zwpy.config import get_etl_data_dir, get_raw_data_dir, get_ref_db_path
from zwpy.etl.curate_senses import (
    PROMPT_VERSION,
    SYSTEM_INSTRUCTION,
    VALID_POS,
    VALID_TAGS,
    VALID_TIERS,
    BatchCurationResponse,
    append_curated_records,
    build_batch_user_prompt,
    build_dereferenced_json_schema,
    canonicalize_jsonl,
    load_existing_curated_keys,
    validate_batch_response,
)
from zwpy.etl.curation_targets import HeadwordBundle, load_target_headwords

FLAGSHIP_MODELS: frozenset[str] = frozenset(
    {
        "gemini-4-hydrogen",
        "gemini-4-hydrogen-agy",
        "gemini-3.5-flash",
        "gemini-3.6-flash",
        "agy-flash",
        "agy-pro",
    }
)

DEFAULT_MODEL_TAG = "gemini-4-hydrogen-agy"


def _hsk_sort_key(hw: HeadwordBundle) -> tuple[int, int, str]:
    lvl = hw.hsk_level
    if lvl and lvl.isdigit():
        lvl_num = int(lvl)
    elif lvl == "7-9":
        lvl_num = 7
    else:
        lvl_num = 99
    return (lvl_num, hw.freq_rank if hw.freq_rank is not None else 999_999, hw.simplified)


def is_headword_flagship(hw: HeadwordBundle, existing: dict[str, dict[str, Any]]) -> bool:
    """Return True if every active reading of `hw` is already curated by a flagship model."""
    if not hw.readings:
        return False
    for rd in hw.readings:
        rec = existing.get(rd.concept_key)
        if not rec or rec.get("model") not in FLAGSHIP_MODELS:
            return False
    return True


def select_upgrade_targets(
    ref_db_path: Path,
    jsonl_path: Path,
    *,
    scope: str = "hsk1-5",
    tier_filter: str = "complex",
    only_headwords: list[str] | None = None,
    non_hsk_limit: int = 2000,
    force: bool = False,
) -> list[HeadwordBundle]:
    """Select remaining headwords needing flagship Stage B curation, deterministically sorted."""
    bundles = load_target_headwords(
        ref_db_path,
        scope=scope,
        non_hsk_limit=non_hsk_limit,
        only_headwords=only_headwords,
    )
    if tier_filter == "complex":
        bundles = [b for b in bundles if b.is_complex]
    elif tier_filter == "simple":
        bundles = [b for b in bundles if not b.is_complex]

    existing = load_existing_curated_keys(jsonl_path)
    if not force:
        bundles = [b for b in bundles if not is_headword_flagship(b, existing)]

    bundles.sort(key=_hsk_sort_key)
    return bundles


def build_worker_prompt_file_text(batch: list[HeadwordBundle]) -> str:
    """Build a self-contained grounded prompt file for a workflow worker agent."""
    payload = build_batch_user_prompt(batch)
    checklist = (
        "ALLOWED ENUMS:\n"
        f"- pos: {', '.join(VALID_POS)}\n"
        f"- tier / reading_tier: {', '.join(VALID_TIERS)}\n"
        f"- tags: {', '.join(VALID_TAGS)} (use [] when neutral modern usage)\n\n"
        "CRITICAL CHECKLIST:\n"
        "- Include EVERY headword and EVERY reading concept_key from the input JSON verbatim.\n"
        "- reading_rank starts at 1 for each headword and is unique per reading; core <= secondary <= rare.\n"
        "- Every core or secondary reading MUST have at least 1 core sense.\n"
        "- Any sense tagged literary/archaic/obsolete/dated MUST be tier: \"rare\".\n"
        "- Sense ids are sequential strings starting at \"1\" (\"1\", \"2\", ...), max 8 senses per reading.\n"
        "- classifiers: common single-character Mandarin measure words for noun readings only; otherwise [].\n"
        "- Submit the final structured object directly via your `finish` tool matching the schema.\n"
    )
    return f"{SYSTEM_INSTRUCTION}\n\n{checklist}\nINPUT HEADWORDS JSON:\n{payload}\n"


def _runs_root() -> Path:
    return get_raw_data_dir() / "agy_curation_runs"


def cmd_status(args: argparse.Namespace) -> int:
    ref_db_path = args.ref_db or get_ref_db_path()
    jsonl_path = args.out_jsonl or (get_etl_data_dir() / "curated_senses.jsonl")
    bundles = load_target_headwords(ref_db_path, scope=args.scope, non_hsk_limit=args.non_hsk_limit)
    existing = load_existing_curated_keys(jsonl_path)

    bands = ["1", "2", "3", "4", "5", "6", "7-9", "non_hsk"]
    print(f"=== Stage B Flagship Status (scope={args.scope}, batch_size={args.batch_size}) ===")
    total_cx = total_cx_flag = 0
    model_counts: dict[str, int] = {}
    for band in bands:
        in_band = [b for b in bundles if (b.hsk_level or "non_hsk") == band]
        if not in_band:
            continue
        cx = [b for b in in_band if b.is_complex]
        cx_flag = [b for b in cx if is_headword_flagship(b, existing)]
        rem = len(cx) - len(cx_flag)
        batches = (rem + args.batch_size - 1) // args.batch_size if rem else 0
        total_cx += len(cx)
        total_cx_flag += len(cx_flag)
        for b in cx_flag:
            for rd in b.readings:
                m = existing.get(rd.concept_key, {}).get("model", "unknown")
                model_counts[m] = model_counts.get(m, 0) + 1
        label = f"HSK3-L{band}" if band != "non_hsk" else "Non-HSK"
        pct = (len(cx_flag) * 100.0 / len(cx)) if cx else 100.0
        print(
            f"  {label:10} complex: {len(cx_flag):4,}/{len(cx):4,} ({pct:5.1f}%) "
            f"| rem={rem:4,} ({batches:3d} batches @{args.batch_size})"
        )

    tot_rem = total_cx - total_cx_flag
    tot_pct = (total_cx_flag * 100.0 / total_cx) if total_cx else 100.0
    print(f"  {'TOTAL':10} complex: {total_cx_flag:4,}/{total_cx:4,} ({tot_pct:5.1f}%) | rem={tot_rem:4,}")
    if model_counts:
        summary = ", ".join(f"{k}={v:,}" for k, v in sorted(model_counts.items(), key=lambda x: -x[1]))
        print(f"  Flagship lexeme models: {summary}")
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    ref_db_path = args.ref_db or get_ref_db_path()
    jsonl_path = args.out_jsonl or (get_etl_data_dir() / "curated_senses.jsonl")

    targets = select_upgrade_targets(
        ref_db_path,
        jsonl_path,
        scope=args.scope,
        tier_filter=args.tier,
        only_headwords=args.headwords,
        non_hsk_limit=args.non_hsk_limit,
        force=args.force,
    )

    run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = _runs_root() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    schema = build_dereferenced_json_schema(BatchCurationResponse)
    schema_path = run_dir / "schema.json"
    schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    batches_meta: list[dict[str, Any]] = []
    bs = max(1, args.batch_size)
    chunks = [targets[i : i + bs] for i in range(0, len(targets), bs)]
    if args.max_batches is not None:
        chunks = chunks[: max(0, args.max_batches)]

    for idx, chunk in enumerate(chunks, start=1):
        prompt_text = build_worker_prompt_file_text(chunk)
        prompt_path = run_dir / f"batch_{idx:03d}_prompt.txt"
        prompt_path.write_text(prompt_text, encoding="utf-8")
        batches_meta.append(
            {
                "batch_idx": idx,
                "headwords": [hw.simplified for hw in chunk],
                "reading_count": sum(len(hw.readings) for hw in chunk),
                "prompt_path": str(prompt_path.resolve()),
                "prompt_chars": len(prompt_text),
                "est_tokens": len(prompt_text) // 3,
            }
        )

    manifest = {
        "run_id": run_id,
        "run_dir": str(run_dir.resolve()),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "prompt_version": PROMPT_VERSION,
        "scope": args.scope,
        "tier": args.tier,
        "batch_size": bs,
        "total_targets_available": len(targets),
        "planned_headwords": sum(len(b["headwords"]) for b in batches_meta),
        "planned_batches": len(batches_meta),
        "schema_path": str(schema_path.resolve()),
        "batches": batches_meta,
    }
    manifest_path = run_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({"manifest_path": str(manifest_path.resolve()), **manifest}, ensure_ascii=False))
    return 0


def _append_result_log(run_dir: Path, entry: dict[str, Any]) -> None:
    with open(run_dir / "results.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def cmd_ingest(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    ref_db_path = args.ref_db or get_ref_db_path()
    jsonl_path = args.out_jsonl or (get_etl_data_dir() / "curated_senses.jsonl")

    if args.headwords:
        expected_headwords = list(args.headwords)
    else:
        batch_entry = next(
            (b for b in manifest["batches"] if b["batch_idx"] == args.batch_idx),
            None,
        )
        if batch_entry is None:
            raise SystemExit(f"Batch {args.batch_idx} not found in {run_dir / 'manifest.json'}")
        expected_headwords = list(batch_entry["headwords"])

    bundles = load_target_headwords(ref_db_path, only_headwords=expected_headwords)
    raw_text = Path(args.result_json).read_text(encoding="utf-8").strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.split("\n", 1)[1].rsplit("```", 1)[0].strip()

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        parsed = BatchCurationResponse.model_validate_json(raw_text)
    except (ValidationError, ValueError) as exc:
        entry = {
            "batch_idx": args.batch_idx,
            "status": "schema_error",
            "error": str(exc)[:600],
            "headwords_expected": expected_headwords,
            "headwords_saved": [],
            "missing_headwords": expected_headwords,
            "lexemes_saved": 0,
            "warnings": [],
            "model_tag": args.model_tag,
            "conversation_id": args.conversation_id or "",
            "ingested_at": now_iso,
        }
        _append_result_log(run_dir, entry)
        print(json.dumps(entry, ensure_ascii=False))
        return 0

    records, warnings = validate_batch_response(bundles, parsed, model=args.model_tag)
    if records:
        append_curated_records(jsonl_path, records)

    saved_set = {r["simplified"] for r in records}
    saved_ordered = [w for w in expected_headwords if w in saved_set]
    missing = [w for w in expected_headwords if w not in saved_set]
    status = "ok" if not missing else ("partial" if saved_ordered else "empty")

    entry = {
        "batch_idx": args.batch_idx,
        "status": status,
        "headwords_expected": expected_headwords,
        "headwords_saved": saved_ordered,
        "missing_headwords": missing,
        "lexemes_saved": len(records),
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
    expected = list(args.headwords) if args.headwords else (list(batch_entry["headwords"]) if batch_entry else [])
    entry = {
        "batch_idx": args.batch_idx,
        "status": "worker_error",
        "error": (args.error or "")[:600],
        "headwords_expected": expected,
        "headwords_saved": [],
        "missing_headwords": expected,
        "lexemes_saved": 0,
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
    jsonl_path = args.out_jsonl or (get_etl_data_dir() / "curated_senses.jsonl")
    canonical_count = canonicalize_jsonl(jsonl_path) if jsonl_path.exists() else 0

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    results_path = run_dir / "results.jsonl"
    results: list[dict[str, Any]] = []
    if results_path.exists():
        for line in results_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                results.append(json.loads(line))

    planned_hw = [w for b in manifest["batches"] for w in b["headwords"]]
    saved_hw: set[str] = set()
    total_lexemes = 0
    all_warnings: list[str] = []
    worker_conversations: list[dict[str, Any]] = []
    for r in results:
        saved_hw.update(r.get("headwords_saved") or [])
        total_lexemes += int(r.get("lexemes_saved") or 0)
        all_warnings.extend(r.get("warnings") or [])
        worker_conversations.append(
            {
                "batch_idx": r.get("batch_idx"),
                "status": r.get("status"),
                "conversation_id": r.get("conversation_id"),
                "saved": len(r.get("headwords_saved") or []),
                "missing": r.get("missing_headwords") or [],
            }
        )

    still_missing = [w for w in planned_hw if w not in saved_hw]
    summary = {
        "run_id": manifest["run_id"],
        "run_dir": str(run_dir.resolve()),
        "finalized_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "planned_headwords": len(planned_hw),
        "saved_headwords": len(saved_hw),
        "still_missing_headwords": still_missing,
        "lexemes_written": total_lexemes,
        "canonical_lexemes_total": canonical_count,
        "warning_count": len(all_warnings),
        "warnings": all_warnings,
        "worker_conversations": worker_conversations,
    }
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AGY-orchestrated Stage B curation prepare/ingest helper.")
    parser.add_argument("--ref-db", type=Path, default=None)
    parser.add_argument("--out-jsonl", type=Path, default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Show flagship vs flash-lite Stage B progress.")
    p_status.add_argument("--scope", choices=("benchmark", "hsk1-3", "hsk1-5", "hsk1-6", "hsk1-9", "all"), default="all")
    p_status.add_argument("--non-hsk-limit", type=int, default=2000)
    p_status.add_argument("--batch-size", type=int, default=16)

    p_prep = sub.add_parser("prepare", help="Write grounded batch prompt files & schema for a workflow run.")
    p_prep.add_argument("--scope", choices=("benchmark", "hsk1-3", "hsk1-5", "hsk1-6", "hsk1-9", "all"), default="hsk1-5")
    p_prep.add_argument("--tier", choices=("all", "complex", "simple"), default="complex")
    p_prep.add_argument("--headwords", nargs="+", default=None)
    p_prep.add_argument("--non-hsk-limit", type=int, default=2000)
    p_prep.add_argument("--batch-size", type=int, default=16)
    p_prep.add_argument("--max-batches", type=int, default=None)
    p_prep.add_argument("--run-id", default=None)
    p_prep.add_argument("--force", action="store_true")

    p_ing = sub.add_parser("ingest", help="Validate & append one worker JSON result into curated_senses.jsonl.")
    p_ing.add_argument("--run-dir", required=True)
    p_ing.add_argument("--batch-idx", type=int, required=True)
    p_ing.add_argument("--result-json", required=True)
    p_ing.add_argument("--model-tag", default=DEFAULT_MODEL_TAG)
    p_ing.add_argument("--conversation-id", default="")
    p_ing.add_argument("--headwords", nargs="+", default=None)

    p_err = sub.add_parser("record-error", help="Record a failed worker attempt in results.jsonl.")
    p_err.add_argument("--run-dir", required=True)
    p_err.add_argument("--batch-idx", type=int, required=True)
    p_err.add_argument("--error", required=True)
    p_err.add_argument("--model-tag", default=DEFAULT_MODEL_TAG)
    p_err.add_argument("--conversation-id", default="")
    p_err.add_argument("--headwords", nargs="+", default=None)

    p_fin = sub.add_parser("finalize", help="Canonicalize JSONL and write run summary.json.")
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
