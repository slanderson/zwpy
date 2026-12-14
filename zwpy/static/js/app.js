// @ts-check
import { render } from "preact";
import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "./html.js";
import {
  activeTab,
  authState,
  checkAuth,
  grammarViewMode,
  inspectorOpen,
  pendingQueueCount,
  runDictionarySearch,
  searchQuery,
  signOut,
  strokeViewMode,
  toastMessage,
} from "./state.js";
import { LoginView } from "./components/LoginView.js";
import { StudyView } from "./components/StudyView.js";
import { StrokeView } from "./components/StrokeView.js";
import { GrammarView } from "./components/GrammarView.js";
import { TracksView } from "./components/TracksView.js";
import { DictionaryInspector } from "./components/DictionaryInspector.js";
import { DevBackendSwitcher } from "./components/DevBackendSwitcher.js";

function App() {
  const topSearchRef = useRef(null);
  const drawerSearchRef = useRef(null);
  const [menuOpen, setMenuOpen] = useState(false);

  useEffect(() => {
    checkAuth();
  }, []);

  useEffect(() => {
    if (!menuOpen) return;
    const close = () => setMenuOpen(false);
    window.addEventListener("click", close);
    return () => window.removeEventListener("click", close);
  }, [menuOpen]);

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
  const hasSubtabs = tab === "stroke" || tab === "grammar";

  return html`
    <header class=${`topbar ${hasSubtabs ? "has-subtabs" : ""}`}>
      <${DevBackendSwitcher} />

      <nav class="nav-tabs" aria-label="Primary">
        <button
          class=${`nav-btn ${tab === "study" ? "active" : ""}`}
          onClick=${() => (activeTab.value = "study")}
        >
          Vocab
        </button>
        <button
          class=${`nav-btn ${tab === "stroke" ? "active" : ""}`}
          onClick=${() => (activeTab.value = "stroke")}
        >
          Strokes
        </button>
        <button
          class=${`nav-btn ${tab === "grammar" ? "active" : ""}`}
          onClick=${() => (activeTab.value = "grammar")}
        >
          Grammar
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
          aria-label="Dictionary"
          title="Dictionary"
          onClick=${() => (inspectorOpen.value = !inspectorOpen.value)}
        >
          <svg
            viewBox="0 0 20 20"
            width="16"
            height="16"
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
        </button>

        ${auth.authEnabled &&
        html`
          <div class="topbar-menu-wrap" onClick=${(e) => e.stopPropagation()}>
            <button
              class="btn btn-sm btn-ghost topbar-more-btn"
              aria-label="Account menu"
              aria-expanded=${menuOpen}
              title="More"
              onClick=${() => setMenuOpen((v) => !v)}
            >
              <svg
                viewBox="0 0 20 20"
                width="16"
                height="16"
                fill="currentColor"
                aria-hidden="true"
              >
                <circle cx="10" cy="4.5" r="1.5" />
                <circle cx="10" cy="10" r="1.5" />
                <circle cx="10" cy="15.5" r="1.5" />
              </svg>
            </button>
            ${menuOpen &&
            html`
              <div class="topbar-menu" role="menu">
                <button
                  class="stage-menu-item"
                  role="menuitem"
                  onClick=${() => {
                    setMenuOpen(false);
                    signOut();
                  }}
                >
                  Sign out
                </button>
              </div>
            `}
          </div>
        `}
      </div>
    </header>

    ${tab === "stroke" &&
    html`
      <nav class="subtab-bar" aria-label="Strokes view">
        <div class="subtab-bar-inner">
          <button
            class=${`subtab-btn ${strokeViewMode.value === "practice" ? "active" : ""}`}
            onClick=${() => {
              strokeViewMode.value = "practice";
            }}
          >
            Stroke Practice
          </button>
          <button
            class=${`subtab-btn ${strokeViewMode.value === "guide" ? "active" : ""}`}
            onClick=${() => {
              strokeViewMode.value = "guide";
            }}
          >
            Character Guide
          </button>
        </div>
      </nav>
    `}

    ${tab === "grammar" &&
    html`
      <nav class="subtab-bar" aria-label="Grammar view">
        <div class="subtab-bar-inner">
          <button
            class=${`subtab-btn ${grammarViewMode.value === "practice" ? "active" : ""}`}
            onClick=${() => {
              grammarViewMode.value = "practice";
            }}
          >
            Sentence Drill
          </button>
          <button
            class=${`subtab-btn ${grammarViewMode.value === "reference" ? "active" : ""}`}
            onClick=${() => {
              grammarViewMode.value = "reference";
            }}
          >
            Reference Guide
          </button>
        </div>
      </nav>
    `}

    <div class="workspace">
      <main class="main-pane">
        ${tab === "study" && html`<${StudyView} />`}
        ${tab === "stroke" && html`<${StrokeView} />`}
        ${tab === "grammar" && html`<${GrammarView} />`}
        ${tab === "tracks" && html`<${TracksView} />`}
      </main>

      <${DictionaryInspector} inputRef=${drawerSearchRef} />
    </div>

    ${toastMessage.value && html`<div class="toast">${toastMessage.value}</div>`}
  `;
}

render(html`<${App} />`, document.getElementById("app"));
