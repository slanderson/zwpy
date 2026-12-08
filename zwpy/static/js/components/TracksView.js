// @ts-check
import { useEffect, useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import {
  jumpToStrokePractice,
  jumpToStrokeTrack,
  jumpToStudyTrack,
  openConceptDetail,
  showToast,
  stateVersion,
  submitEvent,
} from "../state.js";
import { StatusPill } from "./StatusPill.js";

const PRIMARY_TRACK_ORDER = ["ref:hsk30_vocab_revised", "ref:hsk30_chars_writing"];

export function TracksView() {
  const [tracks, setTracks] = useState(/** @type {any[]} */ ([]));
  const [loading, setLoading] = useState(true);
  const [showOtherTracks, setShowOtherTracks] = useState(false);
  const [selected, setSelected] = useState(
    /** @type {{trackId: string, stage: string, skill: string} | null} */ (null)
  );
  const [items, setItems] = useState(/** @type {any[]} */ ([]));
  const [itemsTotal, setItemsTotal] = useState(0);
  const [statusFilter, setStatusFilter] = useState("all");
  const [searchText, setSearchText] = useState("");
  const [newTrackName, setNewTrackName] = useState("");
  const [busyKey, setBusyKey] = useState("");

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
    }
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

  async function setSingleStatus(item, outcome, meta = {}) {
    await submitEvent({
      concept_key: item.concept_key,
      skill: item.target_skill || "reading",
      event_type: "manual_status",
      prompt_type: "track_browser",
      outcome,
      meta,
    });
    showToast(`Updated "${item.display}" → ${outcome}`);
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
          return html`
            <div key=${`${tr.track_id}:${st.stage}`} class="stage-row">
              <div>
                <strong>${stageLabel}</strong>
                <div style="font-size:12px; color:var(--ink-muted);">${st.total} items</div>
              </div>

              <div>
                <div class="progress-bar" title="Retired / Known / Learning / Refresh">
                  <div class="seg-retired" style=${{ width: pct(st.retired) }}></div>
                  <div class="seg-known" style=${{ width: pct(st.known) }}></div>
                  <div class="seg-learning" style=${{ width: pct(st.learning) }}></div>
                  <div class="seg-refresh" style=${{ width: pct(st.refresh) }}></div>
                </div>
                <div style="font-size:11.5px; color:var(--ink-muted); margin-top:4px; display:flex; gap:10px; flex-wrap:wrap;">
                  <span>Retired: ${st.retired}</span>
                  <span>Known: ${st.known}</span>
                  <span>Learning: ${st.learning}</span>
                  <span>Refresh: ${st.refresh}</span>
                  <span>Unseen: ${st.unseen}</span>
                </div>
              </div>

              <div style="display:flex; gap:6px; flex-wrap:wrap;">
                <button
                  class="btn btn-sm"
                  onClick=${() =>
                    setSelected({ trackId: tr.track_id, stage: st.stage, skill: st.target_skill })
                  }
                >
                  Browse
                </button>
                ${(isLex || isWrite) &&
                html`
                  <button
                    class="btn btn-sm btn-primary"
                    onClick=${() =>
                      isWrite
                        ? jumpToStrokeTrack(tr.track_id, st.stage)
                        : jumpToStudyTrack(tr.track_id, st.stage, "reading")
                    }
                  >
                    Study
                  </button>
                `}
                ${isLex &&
                st.unseen > 0 &&
                html`
                  <button
                    class="btn btn-sm btn-retire"
                    disabled=${busyKey === `${tr.track_id}:${st.stage}:retire`}
                    onClick=${() =>
                      runBulk(
                        tr.track_id,
                        st.stage,
                        st.target_skill,
                        "retire",
                        `Retired ${stageLabel}`
                      )
                    }
                    title="Mark all unseen words in this level as Known & Retired"
                  >
                    ✓ Retire Level
                  </button>
                `}
              </div>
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

      ${selected &&
      html`
        <div class="panel" style="margin-bottom:18px;">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:12px;">
            <div>
              <strong>${selected.trackId.replace("ref:", "")} · Level ${selected.stage}</strong>
              <span style="margin-left:8px; font-size:13px; color:var(--ink-muted);">(${itemsTotal} shown)</span>
            </div>
            <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
              <input
                type="search"
                class="quick-search-input"
                style="width:170px;"
                placeholder="Filter words..."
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
                <option value="refresh">Refresh</option>
                <option value="learning">Learning</option>
                <option value="known">Known</option>
                <option value="retired">Retired</option>
              </select>
              <button class="btn btn-sm" onClick=${() => setSelected(null)}>Close List</button>
            </div>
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
                ${items.map(
                  (it) => html`
                    <tr key=${it.concept_key}>
                      <td>
                        <strong
                          style="font-family:var(--font-cjk); font-size:19px; cursor:pointer;"
                          onClick=${() => openConceptDetail(it.concept_key)}
                        >
                          ${it.display}
                        </strong>
                      </td>
                      <td style="color:var(--accent);">${it.pinyin}</td>
                      <td style="max-width:300px; font-size:13px;">${(it.definitions || []).join("; ")}</td>
                      <td><${StatusPill} state=${it.state} /></td>
                      <td>
                        <div style="display:flex; gap:4px; flex-wrap:wrap;">
                          <button
                            class="btn btn-sm"
                            onClick=${() => setSingleStatus(it, "refresh", { prior_familiarity: true })}
                          >
                            ↻ Refresh
                          </button>
                          <button
                            class="btn btn-sm btn-retire"
                            onClick=${() => setSingleStatus(it, "retired")}
                          >
                            ✓ Retire
                          </button>
                          ${it.kind === "char" &&
                          html`
                            <button class="btn btn-sm" onClick=${() => jumpToStrokePractice(it.display)}>
                              ✍
                            </button>
                          `}
                        </div>
                      </td>
                    </tr>
                  `
                )}
              </tbody>
            </table>
          </div>
        </div>
      `}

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
              HSK 2.0, HSK 3.0 (2021), Reading Chars, Grammar
            </span>
          </button>
          ${showOtherTracks &&
          html`<div style="margin-top:10px;">${secondaryTracks.map((tr) => renderTrackCard(tr))}</div>`}
        </div>
      `}
    </div>
  `;
}
