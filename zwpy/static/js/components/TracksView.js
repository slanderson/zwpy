// @ts-check
import { useEffect, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  jumpToGrammarConcept,
  jumpToGrammarPractice,
  jumpToStrokePractice,
  openConceptDetail,
  openWordDetail,
  showToast,
  stateVersion,
  submitEvent,
} from "../state.js";
import { StatusPill } from "./StatusPill.js";

const PRIMARY_TRACK_ORDER = [
  "ref:hsk30_vocab_revised",
  "ref:hsk30_chars_writing",
  "ref:grammar_core",
];

export function TracksView() {
  const [tracks, setTracks] = useState(/** @type {any[]} */ ([]));
  const [loading, setLoading] = useState(true);
  const [showOtherTracks, setShowOtherTracks] = useState(false);
  const [selected, setSelected] = useState(
    /** @type {{trackId: string, stage: string, skill: string} | null} */ (null)
  );
  const [items, setItems] = useState(/** @type {any[]} */ ([]));
  const [itemsTotal, setItemsTotal] = useState(0);
  const [itemsLoading, setItemsLoading] = useState(false);
  const [statusFilter, setStatusFilter] = useState("all");
  const [searchText, setSearchText] = useState("");
  const [newTrackName, setNewTrackName] = useState("");
  const [busyKey, setBusyKey] = useState("");
  const [openMenuKey, setOpenMenuKey] = useState(/** @type {string | null} */ (null));

  useEffect(() => {
    if (!openMenuKey) return;
    const close = () => setOpenMenuKey(null);
    window.addEventListener("click", close);
    return () => window.removeEventListener("click", close);
  }, [openMenuKey]);

  async function loadTracks() {
    try {
      const res = await api.listTracks();
      setTracks(res.tracks || []);
    } catch (err) {
      showToast(`Failed to load tracks: ${err.message}`);
    } finally {
      setLoading(false);
    }
  }

  async function loadItems(sel = selected, st = statusFilter, q = searchText) {
    if (!sel) return;
    setItemsLoading(true);
    try {
      const res = await api.getTrackItems(sel.trackId, {
        stage: sel.stage,
        status: st,
        q,
        limit: 120,
      });
      setItems(res.items || []);
      setItemsTotal(res.total || 0);
    } catch (err) {
      showToast(`Failed to load items: ${err.message}`);
    } finally {
      setItemsLoading(false);
    }
  }

  function toggleBrowseStage(trackId, stage, skill) {
    if (selected && selected.trackId === trackId && selected.stage === stage) {
      setSelected(null);
      return;
    }
    setItems([]);
    setItemsTotal(0);
    setSearchText("");
    setStatusFilter("all");
    setSelected({ trackId, stage, skill });
  }

  useEffect(() => {
    loadTracks();
  }, [stateVersion.value]);

  useEffect(() => {
    if (selected) loadItems(selected, statusFilter, searchText);
  }, [selected, statusFilter, searchText, stateVersion.value]);

  async function runBulk(trackId, stage, skill, action, label) {
    const key = `${trackId}:${stage}:${action}`;
    setBusyKey(key);
    try {
      const res = await api.bulkTrackAction(trackId, {
        stage,
        skill,
        action,
        only_unseen: true,
      });
      showToast(`${label}: ${res.affected} concepts updated`);
      await loadTracks();
      if (selected && selected.trackId === trackId && selected.stage === stage) {
        await loadItems();
      }
    } catch (err) {
      showToast(`Bulk action failed: ${err.message}`);
    } finally {
      setBusyKey("");
    }
  }

  async function createCustom(e) {
    e.preventDefault();
    if (!newTrackName.trim()) return;
    try {
      await api.createCustomTrack(newTrackName.trim());
      setNewTrackName("");
      showToast("Created custom study list");
      await loadTracks();
    } catch (err) {
      showToast(err.message);
    }
  }

  async function queueSingleSrs(item) {
    await submitEvent({
      concept_key: item.concept_key,
      skill: item.target_skill || "reading",
      event_type: "manual_status",
      prompt_type: "track_browser",
      outcome: "queued",
    });
    showToast(`Added "${item.display}" to SRS queue`);
  }

  async function unretireSingle(item) {
    await submitEvent({
      concept_key: item.concept_key,
      skill: item.target_skill || "reading",
      event_type: "manual_status",
      prompt_type: "track_browser",
      outcome: "unretired",
    });
    showToast(`Un-retired "${item.display}" — restored previous state`);
  }

  async function markSingleFamiliar(item) {
    const ok = window.confirm(
      `Mark "${item.display}" as Familiar? It will graduate to a gentle 21-day review cadence.`
    );
    if (!ok) return;
    const sk = item.target_skill || "reading";
    await submitEvent({
      concept_key: item.concept_key,
      skill: sk,
      event_type: sk === "writing" ? "stroke_quiz" : "srs_review",
      prompt_type: "track_browser",
      outcome: "familiar",
    });
    showToast(`Marked "${item.display}" Familiar → 21d`);
  }

  async function markSingleRetired(item) {
    const ok = window.confirm(
      `Retire "${item.display}" from active SRS? It will no longer appear in study sessions.`
    );
    if (!ok) return;
    await submitEvent({
      concept_key: item.concept_key,
      skill: item.target_skill || "reading",
      event_type: "manual_status",
      prompt_type: "track_browser",
      outcome: "retired",
    });
    showToast(`Retired "${item.display}" (off SRS)`);
  }

  function renderTrackCard(tr) {
    const isWritingTrack = tr.track_id === "ref:hsk30_chars_writing";
    return html`
      <div key=${tr.track_id} class="track-card">
        <div style="display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap; gap:6px; margin-bottom:6px;">
          <div>
            <strong style="font-size:16px;">${tr.name}</strong>
            <span style="margin-left:8px; font-size:12.5px; color:var(--ink-muted);">${tr.description}</span>
          </div>
          <span class="pill">${tr.track_id}</span>
        </div>

        ${(tr.stages || []).length === 0 &&
        html`<div style="font-size:13px; color:var(--ink-muted); padding:8px 0;">No items in this track yet.</div>`}

        ${(tr.stages || []).map((st) => {
          const total = st.total || 1;
          const pct = (n) => `${((n || 0) / total) * 100}%`;
          const isLex = st.target_skill === "reading";
          const isWrite = st.target_skill === "writing";
          const stageLabel = isWritingTrack ? `Band ${st.stage}` : `Level ${st.stage}`;
          const menuKey = `${tr.track_id}:${st.stage}`;
          const canRetire = (isLex || isWrite) && st.unseen > 0;
          const isBrowsing =
            selected?.trackId === tr.track_id && selected?.stage === st.stage;
          return html`
            <div key=${menuKey}>
              <div class="stage-row">
                <div>
                  <div class="stage-header">
                    <strong>${stageLabel}</strong>
                    ${canRetire &&
                    html`
                      <div class="stage-menu-wrap" onClick=${(e) => e.stopPropagation()}>
                        <button
                          class="btn btn-sm btn-ghost stage-more-btn"
                          aria-label="More options for ${stageLabel}"
                          aria-expanded=${openMenuKey === menuKey}
                          title="More options"
                          onClick=${() => setOpenMenuKey(openMenuKey === menuKey ? null : menuKey)}
                        >
                          ⋯
                        </button>
                        ${openMenuKey === menuKey &&
                        html`
                          <div class="stage-menu" role="menu">
                            <button
                              class="stage-menu-item danger"
                              role="menuitem"
                              disabled=${busyKey === `${menuKey}:retire`}
                              onClick=${() => {
                                setOpenMenuKey(null);
                                const ok = window.confirm(
                                  `Are you sure you want to retire all ${st.unseen} unseen items in ${tr.name} (${stageLabel})? They will be marked retired and excluded from SRS.`
                                );
                                if (!ok) return;
                                runBulk(
                                  tr.track_id,
                                  st.stage,
                                  st.target_skill,
                                  "retire",
                                  `Retired ${stageLabel}`
                                );
                              }}
                            >
                              ✓ Retire ${stageLabel} (${st.unseen} unseen)…
                            </button>
                          </div>
                        `}
                      </div>
                    `}
                  </div>
                  <div style="font-size:12px; color:var(--ink-muted);">${st.total} items</div>
                </div>

                <div>
                  <div class="progress-bar" title="Retired / Known / Studying">
                    <div class="seg-retired" style=${{ width: pct(st.retired) }}></div>
                    <div class="seg-known" style=${{ width: pct(st.known) }}></div>
                    <div class="seg-studying" style=${{ width: pct(st.learning) }}></div>
                  </div>
                  <div style="font-size:11.5px; color:var(--ink-muted); margin-top:4px; display:flex; gap:10px; flex-wrap:wrap;">
                    <span>Retired: ${st.retired}</span>
                    <span>Known: ${st.known}</span>
                    <span>Studying: ${st.learning}</span>
                    <span>Unseen: ${st.unseen}</span>
                  </div>
                </div>

                <div style="display:flex; gap:6px; flex-wrap:wrap;">
                  <button
                    class=${`btn btn-sm ${isBrowsing ? "btn-primary" : ""}`}
                    aria-expanded=${isBrowsing}
                    onClick=${() => toggleBrowseStage(tr.track_id, st.stage, st.target_skill)}
                  >
                    ${isBrowsing ? "Hide" : "Browse"}
                  </button>
                  ${st.target_skill === "grammar" &&
                  html`
                    <button
                      class="btn btn-sm btn-primary"
                      onClick=${() => jumpToGrammarPractice(tr.track_id, st.stage)}
                    >
                      Drill
                    </button>
                  `}
                </div>
              </div>

              ${isBrowsing &&
              html`
                <div class="stage-browse-panel">
                  <div class="stage-browse-controls">
                    <input
                      type="search"
                      class="quick-search-input stage-filter-input"
                      placeholder="Filter items..."
                      value=${searchText}
                      onInput=${(e) => setSearchText(e.currentTarget.value)}
                    />
                    <select
                      class="btn btn-sm"
                      value=${statusFilter}
                      onChange=${(e) => setStatusFilter(e.currentTarget.value)}
                    >
                      <option value="all">All statuses</option>
                      <option value="unseen">Unseen</option>
                      <option value="queued">Queued</option>
                      <option value="learning">Studying</option>
                      <option value="known">Known</option>
                      <option value="retired">Retired</option>
                    </select>
                    <span style="font-size:12.5px; color:var(--ink-muted); margin-left:auto;">
                      ${itemsLoading ? "Loading..." : `${itemsTotal} shown`}
                    </span>
                  </div>

                  <div style="overflow-x:auto;">
                    <table class="item-table">
                      <thead>
                        <tr>
                          <th>Concept</th>
                          <th>Pinyin</th>
                          <th>Meaning</th>
                          <th>Status</th>
                          <th>Quick Actions</th>
                        </tr>
                      </thead>
                      <tbody>
                        ${items.map((it) => {
                          const itemSt = it.state || {};
                          const status = itemSt.status || "unseen";
                          const isRetired = status === "retired";
                          const isInSrs =
                            Boolean(itemSt.srs_active) ||
                            status === "queued" ||
                            status === "learning" ||
                            status === "known";
                          const isAlreadyFamiliar =
                            typeof itemSt.stability === "number" && itemSt.stability >= 21;
                          return html`
                            <tr key=${it.concept_key}>
                              <td class="col-concept">
                                <strong
                                  style=${it.kind === "grammar"
                                    ? "font-size:14.5px; cursor:pointer;"
                                    : "font-family:var(--font-cjk); font-size:19px; cursor:pointer;"}
                                  onClick=${() =>
                                    it.kind === "grammar"
                                      ? jumpToGrammarConcept(it.concept_key)
                                      : it.kind === "lexeme"
                                        ? openWordDetail(it.display, it.concept_key)
                                        : it.kind === "char"
                                          ? openWordDetail(it.display)
                                          : openConceptDetail(it.concept_key)
                                  }
                                >
                                  ${it.display}
                                </strong>
                              </td>
                              <td class="col-pinyin" style="color:var(--accent);">${it.pinyin}</td>
                              <td class="col-meaning" style="max-width:300px; font-size:13px;">${(it.definitions || []).join("; ")}</td>
                              <td class="col-status"><${StatusPill} state=${it.state} /></td>
                              <td class="col-actions">
                                <div style="display:flex; gap:6px; flex-wrap:wrap;">
                                  ${isRetired
                                    ? html`
                                        <button
                                          class="btn btn-sm"
                                          onClick=${() => unretireSingle(it)}
                                          title="Restore previous state before retiring"
                                        >
                                          ↩ Un-retire
                                        </button>
                                      `
                                    : html`
                                        ${!isInSrs &&
                                        html`
                                          <button
                                            class="btn btn-sm"
                                            onClick=${() => queueSingleSrs(it)}
                                            title="Add to the front of your New cards queue"
                                          >
                                            + SRS
                                          </button>
                                        `}
                                        ${!isAlreadyFamiliar &&
                                        html`
                                          <button
                                            class="btn btn-sm btn-familiar"
                                            onClick=${() => markSingleFamiliar(it)}
                                            title="Graduate to a gentle 21-day review cadence"
                                          >
                                            ≈ Familiar
                                          </button>
                                        `}
                                        <button
                                          class="btn btn-sm btn-retire"
                                          onClick=${() => markSingleRetired(it)}
                                          title="Mark solid & retire from active SRS"
                                        >
                                          ✓ Retire
                                        </button>
                                      `}
                                  ${it.kind === "char" &&
                                  html`
                                    <button class="btn btn-sm" onClick=${() => jumpToStrokePractice(it.display)}>
                                      ✍
                                    </button>
                                  `}
                                </div>
                              </td>
                            </tr>
                          `;
                        })}
                        ${!itemsLoading &&
                        items.length === 0 &&
                        html`
                          <tr class="item-empty-row">
                            <td colspan="5" style="text-align:center; color:var(--ink-muted); padding:16px;">
                              No matching items.
                            </td>
                          </tr>
                        `}
                      </tbody>
                    </table>
                  </div>
                </div>
              `}
            </div>
          `;
        })}
      </div>
    `;
  }

  if (loading) {
    return html`<div class="panel">Loading curriculum tracks...</div>`;
  }

  const primaryTracks = PRIMARY_TRACK_ORDER.map((id) =>
    tracks.find((t) => t.track_id === id)
  ).filter(Boolean);
  const customTracks = tracks.filter((t) => t.is_custom);
  const secondaryTracks = tracks.filter(
    (t) => !t.is_custom && !PRIMARY_TRACK_ORDER.includes(t.track_id)
  );

  return html`
    <div>
      <div class="panel" style="margin-bottom:16px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;">
        <div>
          <h2 style="margin:0; font-size:18px;">HSK 3.0 Curriculum Tracks</h2>
          <p style="margin:4px 0 0; font-size:13.5px; color:var(--ink-muted);">
            Mastery is shared globally across all tracks. Study your core HSK 3.0 vocabulary and writing tracks below, or expand legacy/reference syllabi at the bottom.
          </p>
        </div>
        <form onSubmit=${createCustom} style="display:flex; gap:6px;">
          <input
            type="text"
            class="quick-search-input"
            style="width:190px;"
            placeholder="New custom track..."
            value=${newTrackName}
            onInput=${(e) => setNewTrackName(e.currentTarget.value)}
          />
          <button class="btn btn-sm btn-primary" type="submit">+ List</button>
        </form>
      </div>

      ${primaryTracks.map((tr) => renderTrackCard(tr))}

      ${customTracks.length > 0 &&
      html`
        <div style="margin:18px 0 8px; font-size:12.5px; font-weight:600; color:var(--ink-muted); text-transform:uppercase; letter-spacing:0.04em;">
          Custom Lists
        </div>
        ${customTracks.map((tr) => renderTrackCard(tr))}
      `}

      ${secondaryTracks.length > 0 &&
      html`
        <div style="margin-top:18px;">
          <button
            class="btn btn-sm btn-ghost collapsible-toggle"
            onClick=${() => setShowOtherTracks((v) => !v)}
            aria-expanded=${showOtherTracks}
          >
            <span>${showOtherTracks ? "▾" : "▸"}</span>
            <span>Other & Legacy Tracks (${secondaryTracks.length})</span>
            <span style="font-size:12px; color:var(--ink-muted); font-weight:400;">
              HSK 2.0, HSK 3.0 (2021), Reading Chars
            </span>
          </button>
          ${showOtherTracks &&
          html`<div style="margin-top:10px;">${secondaryTracks.map((tr) => renderTrackCard(tr))}</div>`}
        </div>
      `}
    </div>
  `;
}
