// @ts-check
import { html } from "../html.js";
import { openTapLookup } from "../state.js";

/**
 * Renders Chinese text where tapping/clicking ANY character triggers the
 * neutral two-level pop-up dictionary (word + constituent characters).
 */
export function ChineseText({ text, className = "" }) {
  if (!text) return null;
  const chars = Array.from(text);
  return html`
    <span class=${className}>
      ${chars.map((ch, idx) => {
        const isHan = /[\u4e00-\u9fff\u3400-\u4dbf]/.test(ch);
        if (!isHan) return html`<span key=${idx}>${ch}</span>`;
        return html`
          <span
            key=${idx}
            class="tappable-char"
            title="Inspect ${ch}"
            onClick=${(e) => {
              e.stopPropagation();
              openTapLookup(text, idx);
            }}
          >
            ${ch}
          </span>
        `;
      })}
    </span>
  `;
}
