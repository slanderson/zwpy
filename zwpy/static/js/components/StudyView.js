// @ts-check
import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  getLiveState,
  jumpToStrokePractice,
  playAudio,
  prefetchAudioUrls,
  showToast,
  studyFilter,
  submitEvent,
  uuid4,
} from "../state.js";
import { ChineseText } from "./ChineseText.js";
import { StatusPill } from "./StatusPill.js";

const INTRA_DAY_REQUEUE_MAX_MS = 20 * 60 * 1000; // Re-queue learning/relearning cards due within 20 min
const AUDIO_PREFETCH_AHEAD = 4;

function formatCountdown(ms) {
  const totalSec = Math.max(0, Math.ceil(ms / 1000));
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${mins}:${String(secs).padStart(2, "0")}`;
}

export function StudyView() {
  const skill = "reading";
  const [trackId, setTrackId] = useState(studyFilter.value.trackId || "");
  const [stage, setStage] = useState(studyFilter.value.stage || "");
  const [batchCards, setBatchCards] = useState(/** @type {any[]} */ ([]));
  const [batchIdx, setBatchIdx] = useState(0); // Index of next unserved card in batchCards
  const [activeEntry, setActiveEntry] = useState(
    /** @type {{ card: any, fromLearning: boolean } | null} */ (null)
  );
  const [learningQueue, setLearningQueue] = useState(
    /** @type {Array<{ card: any, dueAtMs: number }>} */ ([])
  );
  const [counts, setCounts] = useState(/** @type {any} */ (null));
  const [showFamiliarButton, setShowFamiliarButton] = useState(true);
  const [revealed, setRevealed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [cardStartedAt, setCardStartedAt] = useState(Date.now());
  const [undoStack, setUndoStack] = useState(/** @type {any[]} */ ([]));
  const [nowMs, setNowMs] = useState(Date.now());

  const retractedIdsRef = useRef(new Set());
  const sessionSeqRef = useRef(0);

  // Sync external jumps from TracksView
  useEffect(() => {
    const f = studyFilter.value;
    if (f.trackId !== trackId) setTrackId(f.trackId);
    if (f.stage !== stage) setStage(f.stage);
  }, [studyFilter.value]);

  async function loadSession(tid = trackId, stg = stage) {
    const seq = ++sessionSeqRef.current;
    setLoading(true);
    try {
      const data = await api.getSession({ skill, trackId: tid, stage: stg, limit: 30 });
      if (seq !== sessionSeqRef.current) return;
      const fetched = data.cards || [];
      setBatchCards(fetched);
      setBatchIdx(fetched.length > 0 ? 1 : 0);
      setActiveEntry(fetched.length > 0 ? { card: fetched[0], fromLearning: false } : null);
      setLearningQueue([]);
      setCounts(data.counts || null);
      setShowFamiliarButton(data.settings?.show_familiar_button !== false);
      setRevealed(false);
      setCardStartedAt(Date.now());
      setUndoStack([]);
      retractedIdsRef.current.clear();
    } catch (err) {
      showToast(`Could not load session: ${err.message}`);
    } finally {
      if (seq === sessionSeqRef.current) setLoading(false);
    }
  }

  useEffect(() => {
    loadSession(trackId, stage);
  }, [trackId, stage]);

  // Client-side lookahead audio prefetch for current + next N cards
  useEffect(() => {
    const urls = [];
    if (activeEntry?.card?.audio_url) urls.push(activeEntry.card.audio_url);
    for (let i = batchIdx; i < Math.min(batchCards.length, batchIdx + AUDIO_PREFETCH_AHEAD); i++) {
      if (batchCards[i]?.audio_url) urls.push(batchCards[i].audio_url);
    }
    for (let i = 0; i < Math.min(learningQueue.length, 2); i++) {
      if (learningQueue[i]?.card?.audio_url) urls.push(learningQueue[i].card.audio_url);
    }
    prefetchAudioUrls(urls);
  }, [activeEntry, batchCards, batchIdx, learningQueue]);

  // 1-second tick only while intra-day learning cards are pending
  useEffect(() => {
    if (!learningQueue.length) return;
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, [learningQueue.length]);

  // Auto-surface a waiting intra-day learning card once due (only when idle between cards)
  useEffect(() => {
    if (loading || activeEntry || !learningQueue.length) return;
    const next = learningQueue[0];
    if (next.dueAtMs <= nowMs) {
      setLearningQueue((q) => q.slice(1));
      setActiveEntry({ card: next.card, fromLearning: true });
      setRevealed(false);
      setCardStartedAt(Date.now());
    }
  }, [loading, activeEntry, learningQueue, nowMs]);

  const card = activeEntry?.card || null;

  function reviewNextLearningEarly() {
    if (!learningQueue.length) return;
    const [next, ...rest] = learningQueue;
    setLearningQueue(rest);
    setActiveEntry({ card: next.card, fromLearning: true });
    setRevealed(false);
    setCardStartedAt(Date.now());
  }

  async function gradeCard(outcome) {
    if (!activeEntry) return;
    const gradedCard = activeEntry.card;
    const eventId = uuid4();
    const durationMs = Math.min(120000, Date.now() - cardStartedAt);
    const isRetire = outcome === "retired";
    const isFamiliar = outcome === "familiar";
    const seqAtSubmit = sessionSeqRef.current;

    const ev = isRetire
      ? {
          event_id: eventId,
          concept_key: gradedCard.concept_key,
          skill,
          event_type: "manual_status",
          prompt_type: gradedCard.prompt_type,
          outcome: "retired",
          duration_ms: durationMs,
        }
      : {
          event_id: eventId,
          concept_key: gradedCard.concept_key,
          skill,
          event_type: "srs_review",
          prompt_type: gradedCard.prompt_type,
          outcome,
          duration_ms: durationMs,
        };

    // Optimistic instant advance: prefer any already-due intra-day learning card, else next batch card
    const now = Date.now();
    const prevEntry = activeEntry;
    const prevBatchIdx = batchIdx;
    const prevLearningQueue = learningQueue;
    setUndoStack((s) => [
      ...s.slice(-15),
      {
        eventId,
        conceptKey: gradedCard.concept_key,
        skill,
        prevEntry,
        prevBatchIdx,
        prevLearningQueue,
      },
    ]);

    const dueLearnIdx = learningQueue.findIndex(
      (item) => item.card.concept_key !== gradedCard.concept_key && item.dueAtMs <= now
    );
    if (dueLearnIdx >= 0) {
      const dueItem = learningQueue[dueLearnIdx];
      setLearningQueue((q) => q.filter((_, i) => i !== dueLearnIdx));
      setActiveEntry({ card: dueItem.card, fromLearning: true });
    } else if (batchIdx < batchCards.length) {
      setActiveEntry({ card: batchCards[batchIdx], fromLearning: false });
      setBatchIdx(batchIdx + 1);
    } else {
      setActiveEntry(null);
    }
    setRevealed(false);
    setCardStartedAt(now);

    const res = await submitEvent(ev);
    if (seqAtSubmit !== sessionSeqRef.current) return;
    if (retractedIdsRef.current.has(eventId)) return;

    const updated = res.updated?.[0];
    if (isRetire) {
      showToast(`Retired "${gradedCard.simplified}" (known, off SRS)`);
      return;
    }

    if (isFamiliar) {
      const newStab = updated?.card?.stability;
      showToast(
        newStab
          ? `Marked "${gradedCard.simplified}" Familiar → ${Math.round(newStab)}d`
          : `Marked "${gradedCard.simplified}" Familiar`
      );
      return;
    }

    if (gradedCard.state?.prior_familiarity && (outcome === "good" || outcome === "easy")) {
      const newStab = updated?.card?.stability;
      if (newStab) {
        showToast(`Fast-tracked "${gradedCard.simplified}" → ${Math.round(newStab)}d`);
      }
    }

    // Re-queue intra-day Learning / Relearning cards back into this session
    const uCard = updated?.card;
    if (
      uCard &&
      (uCard.fsrs_state === "learning" || uCard.fsrs_state === "relearning") &&
      uCard.effective_due_at
    ) {
      const dueAtMs = Date.parse(uCard.effective_due_at);
      if (!Number.isNaN(dueAtMs) && dueAtMs - Date.now() <= INTRA_DAY_REQUEUE_MAX_MS) {
        const refreshedCard = {
          ...gradedCard,
          queue_bucket: "due",
          state: {
            ...gradedCard.state,
            ...(updated.state || {}),
            ...uCard,
          },
          button_previews: updated.button_previews || gradedCard.button_previews,
          _requeued: true,
        };
        setLearningQueue((q) => {
          const filtered = q.filter((item) => item.card.concept_key !== gradedCard.concept_key);
          return [...filtered, { card: refreshedCard, dueAtMs }].sort(
            (a, b) => a.dueAtMs - b.dueAtMs
          );
        });
        setNowMs(Date.now());
      }
    }
  }

  async function undoLast() {
    if (!undoStack.length) {
      showToast("Nothing to undo");
      return;
    }
    const last = undoStack[undoStack.length - 1];
    retractedIdsRef.current.add(last.eventId);
    setUndoStack((s) => s.slice(0, -1));
    setLearningQueue(
      (last.prevLearningQueue || []).filter((item) => item.card.concept_key !== last.conceptKey)
    );
    setActiveEntry(last.prevEntry);
    setBatchIdx(last.prevBatchIdx);
    setRevealed(true);
    await submitEvent({
      concept_key: last.conceptKey,
      skill: last.skill,
      event_type: "retract",
      retracted_event_id: last.eventId,
      outcome: "undo",
    });
    showToast("Undid last review");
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
        undoLast();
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
  }, [card, revealed, undoStack, showFamiliarButton, batchIdx, batchCards, learningQueue]);

  const liveState = card ? getLiveState(card.concept_key, skill, card.state) : null;
  const previews = card?.button_previews || null;
  const isEarlyGraduate = Boolean(
    previews?.is_learning && previews?.easy?.graduates && !previews?.good?.graduates
  );
  const nextLearningWaitMs = learningQueue.length ? learningQueue[0].dueAtMs - nowMs : 0;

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

        ${counts &&
        html`
          <div class="stat-pills">
            <span class="pill">Due: ${counts.due_total}</span>
            ${counts.refresh_due > 0 &&
            html`<span class="pill refresh">Refresh: ${counts.refresh_due}</span>`}
            ${learningQueue.length > 0 &&
            html`<span class="pill learning">In-session Learning: ${learningQueue.length}</span>`}
            <span class="pill">Today: ${counts.reviews_today}</span>
            <span class="pill">Batch ${Math.min(batchIdx, batchCards.length)} / ${batchCards.length}</span>
          </div>
        `}
      </div>

      ${loading &&
      html`<div class="panel flashcard" style="align-items:center; justify-content:center;">Loading study session...</div>`}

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
            <button class="btn" onClick=${() => loadSession()}>Load Next Batch</button>
            ${undoStack.length > 0 &&
            html`<button class="btn" onClick=${undoLast}>Undo Last <span class="kbd">Z</span></button>`}
          </div>
        </div>
      `}

      ${!loading &&
      !card &&
      learningQueue.length === 0 &&
      html`
        <div class="panel flashcard" style="align-items:center; justify-content:center; text-align:center; gap:14px;">
          <div style="font-size:32px;">✓</div>
          <h2 style="margin:0;">Session Complete</h2>
          <p style="margin:0; color:var(--ink-muted); max-width:420px;">
            You've finished this batch. Fetch another batch, switch to Stroke Practice, or pick a level in Tracks.
          </p>
          <div style="display:flex; gap:10px; flex-wrap:wrap; justify-content:center;">
            <button class="btn btn-primary" onClick=${() => loadSession()}>Load Next Batch</button>
            ${undoStack.length > 0 &&
            html`<button class="btn" onClick=${undoLast}>Undo Last <span class="kbd">Z</span></button>`}
          </div>
        </div>
      `}

      ${!loading &&
      card &&
      html`
        <div class="panel flashcard">
          <div class="card-meta">
            <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
              <${StatusPill} state=${liveState} />
              ${activeEntry?.fromLearning &&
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
                <button class="btn btn-sm" onClick=${undoLast} title="Undo last review (Z)">
                  ↺ Undo <span class="kbd">Z</span>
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
                <ol>
                  ${(card.definitions || []).slice(0, 5).map((d, i) => html`<li key=${i}>${d}</li>`)}
                </ol>
                ${card.classifiers?.length > 0 &&
                html`
                  <div style="margin-top:8px; font-size:13px; color:var(--ink-muted);">
                    Measure word: <${ChineseText} text=${card.classifiers.join("、")} />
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
          </div>
        </div>
      `}
    </div>
  `;
}
