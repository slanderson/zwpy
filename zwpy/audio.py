"""Pluggable TTS provider writing regenerable .mp3 files to audio_cache/."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from urllib.parse import quote

import edge_tts

from zwpy.config import get_audio_cache_dir

DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"

# Per-(event_loop, asset_key) locks to prevent duplicate concurrent synthesis
# racing on the same .mp3.tmp file during lookahead prefetching.
_SYNTH_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _get_synth_lock(asset_key: str) -> tuple[tuple[int, str], asyncio.Lock]:
    loop_key = (id(asyncio.get_running_loop()), asset_key)
    lock = _SYNTH_LOCKS.get(loop_key)
    if lock is None:
        lock = asyncio.Lock()
        _SYNTH_LOCKS[loop_key] = lock
    return loop_key, lock


class AudioGenerationError(RuntimeError):
    """Raised when TTS synthesis fails (e.g. offline or upstream error)."""


def compute_asset_key(
    text: str,
    voice: str = DEFAULT_VOICE,
    speed: float = 1.0,
) -> str:
    """Deterministic cache key for (text, voice, speed)."""
    raw = f"{voice}|{speed:.2f}|{text.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def build_audio_url(
    text: str,
    voice: str = DEFAULT_VOICE,
    speed: float = 1.0,
) -> str:
    """Build cacheable /api/v1/audio/{asset_key} URL with text fallback for cache misses."""
    key = compute_asset_key(text, voice=voice, speed=speed)
    q_text = quote(text.strip())
    q_voice = quote(voice)
    return f"/api/v1/audio/{key}?text={q_text}&voice={q_voice}&speed={speed:.2f}"


def _speed_to_rate(speed: float) -> str:
    pct = round((speed - 1.0) * 100)
    pct = max(-50, min(100, pct))
    return f"+{pct}%" if pct >= 0 else f"{pct}%"


async def ensure_audio_file_async(
    text: str,
    *,
    voice: str = DEFAULT_VOICE,
    speed: float = 1.0,
    cache_dir: Path | None = None,
) -> Path:
    """Return cached .mp3 path, synthesizing via edge-tts on cache miss."""
    cleaned = text.strip()
    if not cleaned:
        raise AudioGenerationError("Empty text for audio synthesis.")

    out_dir = cache_dir or get_audio_cache_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    key = compute_asset_key(cleaned, voice=voice, speed=speed)
    out_path = out_dir / f"{key}.mp3"
    if out_path.exists() and out_path.stat().st_size > 0:
        return out_path

    loop_key, lock = _get_synth_lock(key)
    try:
        async with lock:
            # Re-check after acquiring lock in case a concurrent request just finished
            if out_path.exists() and out_path.stat().st_size > 0:
                return out_path

            tmp_path = out_dir / f"{key}.mp3.tmp"
            try:
                comm = edge_tts.Communicate(
                    cleaned,
                    voice=voice,
                    rate=_speed_to_rate(speed),
                )
                await comm.save(str(tmp_path))
                if not tmp_path.exists() or tmp_path.stat().st_size == 0:
                    raise AudioGenerationError("TTS provider returned empty audio.")
                tmp_path.replace(out_path)
                return out_path
            except Exception as exc:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                raise AudioGenerationError(f"Failed to synthesize audio: {exc}") from exc
    finally:
        if not lock.locked() and _SYNTH_LOCKS.get(loop_key) is lock:
            _SYNTH_LOCKS.pop(loop_key, None)


def ensure_audio_file(
    text: str,
    *,
    voice: str = DEFAULT_VOICE,
    speed: float = 1.0,
    cache_dir: Path | None = None,
) -> Path:
    """Synchronous wrapper for scripts/tests."""
    return asyncio.run(
        ensure_audio_file_async(text, voice=voice, speed=speed, cache_dir=cache_dir)
    )
