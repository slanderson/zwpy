// @ts-check
import { useEffect, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  getLiveState,
  grammarFilter,
  grammarFocusKey,
  grammarViewMode,
  openTapLookup,
  openWordDetail,
  playAudio,
  prefetchAudioUrls,
  showToast,
  stateVersion,
  submitEvent,
} from "../state.js";
import { formatCountdown, useSessionQueue } from "../useSessionQueue.js";
import { ChineseText } from "./ChineseText.js";
import { StatusPill } from "./StatusPill.js";

const STAGE_LABELS = {
  1: "Stage 1 · Foundations",
  2: "Stage 2 · Core Everyday",
  3: "Stage 3 · Intermediate",
  4: "Stage 4 · Upper-Int",
  5: "Stage 5 · Advanced",
  6: "Stage 6 · Formal & Native",
  7: "Stage 7 · Literary & C2",
};

const TRAILING_PUNCT_RE = /^[。！？，、；：）》”’…,.!?;:)\]]$/;
const LEADING_PUNCT_RE = /^[（《“‘(\[]$/;

/**
 * Renders a Chinese sentence where every Hanzi character triggers full-sentence
 * tap lookup, optionally highlighting a target grammar substring, and binding
 * CJK punctuation to adjacent characters so periods/commas never wrap alone.
 */
function HighlightedChineseSentence({ text, highlight = "", className = "" }) {
  if (!text) return null;
  const chars = Array.from(text);
  const hlRanges = [];
  if (highlight) {
    let cursor = 0;
    for (const rawPiece of highlight.split("|")) {
      const piece = rawPiece.trim();
      if (!piece) continue;
      const idx = text.indexOf(piece, cursor);
      if (idx >= 0) {
        hlRanges.push([idx, idx + piece.length]);
        cursor = idx + piece.length;
      }
    }
  }

  const tokens = [];
  let offset = 0;
  for (const ch of chars) {
    const chOffset = offset;
    offset += ch.length;
    tokens.push({
      ch,
      offset: chOffset,
      isHan: /[\u4e00-\u9fff\u3400-\u4dbf]/.test(ch),
      inHl: hlRanges.some(([s, e]) => chOffset >= s && chOffset < e),
    });
  }

  const groups = [];
  let i = 0;
  while (i < tokens.length) {
    const grp = [];
    while (i < tokens.length && LEADING_PUNCT_RE.test(tokens[i].ch)) {
      grp.push(tokens[i++]);
    }
    if (i < tokens.length) {
      grp.push(tokens[i++]);
    }
    while (i < tokens.length && TRAILING_PUNCT_RE.test(tokens[i].ch)) {
      grp.push(tokens[i++]);
    }
    groups.push(grp);
  }

  const renderTok = (t, key) => {
    const cls = `${t.isHan ? "tappable-char" : ""} ${t.inHl ? "gram-hl-char" : ""}`.trim();
    if (!t.isHan) {
      return html`<span key=${key} class=${cls}>${t.ch}</span>`;
    }
    return html`<span
      key=${key}
      class=${cls}
      title="Inspect ${t.ch}"
      onClick=${(e) => {
        e.stopPropagation();
        openTapLookup(text, t.offset);
      }}
    >${t.ch}</span>`;
  };

  return html`<span class=${className}>${groups.map((grp, gIdx) =>
    grp.length === 1
      ? renderTok(grp[0], gIdx)
      : html`<span key=${gIdx} class="cjk-cluster">${grp.map((t, k) => renderTok(t, k))}</span>`
  )}</span>`;
}

/** Render inline **bold**, `code` (clickable Chinese), and *italic* safely. */
function renderInlineMd(text) {
  if (!text) return null;
  // Require non-whitespace / non-opening-paren before closing * so linguistic
  // counterexamples like "not *不必须 or *不得" or "(*X ... *Y)" aren't eaten as italics.
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`|\*[^*\s](?:[^*]*[^*\s(])?\*)/g);
  return parts.map((part, idx) => {
    if (part.startsWith("**") && part.endsWith("**")) {
      const inner = part.slice(2, -2);
      return html`<strong key=${idx}>${renderInlineMd(inner)}</strong>`;
    }
    if (part.startsWith("`") && part.endsWith("`")) {
      const inner = part.slice(1, -1);
      const hasHan = /[\u4e00-\u9fff]/.test(inner);
      return html`
        <code key=${idx} class="gram-inline-code">
          ${hasHan ? html`<${ChineseText} text=${inner} />` : inner}
        </code>
      `;
    }
    if (part.startsWith("*") && part.endsWith("*") && part.length > 2) {
      return html`<em key=${idx}>${part.slice(1, -1)}</em>`;
    }
    return html`<span key=${idx}>${part}</span>`;
  });
}

function MarkdownLesson({ text }) {
  if (!text) return null;
  const blocks = text.split(/\n\n+/);
  return html`
    <div class="gram-md">
      ${blocks.map((block, bIdx) => {
        const lines = block.split("\n").filter((l) => l.trim());
        const isList = lines.every((l) => /^\s*([-*]|\d+\.)\s+/.test(l));
        if (isList) {
          return html`
            <ul key=${bIdx}>
              ${lines.map((l, lIdx) => {
                const cleaned = l.replace(/^\s*([-*]|\d+\.)\s+/, "");
                return html`<li key=${lIdx}>${renderInlineMd(cleaned)}</li>`;
              })}
            </ul>
          `;
        }
        return html`<p key=${bIdx}>${renderInlineMd(lines.join(" "))}</p>`;
      })}
    </div>
  `;
}

function GrammarActionBar({ conceptKey, title, state, hasExamples = false }) {
  const status = state?.status || "unseen";
  const isRetired = status === "retired";
  const isInSrs =
    Boolean(state?.srs_active) ||
    status === "queued" ||
    status === "learning" ||
    status === "known";
  const isAlreadyFamiliar =
    typeof state?.stability === "number" && state.stability >= 21;

  async function queueSrs() {
    await submitEvent({
      concept_key: conceptKey,
      skill: "grammar",
      event_type: "manual_status",
      prompt_type: "grammar_reference",
      outcome: "queued",
    });
    showToast(`Added "${title}" to Grammar SRS queue`);
  }

  async function unretire() {
    await submitEvent({
      concept_key: conceptKey,
      skill: "grammar",
      event_type: "manual_status",
      prompt_type: "grammar_reference",
      outcome: "unretired",
    });
    showToast(`Un-retired "${title}"`);
  }

  async function markFamiliar() {
    const ok = window.confirm(
      `Mark "${title}" as Familiar? It will graduate to a gentle maintenance review cadence.`
    );
    if (!ok) return;
    await submitEvent({
      concept_key: conceptKey,
      skill: "grammar",
      event_type: "srs_review",
      prompt_type: "grammar_reference",
      outcome: "familiar",
    });
    showToast(`Marked "${title}" Familiar`);
  }

  async function markRetired() {
    const ok = window.confirm(
      `Retire "${title}" from active Grammar SRS? It will be marked solid and won't appear in daily sessions.`
    );
    if (!ok) return;
    await submitEvent({
      concept_key: conceptKey,
      skill: "grammar",
      event_type: "manual_status",
      prompt_type: "grammar_reference",
      outcome: "retired",
    });
    showToast(`Retired "${title}" (off SRS)`);
  }

  return html`
    <div style="display:flex; flex-wrap:wrap; gap:6px; align-items:center;">
      ${isRetired
        ? html`
            <button class="btn btn-sm" onClick=${unretire}>
              ↩ Un-retire
            </button>
          `
        : html`
            ${!isInSrs && hasExamples &&
            html`
              <button class="btn btn-sm" onClick=${queueSrs} title="Add to front of Grammar SRS queue">
                + SRS
              </button>
            `}
            ${!isAlreadyFamiliar &&
            html`
              <button class="btn btn-sm btn-familiar" onClick=${markFamiliar}>
                ≈ Familiar
              </button>
            `}
            <button class="btn btn-sm btn-retire" onClick=${markRetired}>
              ✓ Retire
            </button>
          `}
    </div>
  `;
}

/**
 * Full-width Grammar Reference Lesson view (sits in main pane while Dictionary stays on right).
 */
function GrammarLessonDetail({ conceptKey, onBack, onOpenConcept }) {
  const [detail, setDetail] = useState(/** @type {any} */ (null));
  const [loading, setLoading] = useState(true);
  const [noteDraft, setNoteDraft] = useState("");
  const [savingNote, setSavingNote] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    api
      .getConcept(conceptKey)
      .then((data) => {
        if (cancelled) return;
        setDetail(data);
        setNoteDraft(data.note_md || "");
        prefetchAudioUrls((data.examples || []).slice(0, 5).map((e) => e.audio_url));
      })
      .catch((err) => {
        if (!cancelled) showToast(`Failed to load grammar entry: ${err.message}`);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [conceptKey, stateVersion.value]);

  async function saveNote() {
    if (!detail) return;
    setSavingNote(true);
    try {
      await api.saveNote(detail.concept_key, noteDraft);
      showToast("Note saved");
    } catch (err) {
      showToast(`Failed to save note: ${err.message}`);
    } finally {
      setSavingNote(false);
    }
  }

  if (loading) {
    return html`<div class="panel">Loading grammar lesson...</div>`;
  }
  if (!detail || !detail.grammar) {
    return html`
      <div class="panel">
        <p>Grammar entry not found.</p>
        <button class="btn btn-sm" onClick=${onBack}>← All Grammar</button>
      </div>
    `;
  }

  const g = detail.grammar;
  const liveState = getLiveState(detail.concept_key, "grammar", detail.states?.grammar);
  const examples = detail.examples || [];
  const linkedLexemes = detail.linked_lexemes || [];
  const contrasts = detail.contrasts || [];

  return html`
    <div class="panel gram-lesson-panel">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:14px;">
        <button class="btn btn-sm" onClick=${onBack}>← All Grammar</button>
        <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
          <span class="pill">Stage ${g.stage}</span>
          <span class="pill">${g.category}</span>
          <${StatusPill} state=${liveState} />
        </div>
      </div>

      <h2 style="margin:0 0 8px; font-size:21px; line-height:1.3;">${g.title}</h2>
      <div class="gram-pattern-banner">
        <${ChineseText} text=${g.pattern} />
      </div>
      <p style="margin:10px 0 14px; font-size:14.5px; color:var(--ink-muted); line-height:1.5;">
        ${g.summary}
      </p>

      <${GrammarActionBar}
        conceptKey=${detail.concept_key}
        title=${g.title}
        state=${liveState}
        hasExamples=${examples.length > 0}
      />

      ${g.explanation_md
        ? html`
            <div class="gram-section">
              <div class="gram-section-title">How It Works</div>
              <${MarkdownLesson} text=${g.explanation_md} />
            </div>
          `
        : html`
            <div class="gram-outline-notice">
              <strong>Outline Entry (Stage ${g.stage}):</strong> Full explanation and spoken sentence pool for Stage ${g.stage} haven't been authored yet. You can still inspect its linked words, source references, and contrasts below.
            </div>
          `}

      ${(g.pitfalls || []).length > 0 &&
      html`
        <div class="gram-pitfalls">
          <div class="gram-section-title" style="color:var(--amber); margin-bottom:6px;">
            Common Pitfalls
          </div>
          <ul>
            ${g.pitfalls.map(
              (p, i) => html`<li key=${i}>${renderInlineMd(p)}</li>`
            )}
          </ul>
        </div>
      `}

      ${examples.length > 0 &&
      html`
        <div class="gram-section">
          <div class="gram-section-title">
            Spoken Examples (${examples.length}) · <span style="font-weight:400; text-transform:none;">Tap any character to look up in Dictionary</span>
          </div>
          <div class="gram-example-list">
            ${examples.map(
              (ex) => html`
                <div key=${ex.text_id} class="gram-example-card">
                  <div style="display:flex; align-items:flex-start; gap:10px;">
                    <button
                      class="btn btn-sm"
                      style="flex-shrink:0; margin-top:2px;"
                      onClick=${() => ex.audio_url && playAudio(ex.audio_url)}
                      title="Play sentence audio"
                    >
                      ▶
                    </button>
                    <div style="flex:1; min-width:0;">
                      <div class="gram-example-zh">
                        <${HighlightedChineseSentence}
                          text=${ex.raw_text}
                          highlight=${ex.highlight}
                        />
                      </div>
                      <div class="gram-example-py">${ex.pinyin}</div>
                      <div class="gram-example-en">${ex.en_translation}</div>
                      ${ex.note &&
                      html`<div class="gram-example-note">${ex.note}</div>`}
                      ${(ex.secondary_grammar || []).length > 0 &&
                      html`
                        <div class="gram-tag-row">
                          <span style="font-size:11.5px; color:var(--ink-muted);">Also uses:</span>
                          ${ex.secondary_grammar.map(
                            (sg) => html`
                              <button
                                key=${sg.concept_key}
                                class="gram-chip-btn"
                                onClick=${() => onOpenConcept(sg.concept_key)}
                              >
                                ${sg.title}
                              </button>
                            `
                          )}
                        </div>
                      `}
                    </div>
                  </div>
                </div>
              `
            )}
          </div>
        </div>
      `}

      ${linkedLexemes.length > 0 &&
      html`
        <div class="gram-section">
          <div class="gram-section-title">Key Grammatical Words (Open in Dictionary)</div>
          <div class="gram-chip-grid">
            ${linkedLexemes.map(
              (lx) => html`
                <button
                  key=${lx.concept_key}
                  class="gram-lexeme-chip"
                  onClick=${() => openWordDetail(lx.simplified, lx.concept_key)}
                >
                  <span class="gram-lexeme-zh">${lx.simplified}</span>
                  <span class="gram-lexeme-py">${lx.pinyin_marked}</span>
                  <span class="gram-lexeme-def">${(lx.definitions || []).join("; ")}</span>
                </button>
              `
            )}
          </div>
        </div>
      `}

      ${contrasts.length > 0 &&
      html`
        <div class="gram-section">
          <div class="gram-section-title">Contrasts & Related Patterns</div>
          <div class="gram-chip-grid">
            ${contrasts.map(
              (ct) => html`
                <button
                  key=${ct.concept_key}
                  class="gram-contrast-chip"
                  onClick=${() => onOpenConcept(ct.concept_key)}
                >
                  <div style="display:flex; justify-content:space-between; gap:8px; align-items:center;">
                    <strong>${ct.title}</strong>
                    <span class="pill" style="font-size:11px;">S${ct.stage}</span>
                  </div>
                  <div style="font-size:12px; color:var(--ink-muted); margin-top:3px; font-family:var(--font-cjk);">
                    ${ct.pattern}
                  </div>
                </button>
              `
            )}
          </div>
        </div>
      `}

      ${(g.references || []).length > 0 &&
      html`
        <div class="gram-section">
          <div class="gram-section-title">Cross-References</div>
          <div style="display:flex; flex-wrap:wrap; gap:6px;">
            ${g.references.map((ref, idx) => {
              const label = ref.rows
                ? `${ref.source} (#${ref.rows.join(", #")})`
                : ref.source;
              return html`<span key=${idx} class="pill">${label}</span>`;
            })}
          </div>
        </div>
      `}

      <div class="gram-section">
        <div class="gram-section-title">Personal Note</div>
        <textarea
          class="note-textarea"
          value=${noteDraft}
          onInput=${(e) => setNoteDraft(e.currentTarget.value)}
          placeholder="Add your own examples, mental hooks, or contrasts..."
        ></textarea>
        <button
          class="btn btn-sm"
          style="margin-top:6px;"
          disabled=${savingNote}
          onClick=${saveNote}
        >
          ${savingNote ? "Saving..." : "Save Note"}
        </button>
      </div>
    </div>
  `;
}

export function GrammarView() {
  const mode = grammarViewMode.value; // 'practice' | 'reference'
  const [stageFilter, setStageFilter] = useState(grammarFilter.value.stage || "");
  const [trackId, setTrackId] = useState(grammarFilter.value.trackId || "");

  // Practice SRS UI state
  const [audioFirst, setAudioFirst] = useState(false);
  const [revealed, setRevealed] = useState(false);
  const [peekText, setPeekText] = useState(false);
  const [showHint, setShowHint] = useState(false);
  const [showLessonDrawer, setShowLessonDrawer] = useState(false);
  const [showMoreActions, setShowMoreActions] = useState(false);

  // Reference browser state
  const [refItems, setRefItems] = useState(/** @type {any[]} */ ([]));
  const [refStages, setRefStages] = useState(/** @type {any[]} */ ([]));
  const [refCategories, setRefCategories] = useState(/** @type {any[]} */ ([]));
  const [refLoading, setRefLoading] = useState(false);
  const [refStage, setRefStage] = useState("");
  const [refCategory, setRefCategory] = useState("");
  const [refStatus, setRefStatus] = useState("all");
  const [refQuery, setRefQuery] = useState("");
  const [refReadyOnly, setRefReadyOnly] = useState(false);

  // Sync external filter handoffs (e.g. from Tracks or Dictionary)
  useEffect(() => {
    const f = grammarFilter.value;
    if (f.trackId !== trackId) setTrackId(f.trackId);
    if (f.stage !== stageFilter) setStageFilter(f.stage);
  }, [grammarFilter.value]);

  const session = useSessionQueue({
    skill: "grammar",
    eventType: "srs_review",
    trackId: trackId || "ref:grammar_core",
    stage: stageFilter,
    onCardAdvance: (nextCard, { fromUserGesture } = {}) => {
      setRevealed(false);
      setPeekText(false);
      setShowHint(false);
      setShowLessonDrawer(false);
      setShowMoreActions(false);
      if (nextCard?.audio_url && fromUserGesture) {
        playAudio(nextCard.audio_url, { silent: true });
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

  // Reset card UI state and auto-play sentence audio when active grammar card changes
  useEffect(() => {
    setRevealed(false);
    setPeekText(false);
    setShowHint(false);
    setShowLessonDrawer(false);
    setShowMoreActions(false);
    if (mode === "practice" && card?.audio_url) {
      playAudio(card.audio_url, { silent: true });
    }
  }, [card?.concept_key, activeEntry?.source, mode]);

  // Load Reference index when viewing Reference list
  useEffect(() => {
    if (mode !== "reference") return;
    let cancelled = false;
    setRefLoading(true);
    api
      .listGrammar({
        stage: refStage,
        category: refCategory,
        status: refStatus,
        q: refQuery,
        readyOnly: refReadyOnly,
      })
      .then((res) => {
        if (cancelled) return;
        setRefItems(res.items || []);
        setRefStages(res.stages || []);
        setRefCategories(res.categories || []);
      })
      .catch((err) => {
        if (!cancelled) showToast(`Failed to load grammar guide: ${err.message}`);
      })
      .finally(() => {
        if (!cancelled) setRefLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [mode, refStage, refCategory, refStatus, refQuery, refReadyOnly, stateVersion.value]);

  async function handleUndo() {
    const undone = await undoLast();
    if (undone) setRevealed(true);
  }

  // Desktop keyboard shortcuts in Practice SRS mode
  useEffect(() => {
    if (mode !== "practice") return;
    function onKeyDown(e) {
      const tag = e.target?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;

      if (e.code === "Space") {
        e.preventDefault();
        if (card && !revealed) {
          setRevealed(true);
        }
      } else if (e.key === "r" || e.key === "R") {
        if (card?.audio_url) {
          e.preventDefault();
          playAudio(card.audio_url);
        }
      } else if (e.key === "h" || e.key === "H") {
        if (card && !revealed) {
          e.preventDefault();
          setShowHint((v) => !v);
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
  }, [mode, card, revealed, canSkip, showFamiliarButton, undoStack, gradeCard, skipCard]);

  const liveState = card ? getLiveState(card.concept_key, "grammar", card.state) : null;
  const previews = card?.button_previews || null;
  const isEarlyGraduate = Boolean(
    previews?.is_learning && previews?.easy?.graduates && !previews?.good?.graduates
  );
  const sentence = card?.sentence || null;
  const showHanzi = !audioFirst || revealed || peekText;
  const focusedKey = grammarFocusKey.value;

  return html`
    <div>
      <div class="study-toolbar">
        <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
          <div class="seg-toggle">
            <button
              class=${`seg-btn ${mode === "practice" ? "active" : ""}`}
              onClick=${() => {
                grammarViewMode.value = "practice";
              }}
            >
              Sentence Drill
            </button>
            <button
              class=${`seg-btn ${mode === "reference" ? "active" : ""}`}
              onClick=${() => {
                grammarViewMode.value = "reference";
              }}
            >
              Reference Guide
            </button>
          </div>

          ${mode === "practice" && stageFilter &&
          html`
            <span class="pill queued">
              Stage ${stageFilter}
              <button
                style="border:none; background:none; cursor:pointer; color:inherit; font-weight:700; padding:0 0 0 4px;"
                onClick=${() => {
                  setStageFilter("");
                  setTrackId("");
                  grammarFilter.value = { trackId: "", stage: "" };
                }}
                title="Clear stage filter"
              >
                ×
              </button>
            </span>
          `}
        </div>

        ${mode === "practice" && !loading &&
        html`
          <div class="stat-pills">
            <button
              class=${`btn btn-sm ${audioFirst ? "btn-primary" : ""}`}
              onClick=${() => setAudioFirst((v) => !v)}
              title="Hide Hanzi until tapped for listening-first sentence comprehension"
            >
              ${audioFirst ? "🎧 Audio First" : "🔊 Audio + Text"}
            </button>
            <span class="pill">Due: ${dueRemaining}</span>
            ${learningRemaining > 0 &&
            html`<span class="pill learning">Learning: ${learningRemaining}</span>`}
            <span class="pill queued">New: ${newRemaining}</span>
            <span class="pill">Today: ${completedToday}</span>
          </div>
        `}
      </div>

      ${mode === "practice" &&
      (loading
        ? html`<div class="panel flashcard" style="align-items:center; justify-content:center;">Loading grammar session...</div>`
        : !card
          ? learningQueue.length > 0
            ? html`
                <div class="panel flashcard" style="align-items:center; justify-content:center; text-align:center; gap:14px;">
                  <div style="font-size:30px;">⏱</div>
                  <h2 style="margin:0;">
                    ${learningQueue.length} Learning Pattern${learningQueue.length === 1 ? "" : "s"} Waiting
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
              `
            : html`
                <div class="panel flashcard" style="align-items:center; justify-content:center; text-align:center; gap:14px;">
                  <div style="font-size:32px;">✓</div>
                  <h2 style="margin:0;">All Done for Today</h2>
                  <p style="margin:0; color:var(--ink-muted); max-width:420px;">
                    You've completed all due reviews and today's new grammar patterns (${completedToday} finished today).
                  </p>
                  <div style="display:flex; gap:10px; justify-content:center; flex-wrap:wrap;">
                    <button
                      class="btn btn-primary"
                      onClick=${() => (grammarViewMode.value = "reference")}
                    >
                      Browse Reference Guide
                    </button>
                    ${undoStack.length > 0 &&
                    html`<button class="btn" onClick=${handleUndo}>Undo Last <span class="kbd">Z</span></button>`}
                  </div>
                </div>
              `
          : html`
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
                    <span class="pill">Stage ${card.stage}</span>
                  </div>
                  <div style="display:flex; gap:6px; align-items:center;">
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
                    ${card.audio_url &&
                    html`
                      <button
                        class="btn btn-sm"
                        onClick=${() => playAudio(card.audio_url)}
                        title="Replay sentence audio (R)"
                      >
                        ▶ Audio <span class="kbd">R</span>
                      </button>
                    `}
                  </div>
                </div>

                <div class="gram-sentence-stage">
                  ${showHanzi
                    ? html`
                        <div class="gram-sentence-hanzi">
                          <${HighlightedChineseSentence}
                            text=${sentence?.raw_text || ""}
                            highlight=${revealed ? sentence?.highlight || "" : ""}
                          />
                        </div>
                      `
                    : html`
                        <div class="gram-audio-mask">
                          <div style="font-size:14px; color:var(--ink-muted); margin-bottom:10px;">
                            Listen and parse the sentence meaning
                          </div>
                          <div style="display:flex; gap:8px; justify-content:center;">
                            <button
                              class="btn btn-sm"
                              onClick=${() => card.audio_url && playAudio(card.audio_url)}
                            >
                              ▶ Replay
                            </button>
                            <button class="btn btn-sm" onClick=${() => setPeekText(true)}>
                              Show Hanzi
                            </button>
                          </div>
                        </div>
                      `}

                  ${!revealed && showHint &&
                  html`
                    <div class="gram-hint-banner">
                      <strong>Pattern hint:</strong> ${card.title} — <code>${card.pattern}</code>
                    </div>
                  `}

                  <div style="font-size:12px; color:var(--ink-muted); margin-top:8px;">
                    Read & listen, then check your comprehension · Tap any character for Dictionary
                  </div>

                  ${revealed &&
                  html`
                    <div style="margin-top:14px; text-align:left;">
                      <div class="gram-pinyin" style="text-align:center;">${sentence?.pinyin || ""}</div>
                      <div class="gram-en" style="text-align:center;">${sentence?.en_translation || ""}</div>

                      <div class="gram-pattern-box" style="margin-bottom:0;">
                        <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px; flex-wrap:wrap;">
                          <div>
                            <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                              <span style="font-weight:700; font-size:14.5px;">${card.title}</span>
                              <span class="pill" style="font-size:11px;">${card.category}</span>
                              ${sentence && sentence.total_word_count > 0 &&
                              html`
                                <span
                                  class="pill"
                                  style="font-size:11px;"
                                  title="Known reading words out of total segmented words in this sentence"
                                >
                                  Known Words: ${sentence.known_word_count}/${sentence.total_word_count}
                                </span>
                              `}
                            </div>
                            <div class="gram-pattern-formula">
                              <${ChineseText} text=${card.pattern} />
                            </div>
                          </div>
                          <button
                            class="btn btn-sm"
                            onClick=${() => {
                              grammarFocusKey.value = card.concept_key;
                              grammarViewMode.value = "reference";
                            }}
                          >
                            Full Lesson ↗
                          </button>
                        </div>
                        ${sentence?.note &&
                        html`<div style="font-size:13.5px; margin-top:8px; color:var(--ink);">${sentence.note}</div>`}

                        ${(sentence?.secondary_grammar || []).length > 0 &&
                        html`
                          <div class="gram-tag-row" style="margin-top:8px;">
                            <span style="font-size:11.5px; color:var(--ink-muted);">Also uses:</span>
                            ${sentence.secondary_grammar.map(
                              (sg) => html`
                                <button
                                  key=${sg.concept_key}
                                  class="gram-chip-btn"
                                  onClick=${() => {
                                    grammarFocusKey.value = sg.concept_key;
                                    grammarViewMode.value = "reference";
                                  }}
                                >
                                  ${sg.title}
                                </button>
                              `
                            )}
                          </div>
                        `}

                        <div style="margin-top:8px;">
                          <button
                            class="btn btn-sm btn-ghost"
                            style="padding-left:0;"
                            onClick=${() => setShowLessonDrawer((v) => !v)}
                          >
                            ${showLessonDrawer ? "▾ Hide mini-lesson & pitfalls" : "▸ Show mini-lesson & pitfalls"}
                          </button>
                          ${showLessonDrawer &&
                          html`
                            <div style="margin-top:8px; padding-top:8px; border-top:1px solid var(--border);">
                              <${MarkdownLesson} text=${card.explanation_md} />
                              ${(card.pitfalls || []).length > 0 &&
                              html`
                                <div class="gram-pitfalls" style="margin-top:8px;">
                                  <div style="font-size:12px; font-weight:700; color:var(--amber); margin-bottom:4px;">
                                    Watch out
                                  </div>
                                  <ul>
                                    ${card.pitfalls.map((p, i) => html`<li key=${i}>${renderInlineMd(p)}</li>`)}
                                  </ul>
                                </div>
                              `}
                            </div>
                          `}
                        </div>
                      </div>
                    </div>
                  `}
                </div>

                <div class="card-actions">
                  ${!revealed
                    ? html`
                        <div style="display:flex; gap:8px; justify-content:center; flex-wrap:wrap;">
                          <button
                            class="btn btn-primary btn-lg"
                            onClick=${() => setRevealed(true)}
                          >
                            Show Answer <span class="kbd" style="color:#fff;">Space</span>
                          </button>
                          <button
                            class="btn btn-sm"
                            onClick=${() => setShowHint((v) => !v)}
                            title="Show target grammar pattern hint (H)"
                          >
                            ${showHint ? "Hide Hint" : "Pattern Hint"}
                          </button>
                        </div>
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
                          </div>
                        `}
                      `}
                </div>
              </div>
            `)}

      ${mode === "reference" &&
      (focusedKey
        ? html`
            <${GrammarLessonDetail}
              conceptKey=${focusedKey}
              onBack=${() => (grammarFocusKey.value = null)}
              onOpenConcept=${(ck) => (grammarFocusKey.value = ck)}
            />
          `
        : html`
            <div class="panel">
              <div style="display:flex; justify-content:space-between; align-items:flex-start; flex-wrap:wrap; gap:10px; margin-bottom:12px;">
                <div>
                  <h2 style="margin:0; font-size:18px;">Mandarin Grammar Reference</h2>
                  <p style="margin:4px 0 0; font-size:13.5px; color:var(--ink-muted);">
                    202 curated grammar concepts across 7 stages. Search by Hanzi, pattern, or English; click any character inside a lesson to inspect it in the Dictionary.
                  </p>
                </div>
                <div style="font-size:12.5px; color:var(--ink-muted);">
                  Showing <strong>${refItems.length}</strong> concepts
                </div>
              </div>

              <div class="gram-filter-bar">
                <input
                  type="search"
                  class="quick-search-input"
                  style="flex:1; min-width:190px;"
                  placeholder="Search 比, although, 了, complements, word order..."
                  value=${refQuery}
                  onInput=${(e) => setRefQuery(e.currentTarget.value)}
                />
                <select
                  class="btn btn-sm"
                  value=${refCategory}
                  onChange=${(e) => setRefCategory(e.currentTarget.value)}
                >
                  <option value="">All Categories</option>
                  ${refCategories.map(
                    (c) => html`<option key=${c.category} value=${c.category}>${c.category} (${c.total})</option>`
                  )}
                </select>
                <select
                  class="btn btn-sm"
                  value=${refStatus}
                  onChange=${(e) => setRefStatus(e.currentTarget.value)}
                >
                  <option value="all">All Statuses</option>
                  <option value="unseen">Unseen</option>
                  <option value="queued">Queued</option>
                  <option value="learning">Studying</option>
                  <option value="known">Known</option>
                  <option value="retired">Retired</option>
                </select>
                <label class="gram-checkbox-label">
                  <input
                    type="checkbox"
                    checked=${refReadyOnly}
                    onChange=${(e) => setRefReadyOnly(e.currentTarget.checked)}
                  />
                  Full lessons only
                </label>
              </div>

              <div class="gram-stage-pills">
                <button
                  class=${`btn btn-sm ${refStage === "" ? "btn-primary" : ""}`}
                  onClick=${() => setRefStage("")}
                >
                  All Stages
                </button>
                ${refStages.map(
                  (st) => html`
                    <button
                      key=${st.stage}
                      class=${`btn btn-sm ${String(refStage) === String(st.stage) ? "btn-primary" : ""}`}
                      onClick=${() => setRefStage(String(st.stage))}
                      title=${STAGE_LABELS[st.stage] || `Stage ${st.stage}`}
                    >
                      S${st.stage} (${st.total})
                    </button>
                  `
                )}
              </div>

              ${refLoading
                ? html`<div style="color:var(--ink-muted); padding:16px 0;">Loading grammar entries...</div>`
                : refItems.length === 0
                  ? html`<div style="color:var(--ink-muted); padding:16px 0;">No grammar concepts match your filters.</div>`
                  : html`
                      <div class="gram-list">
                        ${refItems.map((it) => {
                          const live = getLiveState(it.concept_key, "grammar", it.state);
                          return html`
                            <div
                              key=${it.concept_key}
                              class="gram-list-row"
                              onClick=${() => (grammarFocusKey.value = it.concept_key)}
                            >
                              <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
                                <div style="min-width:0;">
                                  <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                                    <span class="pill" style="font-size:11px;">S${it.stage}</span>
                                    <strong style="font-size:15px;">${it.title}</strong>
                                    ${it.has_full_lesson
                                      ? html`<span class="pill known" style="font-size:11px;">${it.sentence_count} sentences</span>`
                                      : html`<span class="pill" style="font-size:11px; opacity:0.75;">Outline</span>`}
                                  </div>
                                  <div class="gram-list-pattern">${it.pattern}</div>
                                  <div style="font-size:12.5px; color:var(--ink-muted); margin-top:3px;">
                                    ${it.summary}
                                  </div>
                                </div>
                                <div style="display:flex; flex-direction:column; align-items:flex-end; gap:6px; flex-shrink:0;">
                                  <${StatusPill} state=${live} />
                                  <span style="font-size:11px; color:var(--ink-muted);">${it.category}</span>
                                </div>
                              </div>
                            </div>
                          `;
                        })}
                      </div>
                    `}
            </div>
          `)}
    </div>
  `;
}
