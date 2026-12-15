// @ts-check
import { useEffect, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  jumpToCharacterExplorer,
  jumpToComponentExplorer,
  jumpToStrokePractice,
  showToast,
} from "../state.js";
import { ROLE_COLORS, ROLE_LABELS } from "./CharacterSvg.js";

export const ARCHETYPE_LABELS = {
  pictograph: "Picture",
  ideograph: "Visual Concept",
  meaning_combo: "Meaning + Meaning",
  sound_meaning: "Meaning + Sound",
  simplified: "Simplified Form",
};

export const LAYOUT_GLYPHS = {
  single: "口",
  left_right: "⿰",
  top_bottom: "⿱",
  left_mid_right: "⿲",
  top_mid_bottom: "⿳",
  surround: "⿴",
  fused: "⿻",
};

/** @type {Map<string, Promise<any>>} */
const _compProfileCache = new Map();

function fetchComponentProfileCached(componentId) {
  if (!componentId) return Promise.resolve(null);
  if (!_compProfileCache.has(componentId)) {
    const p = api.getComponentDetail(componentId).catch(() => null);
    _compProfileCache.set(componentId, p);
  }
  return _compProfileCache.get(componentId);
}

/** Safely render `**bold**` keyword spans without innerHTML. */
export function renderBoldText(text) {
  if (!text) return null;
  const parts = String(text).split(/(\*\*[^*]+\*\*)/g);
  return parts.map((part, idx) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      return html`<strong key=${idx} class="anat-kw">${part.slice(2, -2)}</strong>`;
    }
    return part;
  });
}

function formatPhoneticCue(comp, omitSound = false) {
  if (comp.role !== "phonetic" && comp.role !== "both") return "";
  const snd = omitSound ? "" : comp.sound_hint || "";
  const rel = comp.phonetic_reliability;
  if (rel === "exact") return snd ? `${snd} =` : "exact";
  if (rel === "tone_shift") return snd ? `${snd} ~tone` : "~tone";
  if (rel === "near") return snd ? `${snd} ≈` : "near";
  if (rel === "drifted") return snd ? `${snd} drifted` : "drifted";
  return snd;
}

/**
 * Unified Character Anatomy & Mnemonic Panel.
 * Shared across StrokeView (open on unseen & post-completion) and CharactersView.
 */
export function AnatomyPanel({
  char,
  anatomy,
  initialNote = "",
  compact = false,
  collapsible = false,
  collapsed = false,
  onToggleCollapse = null,
  hoveredIdx = null,
  onHoverComponent = null,
  onNoteSaved = null,
  showExplorerLink = true,
}) {
  const [selectedCompId, setSelectedCompId] = useState(/** @type {string | null} */ (null));
  const [selectedCompIdx, setSelectedCompIdx] = useState(/** @type {number | null} */ (null));
  const [compProfile, setCompProfile] = useState(/** @type {any} */ (null));
  const [loadingComp, setLoadingComp] = useState(false);

  const [savedNote, setSavedNote] = useState(initialNote || "");
  const [noteDraft, setNoteDraft] = useState(initialNote || "");
  const [editingNote, setEditingNote] = useState(false);
  const [savingNote, setSavingNote] = useState(false);

  useEffect(() => {
    setSelectedCompId(null);
    setSelectedCompIdx(null);
    setCompProfile(null);
    setEditingNote(false);
    setSavedNote(initialNote || "");
    setNoteDraft(initialNote || "");
  }, [char, initialNote]);

  useEffect(() => {
    if (!selectedCompId) {
      setCompProfile(null);
      return;
    }
    let cancelled = false;
    setLoadingComp(true);
    fetchComponentProfileCached(selectedCompId).then((res) => {
      if (!cancelled) {
        setCompProfile(res);
        setLoadingComp(false);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [selectedCompId]);

  async function handleSaveNote() {
    if (!char) return;
    setSavingNote(true);
    try {
      await api.saveNote(`char:${char}`, noteDraft.trim());
      setSavedNote(noteDraft.trim());
      setEditingNote(false);
      if (onNoteSaved) onNoteSaved(noteDraft.trim());
      showToast("Personal character mnemonic saved");
    } catch (err) {
      showToast(`Failed to save mnemonic: ${err.message}`);
    } finally {
      setSavingNote(false);
    }
  }

  if (!anatomy) return null;

  const comps = anatomy.components || [];
  const archetypeLabel = ARCHETYPE_LABELS[anatomy.archetype] || anatomy.archetype;
  const layoutGlyph = LAYOUT_GLYPHS[anatomy.layout] || "";
  const pulled = anatomy.pulled_meta;

  return html`
    <div class=${`anatomy-panel ${compact ? "compact" : ""} ${collapsible && collapsed ? "collapsed" : ""}`}>
      <div
        class=${`anatomy-head ${collapsible ? "clickable" : ""}`}
        onClick=${collapsible && onToggleCollapse ? onToggleCollapse : undefined}
      >
        <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap; min-width:0;">
          ${collapsible &&
          html`
            <button
              type="button"
              class="anat-collapse-btn"
              aria-expanded=${!collapsed}
              aria-label=${collapsed ? "Expand character anatomy" : "Collapse character anatomy"}
              onClick=${(e) => {
                e.stopPropagation();
                if (onToggleCollapse) onToggleCollapse();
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
                ${collapsed
                  ? html`<path d="M6 3.5 10.5 8 6 12.5" />`
                  : html`<path d="M3.5 6 8 10.5 12.5 6" />`}
              </svg>
            </button>
          `}
          <span class="pill anatomy-archetype">${archetypeLabel}</span>
          ${layoutGlyph &&
          anatomy.layout !== "single" &&
          html`<span class="anat-layout-badge" title=${anatomy.layout.replaceAll("_", " ")}>${layoutGlyph}</span>`}
          ${pulled?.unlocks?.length > 0 &&
          html`
            <span class="pill queued" title=${`Pulled up from Band ${pulled.from_stage} as a key building block`}>
              Building block → ${pulled.unlocks.slice(0, 4).join(" ")}
            </span>
          `}
        </div>
        ${showExplorerLink &&
        char &&
        html`
          <button
            class="link-btn"
            style="font-size:12.5px;"
            onClick=${(e) => {
              e.stopPropagation();
              jumpToCharacterExplorer(char);
            }}
          >
            Anatomy & Families →
          </button>
        `}
      </div>

      ${(!collapsible || !collapsed) &&
      html`
        <div class="anatomy-body">

      ${comps.length > 0 &&
      html`
        <div class="anat-chip-row">
          ${comps.map((c, idx) => {
            const roleColor = ROLE_COLORS[c.role] || ROLE_COLORS.structural;
            const roleLabel = ROLE_LABELS[c.role] || c.role;
            const isActive = selectedCompId === c.component_id || hoveredIdx === idx;
            const isSoundOnly = !c.keyword && Boolean(c.sound_hint);
            const phonCue = formatPhoneticCue(c, isSoundOnly);
            const primaryTag =
              c.keyword || (c.sound_hint ? `${c.sound_hint} block` : c.canonical_glyph);

            return html`
              <button
                key=${`${c.component_id}-${idx}`}
                type="button"
                class=${`anat-comp-chip ${isActive ? "active" : ""}`}
                style=${`--role-color: ${roleColor};`}
                onMouseEnter=${() => onHoverComponent && onHoverComponent(c, idx)}
                onMouseLeave=${() =>
                  onHoverComponent && onHoverComponent(null, selectedCompIdx)}
                onFocus=${() => onHoverComponent && onHoverComponent(c, idx)}
                onBlur=${() =>
                  onHoverComponent && onHoverComponent(null, selectedCompIdx)}
                onClick=${() => {
                  const closing = selectedCompId === c.component_id && selectedCompIdx === idx;
                  const nextId = closing ? null : c.component_id;
                  const nextIdx = closing ? null : idx;
                  setSelectedCompId(nextId);
                  setSelectedCompIdx(nextIdx);
                  if (onHoverComponent) onHoverComponent(closing ? null : c, nextIdx);
                }}
                title="Hover to highlight strokes · Click for component details"
              >
                <span class="anat-chip-glyph">${c.surface_glyph || c.canonical_glyph}</span>
                <span class="anat-chip-meta">
                  <span class="anat-chip-kw">${primaryTag}</span>
                  <span class="anat-chip-role">
                    ${phonCue ? `${phonCue} · ${roleLabel}` : roleLabel}
                  </span>
                </span>
              </button>
            `;
          })}
        </div>
      `}

      ${selectedCompId &&
      html`
        <div class="anat-comp-popover">
          ${loadingComp && html`<div style="font-size:12.5px; color:var(--ink-muted);">Loading component...</div>`}
          ${!loadingComp &&
          compProfile &&
          html`
            <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
              <div style="display:flex; align-items:baseline; gap:8px; flex-wrap:wrap;">
                <span class="anat-pop-glyph">${compProfile.canonical_glyph}</span>
                ${compProfile.keyword &&
                html`<strong style="font-size:14px;">${compProfile.keyword}</strong>`}
                ${compProfile.sound_hint &&
                html`<span style="color:var(--accent); font-size:13px; font-weight:600;">${compProfile.sound_hint}</span>`}
                ${compProfile.variants?.length > 1 &&
                html`
                  <span style="font-size:12px; color:var(--ink-muted); font-family:var(--font-cjk);">
                    forms: ${compProfile.variants.join(" · ")}
                  </span>
                `}
              </div>
              <button
                class="btn btn-sm btn-ghost"
                style="padding:2px 6px;"
                onClick=${() => {
                  setSelectedCompId(null);
                  setSelectedCompIdx(null);
                  if (onHoverComponent) onHoverComponent(null, null);
                }}
                title="Close component info"
              >
                ×
              </button>
            </div>
            ${compProfile.shape_hook &&
            html`<div style="font-size:12.5px; margin-top:4px; line-height:1.45;">${compProfile.shape_hook}</div>`}
            ${compProfile.note &&
            html`<div style="font-size:12px; color:var(--ink-muted); margin-top:3px;">${compProfile.note}</div>`}
            ${compProfile.characters?.length > 0 &&
            html`
              <div class="anat-pop-siblings">
                <span style="font-size:11.5px; color:var(--ink-muted);">
                  Used in ${compProfile.char_count} chars:
                </span>
                ${compProfile.characters.slice(0, 8).map(
                  (sib) => html`
                    <button
                      key=${sib.char}
                      type="button"
                      class=${`anat-sib-pill status-${sib.writing_status || "unseen"}`}
                      onClick=${() => jumpToCharacterExplorer(sib.char)}
                      title=${`${sib.char} (${sib.pinyin}) — ${sib.definition}`}
                    >
                      <span>${sib.char}</span>
                      <span class="anat-sib-py">${sib.pinyin}</span>
                    </button>
                  `
                )}
              </div>
            `}
            <div style="display:flex; gap:8px; margin-top:7px; flex-wrap:wrap;">
              <button
                class="link-btn"
                style="font-size:12px;"
                onClick=${() => jumpToComponentExplorer(compProfile.component_id)}
              >
                Open full Component Profile →
              </button>
              ${compProfile.standalone_char &&
              compProfile.standalone_char.char !== char &&
              html`
                <button
                  class="link-btn"
                  style="font-size:12px; color:var(--ink-muted);"
                  onClick=${() => jumpToStrokePractice(compProfile.standalone_char.char)}
                >
                  ✍ Practice ${compProfile.standalone_char.char}
                </button>
              `}
            </div>
          `}
        </div>
      `}

      ${savedNote &&
      !editingNote &&
      html`
        <div class="anat-personal-note">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:6px;">
            <span class="anat-personal-label">Your character mnemonic</span>
            <button
              class="link-btn"
              style="font-size:11.5px; color:var(--ink-muted);"
              onClick=${() => setEditingNote(true)}
            >
              ✎ Edit
            </button>
          </div>
          <div style="font-size:13.5px; line-height:1.45; margin-top:2px;">${savedNote}</div>
        </div>
      `}

      ${anatomy.mnemonic &&
      html`
        <div class=${`anat-mnemonic ${savedNote ? "secondary" : ""}`}>
          ${renderBoldText(anatomy.mnemonic)}
        </div>
      `}

      ${anatomy.trad_note &&
      html`
        <div class="anat-trad-note">
          <span class="anat-trad-tag">Traditional</span>
          <span>${anatomy.trad_note}</span>
        </div>
      `}

      <div style="margin-top:8px;">
        ${!editingNote
          ? !savedNote &&
            html`
              <button
                class="link-btn"
                style="font-size:12px; color:var(--ink-muted);"
                onClick=${() => setEditingNote(true)}
              >
                + Add personal character mnemonic
              </button>
            `
          : html`
              <div style="margin-top:4px;">
                <textarea
                  class="note-textarea"
                  style="min-height:54px;"
                  value=${noteDraft}
                  onInput=${(e) => setNoteDraft(e.currentTarget.value)}
                  placeholder="Write your own character memory hook (saved separately from word usage notes)..."
                ></textarea>
                <div style="display:flex; gap:6px; margin-top:5px;">
                  <button
                    class="btn btn-sm btn-primary"
                    disabled=${savingNote}
                    onClick=${handleSaveNote}
                  >
                    ${savingNote ? "Saving..." : "Save Mnemonic"}
                  </button>
                  <button
                    class="btn btn-sm"
                    onClick=${() => {
                      setNoteDraft(savedNote);
                      setEditingNote(false);
                    }}
                  >
                    Cancel
                  </button>
                </div>
              </div>
            `}
      </div>
        </div>
      `}
    </div>
  `;
}
