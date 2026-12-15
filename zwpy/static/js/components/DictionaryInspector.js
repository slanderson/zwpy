// @ts-check
import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  conceptDetail,
  getLiveState,
  grammarSearchResults,
  inspectorLoading,
  inspectorMode,
  inspectorOpen,
  jumpToCharacterExplorer,
  jumpToGrammarConcept,
  jumpToStrokePractice,
  lookupData,
  openConceptDetail,
  openWordDetail,
  playAudio,
  runDictionarySearch,
  searchQuery,
  searchResults,
  showToast,
  submitEvent,
  wordDetail,
} from "../state.js";
import { renderBoldText } from "./AnatomyPanel.js";
import { ChineseText } from "./ChineseText.js";
import { SenseList } from "./SenseList.js";
import { StatusPill } from "./StatusPill.js";

function formatCompactAnatomyFormula(ch) {
  const comps = ch?.anatomy?.components || [];
  if (!comps.length) return "";
  return comps
    .map((c) => {
      const g = c.surface_glyph || c.canonical_glyph || "";
      const tag = c.keyword || (c.sound_hint ? c.sound_hint : "");
      return tag ? `${g} ${tag}` : g;
    })
    .join(" + ");
}

function ConceptActions({
  conceptKey,
  display = "",
  skill = "reading",
  audioUrl = "",
  state = null,
}) {
  const name = display || conceptKey;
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
      skill,
      event_type: "manual_status",
      prompt_type: "dictionary_drawer",
      outcome: "queued",
    });
    showToast(`Added "${name}" to SRS queue`);
  }

  async function unretire() {
    await submitEvent({
      concept_key: conceptKey,
      skill,
      event_type: "manual_status",
      prompt_type: "dictionary_drawer",
      outcome: "unretired",
    });
    showToast(`Un-retired "${name}" — restored previous state`);
  }

  async function markFamiliar() {
    const ok = window.confirm(
      `Mark "${name}" as Familiar? It will graduate to a gentle 21-day review cadence.`
    );
    if (!ok) return;
    await submitEvent({
      concept_key: conceptKey,
      skill,
      event_type: skill === "writing" ? "stroke_quiz" : "srs_review",
      prompt_type: "dictionary_drawer",
      outcome: "familiar",
    });
    showToast(`Marked "${name}" Familiar → 21d`);
  }

  async function markRetired() {
    const ok = window.confirm(
      `Retire "${name}" from active SRS? It will no longer appear in study sessions.`
    );
    if (!ok) return;
    await submitEvent({
      concept_key: conceptKey,
      skill,
      event_type: "manual_status",
      prompt_type: "dictionary_drawer",
      outcome: "retired",
    });
    showToast(`Retired "${name}" (off SRS)`);
  }

  return html`
    <div style="display:flex; flex-wrap:wrap; gap:6px; margin-top:8px;">
      ${audioUrl &&
      html`
        <button class="btn btn-sm" onClick=${() => playAudio(audioUrl)} title="Play audio">
          ▶ Audio
        </button>
      `}
      ${isRetired
        ? html`
            <button class="btn btn-sm" onClick=${unretire} title="Restore previous state before retiring">
              ↩ Un-retire
            </button>
          `
        : html`
            ${!isInSrs &&
            html`
              <button class="btn btn-sm" onClick=${queueSrs} title="Add to the front of your New cards queue">
                + SRS
              </button>
            `}
            ${!isAlreadyFamiliar &&
            html`
              <button
                class="btn btn-sm btn-familiar"
                onClick=${markFamiliar}
                title="Graduate to a gentle 21-day review cadence"
              >
                ≈ Familiar
              </button>
            `}
            <button
              class="btn btn-sm btn-retire"
              onClick=${markRetired}
              title="Mark solid & retire from active SRS"
            >
              ✓ Retire
            </button>
          `}
    </div>
  `;
}

function ContainingWordsSection({ label, words = [] }) {
  const [expanded, setExpanded] = useState(false);
  useEffect(() => {
    setExpanded(false);
  }, [label]);

  if (!Array.isArray(words) || !words.length) return null;
  const shown = expanded ? words : words.slice(0, 6);
  const remaining = words.length - shown.length;

  return html`
    <div style="margin-top:12px;">
      <div style="font-size:12px; color:var(--ink-muted); margin-bottom:6px;">
        Words containing ${label}
      </div>
      <div style="display:flex; flex-direction:column; gap:6px;">
        ${shown.map((w) => {
          const live = getLiveState(
            w.concept_key,
            "reading",
            w.reading_state || { status: w.status || "unseen" }
          );
          const summary = w.summary || (w.definitions || []).slice(0, 2).join(" · ");
          return html`
            <div
              key=${w.concept_key}
              class="dict-entry"
              style="margin-bottom:0; padding:8px 10px; cursor:pointer;"
              onClick=${() => openWordDetail(w.simplified, w.concept_key)}
            >
              <div style="display:flex; justify-content:space-between; align-items:center; gap:6px;">
                <div style="display:flex; align-items:baseline; gap:6px; flex-wrap:wrap; min-width:0;">
                  <span style="font-family:var(--font-cjk); font-size:17px; font-weight:600;">
                    ${w.simplified}
                  </span>
                  <span style="color:var(--accent); font-size:12.5px; font-weight:500;">
                    ${w.pinyin_marked}
                  </span>
                  ${w.badges?.[0] && html`<span class="pill">${w.badges[0]}</span>`}
                </div>
                <${StatusPill} state=${live} />
              </div>
              ${summary &&
              html`
                <div style="font-size:12.5px; color:var(--ink-muted); margin-top:2px; line-height:1.4;">
                  ${summary}
                </div>
              `}
            </div>
          `;
        })}
      </div>
      ${words.length > 6 &&
      html`
        <div style="margin-top:6px;">
          <button class="link-btn" onClick=${() => setExpanded((v) => !v)}>
            ${expanded ? "Show fewer words" : `Show ${remaining} more ${remaining === 1 ? "word" : "words"}`}
          </button>
        </div>
      `}
    </div>
  `;
}

function summarizeReading(rd, maxGlosses = 3) {
  const senses = Array.isArray(rd.senses) ? rd.senses : [];
  const core = senses.filter((s) => s.tier === "core" && s.gloss);
  const pool = core.length ? core : senses.filter((s) => s.gloss);
  if (pool.length) {
    return pool
      .slice(0, maxGlosses)
      .map((s) => (s.pos ? `(${s.pos}) ${s.gloss}` : s.gloss))
      .join(" · ");
  }
  return (rd.definitions || []).slice(0, maxGlosses).join(" · ");
}

function formatReadingLabel(rd, duplicatePinyins) {
  const py = rd.pinyin_marked || "";
  if (duplicatePinyins.has(py) && rd.traditional) {
    return `${py} (${rd.traditional})`;
  }
  return py;
}

function getDuplicatePinyins(readings) {
  const counts = new Map();
  for (const rd of readings || []) {
    const py = rd.pinyin_marked || "";
    counts.set(py, (counts.get(py) || 0) + 1);
  }
  const dups = new Set();
  for (const [py, cnt] of counts.entries()) {
    if (py && cnt > 1) dups.add(py);
  }
  return dups;
}

function ReadingBlock({ rd, simplified, showTradAlways = false, isRare = false, showNoteEditor = true }) {
  const [noteOpen, setNoteOpen] = useState(Boolean(rd.note_md));
  const [noteDraft, setNoteDraft] = useState(rd.note_md || "");
  const [savingNote, setSavingNote] = useState(false);

  useEffect(() => {
    setNoteDraft(rd.note_md || "");
    setNoteOpen(Boolean(rd.note_md));
  }, [rd.concept_key, rd.note_md]);

  async function saveNote() {
    setSavingNote(true);
    try {
      await api.saveNote(rd.concept_key, noteDraft);
      showToast("Note saved");
    } catch (err) {
      showToast(`Failed to save note: ${err.message}`);
    } finally {
      setSavingNote(false);
    }
  }

  const live = getLiveState(rd.concept_key, "reading", rd.reading_state);
  const showTrad = Boolean(rd.traditional) && (showTradAlways || rd.traditional !== simplified);

  return html`
    <div class=${`reading-block ${isRare ? "rare-block" : ""}`}>
      <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
        <div>
          <span style="color:var(--accent); font-size:16px; font-weight:600;">
            ${rd.pinyin_marked}
          </span>
          ${showTrad &&
          html`
            <span style="margin-left:6px; font-family:var(--font-cjk); font-size:14px; color:var(--ink-muted);">
              (${rd.traditional})
            </span>
          `}
          ${rd.pos && html`<span class="pos-tag" style="margin-left:6px;">${rd.pos}</span>`}
          ${rd.is_separable && html`<span class="usage-tag">separable</span>`}
        </div>
        <${StatusPill} state=${live} />
      </div>

      ${rd.badges?.length > 0 &&
      html`
        <div style="display:flex; flex-wrap:wrap; gap:4px; margin-top:5px;">
          ${rd.badges.slice(0, 4).map((b) => html`<span key=${b} class="pill">${b}</span>`)}
        </div>
      `}

      ${rd.classifiers?.length > 0 &&
      html`
        <div style="margin-top:6px; font-size:12.5px; color:var(--ink-muted);">
          Measure word:${" "}
          <span style="font-family:var(--font-cjk); color:var(--ink);">
            <${ChineseText} text=${rd.classifiers.join("、")} />
          </span>
        </div>
      `}

      <${SenseList}
        key=${rd.concept_key}
        senses=${rd.senses}
        definitions=${rd.definitions}
        showSecondaryByDefault=${true}
        showExamples=${true}
      />

      <${ConceptActions}
        conceptKey=${rd.concept_key}
        display=${simplified}
        skill="reading"
        audioUrl=${rd.audio_url}
        state=${live}
      />

      ${showNoteEditor &&
      !isRare &&
      html`
        <div style="margin-top:8px;">
          ${!noteOpen
            ? html`
                <button class="link-btn" style="color:var(--ink-muted);" onClick=${() => setNoteOpen(true)}>
                  + Add personal note
                </button>
              `
            : html`
                <div>
                  <textarea
                    class="note-textarea"
                    style="min-height:54px;"
                    value=${noteDraft}
                    onInput=${(e) => setNoteDraft(e.currentTarget.value)}
                    placeholder="Personal memory hook or usage note..."
                  ></textarea>
                  <button
                    class="btn btn-sm"
                    style="margin-top:4px;"
                    disabled=${savingNote}
                    onClick=${saveNote}
                  >
                    ${savingNote ? "Saving..." : "Save Note"}
                  </button>
                </div>
              `}
        </div>
      `}
    </div>
  `;
}

export function DictionaryInspector({ inputRef }) {
  const [localInput, setLocalInput] = useState(searchQuery.value);
  const [noteDraft, setNoteDraft] = useState("");
  const [savingNote, setSavingNote] = useState(false);
  const [showRareReadings, setShowRareReadings] = useState(false);

  useEffect(() => {
    setLocalInput(searchQuery.value);
  }, [searchQuery.value]);

  useEffect(() => {
    if (conceptDetail.value) {
      setNoteDraft(conceptDetail.value.note_md || "");
    }
  }, [conceptDetail.value]);

  useEffect(() => {
    setShowRareReadings(false);
  }, [wordDetail.value?.simplified]);

  const debounceRef = useRef(null);
  function onSearchInput(val) {
    setLocalInput(val);
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      runDictionarySearch(val);
    }, 140);
  }

  async function saveConceptNote() {
    if (!conceptDetail.value) return;
    setSavingNote(true);
    try {
      await api.saveNote(conceptDetail.value.concept_key, noteDraft);
      showToast("Note saved");
    } catch (err) {
      showToast(`Failed to save note: ${err.message}`);
    } finally {
      setSavingNote(false);
    }
  }

  const mode = inspectorMode.value;
  const loading = inspectorLoading.value;

  const wd = wordDetail.value;
  const wdPrimaryReadings = wd ? (wd.readings || []).filter((r) => r.reading_tier !== "rare") : [];
  const wdRareReadings = wd ? (wd.readings || []).filter((r) => r.reading_tier === "rare") : [];
  const wdShownReadings = wdPrimaryReadings.length ? wdPrimaryReadings : wdRareReadings.slice(0, 2);
  const wdCollapsedRare = wdPrimaryReadings.length ? wdRareReadings : wdRareReadings.slice(2);
  const wdDupPinyins = getDuplicatePinyins(wdShownReadings);

  return html`
    <div
      class=${`mobile-backdrop ${inspectorOpen.value ? "open" : ""}`}
      onClick=${() => (inspectorOpen.value = false)}
    ></div>
    <aside class=${`inspector-pane ${inspectorOpen.value ? "open" : ""}`}>
      <div class="inspector-header">
        <strong style="font-size:15px;">Dictionary</strong>
        <div style="display:flex; gap:6px; align-items:center;">
          <button
            class="btn btn-sm mobile-dict-toggle"
            aria-label="Close dictionary"
            title="Close"
            onClick=${() => (inspectorOpen.value = false)}
          >
            <svg
              viewBox="0 0 20 20"
              width="16"
              height="16"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              stroke-linecap="round"
              aria-hidden="true"
            >
              <path d="M5 5l10 10M15 5 5 15" />
            </svg>
          </button>
        </div>
      </div>

      <form
        onSubmit=${(e) => {
          e.preventDefault();
          runDictionarySearch(localInput);
        }}
        style="display:flex; gap:6px; margin-bottom:12px;"
      >
        <input
          ref=${inputRef}
          type="search"
          class="quick-search-input"
          style="width:100%;"
          placeholder="Search Hanzi, pinyin, or English..."
          value=${localInput}
          onInput=${(e) => onSearchInput(e.currentTarget.value)}
        />
      </form>

      ${loading && html`<div style="color:var(--ink-muted); font-size:13px;">Loading...</div>`}

      ${!loading &&
      mode === "word" &&
      wd &&
      html`
        <div>
          <div class="dict-entry" style="background:var(--surface);">
            <div style="display:flex; justify-content:space-between; align-items:baseline; gap:8px; flex-wrap:wrap;">
              <div class="dict-word" style="font-size:32px;">${wd.simplified}</div>
              ${wd.freq_rank &&
              wd.freq_rank <= 25000 &&
              html`
                <span style="font-size:11.5px; color:var(--ink-muted);">
                  Freq #${wd.freq_rank.toLocaleString()}
                </span>
              `}
            </div>
            ${wd.badges?.length > 0 &&
            html`
              <div style="display:flex; flex-wrap:wrap; gap:4px; margin-top:6px;">
                ${wd.badges.slice(0, 5).map((b) => html`<span key=${b} class="pill">${b}</span>`)}
              </div>
            `}
          </div>

          ${wdShownReadings.map(
            (rd) => html`
              <${ReadingBlock}
                key=${rd.concept_key}
                rd=${rd}
                simplified=${wd.simplified}
                showTradAlways=${wdDupPinyins.has(rd.pinyin_marked || "")}
                isRare=${rd.reading_tier === "rare"}
              />
            `
          )}

          ${wdCollapsedRare.length > 0 &&
          html`
            <div style="margin:6px 0 12px;">
              <button
                class="btn btn-sm"
                style="width:100%; justify-content:center; color:var(--ink-muted);"
                onClick=${() => setShowRareReadings((v) => !v)}
              >
                ${showRareReadings
                  ? "Hide rare / variant readings"
                  : `Show ${wdCollapsedRare.length} rare / variant ${wdCollapsedRare.length === 1 ? "reading" : "readings"}`}
              </button>
              ${showRareReadings &&
              html`
                <div style="margin-top:8px;">
                  ${wdCollapsedRare.map(
                    (rd) => html`
                      <${ReadingBlock}
                        key=${rd.concept_key}
                        rd=${rd}
                        simplified=${wd.simplified}
                        isRare=${true}
                        showNoteEditor=${false}
                      />
                    `
                  )}
                </div>
              `}
            </div>
          `}

          ${(wd.related_grammar || []).length > 0 &&
          html`
            <div style="margin:12px 0;">
              <div style="font-size:12px; color:var(--ink-muted); margin-bottom:6px;">
                Grammar Patterns Using This Word
              </div>
              <div style="display:flex; flex-direction:column; gap:6px;">
                ${wd.related_grammar.map(
                  (rg) => html`
                    <button
                      key=${rg.concept_key}
                      class="dict-grammar-link"
                      onClick=${() => jumpToGrammarConcept(rg.concept_key)}
                    >
                      <div style="display:flex; justify-content:space-between; gap:6px; align-items:center;">
                        <strong style="font-size:13px;">${rg.title}</strong>
                        <span class="pill" style="font-size:10.5px;">S${rg.stage}</span>
                      </div>
                      <div style="font-size:12px; color:var(--accent); font-family:var(--font-cjk); margin-top:2px;">
                        ${rg.pattern}
                      </div>
                    </button>
                  `
                )}
              </div>
            </div>
          `}

          <${ContainingWordsSection}
            label=${wd.simplified}
            words=${wd.containing_words}
          />

          ${(wd.characters || []).length > 0 &&
          html`
            <div style="font-size:12px; color:var(--ink-muted); margin:12px 0 6px;">
              Constituent Characters
            </div>
            ${wd.characters.map((ch) => {
              const wLive = getLiveState(ch.concept_key, "writing", { status: ch.writing_status });
              const formula = formatCompactAnatomyFormula(ch);
              return html`
                <div key=${ch.concept_key} class="char-chip">
                  <div
                    class="char-glyph"
                    style="cursor:pointer;"
                    onClick=${() => jumpToCharacterExplorer(ch.char)}
                    title="Inspect character anatomy"
                  >
                    ${ch.char}
                  </div>
                  <div style="flex:1; min-width:0;">
                    <div style="display:flex; align-items:center; justify-content:space-between; gap:6px;">
                      <strong style="color:var(--accent); font-size:13.5px;">
                        ${(ch.readings || [ch.pinyin]).filter(Boolean).slice(0, 3).join(", ")}
                      </strong>
                      <${StatusPill} state=${wLive} />
                    </div>
                    <div style="font-size:12.5px; margin-top:2px;">
                      ${ch.etymology?.definition || ""}
                    </div>
                    <div style="font-size:11.5px; color:var(--ink-muted); margin-top:4px;">
                      ${formula
                        ? `${formula} · ${ch.stroke_count} strokes`
                        : `Radical: ${ch.radical || "—"} · ${ch.stroke_count} strokes${ch.decomposition && ch.decomposition !== "？" ? ` · ${ch.decomposition}` : ""}`}
                    </div>
                    ${ch.anatomy?.mnemonic &&
                    html`
                      <div style="font-size:12px; color:var(--ink); margin-top:4px; line-height:1.4;">
                        ${renderBoldText(ch.anatomy.mnemonic)}
                      </div>
                    `}
                    <div style="display:flex; gap:6px; margin-top:6px; flex-wrap:wrap;">
                      <button class="btn btn-sm" onClick=${() => jumpToStrokePractice(ch.char)}>
                        ✍ Stroke
                      </button>
                      <button class="btn btn-sm" onClick=${() => jumpToCharacterExplorer(ch.char)}>
                        🧩 Anatomy
                      </button>
                    </div>
                  </div>
                </div>
              `;
            })}
          `}
        </div>
      `}

      ${!loading &&
      mode === "lookup" &&
      lookupData.value &&
      html`
        <div>
          <div style="font-size:12px; color:var(--ink-muted); margin-bottom:8px;">
            Word matches for <strong>${lookupData.value.tapped_char}</strong>
          </div>
          ${(lookupData.value.candidates || []).map((c) => {
            const allReadings = Array.isArray(c.readings) && c.readings.length ? c.readings : [c];
            const nonRare = allReadings.filter((r) => r.reading_tier !== "rare");
            const shown = nonRare.length ? nonRare : allReadings.slice(0, 1);
            const dupPinyins = getDuplicatePinyins(shown);
            const primary = shown[0];
            const live = getLiveState(primary.concept_key, "reading", primary.reading_state);
            return html`
              <div key=${c.simplified} class="dict-entry">
                <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
                  <div
                    style="cursor:pointer;"
                    onClick=${() => openWordDetail(c.simplified, primary.concept_key)}
                  >
                    <span class="dict-word">${c.simplified}</span>
                    ${shown.length === 1 &&
                    primary.traditional !== c.simplified &&
                    html`<span style="margin-left:6px; color:var(--ink-muted); font-family:var(--font-cjk);">(${primary.traditional})</span>`}
                  </div>
                  <div style="display:flex; align-items:center; gap:6px;">
                    <${StatusPill} state=${live} />
                  </div>
                </div>

                ${c.badges?.length > 0 &&
                html`
                  <div style="display:flex; flex-wrap:wrap; gap:4px; margin-top:5px;">
                    ${c.badges.slice(0, 4).map((b) => html`<span key=${b} class="pill">${b}</span>`)}
                  </div>
                `}

                <div style="margin-top:6px;">
                  ${shown.slice(0, 3).map(
                    (rd) => html`
                      <div key=${rd.concept_key} style="margin-bottom:5px;">
                        <div>
                          <span style="color:var(--accent); font-size:14px; font-weight:600;">
                            ${rd.pinyin_marked}
                          </span>
                          ${rd.traditional &&
                          (rd.traditional !== c.simplified || dupPinyins.has(rd.pinyin_marked || "")) &&
                          html`<span style="margin-left:4px; font-size:12px; color:var(--ink-muted); font-family:var(--font-cjk);">(${rd.traditional})</span>`}
                          ${rd.pos && html`<span class="pos-tag" style="margin-left:5px;">${rd.pos}</span>`}
                        </div>
                        <div style="font-size:13px; line-height:1.45; margin-top:1px;">
                          ${summarizeReading(rd, 3)}
                        </div>
                      </div>
                    `
                  )}
                </div>

                <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:6px; margin-top:4px;">
                  <button
                    class="link-btn"
                    onClick=${() => openWordDetail(c.simplified, primary.concept_key)}
                  >
                    ${allReadings.length > 1
                      ? `Open full entry (${allReadings.length} readings)`
                      : "Open full entry"}
                  </button>
                </div>

                <${ConceptActions}
                  conceptKey=${primary.concept_key}
                  display=${c.simplified}
                  skill="reading"
                  audioUrl=${primary.audio_url}
                  state=${live}
                />
              </div>
            `;
          })}

          ${(lookupData.value.characters || []).length > 0 &&
          html`
            <div style="font-size:12px; color:var(--ink-muted); margin:14px 0 8px;">
              Constituent Characters
            </div>
            ${lookupData.value.characters.map((ch) => {
              const wLive = getLiveState(ch.concept_key, "writing", ch.writing_state);
              const formula = formatCompactAnatomyFormula(ch);
              return html`
                <div key=${ch.concept_key} class="char-chip">
                  <div
                    class="char-glyph"
                    style="cursor:pointer;"
                    onClick=${() => jumpToCharacterExplorer(ch.char)}
                    title="Inspect character anatomy"
                  >
                    ${ch.char}
                  </div>
                  <div style="flex:1; min-width:0;">
                    <div style="display:flex; align-items:center; justify-content:space-between; gap:6px;">
                      <strong style="color:var(--accent); font-size:13.5px;">
                        ${(ch.readings || []).slice(0, 3).join(", ")}
                      </strong>
                      <${StatusPill} state=${wLive} />
                    </div>
                    <div style="font-size:12.5px; margin-top:2px;">
                      ${ch.etymology?.definition || ""}
                    </div>
                    <div style="font-size:11.5px; color:var(--ink-muted); margin-top:4px;">
                      ${formula
                        ? `${formula} · ${ch.stroke_count} strokes`
                        : `Radical: ${ch.radical || "—"} · ${ch.stroke_count} strokes${ch.decomposition && ch.decomposition !== "？" ? ` · ${ch.decomposition}` : ""}`}
                    </div>
                    ${ch.anatomy?.mnemonic
                      ? html`
                          <div style="font-size:12px; color:var(--ink); margin-top:4px; line-height:1.4;">
                            ${renderBoldText(ch.anatomy.mnemonic)}
                          </div>
                        `
                      : ch.etymology?.hint &&
                        html`<div style="font-size:11.5px; color:var(--ink-muted); margin-top:2px;">${ch.etymology.hint}</div>`}
                    <div style="display:flex; gap:6px; margin-top:6px; flex-wrap:wrap;">
                      <button
                        class="btn btn-sm"
                        onClick=${() => jumpToStrokePractice(ch.char)}
                      >
                        ✍ Stroke
                      </button>
                      <button
                        class="btn btn-sm"
                        onClick=${() => jumpToCharacterExplorer(ch.char)}
                      >
                        🧩 Anatomy
                      </button>
                      <button
                        class="btn btn-sm"
                        onClick=${() => openWordDetail(ch.char)}
                      >
                        Word
                      </button>
                    </div>
                  </div>
                </div>
              `;
            })}
          `}
        </div>
      `}

      ${!loading &&
      mode === "search" &&
      html`
        <div>
          ${!searchQuery.value.trim()
            ? html`
                <div style="font-size:13.5px; color:var(--ink-muted); line-height:1.55;">
                  <p style="margin-top:0;">
                    Tap or click <strong>any Chinese character</strong> anywhere in the app to inspect both the full word and its constituent characters.
                  </p>
                  <p>
                    Or type above (shortcut <span class="kbd">/</span>) using Hanzi, toneless pinyin (<code>tushuguan</code>), or English.
                  </p>
                  <p style="font-size:12.5px;">
                    Dictionary lookups are <strong>100% neutral</strong> — they never penalize mastery or FSRS intervals.
                  </p>
                </div>
              `
            : searchResults.value.length === 0 && grammarSearchResults.value.length === 0
              ? html`<div style="color:var(--ink-muted); font-size:13.5px;">No matches for "${searchQuery.value}".</div>`
              : html`
                  ${grammarSearchResults.value.length > 0 &&
                  html`
                    <div style="margin-bottom:12px;">
                      <div style="font-size:11.5px; font-weight:700; text-transform:uppercase; letter-spacing:0.04em; color:var(--ink-muted); margin-bottom:6px;">
                        Grammar Patterns (${grammarSearchResults.value.length})
                      </div>
                      ${grammarSearchResults.value.map((gr) => {
                        const gLive = getLiveState(gr.concept_key, "grammar", gr.grammar_state);
                        return html`
                          <div
                            key=${gr.concept_key}
                            class="dict-entry dict-grammar-hit"
                            onClick=${() => jumpToGrammarConcept(gr.concept_key)}
                          >
                            <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
                              <div style="min-width:0;">
                                <div style="font-weight:700; font-size:13.5px;">
                                  <span class="pill" style="font-size:10.5px; margin-right:5px;">S${gr.stage}</span>
                                  ${gr.title}
                                </div>
                                <div style="font-size:12.5px; color:var(--accent); font-family:var(--font-cjk); margin-top:2px;">
                                  ${gr.pattern}
                                </div>
                              </div>
                              <${StatusPill} state=${gLive} />
                            </div>
                          </div>
                        `;
                      })}
                    </div>
                  `}

                  ${searchResults.value.length > 0 &&
                  html`
                    <div>
                      ${grammarSearchResults.value.length > 0 &&
                      html`
                        <div style="font-size:11.5px; font-weight:700; text-transform:uppercase; letter-spacing:0.04em; color:var(--ink-muted); margin-bottom:6px;">
                          Dictionary Words (${searchResults.value.length})
                        </div>
                      `}
                      ${searchResults.value.map((r) => {
                        const allReadings = Array.isArray(r.readings) && r.readings.length ? r.readings : [r];
                        const nonRare = allReadings.filter((rd) => rd.reading_tier !== "rare");
                        const shown = nonRare.length ? nonRare : allReadings.slice(0, 1);
                        const dupPinyins = getDuplicatePinyins(shown);
                        const matchedKey = r.matched_concept_key || r.concept_key;
                        const live = getLiveState(r.concept_key, "reading", r.reading_state);
                        return html`
                          <div key=${r.simplified} class="dict-entry">
                            <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
                              <div
                                style="cursor:pointer; flex:1; min-width:0;"
                                onClick=${() => openWordDetail(r.simplified, matchedKey)}
                              >
                                <div style="display:flex; align-items:baseline; gap:8px; flex-wrap:wrap;">
                                  <span class="dict-word" style="font-size:22px;">${r.simplified}</span>
                                  <div style="display:flex; gap:5px; flex-wrap:wrap;">
                                    ${shown.slice(0, 4).map(
                                      (rd) => html`
                                        <span key=${rd.concept_key} class="reading-chip">
                                          ${formatReadingLabel(rd, dupPinyins)}
                                        </span>
                                      `
                                    )}
                                  </div>
                                </div>
                              </div>
                              <${StatusPill} state=${live} />
                            </div>

                            <div
                              style="font-size:13px; margin-top:5px; line-height:1.45; cursor:pointer;"
                              onClick=${() => openWordDetail(r.simplified, matchedKey)}
                            >
                              ${shown.length === 1
                                ? summarizeReading(shown[0], 3)
                                : shown.slice(0, 3).map(
                                    (rd) => html`
                                      <div key=${rd.concept_key} style="margin-bottom:2px;">
                                        <strong style="color:var(--accent); font-size:12.5px;">${formatReadingLabel(rd, dupPinyins)}:</strong>${" "}
                                        ${summarizeReading(rd, 2)}
                                      </div>
                                    `
                                  )}
                            </div>

                            <${ConceptActions}
                              conceptKey=${r.concept_key}
                              display=${r.simplified}
                              skill="reading"
                              audioUrl=${r.audio_url}
                              state=${live}
                            />
                          </div>
                        `;
                      })}
                    </div>
                  `}
                `}
        </div>
      `}

      ${!loading &&
      mode === "concept" &&
      conceptDetail.value &&
      html`
        <div>
          <div class="dict-entry">
            <div style="display:flex; justify-content:space-between; align-items:flex-start;">
              <div>
                <div class="dict-word">${conceptDetail.value.display}</div>
                <div style="color:var(--accent); font-weight:500;">
                  ${conceptDetail.value.primary_pinyin}
                </div>
              </div>
              <${StatusPill}
                state=${getLiveState(
                  conceptDetail.value.concept_key,
                  conceptDetail.value.kind === "char"
                    ? "writing"
                    : conceptDetail.value.kind === "grammar"
                      ? "grammar"
                      : "reading",
                  conceptDetail.value.states?.[
                    conceptDetail.value.kind === "char"
                      ? "writing"
                      : conceptDetail.value.kind === "grammar"
                        ? "grammar"
                        : "reading"
                  ]
                )}
              />
            </div>

            ${conceptDetail.value.lexeme &&
            html`
              <${SenseList}
                key=${conceptDetail.value.concept_key}
                senses=${conceptDetail.value.lexeme.senses}
                definitions=${conceptDetail.value.lexeme.definitions}
                showSecondaryByDefault=${true}
              />
              <div style="margin-top:6px;">
                <button
                  class="link-btn"
                  onClick=${() =>
                    openWordDetail(conceptDetail.value.lexeme.simplified, conceptDetail.value.concept_key)
                  }
                >
                  View all readings of ${conceptDetail.value.lexeme.simplified}
                </button>
              </div>
              <${ConceptActions}
                conceptKey=${conceptDetail.value.concept_key}
                display=${conceptDetail.value.display}
                skill="reading"
                audioUrl=${conceptDetail.value.audio_url}
                state=${getLiveState(
                  conceptDetail.value.concept_key,
                  "reading",
                  conceptDetail.value.states?.reading
                )}
              />
            `}

            ${conceptDetail.value.character &&
            html`
              <div style="font-size:13px; margin-top:8px;">
                <div>${conceptDetail.value.character.etymology?.definition || ""}</div>
                <div style="color:var(--ink-muted); margin-top:4px;">
                  ${formatCompactAnatomyFormula(conceptDetail.value.character)
                    ? `${formatCompactAnatomyFormula(conceptDetail.value.character)} · ${conceptDetail.value.character.stroke_count} strokes`
                    : `Radical: ${conceptDetail.value.character.radical} · ${conceptDetail.value.character.stroke_count} strokes · ${conceptDetail.value.character.decomposition}`}
                </div>
                ${conceptDetail.value.character.anatomy?.mnemonic &&
                html`
                  <div style="margin-top:6px; line-height:1.45;">
                    ${renderBoldText(conceptDetail.value.character.anatomy.mnemonic)}
                  </div>
                `}
                <div style="margin-top:8px; display:flex; gap:6px; flex-wrap:wrap;">
                  <button
                    class="btn btn-sm btn-primary"
                    onClick=${() => jumpToStrokePractice(conceptDetail.value.character.char)}
                  >
                    ✍ Practice Strokes
                  </button>
                  <button
                    class="btn btn-sm"
                    onClick=${() => jumpToCharacterExplorer(conceptDetail.value.character.char)}
                  >
                    🧩 Full Anatomy
                  </button>
                  <button
                    class="btn btn-sm"
                    onClick=${() => openWordDetail(conceptDetail.value.character.char)}
                  >
                    Word Entry
                  </button>
                  ${conceptDetail.value.audio_url &&
                  html`
                    <button class="btn btn-sm" onClick=${() => playAudio(conceptDetail.value.audio_url)}>
                      ▶ Audio
                    </button>
                  `}
                </div>
              </div>
            `}

            ${conceptDetail.value.grammar &&
            html`
              <div style="font-size:13px; margin-top:8px;">
                <div style="display:flex; gap:6px; flex-wrap:wrap; margin-bottom:6px;">
                  <span class="pill">Stage ${conceptDetail.value.grammar.stage}</span>
                  <span class="pill">${conceptDetail.value.grammar.category}</span>
                </div>
                <div style="color:var(--ink-muted); line-height:1.45;">
                  ${conceptDetail.value.grammar.summary}
                </div>
                <div style="margin-top:10px; display:flex; gap:6px; flex-wrap:wrap;">
                  <button
                    class="btn btn-sm btn-primary"
                    onClick=${() => jumpToGrammarConcept(conceptDetail.value.concept_key)}
                  >
                    Open Full Lesson ↗
                  </button>
                </div>
                <${ConceptActions}
                  conceptKey=${conceptDetail.value.concept_key}
                  display=${conceptDetail.value.grammar.title}
                  skill="grammar"
                  state=${getLiveState(
                    conceptDetail.value.concept_key,
                    "grammar",
                    conceptDetail.value.states?.grammar
                  )}
                />
              </div>
            `}
          </div>

          ${(conceptDetail.value.related_grammar || []).length > 0 &&
          html`
            <div style="margin:12px 0;">
              <div style="font-size:12px; color:var(--ink-muted); margin-bottom:6px;">
                Grammar Patterns Using This Word
              </div>
              <div style="display:flex; flex-direction:column; gap:6px;">
                ${conceptDetail.value.related_grammar.map(
                  (rg) => html`
                    <button
                      key=${rg.concept_key}
                      class="dict-grammar-link"
                      onClick=${() => jumpToGrammarConcept(rg.concept_key)}
                    >
                      <div style="display:flex; justify-content:space-between; gap:6px; align-items:center;">
                        <strong style="font-size:13px;">${rg.title}</strong>
                        <span class="pill" style="font-size:10.5px;">S${rg.stage}</span>
                      </div>
                      <div style="font-size:12px; color:var(--accent); font-family:var(--font-cjk); margin-top:2px;">
                        ${rg.pattern}
                      </div>
                    </button>
                  `
                )}
              </div>
            </div>
          `}

          ${(conceptDetail.value.characters || []).length > 0 &&
          html`
            <div style="font-size:12px; color:var(--ink-muted); margin:10px 0 6px;">Characters</div>
            ${conceptDetail.value.characters.map(
              (ch) => html`
                <div key=${ch.concept_key} class="char-chip">
                  <div class="char-glyph">${ch.char}</div>
                  <div style="flex:1;">
                    <div><strong>${ch.pinyin}</strong> · ${ch.stroke_count} strokes</div>
                    <div style="font-size:12px; color:var(--ink-muted);">${ch.etymology?.definition || ""}</div>
                    <button
                      class="btn btn-sm"
                      style="margin-top:5px;"
                      onClick=${() => jumpToStrokePractice(ch.char)}
                    >
                      ✍ Practice Stroke
                    </button>
                  </div>
                </div>
              `
            )}
          `}

          <${ContainingWordsSection}
            label=${conceptDetail.value.display}
            words=${conceptDetail.value.example_words}
          />

          <div style="margin-top:12px;">
            <div style="font-size:12px; color:var(--ink-muted); margin-bottom:4px;">
              ${conceptDetail.value.kind === "char"
                ? "Personal Character Mnemonic"
                : "Personal Word Usage Note"}
            </div>
            <textarea
              class="note-textarea"
              value=${noteDraft}
              onInput=${(e) => setNoteDraft(e.currentTarget.value)}
              placeholder=${conceptDetail.value.kind === "char"
                ? "Add your own character memory hook..."
                : "Add your own word usage note..."}
            ></textarea>
            <button
              class="btn btn-sm"
              style="margin-top:6px;"
              disabled=${savingNote}
              onClick=${saveConceptNote}
            >
              ${savingNote ? "Saving..." : "Save Note"}
            </button>
          </div>
        </div>
      `}
    </aside>
  `;
}
