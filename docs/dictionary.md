# `zwpy` Dictionary Architecture & Enrichment Pipeline

This document describes the design goals, data model, assembly pipeline, and reproducibility conventions for `zwpy`'s reference dictionary (`data/ref.db`).

---

## 1. Design Goals

1. **Learner-first clarity, reference-grade coverage**:
   - Cover the full ~125k CC-CEDICT vocabulary spine for broad tap-lookup and search, while delivering clean, frequency-ordered, learner-grade entries for commonly used modern Mandarin (HSK 3.0 Revised Levels 1–9 plus top non-HSK spoken words).
2. **Unified headword entries in the dictionary; reading-level concepts for SRS**:
   - In the **Dictionary UI**, a written word (`行`, `还`, `发`, `图书馆`) is a single unified entry showing all of its readings together in frequency order — whether you arrived by clicking `行` in text, searching `hai`, searching `huan`, or searching English `"return"`.
   - Underneath in `ref.db` and `user.db`, each reading/Traditional-form pair remains a distinct **lexeme** (`lex:<simp>|<trad>|<canon_pinyin>[#<sense_tag>]`). This keeps HSK 3.0 reading-level flashcards separate (e.g. `还 hái` in HSK 1 vs. `还 huán` in HSK 3), gives each reading its own TTS audio, and preserves Traditional character distinctions losslessly.
3. **Traditional-aware behind the scenes, Simplified-first UX**:
   - Simplified Chinese is the primary learning script, but `ref.db` preserves `(simplified, traditional, pinyin)` on every lexeme so simplified merges (`发` → `發 fā` vs `髮 fà`; `面` → `面` vs `麵`; `干` → `干`/`乾`/`幹`) never lose their underlying identity, Wiktionary joins cleanly on Traditional lemmas, and future Traditional-mode support works naturally.
4. **Structured senses, standardized POS, and example sentences**:
   - Replace flat, unranked CC-CEDICT gloss arrays with structured senses carrying part-of-speech (`pos`), tier (`core` / `secondary` / `rare`), usage tags (`colloquial`, `formal`, `Taiwan`, `figurative`, etc.), optional concise `usage_note`, and natural modern Mandarin example sentences for `core` and `secondary` senses.
5. **100% deterministic, reproducible builds**:
   - `build_ref` never calls external APIs or network endpoints. External raw datasets are downloaded once into git-ignored `raw_data/` via `scripts/fetch_raw_data.py`; LLM-curated outputs are committed as diffable JSONL in `etl_data/`.

---

## 2. Two-Layer Data Model

### Layer 1: Unified Headword (Dictionary View)
- Identified by written `simplified` string (e.g. `还`, `行`, `发`, `地道`).
- Groups all matching `lexemes` rows sorted by `reading_rank` (then `reading_tier`, then frequency).
- Displays `core` and `secondary` readings prominently (showing Traditional form alongside pinyin whenever `traditional != simplified` or multiple Traditional lemmas merge under one Simplified headword), and collapses `rare` readings, `#surname`/`#proper` entries, and archaic Traditional variant stubs (`芲`, `蘤`, `麪`) behind an expandable toggle.

### Layer 2: Reading-Level Lexeme (`ref.lexemes`)
- Primary key: `concept_key = lex:<simp>|<trad>|<canon_pinyin>[#<sense_tag>]` (canonicalized in `zwpy/canon.py`).
- Key enrichment columns on `ref.lexemes`:
  - `senses_json`: Ordered JSON array of structured senses (see schema below).
  - `sense_source`: Internal provenance (`"override" | "curated" | "kaikki" | "cedict"`).
  - `reading_rank`: 1-based frequency rank among all readings sharing the same `simplified` headword (`1` = most common).
  - `reading_tier`: `"core" | "secondary" | "rare"` — indicates how common this reading itself is for the headword.
  - `freq_rank`: Corpus frequency rank (primarily SUBTLEX-CH contextual diversity rank, falling back to `complete.json`).
  - `definitions_json`: Preserved raw CC-CEDICT gloss list (always available as full reference fallback).
- `lexemes_fts` (SQLite FTS5): Indexes `simplified`, `traditional`, `pinyin_plain`, `pinyin_spaced`, `pinyin_num`, `core_glosses`, and `definitions` so English searches prioritize primary meanings over obscure glosses.
- `ref_texts` & `ref_text_tokens`: Materialized sentence corpus populated from curated sense examples during `build_ref`, powering both inline flashcard examples and future sentence-based Listening / `i+1` drills.

---

## 3. Sense Schema & Taxonomies

Each entry in `lexemes.senses_json` has the shape:

```json
{
  "id": "1",
  "pos": "v",
  "gloss": "to spend (time, money)",
  "tier": "core",
  "tags": ["colloquial"],
  "usage_note": "Optional 1-line grammar/collocation note for function words or tricky verbs.",
  "example": {
    "zh": "我花了一个小时做饭。",
    "pinyin": "Wǒ huā le yī gè xiǎoshí zuòfàn.",
    "en": "I spent an hour cooking."
  }
}
```

### Sense Tiers
| Tier | Meaning | Flashcards | Dictionary | Example Sentence |
|---|---|---|---|---|
| `core` | Everyday high-frequency modern Mandarin meaning(s) a learner actively needs | Shown by default | Shown prominently | Yes (Stage C) |
| `secondary` | Real, modern Mandarin meaning(s) encountered in media, articles, or intermediate/advanced use | Behind quick expand | Shown cleanly below `core` | Yes (Stage C) |
| `rare` | Archaic, classical/literary, obscure dialectal, surname-only, or ultra-niche usage | Hidden / reference only | Collapsed under "More" | No |

### Standardized POS Taxonomy
All sources (Kaikki, `hsk30.csv`, Stage B LLM curation) normalize to a single learner-friendly POS set:
`n` (noun), `v` (verb), `adj` (adjective), `adv` (adverb), `mw` (measure word / classifier), `prep` (preposition), `conj` (conjunction), `part` (particle), `pron` (pronoun), `det` (determiner), `num` (numeral), `intj` (interjection), `idiom` (chengyu / idiom), `phr` (set phrase), `affix` (prefix / suffix), `bound` (bound morpheme), `propn` (proper noun).

---

## 4. Multi-Stage Assembly Pipeline

### Raw Data & Committed Artifacts Layout
- `raw_data/` *(git-ignored)*: External upstream datasets downloaded by `scripts/fetch_raw_data.py`:
  - `cedict_ts.u8.gz` — CC-CEDICT (CC-BY-SA 4.0)
  - `makemeahanzi/{dictionary.txt, graphics.txt}` — Make Me a Hanzi
  - `hsk30/{hsk30.csv, hsk30-chars.csv, hsk30-grammar.csv}` — `ivankra/hsk30`
  - `complete-hsk-vocabulary/complete.json` — `drkameleon/complete-hsk-vocabulary`
  - `kaikki/kaikki.org-dictionary-Chinese.jsonl.gz` — English Wiktionary Chinese extract via Kaikki.org (CC-BY-SA 4.0)
  - `subtlex/SUBTLEX-CH-WF` — SUBTLEX-CH subtitle word frequency corpus (Cai & Brysbaert, 2010)
- `etl_data/` *(committed, outside `zwpy/` so `deploy.sh` does not ship build-time JSONL to prod)*:
  - `curated_senses.jsonl` — Stage B grounded LLM sense & reading curations
  - `curated_examples.jsonl` — Stage C validated example sentences for `core` and `secondary` senses
- `zwpy/etl/overrides.py` *(committed)*: Hand-edited overrides that always take highest precedence over LLM and deterministic sources.

### Stage A — Deterministic Kaikki/Wiktionary + SUBTLEX-CH Join (All ~125k Lexemes)
- Implemented in `zwpy/etl/kaikki.py` and `zwpy/etl/frequency.py`, wired into `zwpy/etl/build_ref.py`.
- **Traditional-first join**: Wiktionary hosts full definitions on Traditional lemmas while Simplified entries are mostly `soft-redirect` stubs; Stage A matches `lexeme["traditional"]` first, falling back to `simplified` only for non-variant entries.
- **Primary-reading matching**: Extracts Standard Modern Mandarin `sounds[].zh_pron` (excluding regional dialects, archaic/literary-only readings, and Taiwan-only secondary tone variants when a Mainland primary reading exists) and matches normalized tone-marked pinyin against `lexeme["pinyin_marked"]`.
- **Clean filtering**: Drops non-Mandarin dialect senses (Cantonese, Hokkien/Min Nan, Hakka, Wu, Nanjing, Sichuanese, etc.) and `form_of`/`alt_of` stub glosses; marks `archaic`/`obsolete`/`literary`/`Classical-Chinese`/surname senses as `tier="rare"`; extracts Mandarin classifiers from `(Classifier: ...)`.
- **Frequency ranking**: Ranks words by SUBTLEX-CH **Contextual Diversity (`W-CD`)** (films/shows out of 6,243) with raw `WCount` tie-break, falling back to `complete.json` frequency.
- **Initial reading ranking**: Orders sibling readings of each `simplified` headword by putting HSK-preferred and active non-variant readings first and demoting `#surname`, `#proper`, and archaic variant stubs to `reading_tier="rare"`.

### Stage B — Grounded Offline LLM Sense & Reading Curation (HSK 1–9 + Top Non-HSK)
- Implemented in `zwpy/etl/curation_targets.py`, `zwpy/etl/curate_senses.py`, and `zwpy/etl/validate_curated.py`.
- Targets all HSK 3.0 Revised Levels 1–9 (`10,057` headwords) plus top high-frequency non-HSK everyday words from SUBTLEX-CH (`2,000` headwords, excluding foreign person-name transliterations while keeping countries/cities/holidays) = `12,060` total headwords (`12,568` active lexemes), starting with a 56-word benchmark set (`BENCHMARK_HEADWORDS`) and ordered by HSK level (`L1` → `L7-9` → non-HSK).
- **Headword-grouped input & tiered models**: Sends all active readings of a `simplified` headword together (deduplicating orthographic Traditional doublets while preserving real splits like `面`/`麵`, `发`/`發`/`髮`, `台`/`臺`/`檯`/`颱`, passing `is_chengyu` and `is_separable`, and omitting Stage A's positional tier). Supports `--tier-filter complex|simple` so flagship models (`gemini-4-hydrogen` / `gemini-3.5-flash`) can curate complex single-char/polyphone headwords (`4/request`) while `gemini-3.5-flash-lite` (`500 RPD`) handles straightforward compounds (`20/request`).
- **Free-Tier Quota Guard & campaign resilience**: Tracks exact daily RPD, RPM, TPM, and token counts per `(Pacific Time date, model)` in git-ignored `raw_data/gemini_quota_ledger.json` with `fcntl` file locking, paces within RPM/TPM limits, binary-splits any failing batch down to single headwords with dead-letter logging (`raw_data/curate_senses_failures.jsonl`), and stops cleanly on daily quota exhaustion.
- **High-Throughput AGY Workflow Refinement (`zwpy/etl/agy_curation.py` + `scripts/agy_curate_stage_b_workflow.py`)**: For fast flagship upgrades without waiting on AI Studio's 20 RPD free-tier cap, `scripts/agy_curate_stage_b_workflow.py` runs via Antigravity's `run_workflow` tool, fanning out parallel worker agents (`model="flash"` → `gemini-4-hydrogen-tiered-high`) in resumable waves (default 16 headwords/batch, 8 concurrent workers).
  - **Shared deterministic contract**: `agy_curation.py` reuses `curate_senses.py`'s exact `SYSTEM_INSTRUCTION`, `build_batch_user_prompt()`, dereferenced `BatchCurationResponse` JSON Schema (enforced natively by each worker's `finish` tool AND re-validated via Pydantic on ingest), `validate_batch_response()` post-processing, and `fcntl`-locked `append_curated_records()` / `canonicalize_jsonl()`.
  - **Provenance & reproducibility**: Records written via AGY workers are tagged `"model": "gemini-4-hydrogen-agy"` (with the same `prompt_version`) so model provenance is transparent and filterable, while `curate_senses.py` remains the standalone API pipeline capable of reproducing the entire dictionary from scratch with any Gemini API key.
  - **Post-mortem & debugging artifacts**: Every workflow run persists its full audit trail under git-ignored `raw_data/agy_curation_runs/<run_id>/`:
    - `manifest.json` — run parameters (`scope`, `tier`, `batch_size`, `prompt_version`) and ordered batch headword lists.
    - `schema.json` — exact dereferenced `BatchCurationResponse` JSON Schema passed to workers.
    - `batch_NNN_prompt.txt` & `batch_NNN_result.json` — exact grounded prompt read by each worker and raw structured JSON returned.
    - `results.jsonl` & `summary.json` — per-batch status (`ok`/`partial`/`schema_error`/`worker_error`), missing headwords, validator warnings, and every worker's Antigravity `conversation_id` so follow-on agents can inspect `<appDataDir>/brain/<conversation_id>/.system_generated/logs/transcript.jsonl` for exact token counts, thinking traces, or failure root causes.
  - **Resumable & idempotent**: `prepare` skips any headword whose active readings are already curated by a model in `FLAGSHIP_MODELS` (unless `--force` is passed), and the workflow automatically retries any failed/missing headwords in a smaller half-size batch pass.
- **Automated Quality Gates (`validate_curated.py`)**: Enforces 6 post-curation checks across the full JSONL (cross-reading polyphone gloss bleed detector at Jaccard ≥ 0.50, tier/tag discipline, single-reading `core` check, HSK 1–3 reading-rank sanity, noun/bound-only classifier hygiene, and chengyu `idiom` POS check) and outputs a flagged headword list for surgical flagship re-curation.

### Stage C — Validated Example Sentences (`core` + `secondary`)
- Implemented in `zwpy/etl/curate_examples.py` and validated by `zwpy/etl/validate_curated.py --examples`.
- Generates 1 natural modern Mandarin example sentence (`zh`, `pinyin`, `en`) per `core` and `secondary` sense of curated headwords, constraining vocabulary roughly to the word's HSK level and tracking `sense_gloss` so any Stage B edit automatically marks affected examples stale for regeneration.
- Automated verification ensures target-word presence (including 2- and 3-char separable verbs like `帮…忙`, `开…玩笑`), runs `pypinyin` polyphone checks, and runs `check_pinyin_alignment()` to catch dropped/mismatched syllables live before saving.
- Output persisted as `etl_data/curated_examples.jsonl` and materialized into both `lexemes.senses_json` and `ref_texts` / `ref_text_tokens` during `build_ref` (which also guards on `sense_gloss` equality so old examples left on senses demoted to `rare` never attach to mismatched senses).

---

## 5. Commands

```bash
# 1. Fetch all external raw datasets into raw_data/
uv run python scripts/fetch_raw_data.py

# 2. Run Stage A diagnostic coverage & sample report
uv run python -m zwpy.etl.kaikki --report

# 3. Rebuild data/ref.db and data/hanzi_json/ deterministically
uv run python -m zwpy.etl.build_ref

# 4. Stage B curation status, dry-run, and tiered free-tier runs (quota guarded)
uv run python -m zwpy.etl.curate_senses --status
uv run python -m zwpy.etl.curate_senses --dry-run --scope all
uv run python -m zwpy.etl.curate_senses --list-models
# Tiered campaign: simple compounds on 500-RPD flash-lite, complex/flagged on flagship
uv run python -m zwpy.etl.curate_senses --scope all --tier-filter simple --simple-batch-size 20 --model gemini-3.1-flash-lite --max-rpd 480 --rpm 12
uv run python -m zwpy.etl.curate_senses --scope hsk1-3 --tier-filter complex --complex-batch-size 4 --model gemini-4-hydrogen --max-rpd 19 --rpm 4
uv run python -m zwpy.etl.curate_senses --scope all --tier-filter complex --complex-batch-size 4 --model gemini-3.5-flash-lite --max-rpd 480 --rpm 12

# 4b. High-throughput flagship Stage B status & AGY workflow helper
uv run python -m zwpy.etl.agy_curation status --scope all
# (Then run `scripts/agy_curate_stage_b_workflow.py` via Antigravity `run_workflow`
#  with Args: {"scope": "hsk1-5", "tier": "complex", "batch_size": 16, "concurrency": 8, "model_tier": "flash"})

# 5. Validate Stage B senses & inspect benchmark review table
uv run python -m zwpy.etl.validate_curated --show-benchmark

# 6. Stage C example sentences for all core & secondary senses (stale-sense aware)
uv run python -m zwpy.etl.curate_examples --status
uv run python -m zwpy.etl.curate_examples --dry-run --scope all
uv run python -m zwpy.etl.curate_examples --scope all --batch-size 20 --model gemini-3.1-flash-lite --max-rpd 480 --rpm 12
uv run python -m zwpy.etl.validate_curated --examples

# 7. Rebuild ref.db with Stage B senses + Stage C examples (materialized into ref_texts)
uv run python -m zwpy.etl.build_ref
```

---

## 6. Attribution & Licenses
- **CC-CEDICT**: Creative Commons Attribution-ShareAlike 4.0 (MDBG).
- **Wiktionary / Kaikki.org**: Creative Commons Attribution-ShareAlike 4.0 (`wiktextract` extract from English Wiktionary).
- **SUBTLEX-CH**: Cai, Q., & Brysbaert, M. (2010), *SUBTLEX-CH: Chinese Word and Character Frequencies Based on Film Subtitles*, PLoS ONE.
- **Make Me a Hanzi**: Arphic Public License / LGPL.
