// @ts-check
import { html } from "../html.js";
import { openTapLookup } from "../state.js";

const TRAILING_PUNCT_RE = /^[。！？，、；：）》”’…,.!?;:)\]]$/;
const LEADING_PUNCT_RE = /^[（《“‘(\[]$/;

/**
 * Renders Chinese text where tapping/clicking ANY character triggers the
 * neutral two-level pop-up dictionary (word + constituent characters), while
 * keeping CJK punctuation attached to adjacent characters so it never orphans
 * onto its own line.
 */
export function ChineseText({ text, className = "" }) {
  if (!text) return null;
  const chars = Array.from(text);
  const tokens = [];
  let offset = 0;
  for (const ch of chars) {
    tokens.push({ ch, offset, isHan: /[\u4e00-\u9fff\u3400-\u4dbf]/.test(ch) });
    offset += ch.length;
  }

  // Group leading/trailing punctuation with adjacent char into unbreakable clusters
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

  const renderTok = (t, key) =>
    t.isHan
      ? html`<span
          key=${key}
          class="tappable-char"
          title="Inspect ${t.ch}"
          onClick=${(e) => {
            e.stopPropagation();
            openTapLookup(text, t.offset);
          }}
        >${t.ch}</span>`
      : html`<span key=${key}>${t.ch}</span>`;

  return html`<span class=${className}>${groups.map((grp, gIdx) =>
    grp.length === 1
      ? renderTok(grp[0], gIdx)
      : html`<span key=${gIdx} class="cjk-cluster">${grp.map((t, k) => renderTok(t, k))}</span>`
  )}</span>`;
}
