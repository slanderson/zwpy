// @ts-check
import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  openConceptDetail,
  playAudio,
  prefetchAudioUrls,
  showToast,
  strokeFilter,
  strokeTargetChar,
  submitEvent,
} from "../state.js";

const AUDIO_PREFETCH_AHEAD = 4;

/**
 * Tofu-Learn-style guided stroke practice using vendored HanziWriter
 * backed 100% by local /static/hanzi/{char}.json (zero CDN calls).
 */
export function StrokeView() {
  const containerRef = useRef(null);
  const writerRef = useRef(null);
  const lastAutoPlayedRef = useRef("");

  const [trackId, setTrackId] = useState(strokeFilter.value.trackId || "");
  const [stage, setStage] = useState(strokeFilter.value.stage || "");
  const [queue, setQueue] = useState(/** @type {any[]} */ ([]));
  const [queueIdx, setQueueIdx] = useState(0);
  const [currentChar, setCurrentChar] = useState(strokeTargetChar.value || "爱");
  const [charInfo, setCharInfo] = useState(/** @type {any} */ (null));
  const [customInput, setCustomInput] = useState("");
  const [showOutline, setShowOutline] = useState(false);
  const [highlightRadical, setHighlightRadical] = useState(true);
  const [mistakes, setMistakes] = useState(0);
  const [completed, setCompleted] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [startedAt, setStartedAt] = useState(Date.now());

  // Sync external track/stage jumps from TracksView
  useEffect(() => {
    const f = strokeFilter.value;
    if (f.trackId !== trackId) setTrackId(f.trackId);
    if (f.stage !== stage) setStage(f.stage);
  }, [strokeFilter.value]);

  // Load writing queue whenever track/stage filter changes
  useEffect(() => {
    api
      .getSession({ skill: "writing", trackId, stage, limit: 20 })
      .then((res) => {
        const cards = res.cards || [];
        setQueue(cards);
        setQueueIdx(0);
        if (!strokeTargetChar.value && cards.length > 0) {
          setCurrentChar(cards[0].char);
        }
      })
      .catch(() => {});
  }, [trackId, stage]);

  // React to external jumps (e.g. clicking "Practice Stroke" in Dictionary Inspector)
  useEffect(() => {
    if (strokeTargetChar.value) {
      setCurrentChar(strokeTargetChar.value);
    }
  }, [strokeTargetChar.value]);

  // Prefetch next N characters' audio in the writing queue
  useEffect(() => {
    if (!queue.length) return;
    const urls = [];
    for (let i = queueIdx; i < Math.min(queue.length, queueIdx + AUDIO_PREFETCH_AHEAD); i++) {
      if (queue[i]?.audio_url) urls.push(queue[i].audio_url);
    }
    prefetchAudioUrls(urls);
  }, [queue, queueIdx]);

  // Fetch character metadata & auto-play audio on the front of each stroke card
  useEffect(() => {
    if (!currentChar) return;
    let cancelled = false;
    api
      .getConcept(`char:${currentChar}`)
      .then((d) => {
        if (cancelled) return;
        setCharInfo(d);
        if (d?.audio_url && lastAutoPlayedRef.current !== currentChar) {
          lastAutoPlayedRef.current = currentChar;
          playAudio(d.audio_url, { silent: true });
        }
      })
      .catch(() => {
        if (!cancelled) setCharInfo(null);
      });
    return () => {
      cancelled = true;
    };
  }, [currentChar]);

  // Initialize HanziWriter with strict local charDataLoader
  function initWriter(ch, outline = showOutline, radHi = highlightRadical) {
    const el = containerRef.current;
    if (!el) return;
    el.innerHTML = "";
    setMistakes(0);
    setCompleted(false);
    setLoadError("");
    setStartedAt(Date.now());

    const HW = /** @type {any} */ (window).HanziWriter;
    if (!HW) {
      setLoadError("HanziWriter library failed to load.");
      return;
    }

    const size = Math.min(316, Math.floor(el.clientWidth || 300));
    let totalMistakes = 0;

    const writer = HW.create(el, ch, {
      width: size,
      height: size,
      padding: 14,
      showOutline: outline,
      showCharacter: false,
      strokeColor: "#1f242c",
      radicalColor: radHi ? "#b83b2a" : "#1f242c",
      outlineColor: "#d6d0c4",
      drawingColor: "#1f242c",
      drawingWidth: 16,
      showHintAfterMisses: 2,
      highlightOnComplete: true,
      highlightColor: "#16794c",
      charDataLoader: (character, onComplete, onError) => {
        fetch(`/static/hanzi/${encodeURIComponent(character)}.json`)
          .then((r) => {
            if (!r.ok) throw new Error(`No local stroke data for "${character}"`);
            return r.json();
          })
          .then((data) => onComplete(data))
          .catch((err) => {
            setLoadError(err.message);
            if (onError) onError(err);
          });
      },
    });

    writerRef.current = writer;
    writer.quiz({
      onMistake: () => {
        totalMistakes += 1;
        setMistakes(totalMistakes);
      },
      onComplete: async (summary) => {
        const mCount = summary?.totalMistakes ?? totalMistakes;
        setMistakes(mCount);
        setCompleted(true);
        const outcome = mCount === 0 ? "pass_clean" : mCount <= 2 ? "pass" : "pass_hints";
        await submitEvent({
          concept_key: `char:${ch}`,
          skill: "writing",
          event_type: "stroke_quiz",
          prompt_type: outline ? "stroke_guided" : "stroke_blank",
          outcome,
          duration_ms: Math.min(120000, Date.now() - startedAt),
          meta: { mistakes: mCount, show_outline: outline },
        });
        showToast(
          mCount === 0
            ? `Perfect "${ch}"! Logged to writing SRS`
            : `Completed "${ch}" (${mCount} mistake${mCount === 1 ? "" : "s"})`
        );
      },
    });
  }

  useEffect(() => {
    if (currentChar) {
      initWriter(currentChar, showOutline, highlightRadical);
    }
  }, [currentChar, showOutline, highlightRadical]);

  function animateStroke() {
    if (writerRef.current) {
      writerRef.current.animateCharacter();
    }
  }

  function selectQueueChar(index) {
    const item = queue[index];
    if (!item) return;
    setQueueIdx(index);
    strokeTargetChar.value = null;
    if (item.audio_url) {
      // Play inside user gesture handler so iOS Safari allows instant front-of-card audio
      lastAutoPlayedRef.current = item.char;
      playAudio(item.audio_url, { silent: true });
    }
    setCurrentChar(item.char);
  }

  function nextInQueue() {
    if (queue.length > 0) {
      const next = (queueIdx + 1) % queue.length;
      selectQueueChar(next);
    } else {
      initWriter(currentChar, showOutline, highlightRadical);
    }
  }

  function onTryCustom(e) {
    e.preventDefault();
    const match = Array.from(customInput.trim()).find((c) => /[\u4e00-\u9fff]/.test(c));
    if (!match) {
      showToast("Enter a Chinese character");
      return;
    }
    lastAutoPlayedRef.current = "";
    strokeTargetChar.value = match;
    setCurrentChar(match);
    setCustomInput("");
  }

  return html`
    <div class="stroke-layout">
      <div class="panel">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:14px;">
          <div>
            <div style="font-size:20px; font-weight:600; display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
              <span>Stroke Practice</span>
              <span style="color:var(--accent);">${charInfo?.primary_pinyin || ""}</span>
              ${charInfo?.character?.stroke_count &&
              html`<span class="pill">${charInfo.character.stroke_count} strokes</span>`}
              ${stage &&
              html`
                <span class="pill queued">
                  Band ${stage}
                  <button
                    style="border:none; background:none; cursor:pointer; color:inherit; font-weight:700; padding:0 0 0 4px;"
                    onClick=${() => {
                      setTrackId("");
                      setStage("");
                      strokeFilter.value = { trackId: "", stage: "" };
                    }}
                    title="Clear writing band filter"
                  >
                    ×
                  </button>
                </span>
              `}
            </div>
            <div style="font-size:13.5px; color:var(--ink-muted); margin-top:2px;">
              ${charInfo?.character?.etymology?.definition || "Draw strokes in order with mouse, trackpad, or touch"}
            </div>
          </div>

          <form onSubmit=${onTryCustom} style="display:flex; gap:6px;">
            <input
              type="text"
              class="quick-search-input"
              style="width:120px;"
              placeholder="Any char..."
              value=${customInput}
              onInput=${(e) => setCustomInput(e.currentTarget.value)}
            />
            <button class="btn btn-sm" type="submit">Practice</button>
          </form>
        </div>

        <div class="stroke-canvas-box" ref=${containerRef}></div>

        ${loadError &&
        html`<div style="text-align:center; color:var(--accent); margin-top:10px; font-size:13.5px;">${loadError}</div>`}

        <div style="text-align:center; margin-top:12px; font-size:13.5px; color:var(--ink-muted);">
          ${completed
            ? html`<strong style="color:var(--green);">✓ Completed! (${mistakes} mistake${mistakes === 1 ? "" : "s"})</strong>`
            : html`Mistakes: <strong>${mistakes}</strong> · Draw stroke by stroke (hints appear after 2 misses)`}
        </div>

        <div style="display:flex; flex-wrap:wrap; gap:8px; justify-content:center; margin-top:14px;">
          <button class="btn btn-sm" onClick=${animateStroke}>▶ Animate Order</button>
          <button
            class="btn btn-sm"
            onClick=${() => setShowOutline((v) => !v)}
          >
            ${showOutline ? "Hide Outline" : "Show Outline"}
          </button>
          <button
            class="btn btn-sm"
            onClick=${() => setHighlightRadical((v) => !v)}
          >
            ${highlightRadical ? "Radical Color: On" : "Radical Color: Off"}
          </button>
          <button
            class="btn btn-sm"
            onClick=${() => initWriter(currentChar, showOutline, highlightRadical)}
          >
            ↺ Retry
          </button>
          ${charInfo?.audio_url &&
          html`
            <button class="btn btn-sm" onClick=${() => playAudio(charInfo.audio_url)}>
              ▶ Audio
            </button>
          `}
          <button
            class="btn btn-sm"
            onClick=${() => openConceptDetail(`char:${currentChar}`)}
          >
            Inspect
          </button>
          <button class="btn btn-sm btn-primary" onClick=${nextInQueue}>
            Next Character →
          </button>
        </div>
      </div>
    </div>
  `;
}
