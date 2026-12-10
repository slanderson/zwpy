// @ts-check
import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  getLiveState,
  openWordDetail,
  playAudio,
  showToast,
  strokeFilter,
  strokeTargetChar,
} from "../state.js";
import { formatCountdown, useSessionQueue } from "../useSessionQueue.js";
import { StatusPill } from "./StatusPill.js";

/**
 * Guided stroke practice using vendored HanziWriter backed 100% by local
 * /static/hanzi/{char}.json (zero CDN calls), sharing unified SRS session
 * mechanics with StudyView.
 */
export function StrokeView() {
  const skill = "writing";
  const containerRef = useRef(null);
  const writerRef = useRef(null);
  const lastAutoPlayedRef = useRef("");
  const highlightRadicalRef = useRef(true);

  const [trackId, setTrackId] = useState(strokeFilter.value.trackId || "");
  const [stage, setStage] = useState(strokeFilter.value.stage || "");
  const [freeChar, setFreeChar] = useState(/** @type {string | null} */ (strokeTargetChar.value));
  const [freeCharInfo, setFreeCharInfo] = useState(/** @type {any} */ (null));
  const [customInput, setCustomInput] = useState("");
  const [showOutline, setShowOutline] = useState(false);
  const [usedOutline, setUsedOutline] = useState(false);
  const [highlightRadical, setHighlightRadical] = useState(true);
  const [mistakes, setMistakes] = useState(0);
  const [completed, setCompleted] = useState(false);
  const [showMoreActions, setShowMoreActions] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [retrySeq, setRetrySeq] = useState(0);

  // Sync external filter or single-char jumps (e.g. "Write X" from StudyView / Dictionary)
  useEffect(() => {
    const f = strokeFilter.value;
    if (f.trackId !== trackId) setTrackId(f.trackId);
    if (f.stage !== stage) setStage(f.stage);
  }, [strokeFilter.value]);

  useEffect(() => {
    if (strokeTargetChar.value) {
      setFreeChar(strokeTargetChar.value);
    }
  }, [strokeTargetChar.value]);

  const session = useSessionQueue({
    skill,
    eventType: "stroke_quiz",
    trackId,
    stage,
    onCardAdvance: (nextCard, { fromUserGesture }) => {
      setShowOutline(false);
      setUsedOutline(false);
      setCompleted(false);
      setShowMoreActions(false);
      setMistakes(0);
      if (nextCard?.audio_url) {
        lastAutoPlayedRef.current = `${nextCard.char}:${Date.now()}`;
        playAudio(nextCard.audio_url, { silent: !fromUserGesture });
      }
    },
  });

  const {
    card,
    activeEntry,
    learningQueue,
    completedToday,
    dueRemaining,
    learningRemaining,
    newRemaining,
    canSkip,
    showFamiliarButton,
    loading,
    undoStack,
    nextLearningWaitMs,
    gradeCard,
    skipCard,
    undoLast,
    reviewNextLearningEarly,
  } = session;

  const isFreePractice = Boolean(freeChar);
  const currentChar = isFreePractice ? freeChar : card?.char || null;
  const activeAudioUrl = isFreePractice ? freeCharInfo?.audio_url : card?.audio_url;
  const activePinyin = isFreePractice
    ? freeCharInfo?.primary_pinyin || ""
    : card?.pinyin_marked || "";
  const activeStrokeCount = isFreePractice
    ? freeCharInfo?.character?.stroke_count
    : card?.stroke_count;
  const activeDefinition = isFreePractice
    ? freeCharInfo?.character?.etymology?.definition || ""
    : card?.definition || card?.etymology?.definition || "";

  // Fetch metadata in Free Practice mode (session cards already include metadata + audio_url)
  useEffect(() => {
    if (!freeChar) {
      setFreeCharInfo(null);
      return;
    }
    let cancelled = false;
    api
      .getConcept(`char:${freeChar}`)
      .then((d) => {
        if (cancelled) return;
        setFreeCharInfo(d);
        if (d?.audio_url) {
          playAudio(d.audio_url, { silent: true });
        }
      })
      .catch(() => {
        if (!cancelled) setFreeCharInfo(null);
      });
    return () => {
      cancelled = true;
    };
  }, [freeChar]);

  // Auto-play audio on the front of the initial session card
  useEffect(() => {
    if (isFreePractice || !card?.audio_url) return;
    if (lastAutoPlayedRef.current.startsWith(`${card.char}:`)) return;
    lastAutoPlayedRef.current = `${card.char}:init`;
    playAudio(card.audio_url, { silent: true });
  }, [isFreePractice, card?.concept_key, card?.audio_url]);

  // Reset per-card drawing flags when switching cards
  useEffect(() => {
    setShowOutline(false);
    setUsedOutline(false);
    setCompleted(false);
    setShowMoreActions(false);
    setMistakes(0);
  }, [currentChar, activeEntry?.source]);

  // Initialize HanziWriter with strict local charDataLoader
  useEffect(() => {
    const el = containerRef.current;
    if (!el || !currentChar) return;
    el.innerHTML = "";
    setMistakes(0);
    setCompleted(false);
    setLoadError("");

    const HW = /** @type {any} */ (window).HanziWriter;
    if (!HW) {
      setLoadError("HanziWriter library failed to load.");
      return;
    }

    const size = Math.min(316, Math.floor(el.clientWidth || 300));
    let totalMistakes = 0;

    const writer = HW.create(el, currentChar, {
      width: size,
      height: size,
      padding: 14,
      showOutline: false,
      showCharacter: false,
      strokeColor: "#1f242c",
      radicalColor: highlightRadicalRef.current ? "#b83b2a" : "#1f242c",
      outlineColor: "#d6d0c4",
      drawingColor: "#1f242c",
      drawingWidth: 16,
      leniency: 1.35,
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
      onComplete: (summary) => {
        const mCount = summary?.totalMistakes ?? totalMistakes;
        setMistakes(mCount);
        setCompleted(true);
      },
    });
  }, [currentChar, retrySeq]);

  function toggleOutline() {
    setShowOutline((prev) => {
      const next = !prev;
      if (next) {
        setUsedOutline(true);
        if (writerRef.current) writerRef.current.showOutline();
      } else if (writerRef.current) {
        writerRef.current.hideOutline();
      }
      return next;
    });
  }

  function toggleRadicalColor() {
    setHighlightRadical((prev) => {
      const next = !prev;
      highlightRadicalRef.current = next;
      if (writerRef.current && typeof writerRef.current.updateColor === "function") {
        writerRef.current.updateColor("radicalColor", next ? "#b83b2a" : "#1f242c");
      }
      return next;
    });
  }

  function animateStroke() {
    if (writerRef.current) {
      setUsedOutline(true);
      writerRef.current.animateCharacter();
    }
  }

  function onTryCustom(e) {
    e.preventDefault();
    const match = Array.from(customInput.trim()).find((c) => /[\u4e00-\u9fff]/.test(c));
    if (!match) {
      showToast("Enter a Chinese character");
      return;
    }
    strokeTargetChar.value = match;
    setFreeChar(match);
    setCustomInput("");
  }

  function exitFreePractice() {
    strokeTargetChar.value = null;
    setFreeChar(null);
    lastAutoPlayedRef.current = "";
  }

  const suggestedGrade =
    usedOutline || mistakes >= 3 ? "hard" : mistakes === 0 ? "easy" : "good";

  function submitStrokeGrade(outcome) {
    return gradeCard(outcome, {
      promptType: usedOutline ? "stroke_guided" : "stroke_blank",
      meta: { mistakes, used_outline: usedOutline },
    });
  }

  // Mac Desktop keyboard shortcuts (matching StudyView)
  useEffect(() => {
    if (isFreePractice) return;
    function onKeyDown(e) {
      const tag = e.target?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;

      if (e.key === "r" || e.key === "R") {
        if (activeAudioUrl) {
          e.preventDefault();
          playAudio(activeAudioUrl);
        }
      } else if (e.key === "z" || e.key === "Z") {
        e.preventDefault();
        undoLast();
      } else if (e.key === "s" || e.key === "S") {
        if (card && canSkip) {
          e.preventDefault();
          skipCard();
        }
      } else if (card) {
        if ((e.key === "f" || e.key === "F") && showFamiliarButton) {
          e.preventDefault();
          submitStrokeGrade("familiar");
        } else if (e.key === "k" || e.key === "K") {
          e.preventDefault();
          submitStrokeGrade("retired");
        } else if (completed) {
          if (e.key === "1") submitStrokeGrade("again");
          else if (e.key === "2") submitStrokeGrade("hard");
          else if (e.key === "3") submitStrokeGrade("good");
          else if (e.key === "4") submitStrokeGrade("easy");
          else if (e.code === "Enter" || e.code === "Space") {
            e.preventDefault();
            submitStrokeGrade(suggestedGrade);
          }
        }
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    isFreePractice,
    card,
    completed,
    canSkip,
    showFamiliarButton,
    activeAudioUrl,
    suggestedGrade,
    mistakes,
    usedOutline,
    undoStack,
    gradeCard,
    skipCard,
  ]);

  const liveState =
    !isFreePractice && card ? getLiveState(card.concept_key, skill, card.state) : null;
  const previews = !isFreePractice ? card?.button_previews || null : null;
  const isEarlyGraduate = Boolean(
    previews?.is_learning && previews?.easy?.graduates && !previews?.good?.graduates
  );

  return html`
    <div class="stroke-layout">
      <div class="study-toolbar" style="margin-bottom:0;">
        <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
          <strong style="font-size:15px;">Stroke Practice</strong>
          ${stage &&
          !isFreePractice &&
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
          ${isFreePractice &&
          html`
            <span class="pill refresh">Free Practice</span>
            <button class="btn btn-sm" onClick=${exitFreePractice}>
              ← Back to Session
            </button>
          `}
        </div>

        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
          ${!isFreePractice &&
          !loading &&
          html`
            <div class="stat-pills">
              <span class="pill">Due: ${dueRemaining}</span>
              ${learningRemaining > 0 &&
              html`<span class="pill learning">Learning: ${learningRemaining}</span>`}
              <span class="pill queued">New: ${newRemaining}</span>
              <span class="pill">Today: ${completedToday}</span>
            </div>
          `}
          <form onSubmit=${onTryCustom} style="display:flex; gap:6px;">
            <input
              type="text"
              class="quick-search-input"
              style="width:108px; padding:5px 9px; font-size:13px;"
              placeholder="Any char..."
              value=${customInput}
              onInput=${(e) => setCustomInput(e.currentTarget.value)}
            />
            <button class="btn btn-sm" type="submit">Practice</button>
          </form>
        </div>
      </div>

      ${!isFreePractice &&
      loading &&
      html`<div class="panel flashcard" style="align-items:center; justify-content:center;">Loading today's characters...</div>`}

      ${!isFreePractice &&
      !loading &&
      !card &&
      learningQueue.length > 0 &&
      html`
        <div class="panel flashcard" style="align-items:center; justify-content:center; text-align:center; gap:14px;">
          <div style="font-size:30px;">⏱</div>
          <h2 style="margin:0;">
            ${learningQueue.length} Learning Character${learningQueue.length === 1 ? "" : "s"} Waiting
          </h2>
          <p style="margin:0; color:var(--ink-muted); max-width:420px;">
            Next intra-day step ready in <strong>${formatCountdown(nextLearningWaitMs)}</strong>.
            It will appear automatically, or you can practice it right now.
          </p>
          <div style="display:flex; gap:10px; flex-wrap:wrap; justify-content:center;">
            <button class="btn btn-primary" onClick=${reviewNextLearningEarly}>
              Review Next Now
            </button>
            ${undoStack.length > 0 &&
            html`<button class="btn" onClick=${undoLast}>Undo Last <span class="kbd">Z</span></button>`}
          </div>
        </div>
      `}

      ${!isFreePractice &&
      !loading &&
      !card &&
      learningQueue.length === 0 &&
      html`
        <div class="panel flashcard" style="align-items:center; justify-content:center; text-align:center; gap:14px;">
          <div style="font-size:32px;">✓</div>
          <h2 style="margin:0;">All Done for Today</h2>
          <p style="margin:0; color:var(--ink-muted); max-width:420px;">
            You've completed all due reviews and today's new writing characters (${completedToday} finished today).
          </p>
          ${undoStack.length > 0 &&
          html`
            <div style="display:flex; gap:10px; flex-wrap:wrap; justify-content:center;">
              <button class="btn" onClick=${undoLast}>Undo Last <span class="kbd">Z</span></button>
            </div>
          `}
        </div>
      `}

      ${currentChar &&
      (isFreePractice || !loading) &&
      html`
        <div class="panel">
          <div class="card-meta" style="margin-bottom:12px;">
            <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
              ${!isFreePractice && html`<${StatusPill} state=${liveState} />`}
              ${!isFreePractice &&
              activeEntry?.source === "learning" &&
              html`<span class="pill learning">Learning Step</span>`}
              <span style="font-size:19px; font-weight:600; color:var(--accent);">${activePinyin}</span>
              ${activeStrokeCount && html`<span class="pill">${activeStrokeCount} strokes</span>`}
            </div>
            <div style="display:flex; gap:6px;">
              ${!isFreePractice &&
              undoStack.length > 0 &&
              html`
                <button class="btn btn-sm" onClick=${undoLast} title="Undo last review (Z)">
                  ↺ Undo <span class="kbd">Z</span>
                </button>
              `}
              ${!isFreePractice &&
              canSkip &&
              html`
                <button
                  class="btn btn-sm"
                  onClick=${skipCard}
                  title="Skip for now — move to end of due queue (S)"
                >
                  Skip → <span class="kbd">S</span>
                </button>
              `}
              ${activeAudioUrl &&
              html`
                <button
                  class="btn btn-sm"
                  onClick=${() => playAudio(activeAudioUrl)}
                  title="Play pronunciation (R)"
                >
                  ▶ Audio <span class="kbd">R</span>
                </button>
              `}
            </div>
          </div>

          <div style="text-align:center; font-size:14px; color:var(--ink-muted); margin-bottom:14px;">
            ${activeDefinition || "Draw strokes in order with mouse, trackpad, or touch"}
          </div>

          <div class="stroke-canvas-box" ref=${containerRef}></div>

          ${loadError &&
          html`<div style="text-align:center; color:var(--accent); margin-top:10px; font-size:13.5px;">${loadError}</div>`}

          <div style="text-align:center; margin-top:10px; font-size:13.5px; color:var(--ink-muted);">
            ${completed
              ? html`<strong style="color:var(--green);">✓ Completed! (${mistakes} mistake${mistakes === 1 ? "" : "s"})</strong>`
              : html`Mistakes: <strong>${mistakes}</strong> · Draw stroke by stroke (hints appear after 2 misses)`}
          </div>

          ${!isFreePractice &&
          completed &&
          html`
            <div style="margin-top:12px;">
              <div class="grade-row">
                <button
                  class=${`btn btn-grade btn-again ${suggestedGrade === "again" ? "btn-suggested" : ""}`}
                  onClick=${() => submitStrokeGrade("again")}
                >
                  <span class="grade-label">Again <span class="kbd">1</span></span>
                  ${previews?.again?.label &&
                  html`<span class="grade-ivl">${previews.again.label}</span>`}
                </button>
                <button
                  class=${`btn btn-grade btn-hard ${suggestedGrade === "hard" ? "btn-suggested" : ""}`}
                  onClick=${() => submitStrokeGrade("hard")}
                >
                  <span class="grade-label">Hard <span class="kbd">2</span></span>
                  ${previews?.hard?.label &&
                  html`<span class="grade-ivl">${previews.hard.label}</span>`}
                </button>
                <button
                  class=${`btn btn-grade btn-good ${suggestedGrade === "good" ? "btn-suggested" : ""}`}
                  onClick=${() => submitStrokeGrade("good")}
                >
                  <span class="grade-label">Good <span class="kbd">3</span></span>
                  ${previews?.good?.label &&
                  html`<span class="grade-ivl">${previews.good.label}</span>`}
                </button>
                <button
                  class=${`btn btn-grade btn-easy ${suggestedGrade === "easy" ? "btn-suggested" : ""}`}
                  onClick=${() => submitStrokeGrade("easy")}
                  title=${isEarlyGraduate
                    ? "Easy — skip remaining learning steps and graduate to Review (4)"
                    : "Easy (4)"}
                >
                  <span class="grade-label">
                    ${isEarlyGraduate ? "Graduate" : "Easy"} <span class="kbd">4</span>
                  </span>
                  ${previews?.easy?.label &&
                  html`<span class="grade-ivl">${previews.easy.label}</span>`}
                </button>
              </div>
            </div>
          `}

          <div style="display:flex; flex-wrap:wrap; gap:8px; justify-content:center; margin-top:12px;">
            <button class="btn btn-sm" onClick=${animateStroke}>▶ Animate Order</button>
            <button class="btn btn-sm" onClick=${toggleOutline}>
              ${showOutline ? "Hide Outline" : "Show Outline"}
            </button>
            <button class="btn btn-sm" onClick=${toggleRadicalColor}>
              ${highlightRadical ? "Radical Color: On" : "Radical Color: Off"}
            </button>
            <button
              class="btn btn-sm"
              onClick=${() => setRetrySeq((s) => s + 1)}
            >
              ↺ Retry
            </button>
            <button
              class="btn btn-sm"
              onClick=${() => openWordDetail(currentChar)}
              title="Open full dictionary entry for this character"
            >
              📖 Dictionary
            </button>
          </div>

          ${!isFreePractice &&
          html`
            <div class="card-actions" style="margin-top:12px; padding-top:10px;">
              <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
                <button
                  class="btn btn-sm btn-ghost"
                  onClick=${() => setShowMoreActions((v) => !v)}
                  aria-expanded=${showMoreActions}
                >
                  ${showMoreActions ? "Less ▴" : "More ▾"}
                </button>
                ${completed &&
                html`
                  <span style="font-size:12px; color:var(--ink-muted);">
                    Press <span class="kbd">Enter</span> for suggested grade
                  </span>
                `}
              </div>
              ${showMoreActions &&
              html`
                <div class="utility-row">
                  <div style="display:flex; gap:6px; flex-wrap:wrap;">
                    ${showFamiliarButton &&
                    html`
                      <button
                        class="btn btn-sm btn-familiar"
                        onClick=${() => submitStrokeGrade("familiar")}
                        title="Rusty / familiar — move to gentle review cadence (F)"
                      >
                        ≈ Familiar${previews?.familiar?.label ? ` (${previews.familiar.label})` : ""} <span class="kbd">F</span>
                      </button>
                    `}
                    <button
                      class="btn btn-sm btn-retire"
                      onClick=${() => submitStrokeGrade("retired")}
                      title="Mark solid & retire from active writing SRS (K)"
                    >
                      ✓ Solid → Retire <span class="kbd">K</span>
                    </button>
                  </div>
                </div>
              `}
            </div>
          `}
        </div>
      `}
    </div>
  `;
}
