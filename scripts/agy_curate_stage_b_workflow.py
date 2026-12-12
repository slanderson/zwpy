"""Antigravity `run_workflow` script for Stage B flagship dictionary refinement.

Orchestrates parallel worker agents (default `model="flash"` -> `gemini-4-hydrogen-tiered-high`)
using `zwpy.etl.agy_curation` for deterministic prompt generation, strict Pydantic
`BatchCurationResponse` validation, deterministic post-processing, flock-safe JSONL
ingestion, and full post-mortem artifacts in `raw_data/agy_curation_runs/<run_id>/`.

Usage (via `run_workflow` tool):
    ScriptPath: "<workspace>/scripts/agy_curate_stage_b_workflow.py"
    Args: {
        "scope": "hsk1-5",          # benchmark | hsk1-3 | hsk1-5 | hsk1-6 | hsk1-9 | all
        "tier": "complex",          # complex | simple | all
        "batch_size": 16,           # headwords per worker
        "concurrency": 8,           # parallel workers per wave
        "model_tier": "flash",      # flash_lite | flash | pro | inherit
        "model_tag": "gemini-4-hydrogen-agy",
        "max_batches": null,        # optional cap for pilot runs
        "headwords": null,          # optional list[str] of explicit headwords
        "force": false
    }

Because `zwpy.etl.agy_curation prepare` automatically skips headwords whose active
readings are already flagship-curated (unless `force=true`), re-running this
workflow is idempotent and safely resumes after any interruption.
"""

import json
import subprocess
from pathlib import Path

cfg = args if isinstance(args, dict) else {}
scope = str(cfg.get("scope") or "hsk1-5")
tier = str(cfg.get("tier") or "complex")
batch_size = int(cfg.get("batch_size") or 16)
concurrency = max(1, int(cfg.get("concurrency") or 8))
model_tier = str(cfg.get("model_tier") or "flash")
model_tag = str(cfg.get("model_tag") or "gemini-4-hydrogen-agy")
max_batches = cfg.get("max_batches")
explicit_headwords = cfg.get("headwords")
force = bool(cfg.get("force") or False)


def _run_helper(helper_args):
    cmd = ["uv", "run", "python", "-m", "zwpy.etl.agy_curation", *helper_args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Helper failed ({' '.join(cmd)}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip().splitlines()[-1])


phase("Prepare")
prep_args = [
    "prepare",
    "--scope",
    scope,
    "--tier",
    tier,
    "--batch-size",
    str(batch_size),
]
if max_batches is not None:
    prep_args.extend(["--max-batches", str(int(max_batches))])
if explicit_headwords:
    prep_args.append("--headwords")
    prep_args.extend([str(w) for w in explicit_headwords])
if force:
    prep_args.append("--force")

manifest = _run_helper(prep_args)
run_dir = Path(manifest["run_dir"])
schema = json.loads(Path(manifest["schema_path"]).read_text(encoding="utf-8"))
batches = manifest["batches"]

log(
    f"Run {manifest['run_id']}: {manifest['planned_headwords']} headwords in "
    f"{manifest['planned_batches']} batches (scope={scope}, tier={tier}, "
    f"batch_size={batch_size}, concurrency={concurrency}, model={model_tier})"
)
log(f"Artifacts dir: {run_dir}")

if not batches:
    log("No remaining headwords to upgrade.")
    print(json.dumps({"run_id": manifest["run_id"], "planned_headwords": 0, "saved_headwords": 0}))
else:
    async def _run_batch(batch_meta, target_run_dir, label_prefix="Batch"):
        idx = int(batch_meta["batch_idx"])
        hw_list = batch_meta["headwords"]
        preview = " ".join(hw_list[:4]) + (f" +{len(hw_list) - 4}" if len(hw_list) > 4 else "")
        prompt_path = batch_meta["prompt_path"]
        worker_prompt = (
            f"1. Call `read_file` on `{prompt_path}`.\n"
            f"2. Carefully curate ALL {len(hw_list)} headwords and EVERY reading listed in that file, "
            f"following every lexicographer rule and enum constraint verbatim.\n"
            f"3. Submit the completed structured object `{{\"headwords\": [...]}}` via your `finish` tool.\n"
            f"Do not call any other tools or write files."
        )
        worker = agent(
            prompt=worker_prompt,
            schema=schema,
            role=f"{label_prefix} {idx:02d}: {preview}",
            type_name="research",
            model=model_tier,
        )
        try:
            result_obj = await worker
            cid = worker.conversation_id or ""
            out_path = target_run_dir / f"batch_{idx:03d}_result.json"
            out_path.write_text(
                json.dumps(result_obj, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            ing = _run_helper(
                [
                    "ingest",
                    "--run-dir",
                    str(target_run_dir),
                    "--batch-idx",
                    str(idx),
                    "--result-json",
                    str(out_path),
                    "--model-tag",
                    model_tag,
                    "--conversation-id",
                    cid,
                ]
            )
            log(
                f"  {label_prefix} {idx:02d}: status={ing['status']} "
                f"saved={len(ing['headwords_saved'])}/{len(hw_list)} hw "
                f"({ing['lexemes_saved']} lex, {len(ing['warnings'])} warn) cid={cid[:8]}"
            )
            return ing
        except Exception as exc:
            cid = worker.conversation_id or ""
            err_msg = f"{type(exc).__name__}: {exc}"
            log(f"  {label_prefix} {idx:02d} FAILED ({cid[:8]}): {err_msg[:200]}")
            return _run_helper(
                [
                    "record-error",
                    "--run-dir",
                    str(target_run_dir),
                    "--batch-idx",
                    str(idx),
                    "--error",
                    err_msg[:500],
                    "--model-tag",
                    model_tag,
                    "--conversation-id",
                    cid,
                ]
            )

    phase("Curate Waves")
    waves = [batches[i : i + concurrency] for i in range(0, len(batches), concurrency)]
    for w_idx, wave in enumerate(waves, start=1):
        log(f"Wave {w_idx}/{len(waves)} ({len(wave)} batches)...")
        await parallel(wave, lambda b: _run_batch(b, run_dir, "Batch"))

    summary = _run_helper(["finalize", "--run-dir", str(run_dir)])
    missing = summary.get("still_missing_headwords") or []

    if missing:
        phase("Retry Missing")
        retry_bs = max(4, batch_size // 2)
        retry_run_id = f"{manifest['run_id']}_retry"
        log(f"Retrying {len(missing)} missing headwords at batch_size={retry_bs}: {' '.join(missing[:12])}")
        retry_manifest = _run_helper(
            [
                "prepare",
                "--scope",
                scope,
                "--tier",
                tier,
                "--batch-size",
                str(retry_bs),
                "--run-id",
                retry_run_id,
                "--headwords",
                *missing,
                "--force",
            ]
        )
        retry_dir = Path(retry_manifest["run_dir"])
        retry_batches = retry_manifest["batches"]
        retry_waves = [retry_batches[i : i + concurrency] for i in range(0, len(retry_batches), concurrency)]
        for rw_idx, rwave in enumerate(retry_waves, start=1):
            log(f"Retry wave {rw_idx}/{len(retry_waves)} ({len(rwave)} batches)...")
            await parallel(rwave, lambda b: _run_batch(b, retry_dir, "Retry"))
        retry_summary = _run_helper(["finalize", "--run-dir", str(retry_dir)])
        summary["retry_run_id"] = retry_run_id
        summary["retry_saved_headwords"] = retry_summary["saved_headwords"]
        summary["still_missing_after_retry"] = retry_summary["still_missing_headwords"]

    phase("Finalize")
    log(
        f"Done: saved {summary['saved_headwords']}/{summary['planned_headwords']} headwords "
        f"(retry saved: {summary.get('retry_saved_headwords', 0)}), "
        f"missing={len(summary.get('still_missing_after_retry', summary['still_missing_headwords']))}, "
        f"warnings={summary['warning_count']}, canonical={summary['canonical_lexemes_total']:,}"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
