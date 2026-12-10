"""Stage B grounded offline LLM sense & reading curation (Gemini Free-Tier safe).

Reads grounded CC-CEDICT + Stage A Kaikki/Wiktionary bundles from `data/ref.db`,
groups all readings of each simplified headword together, and calls Gemini's
structured-output REST API (`responseJsonSchema`) to produce crisp, frequency-
ordered learner senses, standardized POS, and per-reading ranks/tiers.

Key operational safeguards:
- Zero extra third-party dependencies (uses stdlib `urllib.request` + `pydantic`).
- Strict Free-Tier Quota Guard (`raw_data/gemini_quota_ledger.json`) bucketed by
  Pacific Time (`America/Los_Angeles`, matching Gemini's midnight PT RPD reset):
  tracks exact RPD, RPM, TPM, and token usage per model; enforces local caps;
  backs off on transient RPM 429s; stops cleanly on daily quota exhaustion.
- Resumable & atomic: flushes validated entries to `etl_data/curated_senses.jsonl`
  after every batch so staging across multiple quota periods is seamless.

Examples (no API key needed for inspection / dry-run):
    uv run python -m zwpy.etl.curate_senses --status
    uv run python -m zwpy.etl.curate_senses --dry-run --scope all --max-rpd 200
    uv run python -m zwpy.etl.curate_senses --inspect-prompt 花 还 过

Examples (with GEMINI_API_KEY set):
    uv run python -m zwpy.etl.curate_senses --list-models
    uv run python -m zwpy.etl.curate_senses --benchmark --model gemini-2.5-flash
    uv run python -m zwpy.etl.curate_senses --scope hsk1-3 --max-rpd 200 --rpm 8
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError

from zwpy.config import get_etl_data_dir, get_raw_data_dir, get_ref_db_path
from zwpy.etl.curation_targets import (
    HeadwordBundle,
    load_target_headwords,
    partition_into_batches,
)

PROMPT_VERSION = "stage_b_v3"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")

VALID_POS = (
    "n",
    "v",
    "adj",
    "adv",
    "mw",
    "prep",
    "conj",
    "part",
    "pron",
    "det",
    "num",
    "intj",
    "idiom",
    "phr",
    "affix",
    "bound",
    "propn",
)
VALID_TIERS = ("core", "secondary", "rare")
VALID_TAGS = (
    "colloquial",
    "formal",
    "literary",
    "archaic",
    "obsolete",
    "dated",
    "figurative",
    "idiomatic",
    "slang",
    "humorous",
    "euphemistic",
    "derogatory",
    "Taiwan",
    "Mainland",
    "separable",
    "surname",
)

PosLiteral = Literal[
    "n",
    "v",
    "adj",
    "adv",
    "mw",
    "prep",
    "conj",
    "part",
    "pron",
    "det",
    "num",
    "intj",
    "idiom",
    "phr",
    "affix",
    "bound",
    "propn",
]
TierLiteral = Literal["core", "secondary", "rare"]
TagLiteral = Literal[
    "colloquial",
    "formal",
    "literary",
    "archaic",
    "obsolete",
    "dated",
    "figurative",
    "idiomatic",
    "slang",
    "humorous",
    "euphemistic",
    "derogatory",
    "Taiwan",
    "Mainland",
    "separable",
    "surname",
]


# ---------------------------------------------------------------------------
# Strict Pydantic v2 Structured Output Schema
# ---------------------------------------------------------------------------


class CuratedSense(BaseModel):
    id: str = Field(description="Sequential sense id starting at '1'.")
    pos: PosLiteral = Field(description="Standardized learner part of speech.")
    gloss: str = Field(
        min_length=1,
        max_length=120,
        description="Crisp, natural English learner gloss (1-3 synonyms separated by semicolons).",
    )
    tier: TierLiteral = Field(
        description=(
            "'core' = high-frequency everyday modern Mandarin; "
            "'secondary' = real modern usage encountered in media/articles; "
            "'rare' = archaic, literary/classical, obscure, or surname-only."
        )
    )
    tags: list[TagLiteral] = Field(
        default_factory=list,
        description="Optional concise register/usage tags; omit or empty for neutral modern usage.",
    )
    usage_note: str = Field(
        default="",
        max_length=140,
        description=(
            "Optional concise 1-line grammar/collocation note (useful for particles, prepositions, "
            "measure words, separable verbs, or bound morphemes; leave empty for straightforward words)."
        ),
    )


class ReadingCuration(BaseModel):
    concept_key: str = Field(description="Exact concept_key copied verbatim from the input.")
    reading_rank: int = Field(
        ge=1,
        description="1-based frequency rank among all provided readings of this simplified headword.",
    )
    reading_tier: TierLiteral = Field(
        description="Frequency tier of this pronunciation itself for the headword."
    )
    classifiers: list[str] = Field(
        default_factory=list,
        description="Common single-character Mandarin measure words for noun senses, if applicable (e.g. ['朵', '支']).",
    )
    senses: list[CuratedSense] = Field(
        min_length=1,
        max_length=8,
        description="Consolidated, frequency-ordered senses for this exact pronunciation only.",
    )


class HeadwordCuration(BaseModel):
    simplified: str = Field(description="Exact simplified headword copied verbatim from the input.")
    readings: list[ReadingCuration] = Field(min_length=1)


class BatchCurationResponse(BaseModel):
    headwords: list[HeadwordCuration]


def build_dereferenced_json_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """Produce a clean, $ref-free JSON Schema compatible with Gemini's responseJsonSchema."""
    raw = model_cls.model_json_schema()
    defs = raw.get("$defs") or {}

    def _resolve(node: Any) -> Any:
        if isinstance(node, list):
            return [_resolve(x) for x in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref_name = node["$ref"].split("/")[-1]
            return _resolve(defs[ref_name])
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in ("$defs", "title", "default"):
                continue
            out[k] = _resolve(v)
        return out

    return _resolve(raw)


# ---------------------------------------------------------------------------
# Prompt Builder
# ---------------------------------------------------------------------------

SYSTEM_INSTRUCTION = """You are an expert Modern Standard Mandarin (普通话) lexicographer curating a learner's Chinese-English dictionary.

For each simplified headword in the input, you are given ALL of its active readings (each with its exact `concept_key`, Traditional form, pinyin, CC-CEDICT definitions, and Stage A Wiktionary senses when available).

Rules:
1. Ground strictly in the provided entries and standard Modern Mandarin usage. Copy every `concept_key` and `simplified` string VERBATIM. Return EVERY reading provided for each headword — including when two readings share the same `pinyin` with different Traditional characters (e.g. 面/麵, 台/臺/檯/颱, 糊/餬).
2. Partition senses strictly by pronunciation (`pinyin`) and Traditional form (`發` vs `髮`, `面` vs `麵`). Never leak senses from one reading (e.g. `hái`, `guò`, `dōngxi`, `zhī`) into another (`huán`, `guo`, `dōngxī`, `zhǐ`).
3. Rank readings of each headword by everyday Modern Mandarin frequency (`reading_rank`: 1 = most common, 2 = second, ...). Assign `reading_tier` RELATIVE TO THIS HEADWORD (not overall corpus frequency — the primary reading of ANY modern word, including HSK 7–9 words like 诠释, MUST be `core`):
   - `core`: primary or commonly heard/read pronunciation of this headword in everyday modern Mandarin
   - `secondary`: real modern alternate pronunciation of a polyphone, less frequent than #1 (e.g. `dá` dozen, `dōngxī` east & west, `yuè` music)
   - `rare`: archaic, classical/literary-only, obscure, or used only in one rare word (e.g. `héng` in 道行, `dà fū` ancient official)
4. Consolidate redundant sub-senses into crisp, natural learner glosses ordered from MOST FREQUENT everyday meaning first to least frequent:
   - `core`: everyday modern meanings a learner actively needs on flashcards (typically 1–3 senses; e.g. on 花: 1. (n) flower; blossom, 2. (v) to spend (time, money)).
   - `secondary`: real modern meanings commonly encountered in shows/news/intermediate reading (typically 0–3 senses; e.g. on 花: (adj) patterned; blurred; flowery). Use tag `formal` (not `literary`) for common modern formal writing (`书面语`).
   - `rare`: classical/literary (`文言`), archaic, obsolete, dated, or obscure meanings (include at most 1–2 if notable, or omit pure clutter). Any sense tagged `literary`, `archaic`, `obsolete`, or `dated` MUST be `tier: rare` (never `secondary`). Omit redundant "surname ..." senses on common words (surnames are stored separately).
   - Keep total senses per reading concise (1–6 for most words, up to 8 only for extreme polysemes like 打/花/发/老).
   - Every `core` or `secondary` reading MUST have at least 1 `core` sense.
   - If CC-CEDICT only says "variant of X" for a real modern mainland spelling (e.g. 下功夫, 纪录, 复习), give its actual modern meaning rather than repeating "variant of ...".
5. Assign accurate per-sense POS from the allowed enum (`n`, `v`, `adj`, `adv`, `mw`, `prep`, `conj`, `part`, `pron`, `det`, `num`, `intj`, `idiom`, `phr`, `affix`, `bound`, `propn`).
   - Use `idiom` for 4-character idioms (`成语` / when `is_chengyu: true`) and omit redundant `idiomatic` tag when `pos` is `idiom`.
   - Use `bound` when a single character/sense only occurs inside compound words rather than standalone.
6. Add a concise 1-line `usage_note` ONLY when it gives a concrete pattern, grammar rule, learner disambiguation, or common compound example (e.g. "Used for future repetition; contrast with 又", "Changes to bú before a 4th tone", "Used in compounds like 图书馆, 饭馆", "Object can split the verb: 帮他的忙", "Follows verb as resultative complement: 看到, 买到"). Do NOT write generic filler like "A separable verb." when `separable` is already in `tags`, and leave `usage_note` as `""` for straightforward concrete words like 图书馆 or 电脑.
7. Include common single-character Mandarin measure words in `classifiers` for noun readings where helpful (e.g. `["朵", "支"]` for 花). Leave empty `[]` for non-nouns or when none is standard.
8. Keep glosses concise (typically 2–10 words), lowercase unless proper noun/acronym, using semicolons between synonyms (e.g. "to spend (time, money)" or "flower; blossom")."""


def build_batch_user_prompt(batch: list[HeadwordBundle]) -> str:
    """Serialize a batch of HeadwordBundles into a compact, grounded JSON input payload."""
    payload: list[dict[str, Any]] = []
    for hw in batch:
        readings_json: list[dict[str, Any]] = []
        for rd in hw.readings:
            item: dict[str, Any] = {
                "concept_key": rd.concept_key,
                "traditional": rd.traditional,
                "pinyin": rd.pinyin_marked,
                "pinyin_num": rd.pinyin_num,
                "cedict_defs": rd.cedict_defs,
            }
            if rd.kaikki_senses:
                # Omit Stage A's preliminary positional 'tier' so we don't anchor the LLM
                # to Wiktionary's unranked order; preserve real POS, gloss, and usage tags.
                item["wiktionary_senses"] = [
                    {
                        k: s[k]
                        for k in ("pos", "gloss", "tags")
                        if s.get(k)
                    }
                    for s in rd.kaikki_senses
                ]
            if rd.pos:
                item["hint_pos"] = rd.pos
            if rd.classifiers:
                item["hint_classifiers"] = rd.classifiers
            if rd.is_separable:
                item["is_separable"] = True
            if rd.is_chengyu:
                item["is_chengyu"] = True
            if rd.hsk_badges:
                item["hsk"] = rd.hsk_badges
            readings_json.append(item)

        hw_obj: dict[str, Any] = {
            "simplified": hw.simplified,
            "readings": readings_json,
        }
        if hw.hsk_level:
            hw_obj["hsk3_level"] = hw.hsk_level
        if hw.freq_rank is not None:
            hw_obj["subtlex_rank"] = hw.freq_rank
        payload.append(hw_obj)

    return (
        "Curate the following Chinese headwords into the required JSON schema.\n\n"
        + json.dumps({"headwords": payload}, ensure_ascii=False, indent=2)
    )


# ---------------------------------------------------------------------------
# Free-Tier Quota Ledger & Rate Limiter
# ---------------------------------------------------------------------------


def current_pacific_date(now_utc: datetime | None = None) -> str:
    now = now_utc or datetime.now(timezone.utc)
    return now.astimezone(PACIFIC_TZ).strftime("%Y-%m-%d")


def time_until_pacific_midnight(now_utc: datetime | None = None) -> str:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(PACIFIC_TZ)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    delta = tomorrow - now
    hours, rem = divmod(int(delta.total_seconds()), 3600)
    mins = rem // 60
    return f"{hours}h {mins}m (midnight PT)"


class QuotaExhaustedError(RuntimeError):
    """Raised when daily quota (local cap or API daily 429) is reached."""


class TransientServiceError(RuntimeError):
    """Raised when Gemini returns persistent HTTP 5xx / network outage (never binary-split)."""


class BatchContentError(RuntimeError):
    """Raised when a batch fails due to response content/safety/truncation (safe to binary-split)."""


class QuotaLedger:
    """Persistent Pacific-Time daily ledger + sliding-window RPM/TPM limiter."""

    def __init__(
        self,
        ledger_path: Path,
        *,
        model: str,
        max_rpd: int = 200,
        rpm: int = 8,
        tpm: int = 200_000,
    ) -> None:
        self.ledger_path = ledger_path
        self.model = model
        self.max_rpd = max_rpd
        self.rpm = rpm
        self.tpm = tpm
        self._data: dict[str, Any] = self._load()
        self._minute_requests: deque[float] = deque()
        self._minute_tokens: deque[tuple[float, int]] = deque()

    def _load(self) -> dict[str, Any]:
        if self.ledger_path.exists():
            try:
                return json.loads(self.ledger_path.read_text(encoding="utf-8"))
            except Exception:
                return {"days": {}}
        return {"days": {}}

    def _save(self) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.ledger_path.with_suffix(".lock")
        with open(lock_path, "a", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                # Re-merge latest disk state so concurrent runs on different models never clobber each other
                disk = self._load()
                disk_days = disk.setdefault("days", {})
                for day, models_map in self._data.get("days", {}).items():
                    dst_day = disk_days.setdefault(day, {})
                    if self.model in models_map:
                        dst_day[self.model] = models_map[self.model]
                self._data = disk
                tmp = self.ledger_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(self.ledger_path)
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)

    def today_bucket(self, date_str: str | None = None) -> dict[str, Any]:
        day = date_str or current_pacific_date()
        days = self._data.setdefault("days", {})
        day_map = days.setdefault(day, {})
        return day_map.setdefault(
            self.model,
            {
                "requests": 0,
                "prompt_tokens": 0,
                "output_tokens": 0,
                "thoughts_tokens": 0,
                "total_tokens": 0,
                "headwords_curated": 0,
                "lexemes_curated": 0,
                "rate_limit_hits": 0,
                "daily_exhausted": False,
                "last_request_at": None,
            },
        )

    def remaining_rpd(self) -> int:
        b = self.today_bucket()
        return max(0, self.max_rpd - int(b["requests"]))

    def wait_for_slot(self, estimated_tokens: int = 3000) -> None:
        """Enforce RPD, RPM, and TPM limits before issuing a request."""
        b = self.today_bucket()
        if b["requests"] >= self.max_rpd:
            raise QuotaExhaustedError(
                f"Local daily cap reached for {self.model}: "
                f"{b['requests']}/{self.max_rpd} requests today ({current_pacific_date()} PT). "
                f"Resets in {time_until_pacific_midnight()}."
            )

        while True:
            now = time.monotonic()
            cutoff = now - 60.5
            while self._minute_requests and self._minute_requests[0] < cutoff:
                self._minute_requests.popleft()
            while self._minute_tokens and self._minute_tokens[0][0] < cutoff:
                self._minute_tokens.popleft()

            tokens_in_window = sum(t for _, t in self._minute_tokens)
            rpm_wait = 0.0
            tpm_wait = 0.0

            if len(self._minute_requests) >= self.rpm:
                rpm_wait = max(0.2, 60.5 - (now - self._minute_requests[0]))
            if self._minute_tokens and tokens_in_window + estimated_tokens > self.tpm:
                tpm_wait = max(0.2, 60.5 - (now - self._minute_tokens[0][0]))

            sleep_for = max(rpm_wait, tpm_wait)
            if sleep_for > 0:
                print(f"  [quota] pacing {sleep_for:.1f}s to stay within {self.rpm} RPM / {self.tpm:,} TPM...", flush=True)
                time.sleep(sleep_for)
            else:
                break

    def record_success(
        self,
        *,
        prompt_tokens: int,
        output_tokens: int,
        thoughts_tokens: int,
        total_tokens: int,
        headwords: int,
        lexemes: int,
    ) -> None:
        now_m = time.monotonic()
        self._minute_requests.append(now_m)
        self._minute_tokens.append((now_m, max(1, total_tokens)))

        b = self.today_bucket()
        b["requests"] += 1
        b["prompt_tokens"] += prompt_tokens
        b["output_tokens"] += output_tokens
        b["thoughts_tokens"] += thoughts_tokens
        b["total_tokens"] += total_tokens
        b["headwords_curated"] += headwords
        b["lexemes_curated"] += lexemes
        b["daily_exhausted"] = False
        b["last_request_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._save()

    def record_rate_limit(self, *, daily_exhausted: bool = False) -> None:
        self._minute_requests.append(time.monotonic())
        b = self.today_bucket()
        b["rate_limit_hits"] += 1
        if daily_exhausted:
            b["daily_exhausted"] = True
        self._save()


# ---------------------------------------------------------------------------
# Gemini REST API Client (Zero Extra Dependencies)
# ---------------------------------------------------------------------------


DEFAULT_KEY_FILE = Path.home() / ".config" / "zwpy" / "gemini.env"


def _read_key_from_env_file(path: Path) -> str:
    if not path.exists():
        return ""
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            return v.strip().strip('"').strip("'")
    return ""


def _get_api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    if not key.strip():
        key = _read_key_from_env_file(DEFAULT_KEY_FILE)
    if not key.strip():
        raise SystemExit(
            "Missing GEMINI_API_KEY.\n"
            "Either set GEMINI_API_KEY in your shell or save it to ~/.config/zwpy/gemini.env:\n"
            "  mkdir -p ~/.config/zwpy && chmod 700 ~/.config/zwpy\n"
            "  printf 'GEMINI_API_KEY=%s\\n' 'your-key-here' > ~/.config/zwpy/gemini.env\n"
            "  chmod 600 ~/.config/zwpy/gemini.env"
        )
    return key.strip()


def list_gemini_models(api_key: str) -> list[dict[str, Any]]:
    url = f"{GEMINI_API_BASE}/models?pageSize=100"
    req = urllib.request.Request(url, headers={"x-goog-api-key": api_key})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    models = data.get("models") or []
    return [
        m
        for m in models
        if "generateContent" in (m.get("supportedGenerationMethods") or [])
    ]


def _is_daily_quota_error(err_body: str) -> bool:
    low = err_body.lower()
    return any(
        marker in low
        for marker in (
            "perday",
            "per_day",
            "daily",
            "requestsperday",
            "limit: 0",
        )
    )


def call_gemini_structured(
    *,
    api_key: str,
    model: str,
    system_instruction: str,
    user_prompt: str,
    response_schema: dict[str, Any],
    response_model: type[BaseModel] = BatchCurationResponse,
    temperature: float = 0.1,
    max_retries: int = 3,
    server_error_retries: int = 5,
    ledger: QuotaLedger | None = None,
) -> tuple[Any, dict[str, int]]:
    """Call Gemini REST generateContent with strict JSON schema & retry/backoff."""
    model_path = model if model.startswith("models/") else f"models/{model}"
    url = f"{GEMINI_API_BASE}/{model_path}:generateContent"

    body = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
            "responseJsonSchema": response_schema,
        },
    }
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")

    rate_limit_attempts = 0
    server_attempts = 0
    parse_attempts = 0
    while True:
        req = urllib.request.Request(
            url,
            data=encoded,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "x-goog-api-key": api_key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429:
                is_daily = _is_daily_quota_error(err_body)
                if ledger:
                    ledger.record_rate_limit(daily_exhausted=is_daily)
                if is_daily:
                    raise QuotaExhaustedError(
                        f"Gemini daily quota exhausted (HTTP 429) for {model}. "
                        f"Resets in {time_until_pacific_midnight()}.\nDetail: {err_body[:300]}"
                    ) from exc
                rate_limit_attempts += 1
                if rate_limit_attempts >= max_retries:
                    raise QuotaExhaustedError(
                        f"Repeated HTTP 429 rate limits on {model} ({rate_limit_attempts} attempts); "
                        "stopping cleanly so you can resume later."
                    ) from exc
                wait_s = min(65.0, 10.0 * (2 ** (rate_limit_attempts - 1)))
                retry_after = exc.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    wait_s = max(wait_s, float(retry_after))
                print(
                    f"  [429] Transient rate limit (attempt {rate_limit_attempts}/{max_retries}); "
                    f"sleeping {wait_s:.0f}s...",
                    flush=True,
                )
                time.sleep(wait_s)
                continue
            if exc.code in (500, 502, 503, 504):
                server_attempts += 1
                if server_attempts < server_error_retries:
                    wait_s = min(45.0, 10.0 * server_attempts)
                    print(
                        f"  [HTTP {exc.code}] Transient server error "
                        f"(attempt {server_attempts}/{server_error_retries}); retrying in {wait_s:.0f}s...",
                        flush=True,
                    )
                    time.sleep(wait_s)
                    continue
                raise TransientServiceError(
                    f"Gemini HTTP {exc.code} persisted after {server_error_retries} attempts: {err_body[:300]}"
                ) from exc
            raise BatchContentError(f"Gemini HTTP {exc.code}: {err_body[:500]}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            server_attempts += 1
            if server_attempts < server_error_retries:
                wait_s = min(30.0, 5.0 * server_attempts)
                print(
                    f"  [net] {exc} (attempt {server_attempts}/{server_error_retries}); "
                    f"retrying in {wait_s:.0f}s...",
                    flush=True,
                )
                time.sleep(wait_s)
                continue
            raise TransientServiceError(f"Network error persisted after {server_error_retries} attempts: {exc}") from exc

        usage_raw = raw.get("usageMetadata") or {}
        usage = {
            "prompt_tokens": int(usage_raw.get("promptTokenCount") or 0),
            "output_tokens": int(usage_raw.get("candidatesTokenCount") or 0),
            "thoughts_tokens": int(usage_raw.get("thoughtsTokenCount") or 0),
            "total_tokens": int(usage_raw.get("totalTokenCount") or 0),
        }

        candidates = raw.get("candidates") or []
        if not candidates:
            raise BatchContentError(f"Gemini returned no candidates: {json.dumps(raw)[:400]}")
        parts = candidates[0].get("content", {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts).strip()
        if not text:
            finish_reason = candidates[0].get("finishReason")
            raise BatchContentError(f"Gemini returned empty text (finishReason={finish_reason})")

        try:
            parsed = response_model.model_validate_json(text)
            return parsed, usage
        except ValidationError:
            parse_attempts += 1
            if parse_attempts < max_retries:
                print(f"  [parse] Schema validation failed (attempt {parse_attempts}/{max_retries}); retrying...", flush=True)
                time.sleep(2.0)
                continue
            raise


# ---------------------------------------------------------------------------
# Validation & JSONL Persistence
# ---------------------------------------------------------------------------


def validate_batch_response(
    batch: list[HeadwordBundle],
    response: BatchCurationResponse,
    *,
    model: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate structured response strictly against input bundles.

    Returns `(valid_records, warnings)`. Only persists complete headwords where
    every requested `concept_key` was returned verbatim (zero hallucinated keys).
    """
    expected_by_simp: dict[str, set[str]] = {
        hw.simplified: {rd.concept_key for rd in hw.readings} for hw in batch
    }
    returned_by_simp: dict[str, HeadwordCuration] = {}
    warnings: list[str] = []

    for hw_cur in response.headwords:
        if hw_cur.simplified not in expected_by_simp:
            warnings.append(f"Ignored unexpected headword in response: {hw_cur.simplified!r}")
            continue
        returned_by_simp[hw_cur.simplified] = hw_cur

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    records: list[dict[str, Any]] = []

    for hw in batch:
        hw_cur = returned_by_simp.get(hw.simplified)
        if hw_cur is None:
            warnings.append(f"Missing headword in response: {hw.simplified}")
            continue

        expected_keys = expected_by_simp[hw.simplified]
        returned_keys = {rd.concept_key for rd in hw_cur.readings}
        unknown_keys = returned_keys - expected_keys
        missing_keys = expected_keys - returned_keys
        if unknown_keys:
            warnings.append(f"{hw.simplified}: hallucinated concept_key(s) {sorted(unknown_keys)}; skipping headword")
            continue
        if missing_keys:
            warnings.append(f"{hw.simplified}: missing concept_key(s) {sorted(missing_keys)}; skipping headword")
            continue

        # Ensure deterministic reading_rank 1..N sorted by model's reading_rank
        ordered_readings = sorted(hw_cur.readings, key=lambda r: (r.reading_rank, r.concept_key))
        hw_records: list[dict[str, Any]] = []
        hw_ok = True
        for rank_idx, rd in enumerate(ordered_readings, start=1):
            clean_senses: list[dict[str, Any]] = []
            seen_glosses: set[str] = set()
            for s in rd.senses:
                gloss = s.gloss.strip()
                if not gloss:
                    continue
                dk = (s.pos, gloss.lower())
                if dk in seen_glosses:
                    continue
                seen_glosses.add(dk)
                sense_obj: dict[str, Any] = {
                    "id": str(len(clean_senses) + 1),
                    "pos": s.pos,
                    "gloss": gloss,
                    "tier": s.tier,
                }
                clean_tags = list(dict.fromkeys(s.tags))
                if s.pos == "idiom" and "idiomatic" in clean_tags:
                    clean_tags = [t for t in clean_tags if t != "idiomatic"]
                # Demote classical/archaic/obsolete/dated senses from secondary -> rare
                if sense_obj["tier"] == "secondary" and (
                    set(clean_tags) & {"literary", "archaic", "obsolete", "dated"}
                ):
                    sense_obj["tier"] = "rare"
                if clean_tags:
                    sense_obj["tags"] = clean_tags
                note_clean = s.usage_note.strip()
                if note_clean and note_clean.lower() not in ("a separable verb.", "separable verb."):
                    sense_obj["usage_note"] = note_clean
                clean_senses.append(sense_obj)

            if not clean_senses:
                warnings.append(f"{rd.concept_key}: no valid senses returned; skipping headword")
                hw_ok = False
                break

            # Stable-sort senses by tier so core always precedes secondary, then rare
            tier_rank = {"core": 0, "secondary": 1, "rare": 2}
            clean_senses.sort(key=lambda s: tier_rank.get(s["tier"], 2))
            for new_idx, s in enumerate(clean_senses, start=1):
                s["id"] = str(new_idx)

            reading_tier = rd.reading_tier
            # If every sense is rare (e.g. classical/archaic-only reading like 便宜 biàn yí
            # or 生意 shēng yì), demote reading_tier to 'rare' rather than re-promoting a
            # literary sense to 'core'.
            if all(s["tier"] == "rare" for s in clean_senses):
                reading_tier = "rare"
            else:
                # Single-reading modern headwords (e.g. HSK 7-9 诠释, 离谱儿) are always 'core'
                if len(ordered_readings) == 1 and reading_tier == "secondary":
                    reading_tier = "core"
                if reading_tier != "rare" and not any(s["tier"] == "core" for s in clean_senses):
                    clean_senses[0]["tier"] = "core"

            pos_list = list(
                dict.fromkeys(
                    s["pos"] for s in clean_senses if s["tier"] != "rare" and s["pos"]
                )
            )
            dominant_pos = "/".join(pos_list[:2]) or clean_senses[0]["pos"]

            has_noun_sense = any(
                s["tier"] != "rare" and s["pos"] in ("n", "propn", "bound") for s in clean_senses
            )
            clean_cl = (
                [c.strip() for c in rd.classifiers if len(c.strip()) == 1]
                if has_noun_sense
                else []
            )
            rec: dict[str, Any] = {
                "concept_key": rd.concept_key,
                "simplified": hw.simplified,
                "reading_rank": rank_idx,
                "reading_tier": reading_tier,
                "pos": dominant_pos,
                "senses": clean_senses,
                "model": model,
                "prompt_version": PROMPT_VERSION,
                "curated_at": now_iso,
            }
            if clean_cl:
                rec["classifiers"] = list(dict.fromkeys(clean_cl))
            hw_records.append(rec)

        if hw_ok:
            records.extend(hw_records)

    return records, warnings


def load_existing_curated_keys(jsonl_path: Path) -> dict[str, dict[str, Any]]:
    if not jsonl_path.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            ck = obj.get("concept_key")
            if ck:
                out[ck] = obj
    return out


def append_curated_records(jsonl_path: Path, records: list[dict[str, Any]]) -> None:
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = jsonl_path.with_suffix(".lock")
    with open(lock_path, "a", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            with open(jsonl_path, "a", encoding="utf-8") as f:
                for rec in records:
                    f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
                f.flush()
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def append_failed_headword(failures_path: Path, simplified: str, reason: str, model: str) -> None:
    failures_path.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "simplified": simplified,
        "reason": reason[:400],
        "model": model,
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with open(failures_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()


def canonicalize_jsonl(jsonl_path: Path) -> int:
    """Deduplicate (keeping latest entry per concept_key) and sort JSONL deterministically."""
    lock_path = jsonl_path.with_suffix(".lock")
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            existing = load_existing_curated_keys(jsonl_path)
            tmp = jsonl_path.with_suffix(".jsonl.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                for ck in sorted(existing):
                    f.write(json.dumps(existing[ck], ensure_ascii=False, separators=(",", ":")) + "\n")
            tmp.replace(jsonl_path)
            return len(existing)
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# CLI & Status / Dry-Run Reporting
# ---------------------------------------------------------------------------


def _filter_remaining_bundles(
    bundles: list[HeadwordBundle],
    existing: dict[str, dict[str, Any]],
    *,
    force: bool = False,
) -> list[HeadwordBundle]:
    if force:
        return bundles
    remaining: list[HeadwordBundle] = []
    for hw in bundles:
        if all(rd.concept_key in existing for rd in hw.readings):
            continue
        remaining.append(hw)
    return remaining


def print_status(
    *,
    ref_db_path: Path,
    jsonl_path: Path,
    ledger: QuotaLedger,
    scope: str,
    non_hsk_limit: int,
    complex_batch_size: int,
    simple_batch_size: int,
) -> None:
    bundles = load_target_headwords(ref_db_path, scope=scope, non_hsk_limit=non_hsk_limit)
    existing = load_existing_curated_keys(jsonl_path)
    remaining = _filter_remaining_bundles(bundles, existing)
    batches = partition_into_batches(
        remaining,
        complex_batch_size=complex_batch_size,
        simple_batch_size=simple_batch_size,
    )

    total_lexemes = sum(len(hw.readings) for hw in bundles)
    rem_lexemes = sum(len(hw.readings) for hw in remaining)
    complex_n = sum(1 for hw in remaining if hw.is_complex)
    simple_n = len(remaining) - complex_n

    # Breakdown by HSK level
    by_level: dict[str, list[int]] = {}
    for hw in bundles:
        lbl = f"HSK3-L{hw.hsk_level}" if hw.hsk_level else "Non-HSK (SUBTLEX)"
        cur = by_level.setdefault(lbl, [0, 0])
        cur[0] += 1
        if all(rd.concept_key in existing for rd in hw.readings):
            cur[1] += 1

    print(f"=== Stage B Curation Status (scope={scope}, non_hsk_limit={non_hsk_limit}) ===")
    print(f"  Output JSONL: {jsonl_path} ({len(existing):,} curated lexemes)")
    print(f"  Target headwords: {len(bundles):,} ({total_lexemes:,} active lexemes)")
    print(f"  Remaining headwords: {len(remaining):,} ({rem_lexemes:,} lexemes) [complex={complex_n:,}, simple={simple_n:,}]")
    print(
        f"  Estimated API requests remaining: {len(batches):,} "
        f"(complex_batch={complex_batch_size}, simple_batch={simple_batch_size})"
    )
    if batches and ledger.max_rpd > 0:
        days = (len(batches) + ledger.max_rpd - 1) // ledger.max_rpd
        print(f"  Estimated quota days at {ledger.max_rpd} RPD cap: ~{days} day(s)")

    print("\n  Progress by band:")
    for lbl in ["HSK3-L1", "HSK3-L2", "HSK3-L3", "HSK3-L4", "HSK3-L5", "HSK3-L6", "HSK3-L7-9", "Non-HSK (SUBTLEX)"]:
        if lbl in by_level:
            tot, done = by_level[lbl]
            pct = done * 100.0 / max(1, tot)
            print(f"    {lbl:18} {done:5,} / {tot:5,} ({pct:5.1f}%)")

    day = current_pacific_date()
    b = ledger.today_bucket(day)
    print(f"\n=== Gemini Quota Ledger ({day} PT, model={ledger.model}) ===")
    print(f"  Requests used today: {b['requests']:,} / {ledger.max_rpd:,} (remaining: {ledger.remaining_rpd():,})")
    print(
        f"  Tokens used today:   {b['total_tokens']:,} "
        f"(prompt={b['prompt_tokens']:,}, output={b['output_tokens']:,}, thoughts={b['thoughts_tokens']:,})"
    )
    print(f"  Curated today:       {b['headwords_curated']:,} headwords ({b['lexemes_curated']:,} lexemes)")
    print(f"  Rate-limit 429s:     {b['rate_limit_hits']} (daily_exhausted={b['daily_exhausted']})")
    print(f"  Next PT reset in:    {time_until_pacific_midnight()}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage B grounded Gemini sense & reading curation.")
    parser.add_argument("--ref-db", type=Path, default=None)
    parser.add_argument("--out-jsonl", type=Path, default=None)
    parser.add_argument("--ledger", type=Path, default=None)
    parser.add_argument(
        "--scope",
        choices=("benchmark", "hsk1-3", "hsk1-5", "hsk1-6", "hsk1-9", "all"),
        default="all",
    )
    parser.add_argument("--benchmark", action="store_true", help="Shortcut for --scope benchmark")
    parser.add_argument("--headwords", nargs="+", default=None, help="Curate specific simplified headword(s)")
    parser.add_argument("--non-hsk-limit", type=int, default=2000)
    parser.add_argument(
        "--tier-filter",
        choices=("all", "complex", "simple"),
        default="all",
        help="Run only 'complex' (single-char/polyphone -> e.g. gemini-4-hydrogen) or 'simple' (compounds -> e.g. gemini-3.5-flash-lite)",
    )
    parser.add_argument("--complex-batch-size", type=int, default=4)
    parser.add_argument("--simple-batch-size", type=int, default=20)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--max-rpd", type=int, default=480, help="Conservative daily request cap (PT day)")
    parser.add_argument("--rpm", type=int, default=12, help="Conservative requests-per-minute cap")
    parser.add_argument("--tpm", type=int, default=200_000, help="Conservative tokens-per-minute cap")
    parser.add_argument("--max-requests", type=int, default=None, help="Hard cap on requests for this run")
    parser.add_argument("--force", action="store_true", help="Re-curate even if already in JSONL")
    parser.add_argument("--status", action="store_true", help="Show progress & quota ledger without calling API")
    parser.add_argument("--dry-run", action="store_true", help="Show planned batches without calling API")
    parser.add_argument("--inspect-prompt", nargs="+", default=None, help="Print grounded prompt for headword(s)")
    parser.add_argument("--list-models", action="store_true", help="List available Gemini models for your API key")
    parser.add_argument("--canonicalize-jsonl", action="store_true", help="Sort & deduplicate curated_senses.jsonl")
    args = parser.parse_args(argv)

    ref_db_path = args.ref_db or get_ref_db_path()
    jsonl_path = args.out_jsonl or (get_etl_data_dir() / "curated_senses.jsonl")
    ledger_path = args.ledger or (get_raw_data_dir() / "gemini_quota_ledger.json")
    scope = "benchmark" if args.benchmark else args.scope

    if args.canonicalize_jsonl:
        n = canonicalize_jsonl(jsonl_path)
        print(f"Canonicalized {jsonl_path}: {n:,} unique concept_keys.")
        return 0

    if args.list_models:
        api_key = _get_api_key()
        models = list_gemini_models(api_key)
        print(f"Available generateContent models ({len(models)}):")
        for m in models:
            name = m.get("name", "").replace("models/", "")
            disp = m.get("displayName", "")
            in_lim = m.get("inputTokenLimit")
            out_lim = m.get("outputTokenLimit")
            print(f"  {name:35} {disp:32} in={in_lim} out={out_lim}")
        return 0

    if args.inspect_prompt:
        bundles = load_target_headwords(ref_db_path, only_headwords=args.inspect_prompt)
        print("=== SYSTEM INSTRUCTION ===")
        print(SYSTEM_INSTRUCTION)
        print("\n=== USER PROMPT ===")
        print(build_batch_user_prompt(bundles))
        return 0

    ledger = QuotaLedger(
        ledger_path,
        model=args.model,
        max_rpd=args.max_rpd,
        rpm=args.rpm,
        tpm=args.tpm,
    )

    if args.status:
        print_status(
            ref_db_path=ref_db_path,
            jsonl_path=jsonl_path,
            ledger=ledger,
            scope=scope,
            non_hsk_limit=args.non_hsk_limit,
            complex_batch_size=args.complex_batch_size,
            simple_batch_size=args.simple_batch_size,
        )
        return 0

    bundles = load_target_headwords(
        ref_db_path,
        scope=scope,
        non_hsk_limit=args.non_hsk_limit,
        only_headwords=args.headwords,
    )
    if args.tier_filter == "complex":
        bundles = [b for b in bundles if b.is_complex]
    elif args.tier_filter == "simple":
        bundles = [b for b in bundles if not b.is_complex]
    existing = load_existing_curated_keys(jsonl_path)
    remaining = _filter_remaining_bundles(bundles, existing, force=args.force)
    batches = partition_into_batches(
        remaining,
        complex_batch_size=args.complex_batch_size,
        simple_batch_size=args.simple_batch_size,
    )

    if args.dry_run:
        print_status(
            ref_db_path=ref_db_path,
            jsonl_path=jsonl_path,
            ledger=ledger,
            scope=scope,
            non_hsk_limit=args.non_hsk_limit,
            complex_batch_size=args.complex_batch_size,
            simple_batch_size=args.simple_batch_size,
        )
        print(f"\nFirst 5 planned batches (out of {len(batches):,}):")
        for idx, b in enumerate(batches[:5], start=1):
            words = ", ".join(f"{hw.simplified}({len(hw.readings)}r)" for hw in b)
            est_chars = len(build_batch_user_prompt(b))
            print(f"  Batch {idx}: [{len(b)} hw, ~{est_chars // 3:,} prompt tok] {words}")
        return 0

    if not batches:
        print(f"Nothing left to curate for scope={scope}!")
        return 0

    api_key = _get_api_key()
    schema = build_dereferenced_json_schema(BatchCurationResponse)
    failures_path = get_raw_data_dir() / "curate_senses_failures.jsonl"

    run_requests = 0
    run_headwords = 0
    run_lexemes = 0
    run_tokens = 0
    run_failures = 0

    print(
        f"Starting Stage B curation: {len(remaining):,} headwords in {len(batches):,} batches "
        f"(model={args.model}, max_rpd={args.max_rpd}, rpm={args.rpm}, remaining_today={ledger.remaining_rpd()})"
    )

    pending_queue: deque[list[HeadwordBundle]] = deque(batches)
    total_initial = len(batches)
    completed_batches = 0

    try:
        while pending_queue:
            if args.max_requests is not None and run_requests >= args.max_requests:
                print(f"\nReached --max-requests={args.max_requests} cap. Stopping cleanly.")
                break

            batch = pending_queue.popleft()
            prompt = build_batch_user_prompt(batch)
            est_tokens = max(1500, (len(SYSTEM_INSTRUCTION) + len(prompt)) // 3 + 1200)
            ledger.wait_for_slot(estimated_tokens=est_tokens)

            words_preview = ", ".join(hw.simplified for hw in batch[:6])
            if len(batch) > 6:
                words_preview += f", ... (+{len(batch) - 6})"
            print(
                f"[{completed_batches + 1}/{total_initial}] Curating {len(batch)} headwords: {words_preview} ...",
                flush=True,
            )
            try:
                parsed, usage = call_gemini_structured(
                    api_key=api_key,
                    model=args.model,
                    system_instruction=SYSTEM_INSTRUCTION,
                    user_prompt=prompt,
                    response_schema=schema,
                    ledger=ledger,
                )
            except (QuotaExhaustedError, TransientServiceError):
                raise
            except (BatchContentError, ValidationError) as exc:
                # Resilient binary-split isolation ONLY for content/schema/safety errors
                if len(batch) > 1:
                    mid = len(batch) // 2
                    print(
                        f"  [split] Batch failed ({exc}); splitting {len(batch)} -> {mid} + {len(batch) - mid}",
                        file=sys.stderr,
                        flush=True,
                    )
                    pending_queue.appendleft(batch[mid:])
                    pending_queue.appendleft(batch[:mid])
                    continue
                failed_w = batch[0].simplified
                print(
                    f"  [dead-letter] Single headword '{failed_w}' failed ({exc}); logged to {failures_path.name}",
                    file=sys.stderr,
                    flush=True,
                )
                append_failed_headword(failures_path, failed_w, str(exc), args.model)
                run_failures += 1
                completed_batches += 1
                continue

            records, warnings = validate_batch_response(batch, parsed, model=args.model)
            for w in warnings:
                print(f"  [warn] {w}", file=sys.stderr)

            if records:
                append_curated_records(jsonl_path, records)

            curated_simps = len({r["simplified"] for r in records})
            ledger.record_success(
                prompt_tokens=usage["prompt_tokens"],
                output_tokens=usage["output_tokens"],
                thoughts_tokens=usage["thoughts_tokens"],
                total_tokens=usage["total_tokens"],
                headwords=curated_simps,
                lexemes=len(records),
            )
            run_requests += 1
            run_headwords += curated_simps
            run_lexemes += len(records)
            run_tokens += usage["total_tokens"]
            completed_batches += 1

            print(
                f"  -> saved {len(records)} lexemes ({curated_simps}/{len(batch)} hw) | "
                f"tok={usage['total_tokens']:,} (in={usage['prompt_tokens']:,}, out={usage['output_tokens']:,}) | "
                f"today={ledger.today_bucket()['requests']}/{args.max_rpd}",
                flush=True,
            )

    except QuotaExhaustedError as exc:
        print(f"\n[quota stop] {exc}")
        print("All completed batches are saved. Re-run the exact same command after quota resets to resume.")
    except TransientServiceError as exc:
        print(f"\n[service unavailable] {exc}")
        print("Model is experiencing high demand (HTTP 503). All completed batches are saved; retry later or switch model.")
    except KeyboardInterrupt:
        print("\n[interrupted] Stopped cleanly; all completed batches are saved.")

    if jsonl_path.exists():
        canonicalize_jsonl(jsonl_path)

    print(
        f"\nRun summary: {run_requests} requests, {run_headwords} headwords, "
        f"{run_lexemes} lexemes, {run_tokens:,} total tokens, {run_failures} dead-letter failures."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
