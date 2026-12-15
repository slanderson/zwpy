// @ts-check
import { useEffect, useState } from "preact/hooks";
import { html } from "../html.js";

/**
 * Functional-role ink colors for multi-component character visualization:
 *   - semantic:  terracotta red (matches zwpy accent)
 *   - phonetic:  slate blue
 *   - both:      deep plum (meaning + sound)
 *   - shorthand: warm amber-ochre
 *   - structural / default: charcoal ink
 */
export const ROLE_COLORS = {
  semantic: "#b83b2a",
  phonetic: "#24578a",
  both: "#6e3b82",
  shorthand: "#9a6324",
  structural: "#2c3440",
};

export const ROLE_LABELS = {
  semantic: "meaning",
  phonetic: "sound",
  both: "meaning + sound",
  shorthand: "shorthand",
  structural: "structure",
};

export const HANZI_JSON_VERSION = "2";

/** @type {Map<string, Promise<any>>} */
const _hanziCache = new Map();
/** @type {Map<string, any>} */
const _hanziResolved = new Map();

export function fetchHanziJson(char) {
  if (!char) return Promise.resolve(null);
  if (!_hanziCache.has(char)) {
    const p = fetch(`/static/hanzi/${encodeURIComponent(char)}.json?v=${HANZI_JSON_VERSION}`)
      .then((r) => (r.ok ? r.json() : null))
      .catch(() => null)
      .then((d) => {
        _hanziResolved.set(char, d);
        return d;
      });
    _hanziCache.set(char, p);
  }
  return _hanziCache.get(char);
}

/**
 * Lightweight, zero-dependency multi-color SVG character renderer using local
 * Make Me a Hanzi paths + `componentStrokes` from `/static/hanzi/{char}.json`.
 *
 * Matches HanziWriter's exact 1024x1024 Make Me a Hanzi coordinate system
 * (y-flipped with baseline offset 900) so it aligns cleanly with StrokeView's canvas.
 */
export function CharacterSvg({
  char,
  size = 180,
  padding = 10,
  colorRoles = true,
  highlightComponentId = null,
  highlightComponentIdx = null,
  showGrid = true,
  className = "",
}) {
  const [state, setState] = useState(() => {
    if (char && _hanziResolved.has(char)) {
      const cached = _hanziResolved.get(char);
      return { char, data: cached, missing: !cached };
    }
    return { char, data: null, missing: false };
  });

  useEffect(() => {
    let cancelled = false;
    if (!char) {
      setState({ char: "", data: null, missing: false });
      return;
    }
    if (_hanziResolved.has(char)) {
      const cached = _hanziResolved.get(char);
      setState({ char, data: cached, missing: !cached });
      return;
    }
    setState({ char, data: null, missing: false });
    fetchHanziJson(char).then((d) => {
      if (!cancelled) setState({ char, data: d, missing: !d });
    });
    return () => {
      cancelled = true;
    };
  }, [char]);

  const data = state.char === char ? state.data : null;
  const isMissing = state.char === char && state.missing;

  const strokes = data?.strokes || [];
  const compStrokes = Array.isArray(data?.componentStrokes) ? data.componentStrokes : [];

  // Map stroke index -> { role, componentId, compIdx }
  /** @type {Map<number, { role: string, componentId: string, compIdx: number }>} */
  const strokeMeta = new Map();
  compStrokes.forEach((cs, idx) => {
    for (const sIdx of cs.strokes || []) {
      strokeMeta.set(sIdx, {
        role: cs.role || "structural",
        componentId: cs.component_id || "",
        compIdx: idx,
      });
    }
  });

  const hasHighlight =
    Boolean(highlightComponentId) ||
    (typeof highlightComponentIdx === "number" && highlightComponentIdx >= 0);

  // Match HanziWriter's exact Positioner transform:
  // Make Me a Hanzi coordinates live in x:[0..1024], y:[-124..900] (1024x1024 box)
  const inner = Math.max(10, size - padding * 2);
  const scale = inner / 1024;
  const xOffset = padding;
  const yOffset = padding + 900 * scale;

  return html`
    <svg
      class=${`char-svg ${className}`}
      width=${size}
      height=${size}
      viewBox=${`0 0 ${size} ${size}`}
      role="img"
      aria-label=${char ? `Character ${char} component breakdown` : ""}
    >
      ${showGrid &&
      html`
        <g class="char-svg-grid" stroke="#e4ded2" stroke-width="1" stroke-dasharray="4 4">
          <line x1=${size / 2} y1="0" x2=${size / 2} y2=${size} />
          <line x1="0" y1=${size / 2} x2=${size} y2=${size / 2} />
        </g>
      `}
      ${strokes.length > 0
        ? html`
            <g transform=${`translate(${xOffset}, ${yOffset}) scale(${scale}, ${-scale})`}>
              ${strokes.map((d, idx) => {
                const meta = strokeMeta.get(idx);
                let fill = "#1f242c";
                if (colorRoles && meta) {
                  fill = ROLE_COLORS[meta.role] || ROLE_COLORS.structural;
                }
                let opacity = 1;
                if (hasHighlight) {
                  const matchesIdx =
                    typeof highlightComponentIdx === "number" &&
                    highlightComponentIdx >= 0 &&
                    meta?.compIdx === highlightComponentIdx;
                  const matchesId =
                    Boolean(highlightComponentId) &&
                    meta?.componentId === highlightComponentId;
                  opacity = matchesIdx || matchesId ? 1 : 0.16;
                }
                return html`
                  <path
                    key=${idx}
                    d=${d}
                    fill=${fill}
                    opacity=${opacity}
                    style="transition: opacity 0.16s ease, fill 0.16s ease;"
                  />
                `;
              })}
            </g>
          `
        : isMissing &&
          char &&
          html`
            <text
              x="50%"
              y="54%"
              text-anchor="middle"
              dominant-baseline="middle"
              style="font-family:var(--font-cjk); font-size:${Math.round(size * 0.62)}px; fill:var(--ink);"
            >
              ${char}
            </text>
          `}
    </svg>
  `;
}
