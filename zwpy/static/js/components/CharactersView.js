// @ts-check
import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  charExplorerTarget,
  getLiveState,
  jumpToStrokePractice,
  openWordDetail,
  playAudio,
  showToast,
} from "../state.js";
import { AnatomyPanel, LAYOUT_GLYPHS } from "./AnatomyPanel.js";
import { CharacterSvg, HANZI_JSON_VERSION, ROLE_COLORS, ROLE_LABELS } from "./CharacterSvg.js";
import { StatusPill } from "./StatusPill.js";

const CATEGORY_LABELS = {
  "": "All Themes",
  people_body: "People & Body",
  nature: "Nature",
  home_objects: "Home & Objects",
  actions_tools: "Actions & Tools",
  animals: "Animals",
  abstract_numbers: "Abstract & Numbers",
  phonetic_block: "Sound Blocks",
  simplified_shorthand: "Simplified Shorthands",
};

const KIND_LABELS = {
  "": "All Types",
  standalone: "Standalone",
  bound_semantic: "Bound Radicals",
  bound_phonetic: "Sound Blocks",
  variant: "Variants",
  simplified_mark: "Shorthand",
};

const ROLE_SECTION_TITLES = {
  semantic: "Gives Meaning (Semantic)",
  phonetic: "Gives Sound (Phonetic)",
  both: "Gives Meaning + Sound",
  structural: "Visual Structure",
  shorthand: "Simplified Shorthand",
};

function CharMiniTile({ item, onSelectChar }) {
  const status = item.writing_status || "unseen";
  return html`
    <button
      type="button"
      class=${`char-family-tile status-${status}`}
      onClick=${() => onSelectChar(item.char)}
      title=${`${item.char} (${item.pinyin}) — ${item.definition}`}
    >
      <div class="char-family-glyph">${item.char}</div>
      <div class="char-family-py">${item.pinyin}</div>
      ${item.phonetic_reliability &&
      html`
        <div class="char-family-rel">
          ${item.phonetic_reliability === "exact"
            ? "= exact"
            : item.phonetic_reliability === "tone_shift"
              ? "~ tone"
              : item.phonetic_reliability === "near"
                ? "≈ near"
                : "drifted"}
        </div>
      `}
    </button>
  `;
}

/**
 * Dedicated Characters & Components Explorer (separate from Dictionary's word/usage focus).
 * Modes:
 *   - atlas:     Building-Block Atlas (browse ~250 core or all curated components with live mastery)
 *   - component: Component Profile (variants, shape hook, sound family, characters grouped by role)
 *   - char:      Full Character Anatomy (interactive multi-color SVG, recursive tree, families, confusables)
 */
export function CharactersView() {
  const target = charExplorerTarget.value;
  const [mode, setMode] = useState(target.mode || "atlas");
  const [selectedChar, setSelectedChar] = useState(target.char || "");
  const [selectedCompId, setSelectedCompId] = useState(target.componentId || "");
  const [jumpInput, setJumpInput] = useState("");

  // Atlas state
  const [atlasData, setAtlasData] = useState(/** @type {any} */ (null));
  const [atlasLoading, setAtlasLoading] = useState(false);
  const [atlasCategory, setAtlasCategory] = useState("");
  const [atlasKind, setAtlasKind] = useState("");
  const [atlasMinChars, setAtlasMinChars] = useState(3);
  const [atlasQuery, setAtlasQuery] = useState("");
  const [atlasSort, setAtlasSort] = useState("usage");

  // Component profile state
  const [compDetail, setCompDetail] = useState(/** @type {any} */ (null));
  const [compLoading, setCompLoading] = useState(false);

  // Character detail state
  const [charDetail, setCharDetail] = useState(/** @type {any} */ (null));
  const [charLoading, setCharLoading] = useState(false);
  const [hoveredCompIdx, setHoveredCompIdx] = useState(/** @type {number | null} */ (null));
  const [showColorRoles, setShowColorRoles] = useState(true);
  const [animating, setAnimating] = useState(false);
  const animHostRef = useRef(null);
  const animTimersRef = useRef(/** @type {number[]} */ ([]));

  function clearAnimTimers() {
    for (const id of animTimersRef.current) clearTimeout(id);
    animTimersRef.current = [];
  }

  useEffect(() => {
    clearAnimTimers();
    if (animHostRef.current) animHostRef.current.innerHTML = "";
    setAnimating(false);
    return () => clearAnimTimers();
  }, [selectedChar, mode]);

  // Sync external deep links from StrokeView / DictionaryInspector
  useEffect(() => {
    const t = charExplorerTarget.value;
    if (!t) return;
    if (t.mode === "char" && t.char) {
      setMode("char");
      setSelectedChar(t.char);
    } else if (t.mode === "component" && t.componentId) {
      setMode("component");
      setSelectedCompId(t.componentId);
    } else if (t.mode === "atlas") {
      setMode("atlas");
    }
  }, [charExplorerTarget.value]);

  function openAtlas() {
    setMode("atlas");
    charExplorerTarget.value = { mode: "atlas" };
  }

  function openChar(ch) {
    if (!ch) return;
    setSelectedChar(ch);
    setHoveredCompIdx(null);
    setAnimating(false);
    setMode("char");
    charExplorerTarget.value = { mode: "char", char: ch };
  }

  function openComponent(cid) {
    if (!cid) return;
    setSelectedCompId(cid);
    setMode("component");
    charExplorerTarget.value = { mode: "component", componentId: cid };
  }

  // Load Atlas
  useEffect(() => {
    if (mode !== "atlas") return;
    let cancelled = false;
    setAtlasLoading(true);
    api
      .listComponents({
        category: atlasCategory,
        kind: atlasKind,
        q: atlasQuery.trim(),
        minChars: atlasQuery.trim() ? 0 : atlasMinChars,
        sort: atlasSort,
      })
      .then((res) => {
        if (!cancelled) setAtlasData(res);
      })
      .catch((err) => {
        if (!cancelled) showToast(`Failed to load components: ${err.message}`);
      })
      .finally(() => {
        if (!cancelled) setAtlasLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [mode, atlasCategory, atlasKind, atlasMinChars, atlasQuery, atlasSort]);

  // Load Component Profile
  useEffect(() => {
    if (mode !== "component" || !selectedCompId) return;
    let cancelled = false;
    setCompLoading(true);
    api
      .getComponentDetail(selectedCompId)
      .then((res) => {
        if (!cancelled) setCompDetail(res);
      })
      .catch((err) => {
        if (!cancelled) showToast(`Component not found: ${err.message}`);
      })
      .finally(() => {
        if (!cancelled) setCompLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [mode, selectedCompId]);

  // Load Character Detail
  useEffect(() => {
    if (mode !== "char" || !selectedChar) return;
    let cancelled = false;
    setCharLoading(true);
    setHoveredCompIdx(null);
    setAnimating(false);
    api
      .getCharacterDetail(selectedChar)
      .then((res) => {
        if (!cancelled) setCharDetail(res);
      })
      .catch((err) => {
        if (!cancelled) showToast(`Character not found: ${err.message}`);
      })
      .finally(() => {
        if (!cancelled) setCharLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [mode, selectedChar]);

  function onJumpSubmit(e) {
    e.preventDefault();
    const raw = jumpInput.trim();
    if (!raw) return;
    const hanzi = Array.from(raw).find((c) => /[\u4e00-\u9fff]/.test(c));
    if (hanzi) {
      openChar(hanzi);
      setJumpInput("");
    } else {
      setAtlasQuery(raw);
      openAtlas();
    }
  }

  function playAnimation() {
    const ch = charDetail?.char;
    const HW = /** @type {any} */ (window).HanziWriter;
    if (!ch || !HW) return;
    clearAnimTimers();
    setAnimating(true);
    const startId = window.setTimeout(() => {
      const el = animHostRef.current;
      if (!el) return;
      el.innerHTML = "";
      const writer = HW.create(el, ch, {
        width: 196,
        height: 196,
        padding: 10,
        showOutline: true,
        showCharacter: false,
        strokeColor: "#1f242c",
        radicalColor: "#1f242c",
        outlineColor: "#e4ded2",
        strokeAnimationSpeed: 2.2,
        delayBetweenStrokes: 250,
        charDataLoader: (character, onComplete, onError) => {
          fetch(`/static/hanzi/${encodeURIComponent(character)}.json?v=${HANZI_JSON_VERSION}`)
            .then((r) => (r.ok ? r.json() : Promise.reject(new Error("Missing stroke data"))))
            .then(onComplete)
            .catch(onError);
        },
      });
      writer.animateCharacter({
        onComplete: () => {
          const endId = window.setTimeout(() => {
            if (animHostRef.current) animHostRef.current.innerHTML = "";
            setAnimating(false);
          }, 350);
          animTimersRef.current.push(endId);
        },
      });
    }, 0);
    animTimersRef.current.push(startId);
  }

  return html`
    <div class="chars-layout">
      <div class="study-toolbar chars-toolbar" style="margin-bottom:0;">
        ${mode !== "atlas" &&
        html`
          <button class="btn btn-sm toolbar-compact-btn" onClick=${openAtlas}>
            ← Component Atlas
          </button>
        `}

        <form onSubmit=${onJumpSubmit} class="toolbar-inline-form toolbar-inspect-form">
          <input
            type="search"
            class="quick-search-input toolbar-inspect-input"
            placeholder="Char/keyword"
            aria-label="Inspect character or keyword"
            value=${jumpInput}
            onInput=${(e) => setJumpInput(e.currentTarget.value)}
          />
          <button class="btn btn-sm toolbar-compact-btn" type="submit">Inspect</button>
        </form>
      </div>

      ${mode === "atlas" &&
      html`
        <div class="panel">
          <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:10px; flex-wrap:wrap; margin-bottom:12px;">
            <div>
              <h2 style="margin:0; font-size:18px;">Building-Block Atlas</h2>
              <p style="margin:3px 0 0; font-size:13px; color:var(--ink-muted);">
                Explore recurring meaning radicals, sound blocks, and simplified shorthands overlaid with your writing progress.
              </p>
            </div>
            <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">
              <button
                class=${`btn btn-sm ${atlasMinChars === 3 ? "btn-primary" : ""}`}
                onClick=${() => setAtlasMinChars(3)}
              >
                Core (≥ 3 chars)
              </button>
              <button
                class=${`btn btn-sm ${atlasMinChars === 0 ? "btn-primary" : ""}`}
                onClick=${() => setAtlasMinChars(0)}
              >
                All Curated
              </button>
            </div>
          </div>

          <div class="atlas-filter-bar">
            <input
              type="search"
              class="quick-search-input"
              style="flex:1; min-width:160px;"
              placeholder="Filter by glyph, keyword (water, roof), or pinyin (qing, gen)..."
              value=${atlasQuery}
              onInput=${(e) => setAtlasQuery(e.currentTarget.value)}
            />
            <select
              class="atlas-select"
              value=${atlasCategory}
              onChange=${(e) => setAtlasCategory(e.currentTarget.value)}
            >
              ${Object.entries(CATEGORY_LABELS).map(
                ([k, lbl]) => html`<option key=${k} value=${k}>${lbl}</option>`
              )}
            </select>
            <select
              class="atlas-select"
              value=${atlasKind}
              onChange=${(e) => setAtlasKind(e.currentTarget.value)}
            >
              ${Object.entries(KIND_LABELS).map(
                ([k, lbl]) => html`<option key=${k} value=${k}>${lbl}</option>`
              )}
            </select>
            <select
              class="atlas-select"
              value=${atlasSort}
              onChange=${(e) => setAtlasSort(e.currentTarget.value)}
            >
              <option value="usage">Most Productive</option>
              <option value="mastery">Most Learned</option>
              <option value="alpha">A–Z</option>
            </select>
          </div>

          ${atlasLoading && html`<div style="color:var(--ink-muted); font-size:13.5px; padding:16px 0;">Loading building blocks...</div>`}

          ${!atlasLoading &&
          atlasData &&
          html`
            <div style="font-size:12px; color:var(--ink-muted); margin-bottom:10px;">
              Showing <strong>${atlasData.total}</strong> component${atlasData.total === 1 ? "" : "s"}
            </div>
            <div class="atlas-grid">
              ${(atlasData.components || []).map((c) => {
                const pct = c.char_count > 0 ? Math.round((c.known_count * 100) / c.char_count) : 0;
                const primaryLabel = c.keyword || (c.sound_hint ? `${c.sound_hint} sound` : c.canonical_glyph);
                return html`
                  <button
                    key=${c.component_id}
                    type="button"
                    class="atlas-card"
                    onClick=${() => openComponent(c.component_id)}
                  >
                    <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:6px;">
                      <div style="display:flex; align-items:baseline; gap:6px;">
                        <span class="atlas-glyph">${c.canonical_glyph}</span>
                        ${c.variants?.length > 1 &&
                        html`
                          <span class="atlas-variants">
                            ${c.variants.filter((v) => v !== c.canonical_glyph).slice(0, 2).join(" ")}
                          </span>
                        `}
                      </div>
                      <span class="pill" style="font-size:10.5px;">${c.char_count}</span>
                    </div>
                    <div class="atlas-title">
                      <span>${primaryLabel}</span>
                      ${c.keyword &&
                      c.sound_hint &&
                      html`<span class="atlas-sound">${c.sound_hint}</span>`}
                    </div>
                    <div class="atlas-bar-wrap" title=${`${c.known_count} known / ${c.char_count} curated characters`}>
                      <div class="atlas-bar-fill" style=${`width:${pct}%;`}></div>
                    </div>
                    <div class="atlas-meta">
                      <span>${c.known_count}/${c.char_count} known</span>
                      <span>
                        ${c.phonetic_count > 0 && c.semantic_count > 0
                          ? "meaning · sound"
                          : c.phonetic_count > 0
                            ? "sound"
                            : c.kind === "simplified_mark"
                              ? "shorthand"
                              : "meaning"}
                      </span>
                    </div>
                  </button>
                `;
              })}
            </div>
          `}
        </div>
      `}

      ${mode === "component" &&
      html`
        <div class="panel">
          ${compLoading && html`<div style="color:var(--ink-muted);">Loading component profile...</div>`}
          ${!compLoading &&
          compDetail &&
          html`
            <div class="comp-hero">
              <div class="comp-hero-glyph">${compDetail.canonical_glyph}</div>
              <div style="flex:1; min-width:0;">
                <div style="display:flex; align-items:baseline; gap:8px; flex-wrap:wrap;">
                  <h2 style="margin:0; font-size:22px;">
                    ${compDetail.keyword || (compDetail.sound_hint ? `${compDetail.sound_hint} sound block` : compDetail.canonical_glyph)}
                  </h2>
                  ${compDetail.keyword &&
                  compDetail.sound_hint &&
                  html`<span style="color:var(--accent); font-size:16px; font-weight:600;">${compDetail.sound_hint}</span>`}
                </div>
                <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap; margin-top:5px;">
                  <span class="pill">${KIND_LABELS[compDetail.kind] || compDetail.kind}</span>
                  ${compDetail.category &&
                  html`<span class="pill">${CATEGORY_LABELS[compDetail.category] || compDetail.category}</span>`}
                </div>

                ${compDetail.variants?.length > 1 &&
                html`
                  <div style="margin-top:5px; font-size:13px; color:var(--ink-muted);">
                    Forms:${" "}
                    <span style="font-family:var(--font-cjk); font-size:16px; color:var(--ink);">
                      ${compDetail.variants.join("  ·  ")}
                    </span>
                  </div>
                `}

                <p style="margin:8px 0 0; font-size:14px; line-height:1.5;">
                  ${compDetail.shape_hook}
                </p>
                ${compDetail.note &&
                html`
                  <p style="margin:5px 0 0; font-size:13px; color:var(--ink-muted); line-height:1.45;">
                    ${compDetail.note}
                  </p>
                `}

                <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-top:10px;">
                  <span class="pill known">
                    ${compDetail.known_count} / ${compDetail.char_count} characters learned
                  </span>
                  ${compDetail.standalone_char &&
                  html`
                    <button
                      class="btn btn-sm"
                      onClick=${() => openChar(compDetail.standalone_char.char)}
                    >
                      🧩 Character Anatomy (${compDetail.standalone_char.char})
                    </button>
                    <button
                      class="btn btn-sm"
                      onClick=${() => jumpToStrokePractice(compDetail.standalone_char.char)}
                    >
                      ✍ Practice Strokes
                    </button>
                  `}
                </div>
              </div>
            </div>

            ${["semantic", "phonetic", "both", "structural", "shorthand"].map((role) => {
              const list = compDetail.by_role?.[role] || [];
              if (!list.length) return null;
              return html`
                <div key=${role} style="margin-top:18px;">
                  <div style="display:flex; align-items:center; gap:8px; margin-bottom:8px;">
                    <span
                      class="role-dot"
                      style=${`background:${ROLE_COLORS[role] || ROLE_COLORS.structural};`}
                    ></span>
                    <strong style="font-size:14px;">
                      ${ROLE_SECTION_TITLES[role] || role} (${list.length})
                    </strong>
                  </div>
                  <div class="char-family-grid">
                    ${list.map(
                      (item) => html`<${CharMiniTile} key=${item.char} item=${item} onSelectChar=${openChar} />`
                    )}
                  </div>
                </div>
              `;
            })}
          `}
        </div>
      `}

      ${mode === "char" &&
      html`
        <div class="panel">
          ${charLoading && html`<div style="color:var(--ink-muted);">Loading character anatomy...</div>`}
          ${!charLoading &&
          charDetail &&
          html`
            <div class="char-detail-hero">
              <div class="char-svg-stage">
                <div class="char-svg-frame">
                  ${animating
                    ? html`<div key="anim-host" class="char-anim-host" ref=${animHostRef}></div>`
                    : html`
                        <${CharacterSvg}
                          key="static-svg"
                          char=${charDetail.char}
                          size=${196}
                          padding=${10}
                          showGrid=${true}
                          colorRoles=${showColorRoles}
                          highlightComponentIdx=${hoveredCompIdx}
                        />
                      `}
                </div>
                <div key="stage-controls" style="display:flex; gap:6px; justify-content:center; margin-top:8px; flex-wrap:wrap;">
                  <button class="btn btn-sm" onClick=${playAnimation}>▶ Animate</button>
                  <button class="btn btn-sm" onClick=${() => setShowColorRoles((v) => !v)}>
                    ${showColorRoles ? "Colors: On" : "Colors: Off"}
                  </button>
                </div>
              </div>

              <div style="flex:1; min-width:240px;">
                <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                  <span style="font-family:var(--font-cjk); font-size:32px; font-weight:600; line-height:1;">
                    ${charDetail.char}
                  </span>
                  ${charDetail.trad_variants?.length > 0 &&
                  html`
                    <span style="font-family:var(--font-cjk); font-size:18px; color:var(--ink-muted);">
                      (${charDetail.trad_variants.join(" / ")})
                    </span>
                  `}
                  <span style="font-size:20px; font-weight:600; color:var(--accent);">
                    ${charDetail.pinyin_marked}
                  </span>
                  <${StatusPill}
                    state=${getLiveState(
                      charDetail.concept_key,
                      "writing",
                      charDetail.writing_state
                    )}
                  />
                </div>

                ${charDetail.definition &&
                html`
                  <div style="font-size:15px; margin-top:6px; line-height:1.45;">
                    ${charDetail.definition}
                  </div>
                `}

                <div style="display:flex; gap:6px; flex-wrap:wrap; margin-top:8px;">
                  <span class="pill">${charDetail.stroke_count} strokes</span>
                  ${(charDetail.badges || []).slice(0, 4).map((b) => html`<span key=${b} class="pill">${b}</span>`)}
                </div>

                <div style="display:flex; gap:6px; flex-wrap:wrap; margin-top:12px;">
                  <button
                    class="btn btn-sm btn-primary"
                    onClick=${() => jumpToStrokePractice(charDetail.char)}
                  >
                    <svg
                      viewBox="0 0 20 20"
                      width="14"
                      height="14"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="1.8"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                      aria-hidden="true"
                    >
                      <path d="M15.3 2.7a1.85 1.85 0 0 1 2 2l-7.5 7.5-2-2 7.5-7.5Z" />
                      <path d="M7.8 10.2c-1.8.4-2.8 1.6-3 3.3-.2 1.2-.8 2-1.8 2.5 1.6.9 4.5.8 6-.7 1.1-1.1 1.3-2.5.8-3.1" />
                    </svg>
                    <span>Practice</span>
                  </button>
                  ${charDetail.audio_url &&
                  html`
                    <button class="btn btn-sm" onClick=${() => playAudio(charDetail.audio_url)}>
                      ▶ Audio
                    </button>
                  `}
                  <button class="btn btn-sm" onClick=${() => openWordDetail(charDetail.char)}>
                    <svg
                      viewBox="0 0 20 20"
                      width="14"
                      height="14"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="1.75"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                      aria-hidden="true"
                    >
                      <path d="M4 3.75A1.75 1.75 0 0 1 5.75 2H16v15.5H5.75A1.75 1.75 0 0 1 4 15.75V3.75Z" />
                      <path d="M4 15.5A1.75 1.75 0 0 1 5.75 13.75H16" />
                      <path d="M7.5 6.5h5M7.5 9.5h3.5" />
                    </svg>
                    <span>Dictionary</span>
                  </button>
                </div>
              </div>
            </div>

            ${charDetail.anatomy
              ? html`
                  <div style="margin-top:16px;">
                    <${AnatomyPanel}
                      char=${charDetail.char}
                      anatomy=${charDetail.anatomy}
                      initialNote=${charDetail.note_md || ""}
                      compact=${false}
                      hoveredIdx=${hoveredCompIdx}
                      onHoverComponent=${(_c, idx) => setHoveredCompIdx(idx)}
                      showExplorerLink=${false}
                    />
                  </div>

                  ${charDetail.anatomy.components?.some((c) => c.sub_components?.length > 0) &&
                  html`
                    <div class="char-section">
                      <div class="char-section-title">Recursive Breakdown</div>
                      <div class="recursive-tree">
                        ${charDetail.anatomy.components.map(
                          (c, idx) => html`
                            <div key=${`${c.component_id}-${idx}`} class="recursive-branch">
                              <button
                                type="button"
                                class="recursive-node"
                                style=${`--role-color: ${ROLE_COLORS[c.role] || ROLE_COLORS.structural};`}
                                onMouseEnter=${() => setHoveredCompIdx(idx)}
                                onMouseLeave=${() => setHoveredCompIdx(null)}
                                onClick=${() => openComponent(c.component_id)}
                              >
                                <span style="font-family:var(--font-cjk); font-size:20px;">
                                  ${c.surface_glyph || c.canonical_glyph}
                                </span>
                                <span>
                                  <strong>${c.keyword || c.sound_hint || c.canonical_glyph}</strong>
                                  <span style="color:var(--ink-muted); font-size:11.5px; margin-left:5px;">
                                    ${ROLE_LABELS[c.role] || c.role}
                                  </span>
                                </span>
                              </button>
                              ${c.sub_components?.length > 0 &&
                              html`
                                <div class="recursive-children">
                                  <span style="font-size:12px; color:var(--ink-muted);">
                                    = ${LAYOUT_GLYPHS[c.sub_layout] || ""}
                                  </span>
                                  ${c.sub_components.map(
                                    (sc, sidx) => html`
                                      <button
                                        key=${`${sc.component_id}-${sidx}`}
                                        type="button"
                                        class="recursive-sub-chip"
                                        onClick=${() => openComponent(sc.component_id)}
                                      >
                                        <span style="font-family:var(--font-cjk); font-size:15px;">
                                          ${sc.surface_glyph || sc.canonical_glyph}
                                        </span>
                                        <span>${sc.keyword || sc.sound_hint || ""}</span>
                                      </button>
                                    `
                                  )}
                                </div>
                              `}
                            </div>
                          `
                        )}
                      </div>
                    </div>
                  `}
                `
              : html`
                  <div style="margin-top:14px; font-size:13.5px; color:var(--ink-muted);">
                    Curated anatomy is not yet authored for this character (HSK 5–9 expansion coming next).
                    ${charDetail.etymology?.hint && html`<div style="margin-top:6px;">${charDetail.etymology.hint}</div>`}
                  </div>
                `}

            ${(charDetail.confusables || []).length > 0 &&
            html`
              <div class="char-section">
                <div class="char-section-title">Watch Out: Confusable Lookalikes</div>
                <div class="confusable-list">
                  ${charDetail.confusables.map(
                    (cf) => html`
                      <button
                        key=${cf.char}
                        type="button"
                        class="confusable-card"
                        onClick=${() => openChar(cf.char)}
                      >
                        <div class="confusable-glyph">${cf.char}</div>
                        <div style="flex:1; text-align:left;">
                          <div style="display:flex; gap:6px; align-items:baseline;">
                            <strong style="color:var(--accent); font-size:13.5px;">${cf.pinyin}</strong>
                            <span style="font-size:12.5px; color:var(--ink-muted);">${cf.definition}</span>
                          </div>
                          <div style="font-size:13px; margin-top:3px; line-height:1.4;">${cf.tip}</div>
                        </div>
                      </button>
                    `
                  )}
                </div>
              </div>
            `}

            ${(charDetail.phonetic_families || []).map(
              (fam) => html`
                <div key=${fam.component_id} class="char-section">
                  <div class="char-section-head">
                    <div class="char-section-title" style="margin:0;">
                      Same Sound Family:{" "}
                      <span style="font-family:var(--font-cjk); font-size:15px;">${fam.canonical_glyph}</span>
                      ${fam.sound_hint ? ` (${fam.sound_hint})` : ""}
                    </div>
                    <button class="link-btn" style="font-size:12px;" onClick=${() => openComponent(fam.component_id)}>
                      View all →
                    </button>
                  </div>
                  <div class="char-family-grid">
                    ${fam.chars.map(
                      (item) => html`<${CharMiniTile} key=${item.char} item=${item} onSelectChar=${openChar} />`
                    )}
                  </div>
                </div>
              `
            )}

            ${(charDetail.semantic_families || []).map(
              (fam) => html`
                <div key=${fam.component_id} class="char-section">
                  <div class="char-section-head">
                    <div class="char-section-title" style="margin:0;">
                      Same Meaning Component:{" "}
                      <span style="font-family:var(--font-cjk); font-size:15px;">${fam.canonical_glyph}</span>
                      ${fam.keyword ? ` (${fam.keyword})` : ""}
                    </div>
                    <button class="link-btn" style="font-size:12px;" onClick=${() => openComponent(fam.component_id)}>
                      View all →
                    </button>
                  </div>
                  <div class="char-family-grid">
                    ${fam.chars.map(
                      (item) => html`<${CharMiniTile} key=${item.char} item=${item} onSelectChar=${openChar} />`
                    )}
                  </div>
                </div>
              `
            )}

            ${(charDetail.used_in || []).length > 0 &&
            html`
              <div class="char-section">
                <div class="char-section-title">
                  Used as a Building Block In (${charDetail.used_in.length})
                </div>
                <div class="char-family-grid">
                  ${charDetail.used_in.map(
                    (item) => html`<${CharMiniTile} key=${item.char} item=${item} onSelectChar=${openChar} />`
                  )}
                </div>
              </div>
            `}

            ${(charDetail.containing_words || []).length > 0 &&
            html`
              <div class="char-section">
                <div class="char-section-title">Common Words Using ${charDetail.char}</div>
                <div style="display:flex; flex-wrap:wrap; gap:6px;">
                  ${charDetail.containing_words.slice(0, 12).map(
                    (w) => html`
                      <button
                        key=${w.concept_key}
                        type="button"
                        class="btn btn-sm"
                        onClick=${() => openWordDetail(w.simplified, w.concept_key)}
                      >
                        <span style="font-family:var(--font-cjk); font-size:15px;">${w.simplified}</span>
                        <span style="color:var(--accent); font-size:12px;">${w.pinyin_marked}</span>
                      </button>
                    `
                  )}
                </div>
              </div>
            `}
          `}
        </div>
      `}
    </div>
  `;
}
