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

/**
 * Renders a Chinese sentence where every Hanzi character triggers full-sentence
 * tap lookup, optionally highlighting a target grammar substring.
 */
function HighlightedChineseSentence({ text, highlight = "", className = "" }) {
  if (!text) return null;
  const chars = Array.from(text);
  let hlStart = -1;
  let hlEnd = -1;
  if (highlight) {
    const idx = text.indexOf(highlight);
    if (idx >= 0) {
      hlStart = idx;
      hlEnd = idx + highlight.length;
    }
  }

  // Track UTF-16 code unit offset for openTapLookup compatibility
  const nodes = [];
  let offset = 0;
  for (let i = 0; i < chars.length; i++) {
    const ch = chars[i];
    const chOffset = offset;
    offset += ch.length;
    const isHan = /[\u4e00-\u9fff\u3400-\u4dbf]/.test(ch);
    const inHl = hlStart >= 0 && chOffset >= hlStart && chOffset < hlEnd;
    const cls = `${isHan ? "tappable-char" : ""} ${inHl ? "gram-hl-char" : ""}`.trim();
    if (!isHan) {
      nodes.push(html`<span key=${i} class=${cls}>${ch}</span>`);
    } else {
      nodes.push(
        html`
          <span
            key=${i}
            class=${cls}
            title="Inspect ${ch}"
            onClick=${(e) => {
              e.stopPropagation();
              openTapLookup(text, chOffset);
            }}
          >
            ${ch}
          </span>
        `
      );
    }
  }
  return html`<span class=${className}>${nodes}</span>`;
}

/** Render inline **bold**, `code` (clickable Chinese), and *italic* safely. */
function renderInlineMd(text) {
  if (!text) return null;
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`|\*[^*]+\*)/g);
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

function GrammarActionBar({ conceptKey, title, state, onPractice = null, hasExamples = false }) {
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
      `Mark "${title}" as Familiar? It will graduate to a gentle 21-day review cadence.`
    );
    if (!ok) return;
    await submitEvent({
      concept_key: conceptKey,
      skill: "grammar",
      event_type: "srs_review",
      prompt_type: "grammar_reference",
      outcome: "familiar",
    });
    showToast(`Marked "${title}" Familiar → 21d`);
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
      ${onPractice && hasExamples &&
      html`
        <button class="btn btn-sm btn-primary" onClick=${onPractice}>
          ▶ Practice Sentences
        </button>
      `}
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
 * Single-pattern non-SRS sentence drill launched from a Reference lesson.
 */
function FreeSentenceDrill({ detail, audioFirst, onToggleAudioFirst, onExit }) {
  const examples = detail?.examples || [];
  const [idx, setIdx] = useState(0);
  const [revealed, setRevealed] = useState(false);
  const [peekText, setPeekText] = useState(false);
  const ex = examples[idx] || null;

  useEffect(() => {
    prefetchAudioUrls(examples.map((e) => e.audio_url));
  }, [detail?.concept_key]);

  useEffect(() => {
    setRevealed(false);
    setPeekText(false);
    if (ex?.audio_url) {
      playAudio(ex.audio_url, { silent: true });
    }
  }, [idx, detail?.concept_key]);

  function nextSentence() {
    setIdx((i) => (i + 1) % examples.length);
  }
  function prevSentence() {
    setIdx((i) => (i - 1 + examples.length) % examples.length);
  }

  if (!ex) {
    return html`
      <div class="panel">
        <p>No spoken sentences authored yet for this pattern.</p>
        <button class="btn btn-sm" onClick=${onExit}>← Back to Reference</button>
      </div>
    `;
  }

  const showHanzi = !audioFirst || revealed || peekText;

  return html`
    <div class="study-card">
      <div class="card-meta">
        <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
          <span class="pill queued">Free Practice · ${idx + 1} / ${examples.length}</span>
          <span class="pill">${detail.grammar.title}</span>
        </div>
        <div style="display:flex; gap:6px; align-items:center;">
          <button
            class=${`btn btn-sm ${audioFirst ? "btn-primary" : ""}`}
            onClick=${onToggleAudioFirst}
            title="Hide Hanzi until tapped for listening-first comprehension"
          >
            ${audioFirst ? "🎧 Audio First" : "🔊 Audio + Text"}
          </button>
          <button class="btn btn-sm" onClick=${onExit}>← Lesson</button>
        </div>
      </div>

      <div class="gram-sentence-stage">
        <button
          class="btn btn-sm"
          onClick=${() => ex.audio_url && playAudio(ex.audio_url)}
          style="margin-bottom:14px;"
        >
          ▶ Play Sentence
        </button>

        ${showHanzi
          ? html`
              <div class="gram-sentence-hanzi">
                <${HighlightedChineseSentence}
                  text=${ex.raw_text}
                  highlight=${revealed ? ex.highlight : ""}
                />
              </div>
            `
          : html`
              <div class="gram-audio-mask">
                <div style="font-size:14px; color:var(--ink-muted); margin-bottom:10px;">
                  Listen and understand the sentence first
                </div>
                <button class="btn btn-sm" onClick=${() => setPeekText(true)}>
                  Show Hanzi
                </button>
              </div>
            `}

        <div class="hint-text" style="margin-top:8px;">
          Tap any character to inspect its word & character breakdown
        </div>
      </div>

      ${!revealed
        ? html`
            <div style="text-align:center;">
              <button class="btn btn-primary" style="min-width:210px;" onClick=${() => setRevealed(true)}>
                Reveal Meaning & Pattern
              </button>
            </div>
          `
        : html`
            <div class="reveal-box">
              <div class="gram-pinyin">${ex.pinyin}</div>
              <div class="gram-en">${ex.en_translation}</div>
              <div class="gram-pattern-box">
                <div style="font-size:12px; color:var(--ink-muted); font-weight:600;">
                  ${detail.grammar.title} · Stage ${detail.grammar.stage}
                </div>
                <div class="gram-pattern-formula">
                  <${ChineseText} text=${detail.grammar.pattern} />
                </div>
                ${ex.note && html`<div style="font-size:13.5px; margin-top:6px;">${ex.note}</div>`}
              </div>
              <div style="display:flex; justify-content:space-between; gap:8px; margin-top:16px;">
                <button class="btn btn-sm" onClick=${prevSentence}>← Prev</button>
                <button class="btn btn-primary btn-sm" onClick=${nextSentence}>
                  Next Sentence →
                </button>
              </div>
            </div>
          `}
    </div>
  `;
}

/**
 * Full-width Grammar Reference Lesson view (sits in main pane while Dictionary stays on right).
 */
function GrammarLessonDetail({ conceptKey, onBack, onOpenConcept, onStartFreePractice }) {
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
        onPractice=${() => onStartFreePractice(detail)}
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
  const [freeDrillDetail, setFreeDrillDetail] = useState(/** @type {any} */ (null));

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
    if (mode === "practice" && !freeDrillDetail && card?.audio_url) {
      playAudio(card.audio_url, { silent: true });
    }
  }, [card?.concept_key, activeEntry?.source, mode, freeDrillDetail]);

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
    if (mode !== "practice" || freeDrillDetail) return;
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
  }, [mode, freeDrillDetail, card, revealed, canSkip, showFamiliarButton, undoStack, gradeCard, skipCard]);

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
                setFreeDrillDetail(null);
                grammarViewMode.value = "practice";
              }}
            >
              Sentence Drill
            </button>
            <button
              class=${`seg-btn ${mode === "reference" ? "active" : ""}`}
              onClick=${() => {
                setFreeDrillDetail(null);
                grammarViewMode.value = "reference";
              }}
            >
              Reference Guide
            </button>
          </div>

          ${mode === "practice" && !freeDrillDetail && stageFilter &&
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

        ${mode === "practice" && !freeDrillDetail && !loading &&
        html`
          <div class="stat-pills">
            <button
              class=${`btn btn-sm ${audioFirst ? "btn-primary" : ""}`}
              onClick=${() => setAudioFirst((v) => !v)}
              title="Hide Hanzi until tapped for listening-first sentence comprehension"
            >
              ${audioFirst ? "🎧 Audio First" : "🔊 Audio + Text"}
            </button>
            <span class="pill">Due: ${dueRemaining + learningRemaining}</span>
            <span class="pill">New: ${newRemaining}</span>
            <span class="pill known">Today: ${completedToday}</span>
            ${undoStack.length > 0 &&
            html`
              <button class="btn btn-sm" onClick=${handleUndo} title="Undo last review (Z)">
                ↶ Undo
              </button>
            `}
          </div>
        `}
      </div>

      ${mode === "practice" && freeDrillDetail &&
      html`
        <${FreeSentenceDrill}
          detail=${freeDrillDetail}
          audioFirst=${audioFirst}
          onToggleAudioFirst=${() => setAudioFirst((v) => !v)}
          onExit=${() => {
            const key = freeDrillDetail.concept_key;
            setFreeDrillDetail(null);
            grammarFocusKey.value = key;
            grammarViewMode.value = "reference";
          }}
        />
      `}

      ${mode === "practice" && !freeDrillDetail &&
      (loading
        ? html`<div class="panel">Loading grammar session...</div>`
        : !card
          ? learningQueue.length > 0
            ? html`
                <div class="panel" style="text-align:center; padding:38px 20px;">
                  <div style="font-size:32px; margin-bottom:8px;">⏳</div>
                  <h2 style="margin:0 0 8px;">Learning pattern coming up</h2>
                  <p style="color:var(--ink-muted); margin:0 0 16px;">
                    ${learningQueue.length} learning pattern${learningQueue.length === 1 ? "" : "s"} due in
                    <strong>${formatCountdown(nextLearningWaitMs)}</strong>.
                  </p>
                  <button class="btn btn-primary" onClick=${reviewNextLearningEarly}>
                    Review Next Now
                  </button>
                </div>
              `
            : html`
                <div class="panel" style="text-align:center; padding:38px 20px;">
                  <div style="font-size:32px; margin-bottom:8px;">🎉</div>
                  <h2 style="margin:0 0 8px;">All caught up on Grammar for today!</h2>
                  <p style="color:var(--ink-muted); margin:0 0 16px;">
                    Completed ${completedToday} grammar pattern${completedToday === 1 ? "" : "s"} today. Browse the Reference Guide to read ahead or queue specific patterns.
                  </p>
                  <div style="display:flex; gap:8px; justify-content:center; flex-wrap:wrap;">
                    <button
                      class="btn btn-primary"
                      onClick=${() => (grammarViewMode.value = "reference")}
                    >
                      Browse Reference Guide
                    </button>
                  </div>
                </div>
              `
          : html`
              <div class="study-card">
                <div class="card-meta">
                  <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
                    <${StatusPill} state=${liveState} />
                    <span class="pill">Stage ${card.stage}</span>
                    <span class="pill">${card.category}</span>
                    ${sentence && sentence.total_word_count > 0 &&
                    html`
                      <span class="pill" title="Vocabulary you already know in this sentence">
                        i+1: ${sentence.known_word_count}/${sentence.total_word_count}
                      </span>
                    `}
                  </div>
                  <div style="display:flex; gap:6px; align-items:center;">
                    ${canSkip &&
                    html`
                      <button
                        class="btn btn-sm"
                        onClick=${skipCard}
                        title="Skip for now — moves to back of due queue (S)"
                      >
                        Skip →
                      </button>
                    `}
                    ${card.audio_url &&
                    html`
                      <button
                        class="btn btn-sm"
                        onClick=${() => playAudio(card.audio_url)}
                        title="Replay sentence audio (R)"
                      >
                        ▶ Audio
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

                  <div class="hint-text" style="margin-top:8px;">
                    Read & listen, then check your comprehension · Tap any character for Dictionary
                  </div>
                </div>

                ${!revealed
                  ? html`
                      <div style="display:flex; gap:8px; justify-content:center; flex-wrap:wrap;">
                        <button
                          class="btn btn-primary"
                          style="min-width:210px;"
                          onClick=${() => setRevealed(true)}
                        >
                          Reveal Meaning <span class="kbd" style="margin-left:6px; background:#ffffff33; color:#fff; border:none;">Space</span>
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
                      <div class="reveal-box">
                        <div class="gram-pinyin">${sentence?.pinyin || ""}</div>
                        <div class="gram-en">${sentence?.en_translation || ""}</div>

                        <div class="gram-pattern-box">
                          <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px; flex-wrap:wrap;">
                            <div>
                              <div style="font-weight:700; font-size:14.5px;">${card.title}</div>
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

                        <div class="grade-row">
                          <button class="grade-btn again" onClick=${() => gradeCard("again")}>
                            <span class="grade-label">Again <span class="kbd">1</span></span>
                            <span class="grade-sub">${previews?.again?.label || "Soon"}</span>
                          </button>
                          <button class="grade-btn hard" onClick=${() => gradeCard("hard")}>
                            <span class="grade-label">Hard <span class="kbd">2</span></span>
                            <span class="grade-sub">${previews?.hard?.label || "Shorter"}</span>
                          </button>
                          <button class="grade-btn good" onClick=${() => gradeCard("good")}>
                            <span class="grade-label">Good <span class="kbd">3</span></span>
                            <span class="grade-sub">${previews?.good?.label || "Normal"}</span>
                          </button>
                          <button class="grade-btn easy" onClick=${() => gradeCard("easy")}>
                            <span class="grade-label">
                              ${isEarlyGraduate ? "Graduate" : "Easy"} <span class="kbd">4</span>
                            </span>
                            <span class="grade-sub">${previews?.easy?.label || "Longer"}</span>
                          </button>
                        </div>

                        ${liveState?.suggest_retire &&
                        html`
                          <div style="margin-top:12px; padding:10px 12px; border-radius:10px; background:var(--green-soft); display:flex; justify-content:space-between; align-items:center; gap:8px;">
                            <span style="font-size:13px; color:var(--green);">
                              Solid mastery (stability ≥ 60d). Ready to retire from active Grammar SRS?
                            </span>
                            <button class="btn btn-sm btn-retire" onClick=${() => gradeCard("retired")}>
                              ✓ Retire
                            </button>
                          </div>
                        `}

                        <div class="secondary-actions">
                          <div class="secondary-actions-left">
                            <button
                              class="btn btn-sm"
                              onClick=${() => setShowMoreActions((v) => !v)}
                            >
                              ${showMoreActions ? "Hide Actions ▴" : "More Actions ▾"}
                            </button>
                          </div>
                        </div>

                        ${showMoreActions &&
                        html`
                          <div style="margin-top:10px; padding-top:10px; border-top:1px dashed var(--border); display:flex; gap:8px; flex-wrap:wrap;">
                            ${showFamiliarButton &&
                            html`
                              <button class="btn btn-sm btn-familiar" onClick=${() => gradeCard("familiar")}>
                                ≈ Familiar (21d) <span class="kbd">F</span>
                              </button>
                            `}
                            <button class="btn btn-sm btn-retire" onClick=${() => gradeCard("retired")}>
                              ✓ Retire (Known) <span class="kbd">K</span>
                            </button>
                          </div>
                        `}
                      </div>
                    `}
              </div>
            `)}

      ${mode === "reference" &&
      (focusedKey
        ? html`
            <${GrammarLessonDetail}
              conceptKey=${focusedKey}
              onBack=${() => (grammarFocusKey.value = null)}
              onOpenConcept=${(ck) => (grammarFocusKey.value = ck)}
              onStartFreePractice=${(detail) => {
                setFreeDrillDetail(detail);
                grammarViewMode.value = "practice";
              }}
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
