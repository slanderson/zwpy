// @ts-check
import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  conceptDetail,
  getLiveState,
  inspectorLoading,
  inspectorMode,
  inspectorOpen,
  jumpToStrokePractice,
  lookupData,
  openConceptDetail,
  playAudio,
  runDictionarySearch,
  searchQuery,
  searchResults,
  showToast,
  submitEvent,
} from "../state.js";
import { StatusPill } from "./StatusPill.js";

function ConceptActions({ conceptKey, skill = "reading", audioUrl = "", compact = false }) {
  async function setStatus(outcome, label, extraMeta = {}) {
    await submitEvent({
      concept_key: conceptKey,
      skill,
      event_type: "manual_status",
      prompt_type: "dictionary_drawer",
      outcome,
      meta: extraMeta,
    });
    showToast(label);
  }

  async function flagUnknown() {
    await submitEvent({
      concept_key: conceptKey,
      skill,
      event_type: "flagged_unknown",
      prompt_type: "dictionary_drawer",
      outcome: "unknown",
    });
    showToast("Flagged unknown — queued for review");
  }

  return html`
    <div style="display:flex; flex-wrap:wrap; gap:6px; margin-top:8px;">
      ${audioUrl &&
      html`
        <button class="btn btn-sm" onClick=${() => playAudio(audioUrl)} title="Play audio">
          ▶ Audio
        </button>
      `}
      <button class="btn btn-sm" onClick=${() => setStatus("queued", "Added to SRS queue")}>
        + SRS
      </button>
      <button
        class="btn btn-sm"
        onClick=${() => setStatus("refresh", "Queued for Refresh", { prior_familiarity: true })}
      >
        ↻ Refresh
      </button>
      <button class="btn btn-sm btn-retire" onClick=${() => setStatus("retired", "Marked known & retired")}>
        ✓ Retire
      </button>
      ${!compact &&
      html`
        <button class="btn btn-sm" onClick=${flagUnknown} title="Explicitly flag as forgotten/unknown">
          Flag Unknown
        </button>
      `}
    </div>
  `;
}

export function DictionaryInspector({ inputRef }) {
  const [localInput, setLocalInput] = useState(searchQuery.value);
  const [noteDraft, setNoteDraft] = useState("");
  const [savingNote, setSavingNote] = useState(false);

  useEffect(() => {
    setLocalInput(searchQuery.value);
  }, [searchQuery.value]);

  useEffect(() => {
    if (conceptDetail.value) {
      setNoteDraft(conceptDetail.value.note_md || "");
    }
  }, [conceptDetail.value]);

  const debounceRef = useRef(null);
  function onSearchInput(val) {
    setLocalInput(val);
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      runDictionarySearch(val);
    }, 140);
  }

  async function saveNote() {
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

  return html`
    <div
      class=${`mobile-backdrop ${inspectorOpen.value ? "open" : ""}`}
      onClick=${() => (inspectorOpen.value = false)}
    ></div>
    <aside class=${`inspector-pane ${inspectorOpen.value ? "open" : ""}`}>
      <div class="inspector-header">
        <strong style="font-size:15px;">Dictionary Inspector</strong>
        <div style="display:flex; gap:6px; align-items:center;">
          <span style="font-size:11.5px; color:var(--ink-muted);">Neutral lookup</span>
          <button
            class="btn btn-sm mobile-dict-toggle"
            onClick=${() => (inspectorOpen.value = false)}
          >
            Close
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
      mode === "lookup" &&
      lookupData.value &&
      html`
        <div>
          <div style="font-size:12px; color:var(--ink-muted); margin-bottom:8px;">
            Word matches for <strong>${lookupData.value.tapped_char}</strong>
          </div>
          ${(lookupData.value.candidates || []).map((c) => {
            const live = getLiveState(c.concept_key, "reading", c.reading_state);
            return html`
              <div key=${c.concept_key} class="dict-entry">
                <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
                  <div>
                    <span
                      class="dict-word"
                      style="cursor:pointer;"
                      onClick=${() => openConceptDetail(c.concept_key)}
                    >
                      ${c.simplified}
                    </span>
                    ${c.traditional !== c.simplified &&
                    html`<span style="margin-left:6px; color:var(--ink-muted); font-family:var(--font-cjk);">(${c.traditional})</span>`}
                    <div style="color:var(--accent); font-size:14px; font-weight:500;">
                      ${c.pinyin_marked}
                      ${c.pos && html`<span style="color:var(--ink-muted); margin-left:6px; font-size:12px;">${c.pos}</span>`}
                    </div>
                  </div>
                  <${StatusPill} state=${live} />
                </div>
                ${c.badges?.length > 0 &&
                html`
                  <div style="display:flex; flex-wrap:wrap; gap:4px; margin-top:6px;">
                    ${c.badges.slice(0, 4).map((b) => html`<span key=${b} class="pill">${b}</span>`)}
                  </div>
                `}
                <div style="font-size:13.5px; margin-top:6px; line-height:1.45;">
                  ${(c.definitions || []).slice(0, 4).join(" · ")}
                </div>
                <${ConceptActions}
                  conceptKey=${c.concept_key}
                  skill="reading"
                  audioUrl=${c.audio_url}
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
              return html`
                <div key=${ch.concept_key} class="char-chip">
                  <div class="char-glyph">${ch.char}</div>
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
                      Radical: ${ch.radical || "—"} · ${ch.stroke_count} strokes · ${ch.decomposition || ""}
                    </div>
                    ${ch.etymology?.hint &&
                    html`<div style="font-size:11.5px; color:var(--ink-muted); margin-top:2px;">${ch.etymology.hint}</div>`}
                    <div style="display:flex; gap:6px; margin-top:6px; flex-wrap:wrap;">
                      <button
                        class="btn btn-sm"
                        onClick=${() => jumpToStrokePractice(ch.char)}
                      >
                        ✍ Practice Stroke
                      </button>
                      <button
                        class="btn btn-sm"
                        onClick=${() => openConceptDetail(ch.concept_key)}
                      >
                        Details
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
            : searchResults.value.length === 0
              ? html`<div style="color:var(--ink-muted); font-size:13.5px;">No matches for "${searchQuery.value}".</div>`
              : searchResults.value.map((r) => {
                  const live = getLiveState(r.concept_key, "reading", r.reading_state);
                  return html`
                    <div key=${r.concept_key} class="dict-entry">
                      <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
                        <div style="cursor:pointer;" onClick=${() => openConceptDetail(r.concept_key)}>
                          <span class="dict-word" style="font-size:22px;">${r.simplified}</span>
                          <span style="margin-left:8px; color:var(--accent); font-size:14px;">${r.pinyin_marked}</span>
                        </div>
                        <${StatusPill} state=${live} />
                      </div>
                      <div style="font-size:13px; margin-top:4px;">
                        ${(r.definitions || []).slice(0, 3).join(" · ")}
                      </div>
                      <${ConceptActions}
                        conceptKey=${r.concept_key}
                        skill="reading"
                        audioUrl=${r.audio_url}
                        compact=${true}
                      />
                    </div>
                  `;
                })}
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
                  conceptDetail.value.kind === "char" ? "writing" : "reading",
                  conceptDetail.value.states?.[conceptDetail.value.kind === "char" ? "writing" : "reading"]
                )}
              />
            </div>

            ${conceptDetail.value.lexeme &&
            html`
              <div style="font-size:13.5px; margin-top:8px; line-height:1.45;">
                ${conceptDetail.value.lexeme.definitions.join(" · ")}
              </div>
              <${ConceptActions}
                conceptKey=${conceptDetail.value.concept_key}
                skill="reading"
                audioUrl=${conceptDetail.value.audio_url}
              />
            `}

            ${conceptDetail.value.character &&
            html`
              <div style="font-size:13px; margin-top:8px;">
                <div>${conceptDetail.value.character.etymology?.definition || ""}</div>
                <div style="color:var(--ink-muted); margin-top:4px;">
                  Radical: ${conceptDetail.value.character.radical} · ${conceptDetail.value.character.stroke_count} strokes · ${conceptDetail.value.character.decomposition}
                </div>
                <div style="margin-top:8px; display:flex; gap:6px;">
                  <button
                    class="btn btn-sm btn-primary"
                    onClick=${() => jumpToStrokePractice(conceptDetail.value.character.char)}
                  >
                    ✍ Practice Strokes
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
          </div>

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

          <div style="margin-top:12px;">
            <div style="font-size:12px; color:var(--ink-muted); margin-bottom:4px;">Personal Note / Mnemonic</div>
            <textarea
              class="note-textarea"
              value=${noteDraft}
              onInput=${(e) => setNoteDraft(e.currentTarget.value)}
              placeholder="Add your own memory hook or usage note..."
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
      `}
    </aside>
  `;
}
