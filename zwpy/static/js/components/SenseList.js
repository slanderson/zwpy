// @ts-check
import { useState } from "preact/hooks";
import { html } from "../html.js";
import { playAudio } from "../state.js";
import { ChineseText } from "./ChineseText.js";

/**
 * Render structured dictionary senses (core / secondary / rare) cleanly,
 * with POS badges, subtle usage tags, optional usage notes, and clickable
 * example sentences (with audio).
 */
export function SenseList({
  senses = [],
  definitions = [],
  showSecondaryByDefault = true,
  showExamples = true,
  examplesCollapsible = false,
  maxCore = 6,
}) {
  const [expanded, setExpanded] = useState(false);
  const [examplesOpen, setExamplesOpen] = useState(!examplesCollapsible);
  const [showRefDefs, setShowRefDefs] = useState(false);

  const validSenses = Array.isArray(senses) ? senses.filter((s) => s && s.gloss) : [];

  // Fallback if an entry has no structured senses yet
  if (!validSenses.length) {
    const defs = Array.isArray(definitions) ? definitions : [];
    if (!defs.length) return null;
    const visible = expanded ? defs : defs.slice(0, 4);
    return html`
      <ol class="sense-list">
        ${visible.map((d, i) => html`<li key=${i}>${d}</li>`)}
      </ol>
      ${defs.length > 4 &&
      html`
        <div style="margin-top:4px;">
          <button class="link-btn" onClick=${() => setExpanded((v) => !v)}>
            ${expanded ? "Show fewer" : `+ ${defs.length - 4} more`}
          </button>
        </div>
      `}
    `;
  }

  const coreSenses = validSenses.filter((s) => s.tier === "core");
  const secondarySenses = validSenses.filter((s) => s.tier === "secondary");
  const rareSenses = validSenses.filter((s) => s.tier === "rare");

  // Always show at least some senses even if all are secondary or rare
  let primaryVisible = coreSenses.slice(0, maxCore);
  let hiddenCore = coreSenses.slice(maxCore);
  let secondaryVisible = showSecondaryByDefault ? secondarySenses : [];
  let hiddenSecondary = showSecondaryByDefault ? [] : secondarySenses;
  let showingRareAsPrimary = false;

  if (!primaryVisible.length && secondarySenses.length) {
    primaryVisible = secondarySenses.slice(0, 3);
    secondaryVisible = showSecondaryByDefault ? secondarySenses.slice(3) : [];
    hiddenSecondary = showSecondaryByDefault ? [] : secondarySenses.slice(3);
  } else if (!primaryVisible.length && !secondarySenses.length) {
    primaryVisible = rareSenses.slice(0, 3);
    showingRareAsPrimary = true;
  }

  const extraList = [
    ...hiddenCore,
    ...hiddenSecondary,
    ...(showingRareAsPrimary ? rareSenses.slice(3) : rareSenses),
  ];

  const examplesVisible = showExamples && (!examplesCollapsible || examplesOpen);

  const renderSense = (s, idx) => {
    const tierClass =
      s.tier === "rare" ? "sense-rare" : s.tier === "secondary" ? "sense-secondary" : "";
    const ex = examplesVisible && s.example && s.example.zh ? s.example : null;
    return html`
      <li key=${s.id || idx} class=${tierClass}>
        <div>
          ${s.pos && html`<span class="pos-tag">${s.pos}</span>`}
          <span>${s.gloss}</span>
          ${(s.tags || []).slice(0, 3).map((t) => html`<span key=${t} class="usage-tag">${t}</span>`)}
        </div>
        ${s.usage_note && html`<div class="sense-note">${s.usage_note}</div>`}
        ${ex &&
        html`
          <div class="sense-example">
            <div class="sense-example-zh">
              <${ChineseText} text=${ex.zh} />
              ${ex.audio_url &&
              html`
                <button
                  class="btn btn-sm"
                  style="padding:1px 6px; font-size:11px;"
                  onClick=${() => playAudio(ex.audio_url)}
                  title="Play example audio"
                >
                  ▶
                </button>
              `}
            </div>
            ${ex.pinyin && html`<div class="sense-example-py">${ex.pinyin}</div>`}
            ${ex.en && html`<div class="sense-example-en">${ex.en}</div>`}
          </div>
        `}
      </li>
    `;
  };

  const displayed = expanded
    ? [...primaryVisible, ...secondaryVisible, ...extraList]
    : [...primaryVisible, ...secondaryVisible];

  const hasVisibleExamples = displayed.some((s) => s.example && s.example.zh);
  const showExamplesToggle = examplesCollapsible && showExamples && hasVisibleExamples;

  return html`
    <div>
      <ol class="sense-list">
        ${displayed.map(renderSense)}
      </ol>
      ${(extraList.length > 0 ||
        showExamplesToggle ||
        (definitions && definitions.length > 0 && showSecondaryByDefault)) &&
      html`
        <div style="display:flex; gap:12px; flex-wrap:wrap; margin-top:6px;">
          ${showExamplesToggle &&
          html`
            <button class="link-btn" onClick=${() => setExamplesOpen((v) => !v)}>
              ${examplesOpen ? "Hide examples" : "Show examples"}
            </button>
          `}
          ${extraList.length > 0 &&
          html`
            <button class="link-btn" onClick=${() => setExpanded((v) => !v)}>
              ${expanded ? "Show fewer senses" : `+ ${extraList.length} more ${extraList.length === 1 ? "sense" : "senses"}`}
            </button>
          `}
          ${showSecondaryByDefault &&
          definitions &&
          definitions.length > 0 &&
          html`
            <button
              class="link-btn"
              style="color:var(--ink-muted);"
              onClick=${() => setShowRefDefs((v) => !v)}
            >
              ${showRefDefs ? "Hide CC-CEDICT" : "CC-CEDICT"}
            </button>
          `}
        </div>
      `}
      ${showRefDefs &&
      definitions &&
      definitions.length > 0 &&
      html`
        <div style="margin-top:6px; padding:6px 8px; background:var(--bg); border-radius:6px; font-size:12px; color:var(--ink-muted); line-height:1.45;">
          ${definitions.join(" · ")}
        </div>
      `}
    </div>
  `;
}
