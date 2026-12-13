// @ts-check
import { useEffect, useState } from "preact/hooks";
import { html } from "../html.js";
import { authState, showToast } from "../state.js";

function formatRelativeAge(isoStr) {
  if (!isoStr) return "";
  const ts = Date.parse(isoStr);
  if (Number.isNaN(ts)) return "";
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diffSec < 60) return "just now";
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 48) return `${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  return `${days}d ago`;
}

function formatDbSummary(backend) {
  if (!backend || !backend.db_source) return "DB: local / untracked";
  const srcLabel = backend.db_source === "morning" ? "morning backup" : "live prod";
  const age = formatRelativeAge(backend.db_cloned_at);
  return age ? `DB: ${srcLabel} · ${age}` : `DB: ${srcLabel}`;
}

export function DevBackendSwitcher() {
  const auth = authState.value;
  const isDev = auth.env === "dev";
  const activeSlug = auth.devBackend || "main";
  const isBranch = isDev && activeSlug !== "main";

  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [busyAction, setBusyAction] = useState("");
  const [routerUnavailable, setRouterUnavailable] = useState(false);
  const [backends, setBackends] = useState(/** @type {any[]} */ ([]));
  const [selectedSlug, setSelectedSlug] = useState(activeSlug);
  const [errorMsg, setErrorMsg] = useState("");

  useEffect(() => {
    setSelectedSlug(activeSlug);
  }, [activeSlug]);

  useEffect(() => {
    if (!open) return;
    const close = () => {
      if (!busyAction) setOpen(false);
    };
    window.addEventListener("click", close);
    return () => window.removeEventListener("click", close);
  }, [open, busyAction]);

  async function loadBackends() {
    setLoading(true);
    setErrorMsg("");
    try {
      const res = await fetch("/_dev/backends", {
        credentials: "same-origin",
        cache: "no-store",
      });
      if (res.status === 404) {
        setRouterUnavailable(true);
        setBackends([]);
        return;
      }
      if (!res.ok) {
        throw new Error(`${res.status} ${res.statusText}`);
      }
      const data = await res.json();
      setRouterUnavailable(false);
      setBackends(Array.isArray(data.backends) ? data.backends : []);
      if (data.active) setSelectedSlug(data.active);
    } catch (err) {
      setErrorMsg(err?.message || "Failed to load dev backends");
    } finally {
      setLoading(false);
    }
  }

  function toggleMenu(e) {
    e.stopPropagation();
    if (!isDev) return;
    const next = !open;
    setOpen(next);
    if (next) {
      loadBackends();
    }
  }

  async function selectBackend(slug) {
    if (busyAction) return;
    if (slug === selectedSlug) {
      setOpen(false);
      return;
    }
    setBusyAction(`switch:${slug}`);
    setErrorMsg("");
    try {
      const res = await fetch("/_dev/select", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slug }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `${res.status} ${res.statusText}`);
      }
      window.location.reload();
    } catch (err) {
      setErrorMsg(err?.message || "Switch failed");
      setBusyAction("");
    }
  }

  async function refreshDb(source) {
    if (busyAction) return;
    setBusyAction(`db:${source}`);
    setErrorMsg("");
    try {
      const res = await fetch("/_dev/refresh-db", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slug: selectedSlug, source }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `${res.status} ${res.statusText}`);
      }
      showToast(
        source === "morning" ? "Loaded morning prod DB backup" : "Cloned live prod DB",
      );
      window.location.reload();
    } catch (err) {
      setErrorMsg(err?.message || "DB refresh failed");
      setBusyAction("");
    }
  }

  if (!isDev) {
    return html`
      <div class="brand" title="zwpy">
        <span class="brand-mark">字</span>
      </div>
    `;
  }

  const activeInfo = backends.find((b) => b.slug === selectedSlug) || null;
  const buttonTitle = isBranch
    ? `zwpy dev · ${auth.devLabel || activeSlug} (tap to switch)`
    : "zwpy dev · main (tap to switch)";

  return html`
    <div class="brand dev-switcher-wrap" onClick=${(e) => e.stopPropagation()}>
      <button
        type="button"
        class=${`brand-mark brand-dev ${isBranch ? "brand-dev-branch" : ""}`}
        title=${buttonTitle}
        aria-label=${buttonTitle}
        aria-expanded=${open}
        aria-haspopup="menu"
        onClick=${toggleMenu}
      >
        <span class="brand-glyph">字</span>
        ${isBranch && html`<span class="brand-branch-star" aria-hidden="true">*</span>`}
      </button>

      ${open &&
      html`
        <div class="dev-switcher-popover" role="menu">
          <div class="dev-switcher-head">
            <div class="dev-switcher-title-row">
              <span class="dev-switcher-title">${activeInfo?.label || auth.devLabel || activeSlug}</span>
              <span class="dev-switcher-tag">${isBranch ? "branch" : "main"}</span>
            </div>
            <div class="dev-switcher-sub">
              ${activeInfo
                ? formatDbSummary(activeInfo)
                : routerUnavailable
                ? "Direct local server (router inactive)"
                : loading
                ? "Loading backends…"
                : "Dev environment"}
            </div>
          </div>

          ${errorMsg && html`<div class="dev-switcher-error">${errorMsg}</div>`}

          ${!routerUnavailable &&
          html`
            <div class="dev-switcher-section-label">Backends</div>
            <div class="dev-switcher-list">
              ${loading && !backends.length
                ? html`<div class="dev-switcher-empty">Loading…</div>`
                : backends.map((b) => {
                    const isActive = b.slug === selectedSlug;
                    const isSwitching = busyAction === `switch:${b.slug}`;
                    const meta = [
                      b.branch && b.branch !== b.label ? b.branch : "",
                      b.commit_short || "",
                      b.dirty ? "dirty" : "",
                    ]
                      .filter(Boolean)
                      .join(" · ");
                    return html`
                      <button
                        type="button"
                        role="menuitemradio"
                        aria-checked=${isActive}
                        class=${`dev-backend-item ${isActive ? "active" : ""}`}
                        disabled=${Boolean(busyAction)}
                        onClick=${() => selectBackend(b.slug)}
                      >
                        <span
                          class=${`dev-status-dot ${b.status === "running" ? "running" : "sleeping"}`}
                          title=${b.status}
                        ></span>
                        <span class="dev-backend-text">
                          <span class="dev-backend-name">
                            ${b.label}${!b.is_main ? " *" : ""}
                          </span>
                          ${meta && html`<span class="dev-backend-meta">${meta}</span>`}
                        </span>
                        <span class="dev-backend-right">
                          ${isSwitching ? "…" : isActive ? "✓" : b.status === "sleeping" ? "zz" : ""}
                        </span>
                      </button>
                    `;
                  })}
            </div>

            <div class="dev-switcher-divider"></div>
            <div class="dev-switcher-section-label">Refresh user.db from prod</div>
            <div class="dev-db-actions">
              <button
                type="button"
                class="btn btn-sm dev-db-btn"
                disabled=${Boolean(busyAction)}
                onClick=${() => refreshDb("live")}
              >
                ${busyAction === "db:live" ? "Cloning…" : "Live prod"}
              </button>
              <button
                type="button"
                class="btn btn-sm dev-db-btn"
                disabled=${Boolean(busyAction)}
                onClick=${() => refreshDb("morning")}
              >
                ${busyAction === "db:morning" ? "Loading…" : "Morning (4:30)"}
              </button>
            </div>
          `}
        </div>
      `}
    </div>
  `;
}
