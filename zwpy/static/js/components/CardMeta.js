// @ts-check
import { useEffect, useState } from "preact/hooks";
import { html } from "../html.js";
import { StatusPill } from "./StatusPill.js";

/**
 * Partition curriculum badges into one primary badge (preferring e.g. HSK3 or Write)
 * and any remaining badges shown inside an optional overflow dropdown pill.
 */
function splitBadges(badges, preferPrefixes) {
  const list = Array.isArray(badges) ? badges.filter(Boolean) : [];
  if (!list.length) return { primary: null, extras: [] };

  let primaryIdx = -1;
  for (const pref of preferPrefixes || []) {
    primaryIdx = list.findIndex((b) => b.startsWith(pref));
    if (primaryIdx >= 0) break;
  }
  if (primaryIdx < 0) primaryIdx = 0;

  const primary = list[primaryIdx];
  const extras = list.filter((_, i) => i !== primaryIdx);
  return { primary, extras };
}

/**
 * Unified single-row card top bar across Vocab, Strokes, and Grammar:
 * - Left: status pill + primary track badge + optional vertical-dots overflow pill
 * - Right: Undo / Skip / Audio controls
 * - Optional compact flags strip below for special states (Learning Step, Fast-Track, Mature)
 */
export function CardMeta({
  state = null,
  statusLabel = "",
  statusClass = "",
  primaryBadge = "",
  badges = [],
  preferBadgePrefixes = ["HSK3"],
  resetKey = "",
  isLearningStep = false,
  priorFamiliarity = false,
  suggestRetire = false,
  canUndo = false,
  onUndo = null,
  canSkip = false,
  onSkip = null,
  audioUrl = "",
  onPlayAudio = null,
  audioTitle = "Play pronunciation (R)",
}) {
  const [moreOpen, setMoreOpen] = useState(false);

  useEffect(() => {
    setMoreOpen(false);
  }, [resetKey]);

  useEffect(() => {
    if (!moreOpen) return;
    const close = () => setMoreOpen(false);
    window.addEventListener("click", close);
    return () => window.removeEventListener("click", close);
  }, [moreOpen]);

  const { primary: derivedPrimary, extras: derivedExtras } = splitBadges(
    badges,
    preferBadgePrefixes
  );
  const shownPrimary = primaryBadge || derivedPrimary;
  const extraBadges = primaryBadge
    ? (Array.isArray(badges) ? badges.filter((b) => b && b !== primaryBadge) : [])
    : derivedExtras;

  const stab =
    state?.stability != null && state.stability >= 1
      ? `${Math.round(state.stability)}d`
      : "";

  let statusEl = null;
  if (isLearningStep) {
    statusEl = html`<span class="pill learning">Learning Step</span>`;
  } else if (priorFamiliarity) {
    statusEl = html`<span class="pill refresh">Fast-Track</span>`;
  } else if (suggestRetire) {
    statusEl = html`<span class="pill retired">Mature${stab ? ` · ${stab}` : ""}</span>`;
  } else if (state) {
    statusEl = html`<${StatusPill} state=${state} />`;
  } else if (statusLabel) {
    statusEl = html`<span class=${`pill ${statusClass}`}>${statusLabel}</span>`;
  }

  return html`
    <div class="card-meta">
      <div class="card-meta-left">
        ${statusEl}
        ${shownPrimary && html`<span class="pill">${shownPrimary}</span>`}
        ${extraBadges.length > 0 &&
        html`
          <div class="pill-more-wrap" onClick=${(e) => e.stopPropagation()}>
            <button
              type="button"
              class=${`pill pill-more-btn ${moreOpen ? "open" : ""}`}
              aria-label="More tracks"
              aria-expanded=${moreOpen}
              title="Other tracks"
              onClick=${() => setMoreOpen((v) => !v)}
            >
              <svg
                viewBox="0 0 12 12"
                width="12"
                height="12"
                fill="currentColor"
                aria-hidden="true"
              >
                <circle cx="6" cy="2.25" r="1.15" />
                <circle cx="6" cy="6" r="1.15" />
                <circle cx="6" cy="9.75" r="1.15" />
              </svg>
            </button>
            ${moreOpen &&
            html`
              <div class="pill-more-menu" role="menu">
                <div class="pill-more-heading">Other tracks</div>
                <div class="pill-more-list">
                  ${extraBadges.map((b) => html`<span key=${b} class="pill">${b}</span>`)}
                </div>
              </div>
            `}
          </div>
        `}
      </div>

      <div class="card-meta-actions">
        ${canUndo &&
        onUndo &&
        html`
          <button class="btn btn-sm" onClick=${onUndo} title="Undo last review (Z)">
            ↺<span class="undo-label"> Undo</span> <span class="kbd">Z</span>
          </button>
        `}
        ${canSkip &&
        onSkip &&
        html`
          <button
            class="btn btn-sm"
            onClick=${onSkip}
            title="Skip for now — move to end of due queue (S)"
          >
            Skip → <span class="kbd">S</span>
          </button>
        `}
        ${audioUrl &&
        onPlayAudio &&
        html`
          <button class="btn btn-sm" onClick=${onPlayAudio} title=${audioTitle}>
            ▶ Audio <span class="kbd">R</span>
          </button>
        `}
      </div>
    </div>
  `;
}
