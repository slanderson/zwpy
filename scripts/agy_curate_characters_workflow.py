"""Antigravity `run_workflow` script for Character & Component Anatomy Curation.

Orchestrates parallel worker agents (default `model="flash"` -> Gemini 4 Hydrogen) using
`zwpy.etl.agy_char_curation` for grounded prompt generation, strict Pydantic schema
validation, flock-safe JSONL ingestion, and automatic retry of missing items.

Usage (via `run_workflow` tool):
    ScriptPath: "<workspace>/scripts/agy_curate_characters_workflow.py"
    Args: {
        "stage": "components",       # "components" | "characters"
        "scope": "writing_hsk4",     # benchmark | writing | writing_hsk3 | writing_hsk4 | hsk1-6 | all_hsk
        "batch_size": 25,            # items per worker (25 for components, 20 for characters)
        "concurrency": 8,            # parallel workers per wave
        "model_tier": "flash",       # flash_lite | flash | pro | inherit
        "model_tag": "gemini-4-hydrogen-agy",
        "max_batches": null,
        "items": null,
        "force": false
    }
"""

import json
import subprocess
from pathlib import Path

cfg = args if isinstance(args, dict) else {}
stage = str(cfg.get("stage") or "characters")
scope = str(cfg.get("scope") or "writing_hsk4")
batch_size = int(cfg.get("batch_size") or (25 if stage == "components" else 20))
concurrency = max(1, int(cfg.get("concurrency") or 8))
model_tier = str(cfg.get("model_tier") or "flash")
model_tag = str(cfg.get("model_tag") or "gemini-4-hydrogen-agy")
max_batches = cfg.get("max_batches")
explicit_items = cfg.get("items")
force = bool(cfg.get("force") or False)


def _run_helper(helper_args):
    cmd = ["uv", "run", "python", "-m", "zwpy.etl.agy_char_curation", *helper_args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Helper failed ({' '.join(cmd)}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip().splitlines()[-1])


phase(f"Prepare ({stage})")
prep_args = [
    "prepare",
    "--stage",
    stage,
    "--scope",
    scope,
    "--batch-size",
    str(batch_size),
]
if max_batches is not None:
    prep_args.extend(["--max-batches", str(int(max_batches))])
if explicit_items:
    prep_args.append("--items")
    prep_args.extend([str(x) for x in explicit_items])
if force:
    prep_args.append("--force")

manifest = _run_helper(prep_args)
run_dir = Path(manifest["run_dir"])
schema = json.loads(Path(manifest["schema_path"]).read_text(encoding="utf-8"))
batches = manifest["batches"]

log(
    f"Run {manifest['run_id']} ({stage}): {manifest['planned_items']} items in "
    f"{manifest['planned_batches']} batches (scope={scope}, batch_size={batch_size}, "
    f"concurrency={concurrency}, model={model_tier})"
)
log(f"Artifacts dir: {run_dir}")

if not batches:
    log(f"No remaining {stage} to curate.")
    print(json.dumps({"run_id": manifest["run_id"], "planned_items": 0, "saved_items": 0}))
else:
    top_key = "components" if stage == "components" else "characters"

    async def _run_batch(batch_meta, target_run_dir, label_prefix="Batch"):
        idx = int(batch_meta["batch_idx"])
        item_list = batch_meta["items"]
        preview = " ".join(item_list[:4]) + (f" +{len(item_list) - 4}" if len(item_list) > 4 else "")
        prompt_path = batch_meta["prompt_path"]
        worker_prompt = (
            f"1. Call `read_file` on `{prompt_path}`.\n"
            f"2. Carefully curate ALL {len(item_list)} {stage} listed in that file, "
            f"following EVERY rule, frozen component_id, and enum constraint verbatim.\n"
            f"3. Submit the completed structured object `{{\"{top_key}\": [...]}}` via your `finish` tool.\n"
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
                f"saved={len(ing['items_saved'])}/{len(item_list)} "
                f"({len(ing['warnings'])} warn) cid={cid[:8]}"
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

    phase(f"Curate {stage}")
    waves = [batches[i : i + concurrency] for i in range(0, len(batches), concurrency)]
    for w_idx, wave in enumerate(waves, start=1):
        log(f"Wave {w_idx}/{len(waves)} ({len(wave)} batches)...")
        await parallel(wave, lambda b: _run_batch(b, run_dir, "Batch"))

    summary = _run_helper(["finalize", "--run-dir", str(run_dir)])
    missing = summary.get("still_missing_items") or []

    if missing:
        phase("Retry Missing")
        retry_bs = max(5, batch_size // 2)
        retry_run_id = f"{manifest['run_id']}_retry"
        log(f"Retrying {len(missing)} missing {stage} at batch_size={retry_bs}: {' '.join(missing[:12])}")
        retry_manifest = _run_helper(
            [
                "prepare",
                "--stage",
                stage,
                "--scope",
                scope,
                "--batch-size",
                str(retry_bs),
                "--run-id",
                retry_run_id,
                "--items",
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
        summary["retry_saved_items"] = retry_summary["saved_items"]
        summary["still_missing_after_retry"] = retry_summary["still_missing_items"]
        summary["canonical_total"] = retry_summary["canonical_total"]

    phase("Finalize")
    log(
        f"Done ({stage}): saved {summary['saved_items']}/{summary['planned_items']} "
        f"(retry saved: {summary.get('retry_saved_items', 0)}), "
        f"missing={len(summary.get('still_missing_after_retry', summary['still_missing_items']))}, "
        f"warnings={summary['warning_count']}, canonical={summary['canonical_total']:,}"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
