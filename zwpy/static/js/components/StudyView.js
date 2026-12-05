// @ts-check
import { useEffect, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  getLiveState,
  jumpToStrokePractice,
  playAudio,
  showToast,
  studyFilter,
  submitEvent,
  uuid4,
} from "../state.js";
import { ChineseText } from "./ChineseText.js";
import { StatusPill } from "./StatusPill.js";

export function StudyView() {
  const [skill, setSkill] = useState(studyFilter.value.skill || "reading");
  const [trackId, setTrackId] = useState(studyFilter.value.trackId || "");
  const [stage, setStage] = useState(studyFilter.value.stage || "");
  const [cards, setCards] = useState(/** @type {any[]} */ ([]));
  const [counts, setCounts] = useState(/** @type {any} */ (null));
  const [idx, setIdx] = useState(0);
  const [revealed, setRevealed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [cardStartedAt, setCardStartedAt] = useState(Date.now());
  const [undoStack, setUndoStack] = useState(/** @type {any[]} */ ([]));

  // Sync external jumps from TracksView
  useEffect(() => {
    const f = studyFilter.value;
    if (f.skill !== skill) setSkill(f.skill);
    if (f.trackId !== trackId) setTrackId(f.trackId);
    if (f.stage !== stage) setStage(f.stage);
  }, [studyFilter.value]);

  async function loadSession(sk = skill, tid = trackId, stg = stage) {
    setLoading(true);
    try {
      const data = await api.getSession({ skill: sk, trackId: tid, stage: stg, limit: 30 });
      setCards(data.cards || []);
      setCounts(data.counts || null);
      setIdx(0);
      setRevealed(false);
      setCardStartedAt(Date.now());
    } catch (err) {
      showToast(`Could not load session: ${err.message}`);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    loadSession(skill, trackId, stage);
  }, [skill, trackId, stage]);

  const card = cards[idx] || null;

  async function gradeCard(outcome) {
    if (!card) return;
    const eventId = uuid4();
    const durationMs = Math.min(120000, Date.now() - cardStartedAt);
    const isRetire = outcome === "retired";

    const ev = isRetire
      ? {
          event_id: eventId,
          concept_key: card.concept_key,
          skill,
          event_type: "manual_status",
          prompt_type: card.prompt_type,
          outcome: "retired",
          duration_ms: durationMs,
        }
      : {
          event_id: eventId,
          concept_key: card.concept_key,
          skill,
          event_type: "srs_review",
          prompt_type: card.prompt_type,
          outcome,
          duration_ms: durationMs,
        };

    // Optimistic instant advance for 0ms feel on Mac & iOS
    const prevIdx = idx;
    setUndoStack((s) => [...s.slice(-15), { eventId, conceptKey: card.concept_key, skill, prevIdx }]);
    setIdx((i) => i + 1);
    setRevealed(false);
    setCardStartedAt(Date.now());

    const res = await submitEvent(ev);
    if (isRetire) {
      showToast(`Retired "${card.simplified}" (known, off SRS)`);
    } else if (card.state?.prior_familiarity && (outcome === "good" || outcome === "easy")) {
      const newStab = res.updated?.[0]?.card?.stability;
      if (newStab) {
        showToast(`Fast-tracked "${card.simplified}" → ${Math.round(newStab)}d`);
      }
    }
  }

  async function undoLast() {
    if (!undoStack.length) {
      showToast("Nothing to undo");
      return;
    }
    const last = undoStack[undoStack.length - 1];
    setUndoStack((s) => s.slice(0, -1));
    setIdx(last.prevIdx);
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
        else if (e.key === "k" || e.key === "K") gradeCard("retired");
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [card, revealed, undoStack, skill]);

  const liveState = card ? getLiveState(card.concept_key, skill, card.state) : null;

  return html`
    <div>
      <div class="study-toolbar">
        <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
          <div class="segmented">
            <button
              class=${skill === "reading" ? "active" : ""}
              onClick=${() => setSkill("reading")}
            >
              Reading
            </button>
            <button
              class=${skill === "listening" ? "active" : ""}
              onClick=${() => setSkill("listening")}
            >
              Listening
            </button>
          </div>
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
            <span class="pill">Today: ${counts.reviews_today}</span>
            <span class="pill">Card ${Math.min(idx + 1, cards.length)} / ${cards.length}</span>
          </div>
        `}
      </div>

      ${loading &&
      html`<div class="panel flashcard" style="align-items:center; justify-content:center;">Loading study session...</div>`}

      ${!loading &&
      !card &&
      html`
        <div class="panel flashcard" style="align-items:center; justify-content:center; text-align:center; gap:14px;">
          <div style="font-size:32px;">✓</div>
          <h2 style="margin:0;">Session Complete</h2>
          <p style="margin:0; color:var(--ink-muted); max-width:420px;">
            You've finished this batch. Fetch another batch, switch to Listening or Stroke Practice, or queue an HSK 2.0 / 3.0 refresh band in Tracks.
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
            ${skill === "listening" && !revealed
              ? html`
                  <div style="padding:24px 0;">
                    <button
                      class="btn btn-primary"
                      style="font-size:20px; padding:18px 34px; border-radius:999px;"
                      onClick=${() => playAudio(card.audio_url)}
                    >
                      ▶ Tap to Listen <span class="kbd" style="color:#fff;">R</span>
                    </button>
                    <p style="color:var(--ink-muted); font-size:13.5px; margin-top:14px;">
                      Recall meaning and characters from audio
                    </p>
                  </div>
                `
              : html`
                  <div class="hanzi-hero">
                    <${ChineseText} text=${card.simplified} />
                  </div>
                  <div style="font-size:12px; color:var(--ink-muted); margin-top:4px;">
                    Tap any character to inspect dictionary & strokes
                  </div>
                `}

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
                    <button class="btn btn-again" onClick=${() => gradeCard("again")}>
                      Again <span class="kbd">1</span>
                    </button>
                    <button class="btn btn-hard" onClick=${() => gradeCard("hard")}>
                      Hard <span class="kbd">2</span>
                    </button>
                    <button class="btn btn-good" onClick=${() => gradeCard("good")}>
                      ${card.state?.prior_familiarity ? "Good (21d)" : "Good"} <span class="kbd">3</span>
                    </button>
                    <button class="btn btn-easy" onClick=${() => gradeCard("easy")}>
                      ${card.state?.prior_familiarity ? "Easy (60d)" : "Easy"} <span class="kbd">4</span>
                    </button>
                  </div>
                  <div class="utility-row">
                    <button
                      class="btn btn-sm btn-retire"
                      onClick=${() => gradeCard("retired")}
                      title="Mark solid & retire from active SRS (K)"
                    >
                      ✓ Solid → Retire from SRS <span class="kbd">K</span>
                    </button>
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
