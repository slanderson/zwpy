// @ts-check
import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  getLiveState,
  jumpToCharacterExplorer,
  openWordDetail,
  playAudio,
  showToast,
  strokeFilter,
  strokeTargetChar,
  strokeViewMode,
} from "../state.js";
import { formatCountdown, useSessionQueue } from "../useSessionQueue.js";
import { AnatomyPanel, LAYOUT_GLYPHS } from "./AnatomyPanel.js";
import { CardMeta } from "./CardMeta.js";
import { CharactersView } from "./CharactersView.js";
import { CharacterSvg, HANZI_JSON_VERSION } from "./CharacterSvg.js";

/**
 * Guided stroke practice using vendored HanziWriter backed 100% by local
 * /static/hanzi/{char}.json (zero CDN calls), enhanced with role-colored
 * component visualization, escalating hints, and unified Anatomy & Mnemonics.
 */
export function StrokeView() {
  const skill = "writing";
  const viewMode = strokeViewMode.value; // 'practice' | 'guide'
  const containerRef = useRef(null);
  const writerRef = useRef(null);
  const lastAutoPlayedRef = useRef("");

  const [trackId, setTrackId] = useState(strokeFilter.value.trackId || "");
  const [stage, setStage] = useState(strokeFilter.value.stage || "");
  const [freeChar, setFreeChar] = useState(/** @type {string | null} */ (strokeTargetChar.value));
  const [freeCharInfo, setFreeCharInfo] = useState(/** @type {any} */ (null));
  const [customInput, setCustomInput] = useState("");

  const [showOutline, setShowOutline] = useState(false);
  const [usedOutline, setUsedOutline] = useState(false);
  const [hintLevel, setHintLevel] = useState(0); // 0=none, 1=recipe, 2=glyphs, 3=outline
  const [highlightColors, setHighlightColors] = useState(true);
  const [isAnimating, setIsAnimating] = useState(false);
  const [canvasSize, setCanvasSize] = useState(300);
  const [hoveredCompIdx, setHoveredCompIdx] = useState(/** @type {number | null} */ (null));
  const [anatomyPrefExpanded, setAnatomyPrefExpanded] = useState(() => {
    try {
      return localStorage.getItem("zwpy_stroke_anatomy_expanded") !== "0";
    } catch {
      return true;
    }
  });
  const [anatomyOpen, setAnatomyOpen] = useState(false);
  const [noteOverrides, setNoteOverrides] = useState(/** @type {Record<string, string>} */ ({}));

  const [mistakes, setMistakes] = useState(0);
  const [completed, setCompleted] = useState(false);
  const [showMoreActions, setShowMoreActions] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [retrySeq, setRetrySeq] = useState(0);

  // Sync external filter or single-char jumps (e.g. "Write X" from StudyView / Dictionary / Characters)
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
      setHintLevel(0);
      setIsAnimating(false);
      setHoveredCompIdx(null);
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
  const activeBadges = isFreePractice ? freeCharInfo?.badges || [] : card?.badges || [];
  const activeDefinition = isFreePractice
    ? freeCharInfo?.character?.etymology?.definition || ""
    : card?.definition || card?.etymology?.definition || "";
  const activeAnatomy = isFreePractice
    ? freeCharInfo?.character?.anatomy || null
    : card?.anatomy || null;
  const activeCharNote = currentChar
    ? currentChar in noteOverrides
      ? noteOverrides[currentChar]
      : isFreePractice
        ? freeCharInfo?.note_md || ""
        : card?.note_md || ""
    : "";

  const liveState =
    !isFreePractice && card ? getLiveState(card.concept_key, skill, card.state) : null;
  const isUnseenCard = !isFreePractice && liveState?.status === "unseen";

  // Fetch metadata in Free Practice mode (session cards already include anatomy + note + audio_url)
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

  // Reset per-card drawing flags when switching cards (always start anatomy tucked)
  useEffect(() => {
    setShowOutline(false);
    setUsedOutline(false);
    setHintLevel(0);
    setIsAnimating(false);
    setHoveredCompIdx(null);
    setCompleted(false);
    setShowMoreActions(false);
    setMistakes(0);
    setAnatomyOpen(false);
  }, [currentChar, activeEntry?.source]);

  // On card completion, apply the user's sticky expanded/collapsed anatomy preference
  useEffect(() => {
    if (completed && activeAnatomy) {
      setAnatomyOpen(anatomyPrefExpanded);
    }
  }, [completed, activeAnatomy, anatomyPrefExpanded]);

  // Initialize HanziWriter with strict local charDataLoader
  useEffect(() => {
    if (viewMode !== "practice") return;
    const el = containerRef.current;
    if (!el || !currentChar) return;
    el.innerHTML = "";
    setMistakes(0);
    setCompleted(false);
    setIsAnimating(false);
    setHoveredCompIdx(null);
    setShowOutline(false);
    setUsedOutline(false);
    setHintLevel(0);
    setAnatomyOpen(false);
    setLoadError("");

    const HW = /** @type {any} */ (window).HanziWriter;
    if (!HW) {
      setLoadError("HanziWriter library failed to load.");
      return;
    }

    const size = Math.min(316, Math.floor(el.clientWidth || 300));
    setCanvasSize(size);
    let totalMistakes = 0;

    const writer = HW.create(el, currentChar, {
      width: size,
      height: size,
      padding: 14,
      showOutline: false,
      showCharacter: false,
      strokeColor: "#1f242c",
      radicalColor: "#1f242c",
      outlineColor: "#d6d0c4",
      drawingColor: "#1f242c",
      drawingWidth: 16,
      strokeAnimationSpeed: 2.2,
      delayBetweenStrokes: 250,
      leniency: 1.35,
      showHintAfterMisses: 2,
      highlightOnComplete: true,
      highlightColor: "#16794c",
      charDataLoader: (character, onComplete, onError) => {
        fetch(`/static/hanzi/${encodeURIComponent(character)}.json?v=${HANZI_JSON_VERSION}`)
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
  }, [currentChar, retrySeq, viewMode]);

  const hasCompoundAnatomy = Boolean(
    activeAnatomy &&
      activeAnatomy.layout !== "single" &&
      (activeAnatomy.components || []).length > 0
  );
  const hasRecipeHint = Boolean(activeAnatomy?.hint_recipe);
  const showAnatomyOverlay = Boolean(activeAnatomy && (completed || isUnseenCard));
  const anatomyVisible = showAnatomyOverlay && anatomyOpen;

  function toggleAnatomyOverlay() {
    setAnatomyOpen((prev) => {
      const next = !prev;
      // Persist preference when toggled on the completed back of the card
      if (completed) {
        setAnatomyPrefExpanded(next);
        try {
          localStorage.setItem("zwpy_stroke_anatomy_expanded", next ? "1" : "0");
        } catch {
          // ignore storage errors
        }
      }
      return next;
    });
  }

  function revealOutline() {
    setShowOutline(true);
    setUsedOutline(true);
    setHintLevel(3);
    if (writerRef.current) writerRef.current.showOutline();
  }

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

  // Escalating manual Hint chain:
  //   Compound (anatomy collapsed): 0 -> 1 (Recipe, no glyphs) -> 2 (Component Glyphs) -> 3 (Outline)
  //   Single/Fused (anatomy collapsed): 0 -> 1 (Shape hook) -> 3 (Outline)
  //   Anatomy already open (e.g. unseen card) or no anatomy: -> 3 (Outline)
  function escalateHint() {
    if (showOutline || hintLevel >= 3) {
      revealOutline();
      return;
    }
    if (anatomyVisible || !hasRecipeHint) {
      revealOutline();
      return;
    }
    if (hintLevel === 0) {
      setHintLevel(1);
    } else if (hintLevel === 1 && hasCompoundAnatomy) {
      setHintLevel(2);
    } else {
      revealOutline();
    }
  }

  function hintStepLabel() {
    if (showOutline || hintLevel >= 3) return "Outline";
    if (anatomyVisible || !hasRecipeHint) return "Outline";
    if (hintLevel === 0) return hasCompoundAnatomy ? "Recipe" : "Shape";
    if (hintLevel === 1 && hasCompoundAnatomy) return "Parts";
    return "Outline";
  }

  function toggleHighlightColors() {
    setHighlightColors((prev) => !prev);
  }

  function animateStroke() {
    if (writerRef.current) {
      setUsedOutline(true);
      setAnatomyOpen(false);
      setIsAnimating(true);
      writerRef.current.animateCharacter({
        onComplete: () => {
          setIsAnimating(false);
        },
      });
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
    usedOutline || mistakes >= 3
      ? "hard"
      : mistakes === 0 && hintLevel === 0
        ? "easy"
        : "good";

  async function handleUndo() {
    const undone = await undoLast();
    if (undone) {
      setShowOutline(false);
      setUsedOutline(false);
      setHintLevel(0);
      setAnatomyOpen(false);
    }
  }

  function submitStrokeGrade(outcome) {
    return gradeCard(outcome, {
      promptType: usedOutline ? "stroke_guided" : "stroke_blank",
      meta: { mistakes, used_outline: usedOutline, hint_level: hintLevel },
    });
  }

  // Mac Desktop keyboard shortcuts (matching StudyView + 'H' for Hint)
  useEffect(() => {
    if (viewMode !== "practice" || isFreePractice) return;
    function onKeyDown(e) {
      const tag = e.target?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;

      if (e.key === "r" || e.key === "R") {
        if (activeAudioUrl) {
          e.preventDefault();
          playAudio(activeAudioUrl);
        }
      } else if (e.key === "h" || e.key === "H") {
        if (card && !completed) {
          e.preventDefault();
          escalateHint();
        }
      } else if (e.key === "z" || e.key === "Z") {
        e.preventDefault();
        handleUndo();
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
    viewMode,
    isFreePractice,
    card,
    completed,
    canSkip,
    showFamiliarButton,
    activeAudioUrl,
    suggestedGrade,
    mistakes,
    usedOutline,
    hintLevel,
    anatomyVisible,
    hasCompoundAnatomy,
    hasRecipeHint,
    showOutline,
    undoStack,
    gradeCard,
    skipCard,
  ]);

  const previews = !isFreePractice ? card?.button_previews || null : null;
  const isEarlyGraduate = Boolean(
    previews?.is_learning && previews?.easy?.graduates && !previews?.good?.graduates
  );

  // Show multi-color SVG overlay when finished drawing and not animating
  const showColorOverlay = Boolean(
    completed && !isAnimating && currentChar && (highlightColors || hoveredCompIdx !== null)
  );

  if (viewMode === "guide") {
    return html`<${CharactersView} />`;
  }

  return html`
    <div class="stroke-layout">
      <div class="study-toolbar" style="margin-bottom:0;">
        <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
          ${!isFreePractice &&
          !loading &&
          html`
            <div class="stat-pills">
              <span class="pill">Due: ${dueRemaining}</span>
              ${learningRemaining > 0 &&
              html`<span class="pill learning">Learn: ${learningRemaining}</span>`}
              <span class="pill queued">New: ${newRemaining}</span>
              <span class="pill">Today: ${completedToday}</span>
            </div>
          `}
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
            <button class="btn btn-sm toolbar-compact-btn" onClick=${exitFreePractice}>
              ← Back
            </button>
          `}
        </div>

        <form onSubmit=${onTryCustom} class="toolbar-char-group">
          <input
            type="text"
            class="toolbar-char-input"
            placeholder="Char"
            aria-label="Practice any character"
            value=${customInput}
            onInput=${(e) => setCustomInput(e.currentTarget.value)}
          />
          <button
            class="toolbar-char-go"
            type="submit"
            aria-label="Practice character"
            title="Practice character"
          >
            <svg
              viewBox="0 0 20 20"
              width="15"
              height="15"
              fill="none"
              stroke="currentColor"
              stroke-width="1.75"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="M15.3 2.7a1.85 1.85 0 0 1 2 2l-7.5 7.5-2-2 7.5-7.5Z" />
              <path d="M7.8 10.2c-1.8.4-2.8 1.6-3 3.3-.2 1.2-.8 2-1.8 2.5 1.6.9 4.5.8 6-.7 1.1-1.1 1.3-2.5.8-3.1" />
            </svg>
          </button>
        </form>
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
            html`<button class="btn" onClick=${handleUndo}>Undo Last <span class="kbd">Z</span></button>`}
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
              <button class="btn" onClick=${handleUndo}>Undo Last <span class="kbd">Z</span></button>
            </div>
          `}
        </div>
      `}

      ${currentChar &&
      (isFreePractice || !loading) &&
      html`
        <div class="panel">
          <${CardMeta}
            state=${!isFreePractice ? liveState : null}
            statusLabel=${isFreePractice ? "Free Practice" : ""}
            statusClass=${isFreePractice ? "refresh" : ""}
            badges=${activeBadges}
            preferBadgePrefixes=${["Write", "HSK3", "Char"]}
            resetKey=${currentChar}
            isLearningStep=${!isFreePractice && activeEntry?.source === "learning"}
            priorFamiliarity=${Boolean(!isFreePractice && card?.state?.prior_familiarity)}
            suggestRetire=${Boolean(!isFreePractice && card?.state?.suggest_retire)}
            canUndo=${!isFreePractice && undoStack.length > 0}
            onUndo=${handleUndo}
            canSkip=${!isFreePractice && canSkip}
            onSkip=${skipCard}
            audioUrl=${activeAudioUrl || ""}
            onPlayAudio=${() => playAudio(activeAudioUrl)}
          />

          <div class="stroke-prompt">
            ${activePinyin && html`<div class="stroke-prompt-pinyin">${activePinyin}</div>`}
            <div class="stroke-prompt-def">
              ${activeDefinition || "Draw strokes in order with mouse, trackpad, or touch"}
            </div>
          </div>

          <div class="stroke-canvas-box">
            <div
              class=${`stroke-writer-host ${showColorOverlay ? "overlay-active" : ""}`}
              ref=${containerRef}
            ></div>
            ${showColorOverlay &&
            html`
              <div class="stroke-color-overlay" aria-hidden="true">
                <${CharacterSvg}
                  char=${currentChar}
                  size=${canvasSize}
                  padding=${14}
                  showGrid=${false}
                  colorRoles=${highlightColors}
                  highlightComponentIdx=${hoveredCompIdx}
                />
              </div>
            `}
            ${showAnatomyOverlay &&
            !anatomyOpen &&
            html`
              <button
                type="button"
                class="stroke-anat-tuck-btn"
                aria-label="Show character anatomy"
                aria-expanded="false"
                title="Show character anatomy"
                onPointerDown=${(e) => e.stopPropagation()}
                onTouchStart=${(e) => e.stopPropagation()}
                onMouseDown=${(e) => e.stopPropagation()}
                onClick=${(e) => {
                  e.stopPropagation();
                  toggleAnatomyOverlay();
                }}
              >
                <svg
                  viewBox="0 0 16 16"
                  width="14"
                  height="14"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="2"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  aria-hidden="true"
                >
                  <path d="M6 3.5 10.5 8 6 12.5" />
                </svg>
              </button>
            `}
            ${showAnatomyOverlay &&
            anatomyOpen &&
            html`
              <div
                class="stroke-anat-overlay"
                onPointerDown=${(e) => e.stopPropagation()}
                onTouchStart=${(e) => e.stopPropagation()}
                onMouseDown=${(e) => e.stopPropagation()}
              >
                <${AnatomyPanel}
                  char=${currentChar}
                  anatomy=${activeAnatomy}
                  initialNote=${activeCharNote}
                  compact=${true}
                  collapsible=${true}
                  collapsed=${false}
                  onToggleCollapse=${toggleAnatomyOverlay}
                  hoveredIdx=${hoveredCompIdx}
                  onHoverComponent=${(_comp, idx) => setHoveredCompIdx(idx)}
                  onNoteSaved=${(val) =>
                    setNoteOverrides((prev) => ({ ...prev, [currentChar]: val }))}
                  showExplorerLink=${true}
                />
              </div>
            `}
          </div>

          ${loadError &&
          html`<div style="text-align:center; color:var(--accent); margin-top:10px; font-size:13.5px;">${loadError}</div>`}

          <div class=${`stroke-mistakes-line ${completed ? "completed" : ""}`}>
            <span class="stroke-mistakes-text">
              Mistakes: <strong>${mistakes}</strong>
              ${completed && html`<span class="stroke-mistakes-check" aria-label="Completed">✓</span>`}
            </span>
          </div>

          <div class="stroke-controls-row">
            <button
              type="button"
              class=${`btn btn-sm stroke-toggle-btn stroke-hint-btn ${!completed && hintLevel > 0 ? "hint-used" : ""}`}
              disabled=${completed}
              onClick=${escalateHint}
              title="Step through hints: Recipe -> Parts -> Outline (H)"
            >
              <svg
                viewBox="0 0 20 20"
                width="15"
                height="15"
                fill="none"
                stroke="currentColor"
                stroke-width="1.8"
                stroke-linecap="round"
                stroke-linejoin="round"
                aria-hidden="true"
              >
                <path d="M7.5 14.5h5M8.25 17h3.5" />
                <path d="M6.75 11.75A5 5 0 1 1 13.25 11.75c-.55.5-.95 1.15-1.1 1.85l-.15.9H8l-.15-.9c-.15-.7-.55-1.35-1.1-1.85Z" />
              </svg>
              <span>${hintStepLabel()}</span>
              <span class="kbd">H</span>
            </button>
            <button
              type="button"
              class="btn btn-sm stroke-icon-btn"
              onClick=${animateStroke}
              aria-label="Animate stroke order"
              title="Animate stroke order"
            >
              <svg viewBox="0 0 20 20" width="17" height="17" fill="currentColor" aria-hidden="true">
                <path d="M6.25 4.25a.75.75 0 0 1 1.13-.65l9 5.75a.75.75 0 0 1 0 1.3l-9 5.75a.75.75 0 0 1-1.13-.65v-11.5Z" />
              </svg>
            </button>
            <button
              type="button"
              class="btn btn-sm stroke-icon-btn"
              onClick=${() => setRetrySeq((s) => s + 1)}
              aria-label="Retry character"
              title="Retry"
            >
              <svg
                viewBox="0 0 20 20"
                width="17"
                height="17"
                fill="none"
                stroke="currentColor"
                stroke-width="1.9"
                stroke-linecap="round"
                stroke-linejoin="round"
                aria-hidden="true"
              >
                <path d="M4.5 10a5.5 5.5 0 1 0 1.4-3.65L4.5 7.75" />
                <path d="M4.5 3.75v4h4" />
              </svg>
            </button>
            <button
              type="button"
              class=${`btn btn-sm stroke-toggle-btn ${showOutline ? "active" : ""}`}
              aria-pressed=${showOutline}
              onClick=${toggleOutline}
            >
              Outline
            </button>
            <button
              type="button"
              class=${`btn btn-sm stroke-toggle-btn ${highlightColors ? "active" : ""}`}
              aria-pressed=${highlightColors}
              onClick=${toggleHighlightColors}
            >
              Part Colors
            </button>
            <button
              type="button"
              class="btn btn-sm stroke-icon-btn"
              onClick=${() => openWordDetail(currentChar)}
              aria-label="Open in Dictionary"
              title="Open dictionary meanings & usage for this character"
            >
              <svg
                viewBox="0 0 20 20"
                width="17"
                height="17"
                fill="none"
                stroke="currentColor"
                stroke-width="1.75"
                stroke-linecap="round"
                stroke-linejoin="round"
                aria-hidden="true"
              >
                <path d="M4 3.75A1.75 1.75 0 0 1 5.75 2H16v15.5H5.75A1.75 1.75 0 0 1 4 15.75V3.75Z" />
                <path d="M4 15.5A1.75 1.75 0 0 1 5.75 13.75H16" />
                <path d="M7.5 6.5h5M7.5 9.5h3.5" />
              </svg>
            </button>
          </div>

          ${!completed &&
          !anatomyVisible &&
          hintLevel >= 1 &&
          activeAnatomy &&
          html`
            <div class="stroke-hint-banner">
              ${!hasCompoundAnatomy || hintLevel === 1
                ? html`
                    <span class="stroke-hint-tag">
                      ${hasCompoundAnatomy ? "Hint 1 · Recipe" : "Hint 1 · Shape"}
                    </span>
                    <span>${activeAnatomy.hint_recipe}</span>
                  `
                : html`
                    <span class="stroke-hint-tag">Hint 2 · Components</span>
                    <span class="stroke-hint-glyphs">
                      ${activeAnatomy.layout !== "single" && LAYOUT_GLYPHS[activeAnatomy.layout]
                        ? `${LAYOUT_GLYPHS[activeAnatomy.layout]} `
                        : ""}
                      ${(activeAnatomy.components || [])
                        .map((c) => c.surface_glyph || c.canonical_glyph)
                        .join(" + ")}
                    </span>
                    <span style="font-size:12px; color:var(--ink-muted);">
                      (${activeAnatomy.hint_recipe})
                    </span>
                  `}
            </div>
          `}

          ${!isFreePractice &&
          completed &&
          html`
            <div style="margin-top:10px;">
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

          ${!isFreePractice &&
          html`
            <div class="card-actions stroke-bottom-actions">
              <div class="stroke-more-row">
                <button
                  type="button"
                  class="btn btn-sm btn-ghost stroke-more-chevron"
                  onClick=${() => setShowMoreActions((v) => !v)}
                  aria-expanded=${showMoreActions}
                  aria-label=${showMoreActions ? "Hide extra actions" : "Show extra actions"}
                  title=${showMoreActions ? "Hide extra actions" : "More actions"}
                >
                  <svg
                    viewBox="0 0 16 16"
                    width="14"
                    height="14"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="2"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"
                  >
                    ${showMoreActions
                      ? html`<path d="M3.5 10 8 5.5 12.5 10" />`
                      : html`<path d="M3.5 6 8 10.5 12.5 6" />`}
                  </svg>
                </button>
                ${showMoreActions &&
                html`
                  ${showFamiliarButton &&
                  html`
                    <button
                      class="btn btn-sm btn-familiar stroke-extra-btn"
                      onClick=${() => submitStrokeGrade("familiar")}
                      title="Rusty / familiar — move to gentle review cadence (F)"
                    >
                      Familiar${previews?.familiar?.label ? ` (${previews.familiar.label})` : ""} <span class="kbd">F</span>
                    </button>
                  `}
                  <button
                    class="btn btn-sm btn-retire stroke-extra-btn"
                    onClick=${() => submitStrokeGrade("retired")}
                    title="Mark solid & retire from active writing SRS (K)"
                  >
                    Solid → Retire <span class="kbd">K</span>
                  </button>
                  <button
                    class="btn btn-sm stroke-extra-btn"
                    onClick=${() => jumpToCharacterExplorer(currentChar)}
                    title="Open full Character Anatomy & Families view"
                  >
                    Full Anatomy
                  </button>
                `}
                ${!showMoreActions &&
                completed &&
                html`
                  <span class="desktop-only-hint" style="margin-left:auto; font-size:12px; color:var(--ink-muted);">
                    Press <span class="kbd">Enter</span> for suggested grade
                  </span>
                `}
              </div>
            </div>
          `}
        </div>
      `}
    </div>
  `;
}
