// @ts-check
import { useEffect, useState } from "preact/hooks";
import { html } from "../html.js";
import {
  getLiveState,
  jumpToStrokePractice,
  openWordDetail,
  playAudio,
  studyFilter,
} from "../state.js";
import { formatCountdown, useSessionQueue } from "../useSessionQueue.js";
import { ChineseText } from "./ChineseText.js";
import { SenseList } from "./SenseList.js";
import { StatusPill } from "./StatusPill.js";

export function StudyView() {
  const skill = "reading";
  const [trackId, setTrackId] = useState(studyFilter.value.trackId || "");
  const [stage, setStage] = useState(studyFilter.value.stage || "");
  const [revealed, setRevealed] = useState(false);
  const [showMoreActions, setShowMoreActions] = useState(false);

  // Sync external filter updates if any
  useEffect(() => {
    const f = studyFilter.value;
    if (f.trackId !== trackId) setTrackId(f.trackId);
    if (f.stage !== stage) setStage(f.stage);
  }, [studyFilter.value]);

  const session = useSessionQueue({
    skill,
    eventType: "srs_review",
    trackId,
    stage,
    onCardAdvance: () => {
      setRevealed(false);
      setShowMoreActions(false);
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

  // Reset reveal & expanded menus when active card changes on load or auto-surface
  useEffect(() => {
    setRevealed(false);
    setShowMoreActions(false);
  }, [card?.concept_key, activeEntry?.source]);

  async function handleUndo() {
    const undone = await undoLast();
    if (undone) setRevealed(true);
  }

  // Mac Desktop keyboard shortcuts
  useEffect(() => {
    function onKeyDown(e) {
      const tag = e.target?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;

      if (e.code === "Space") {
        e.preventDefault();
        if (card && !revealed) {
          setRevealed(true);
          if (card.audio_url) playAudio(card.audio_url);
        }
      } else if (e.key === "r" || e.key === "R") {
        if (card?.audio_url) {
          e.preventDefault();
          playAudio(card.audio_url);
        }
      } else if (e.key === "z" || e.key === "Z") {
        e.preventDefault();
        handleUndo();
      } else if (e.key === "s" || e.key === "S") {
        if (card && canSkip) {
          e.preventDefault();
          skipCard();
        }
      } else if (revealed && card) {
        if (e.key === "1") gradeCard("again");
        else if (e.key === "2") gradeCard("hard");
        else if (e.key === "3") gradeCard("good");
        else if (e.key === "4") gradeCard("easy");
        else if ((e.key === "f" || e.key === "F") && showFamiliarButton) gradeCard("familiar");
        else if (e.key === "k" || e.key === "K") gradeCard("retired");
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [card, revealed, canSkip, showFamiliarButton, undoStack, gradeCard, skipCard]);

  const liveState = card ? getLiveState(card.concept_key, skill, card.state) : null;
  const previews = card?.button_previews || null;
  const isEarlyGraduate = Boolean(
    previews?.is_learning && previews?.easy?.graduates && !previews?.good?.graduates
  );

  return html`
    <div>
      <div class="study-toolbar">
        <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
          <strong style="font-size:15px;">Vocabulary Study</strong>
          ${trackId &&
          html`
            <span class="pill queued">
              ${trackId.replace("ref:", "")}${stage ? ` · L${stage}` : ""}
              <button
                style="border:none; background:none; cursor:pointer; color:inherit; font-weight:700; padding:0 0 0 4px;"
                onClick=${() => {
                  setTrackId("");
                  setStage("");
                  studyFilter.value = { skill, trackId: "", stage: "" };
                }}
                title="Clear track filter"
              >
                ×
              </button>
            </span>
          `}
        </div>

        ${!loading &&
        html`
          <div class="stat-pills">
            <span class="pill">Due: ${dueRemaining}</span>
            ${learningRemaining > 0 &&
            html`<span class="pill learning">Learning: ${learningRemaining}</span>`}
            <span class="pill queued">New: ${newRemaining}</span>
            <span class="pill">Today: ${completedToday}</span>
          </div>
        `}
      </div>

      ${loading &&
      html`<div class="panel flashcard" style="align-items:center; justify-content:center;">Loading today's cards...</div>`}

      ${!loading &&
      !card &&
      learningQueue.length > 0 &&
      html`
        <div class="panel flashcard" style="align-items:center; justify-content:center; text-align:center; gap:14px;">
          <div style="font-size:30px;">⏱</div>
          <h2 style="margin:0;">
            ${learningQueue.length} Learning Card${learningQueue.length === 1 ? "" : "s"} Waiting
          </h2>
          <p style="margin:0; color:var(--ink-muted); max-width:420px;">
            Next intra-day step ready in <strong>${formatCountdown(nextLearningWaitMs)}</strong>.
            It will appear automatically, or you can review it right now.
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

      ${!loading &&
      !card &&
      learningQueue.length === 0 &&
      html`
        <div class="panel flashcard" style="align-items:center; justify-content:center; text-align:center; gap:14px;">
          <div style="font-size:32px;">✓</div>
          <h2 style="margin:0;">All Done for Today</h2>
          <p style="margin:0; color:var(--ink-muted); max-width:420px;">
            You've completed all due reviews and today's new vocabulary cards (${completedToday} finished today).
          </p>
          ${undoStack.length > 0 &&
          html`
            <div style="display:flex; gap:10px; flex-wrap:wrap; justify-content:center;">
              <button class="btn" onClick=${handleUndo}>Undo Last <span class="kbd">Z</span></button>
            </div>
          `}
        </div>
      `}

      ${!loading &&
      card &&
      html`
        <div class="panel flashcard">
          <div class="card-meta">
            <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
              <${StatusPill} state=${liveState} />
              ${activeEntry?.source === "learning" &&
              html`<span class="pill learning">Learning Step</span>`}
              ${card.state?.prior_familiarity &&
              html`<span class="pill refresh">Prior Knowledge · Fast-Track</span>`}
              ${card.state?.suggest_retire &&
              html`<span class="pill retired">Mature — Ready to Retire</span>`}
              ${(card.badges || []).slice(0, 3).map((b) => html`<span key=${b} class="pill">${b}</span>`)}
            </div>
            <div style="display:flex; gap:6px;">
              ${undoStack.length > 0 &&
              html`
                <button class="btn btn-sm" onClick=${handleUndo} title="Undo last review (Z)">
                  ↺ Undo <span class="kbd">Z</span>
                </button>
              `}
              ${canSkip &&
              html`
                <button
                  class="btn btn-sm"
                  onClick=${skipCard}
                  title="Skip for now — move to end of due queue (S)"
                >
                  Skip → <span class="kbd">S</span>
                </button>
              `}
              <button
                class="btn btn-sm"
                onClick=${() => playAudio(card.audio_url)}
                title="Play pronunciation (R)"
              >
                ▶ Audio <span class="kbd">R</span>
              </button>
            </div>
          </div>

          <div class="card-center">
            <div class="hanzi-hero">
              <${ChineseText} text=${card.simplified} />
            </div>
            <div style="font-size:12px; color:var(--ink-muted); margin-top:4px;">
              Tap any character to inspect dictionary & strokes
            </div>

            ${revealed &&
            html`
              <div class="pinyin-line">${card.pinyin_marked}</div>
              ${card.traditional !== card.simplified &&
              html`<div class="trad-line">Traditional: <${ChineseText} text=${card.traditional} /></div>`}
              <div class="defs-list">
                <${SenseList}
                  key=${card.concept_key}
                  senses=${card.senses}
                  definitions=${card.definitions}
                  showSecondaryByDefault=${false}
                  showExamples=${true}
                  examplesCollapsible=${true}
                  maxCore=${4}
                />
                ${card.classifiers?.length > 0 &&
                html`
                  <div style="margin-top:8px; font-size:13px; color:var(--ink-muted);">
                    Measure word: <${ChineseText} text=${card.classifiers.join("、")} />
                  </div>
                `}
                ${card.other_readings?.length > 0 &&
                html`
                  <div class="other-readings-bar">
                    Also read:${" "}
                    ${card.other_readings.slice(0, 3).map(
                      (r, i) => html`
                        <span key=${r.concept_key}>
                          ${i > 0 ? " · " : ""}
                          <button
                            class="link-btn"
                            onClick=${() => openWordDetail(card.simplified, r.concept_key)}
                          >
                            ${r.pinyin_marked}${r.traditional && r.traditional !== card.simplified ? ` (${r.traditional})` : ""}
                          </button>
                          ${r.summary ? ` — ${r.summary}` : ""}
                        </span>
                      `
                    )}
                  </div>
                `}
                ${card.note_md &&
                html`
                  <div style="margin-top:8px; padding-top:8px; border-top:1px solid var(--border); font-size:13px;">
                    <strong>Note:</strong> ${card.note_md}
                  </div>
                `}
              </div>
            `}
          </div>

          <div class="card-actions">
            ${!revealed
              ? html`
                  <button
                    class="btn btn-primary btn-lg"
                    onClick=${() => {
                      setRevealed(true);
                      if (card.audio_url) playAudio(card.audio_url);
                    }}
                  >
                    Show Answer <span class="kbd" style="color:#fff;">Space</span>
                  </button>
                `
              : html`
                  <div class="grade-row">
                    <button class="btn btn-grade btn-again" onClick=${() => gradeCard("again")}>
                      <span class="grade-label">Again <span class="kbd">1</span></span>
                      ${previews?.again?.label &&
                      html`<span class="grade-ivl">${previews.again.label}</span>`}
                    </button>
                    <button class="btn btn-grade btn-hard" onClick=${() => gradeCard("hard")}>
                      <span class="grade-label">Hard <span class="kbd">2</span></span>
                      ${previews?.hard?.label &&
                      html`<span class="grade-ivl">${previews.hard.label}</span>`}
                    </button>
                    <button class="btn btn-grade btn-good" onClick=${() => gradeCard("good")}>
                      <span class="grade-label">Good <span class="kbd">3</span></span>
                      ${previews?.good?.label &&
                      html`<span class="grade-ivl">${previews.good.label}</span>`}
                    </button>
                    <button
                      class="btn btn-grade btn-easy"
                      onClick=${() => gradeCard("easy")}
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
                  <div style="display:flex; justify-content:center;">
                    <button
                      class="btn btn-sm btn-ghost"
                      onClick=${() => setShowMoreActions((v) => !v)}
                      aria-expanded=${showMoreActions}
                    >
                      ${showMoreActions ? "Less ▴" : "More ▾"}
                    </button>
                  </div>
                  ${showMoreActions &&
                  html`
                    <div class="utility-row">
                      <div style="display:flex; gap:6px; flex-wrap:wrap;">
                        ${showFamiliarButton &&
                        html`
                          <button
                            class="btn btn-sm btn-familiar"
                            onClick=${() => gradeCard("familiar")}
                            title="Rusty / familiar — move to gentle review cadence (F)"
                          >
                            ≈ Familiar${previews?.familiar?.label ? ` (${previews.familiar.label})` : ""} <span class="kbd">F</span>
                          </button>
                        `}
                        <button
                          class="btn btn-sm btn-retire"
                          onClick=${() => gradeCard("retired")}
                          title="Mark solid & retire from active SRS (K)"
                        >
                          ✓ Solid → Retire <span class="kbd">K</span>
                        </button>
                      </div>
                      <div style="display:flex; gap:6px; flex-wrap:wrap;">
                        ${Array.from(card.simplified)
                          .filter((c) => /[\u4e00-\u9fff]/.test(c))
                          .slice(0, 4)
                          .map(
                            (c, i) => html`
                              <button
                                key=${i}
                                class="btn btn-sm"
                                onClick=${() => jumpToStrokePractice(c)}
                              >
                                ✍ Write ${c}
                              </button>
                            `
                          )}
                      </div>
                    </div>
                  `}
                `}
          </div>
        </div>
      `}
    </div>
  `;
}
