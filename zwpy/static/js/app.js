// @ts-check
import { render } from "preact";
import { useEffect, useRef } from "preact/hooks";
import { html } from "./html.js";
import {
  activeTab,
  authState,
  checkAuth,
  inspectorOpen,
  pendingQueueCount,
  runDictionarySearch,
  searchQuery,
  signOut,
  toastMessage,
} from "./state.js";
import { LoginView } from "./components/LoginView.js";
import { StudyView } from "./components/StudyView.js";
import { StrokeView } from "./components/StrokeView.js";
import { TracksView } from "./components/TracksView.js";
import { DictionaryInspector } from "./components/DictionaryInspector.js";

function App() {
  const topSearchRef = useRef(null);
  const drawerSearchRef = useRef(null);

  useEffect(() => {
    checkAuth();
  }, []);

  // Global desktop shortcuts: '/' focuses dictionary search, 'Esc' closes mobile drawer
  useEffect(() => {
    function onKeyDown(e) {
      const tag = e.target?.tagName;
      if (e.key === "/" && tag !== "INPUT" && tag !== "TEXTAREA") {
        e.preventDefault();
        inspectorOpen.value = true;
        if (window.innerWidth <= 960 && drawerSearchRef.current) {
          drawerSearchRef.current.focus();
        } else if (topSearchRef.current) {
          topSearchRef.current.focus();
        }
      } else if (e.key === "Escape") {
        inspectorOpen.value = false;
        if (document.activeElement && typeof document.activeElement.blur === "function") {
          document.activeElement.blur();
        }
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const auth = authState.value;
  if (auth.loading) {
    return html`<div class="login-shell"><div class="login-loading">Loading…</div></div>`;
  }
  if (auth.authEnabled && !auth.authenticated) {
    return html`<${LoginView} />`;
  }

  const tab = activeTab.value;

  return html`
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark">字</span>
        <span>zwpy</span>
        ${auth.env === "dev" && html`<span class="env-badge">DEV</span>`}
      </div>

      <nav class="nav-tabs" aria-label="Primary">
        <button
          class=${`nav-btn ${tab === "study" ? "active" : ""}`}
          onClick=${() => (activeTab.value = "study")}
        >
          Study
        </button>
        <button
          class=${`nav-btn ${tab === "stroke" ? "active" : ""}`}
          onClick=${() => (activeTab.value = "stroke")}
        >
          Strokes
        </button>
        <button
          class=${`nav-btn ${tab === "tracks" ? "active" : ""}`}
          onClick=${() => (activeTab.value = "tracks")}
        >
          Tracks
        </button>
      </nav>

      <div class="topbar-right">
        ${pendingQueueCount.value > 0 &&
        html`<span class="pill refresh">Syncing ${pendingQueueCount.value}</span>`}

        <div class="quick-search-wrap">
          <input
            ref=${topSearchRef}
            type="search"
            class="quick-search-input"
            placeholder="Dictionary lookup..."
            value=${searchQuery.value}
            onInput=${(e) => runDictionarySearch(e.currentTarget.value)}
          />
          <span class="kbd-hint">/</span>
        </div>

        <button
          class="btn btn-sm mobile-dict-toggle"
          onClick=${() => (inspectorOpen.value = !inspectorOpen.value)}
        >
          Dictionary
        </button>

        ${auth.authEnabled &&
        html`
          <button
            class="btn btn-sm btn-ghost"
            title="Sign out"
            onClick=${() => signOut()}
          >
            Sign out
          </button>
        `}
      </div>
    </header>

    <div class="workspace">
      <main class="main-pane">
        ${tab === "study" && html`<${StudyView} />`}
        ${tab === "stroke" && html`<${StrokeView} />`}
        ${tab === "tracks" && html`<${TracksView} />`}
      </main>

      <${DictionaryInspector} inputRef=${drawerSearchRef} />
    </div>

    ${toastMessage.value && html`<div class="toast">${toastMessage.value}</div>`}
  `;
}

render(html`<${App} />`, document.getElementById("app"));
