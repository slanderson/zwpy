// @ts-check
import { signal } from "@preact/signals";
import { api, setUnauthorizedHandler } from "./api.js";

const QUEUE_KEY_PREFIX = "zwpy_offline_event_queue_v1";

export const authState = signal(
  /** @type {{ loading: boolean, authEnabled: boolean, authenticated: boolean, user: any, env: string, devBackend: string | null, devLabel: string | null }} */ ({
    loading: true,
    authEnabled: false,
    authenticated: false,
    user: null,
    env: "local",
    devBackend: null,
    devLabel: null,
  }),
);

function getQueueKey() {
  const { env, devBackend } = authState.value;
  if (env === "dev" && devBackend) {
    return `${QUEUE_KEY_PREFIX}:${devBackend}`;
  }
  return QUEUE_KEY_PREFIX;
}

export const activeTab = signal("study"); // 'study' | 'stroke' | 'grammar' | 'tracks'
export const toastMessage = signal("");

// Reactive mastery cache keyed by `${concept_key}::${skill}` so dictionary drawer,
// flashcards, and track browser stay instantly synchronized.
export const conceptStates = signal(/** @type {Record<string, any>} */ ({}));

// Unified Dictionary Inspector state
export const inspectorOpen = signal(false);
export const inspectorMode = signal("search"); // 'search' | 'lookup' | 'word' | 'concept'
export const searchQuery = signal("");
export const searchResults = signal(/** @type {any[]} */ ([]));
export const grammarSearchResults = signal(/** @type {any[]} */ ([]));
export const lookupData = signal(/** @type {any} */ (null));
export const wordDetail = signal(/** @type {any} */ (null));
export const wordHighlightKey = signal("");
export const conceptDetail = signal(/** @type {any} */ (null));
export const inspectorLoading = signal(false);

// Study, Stroke & Grammar cross-view handoff signals
export const studyFilter = signal({ skill: "reading", trackId: "", stage: "" });
export const strokeViewMode = signal("practice"); // 'practice' | 'guide'
export const strokeFilter = signal({ trackId: "", stage: "" });
export const strokeTargetChar = signal(/** @type {string | null} */ (null));
export const grammarViewMode = signal("practice"); // 'practice' | 'reference'
export const grammarFilter = signal({ trackId: "", stage: "" });
export const grammarFocusKey = signal(/** @type {string | null} */ (null));
export const charExplorerTarget = signal(
  /** @type {{ mode: "atlas" | "char" | "component", char?: string, componentId?: string }} */ ({
    mode: "atlas",
  }),
);
export const pendingQueueCount = signal(0);
export const stateVersion = signal(0);

let toastTimer = null;
export function showToast(msg, ms = 2400) {
  toastMessage.value = msg;
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toastMessage.value = "";
  }, ms);
}

export function uuid4() {
  if (crypto && crypto.randomUUID) return crypto.randomUUID();
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

export function getLiveState(conceptKey, skill = "reading", fallback = null) {
  const map = conceptStates.value;
  return map[`${conceptKey}::${skill}`] || fallback;
}

export function mergeStates(updatedList) {
  if (!updatedList || !updatedList.length) return;
  const next = { ...conceptStates.value };
  for (const u of updatedList) {
    next[`${u.concept_key}::${u.skill}`] = {
      ...u.state,
      ...(u.card || {}),
    };
  }
  conceptStates.value = next;
  stateVersion.value += 1;
}

// Persistent offline-safe event queue
function loadQueue() {
  try {
    const raw = localStorage.getItem(getQueueKey());
    return raw ? JSON.parse(raw) : [];
  } catch {
    return [];
  }
}

function saveQueue(q) {
  try {
    localStorage.setItem(getQueueKey(), JSON.stringify(q));
  } catch {
    // ignore storage quota errors
  }
  pendingQueueCount.value = q.length;
}

export async function flushEventQueue() {
  const queue = loadQueue();
  pendingQueueCount.value = queue.length;
  if (!queue.length) return true;
  try {
    const res = await api.postEvents(queue);
    saveQueue([]);
    mergeStates(res.updated || []);
    return true;
  } catch {
    // Keep queued for next online / visibilitychange / action flush
    return false;
  }
}

export async function submitEvent(event) {
  const fullEvent = {
    event_id: event.event_id || uuid4(),
    occurred_at: event.occurred_at || new Date().toISOString(),
    ...event,
  };
  const queued = loadQueue();
  const batch = queued.length ? [...queued, fullEvent] : [fullEvent];

  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const res = await api.postEvents(batch);
      if (queued.length) saveQueue([]);
      const allUpdated = res.updated || [];
      mergeStates(allUpdated);
      const matching = allUpdated.filter(
        (u) => u.concept_key === fullEvent.concept_key && u.skill === fullEvent.skill
      );
      return {
        ok: true,
        event: fullEvent,
        updated: matching.length ? matching : allUpdated,
        allUpdated,
      };
    } catch (err) {
      if (err && err.status === 401) {
        return { ok: false, event: fullEvent, updated: [] };
      }
      // Retry once quickly on transient mobile/HTTP2 network blips before queuing offline
      if (attempt === 0 && (!err || err.status == null || err.status >= 500)) {
        await new Promise((r) => setTimeout(r, 300));
        continue;
      }
      const q = loadQueue();
      if (!q.some((e) => e.event_id === fullEvent.event_id)) {
        q.push(fullEvent);
        saveQueue(q);
      }
      showToast("Saved offline — will sync when online");
      return { ok: false, event: fullEvent, updated: [] };
    }
  }
  return { ok: false, event: fullEvent, updated: [] };
}

// Single reusable <audio> element unlocked by direct user gesture on iOS Safari
let sharedAudio = null;
const prefetchedAudioUrls = new Set();

export function prefetchAudioUrls(urls) {
  if (!urls || !urls.length) return;
  for (const url of urls) {
    if (!url || prefetchedAudioUrls.has(url)) continue;
    prefetchedAudioUrls.add(url);
    fetch(url, { credentials: "same-origin" }).catch(() => {
      prefetchedAudioUrls.delete(url);
    });
  }
}

export function playAudio(url, { silent = false } = {}) {
  if (!url) return;
  if (!sharedAudio) {
    sharedAudio = new Audio();
    sharedAudio.preload = "auto";
  }
  sharedAudio.pause();
  sharedAudio.src = url;
  const p = sharedAudio.play();
  if (p && typeof p.catch === "function") {
    p.catch(() => {
      if (!silent) {
        showToast("Audio unavailable (offline or blocked by browser)");
      }
    });
  }
}

// Unified dictionary lookup triggers (strictly neutral — never records friction)
export async function openTapLookup(text, index) {
  inspectorOpen.value = true;
  inspectorMode.value = "lookup";
  inspectorLoading.value = true;
  try {
    const data = await api.tapLookup(text, index);
    lookupData.value = data;
  } catch (err) {
    showToast(`Lookup failed: ${err.message}`);
  } finally {
    inspectorLoading.value = false;
  }
}

export async function openWordDetail(word, highlightConceptKey = "") {
  inspectorOpen.value = true;
  inspectorMode.value = "word";
  wordHighlightKey.value = highlightConceptKey || "";
  inspectorLoading.value = true;
  try {
    const data = await api.getWord(word);
    wordDetail.value = data;
  } catch (err) {
    // Rare single characters without a standalone lexeme fall back to character detail
    if (Array.from(word || "").length === 1) {
      return await openConceptDetail(`char:${word}`);
    }
    showToast(`Could not load word: ${err.message}`);
  } finally {
    inspectorLoading.value = false;
  }
}

export async function openConceptDetail(conceptKey) {
  inspectorOpen.value = true;
  inspectorMode.value = "concept";
  inspectorLoading.value = true;
  try {
    const data = await api.getConcept(conceptKey);
    conceptDetail.value = data;
  } catch (err) {
    showToast(`Could not load concept: ${err.message}`);
  } finally {
    inspectorLoading.value = false;
  }
}

export async function runDictionarySearch(q) {
  searchQuery.value = q;
  inspectorOpen.value = true;
  inspectorMode.value = "search";
  if (!q.trim()) {
    searchResults.value = [];
    grammarSearchResults.value = [];
    return;
  }
  inspectorLoading.value = true;
  try {
    const res = await api.searchDictionary(q.trim());
    searchResults.value = res.results || [];
    grammarSearchResults.value = res.grammar_results || [];
  } catch (err) {
    showToast(`Search failed: ${err.message}`);
  } finally {
    inspectorLoading.value = false;
  }
}

export function jumpToGrammarConcept(conceptKey) {
  grammarFocusKey.value = conceptKey;
  grammarViewMode.value = "reference";
  activeTab.value = "grammar";
  if (window.innerWidth <= 960) {
    inspectorOpen.value = false;
  }
}

export function jumpToGrammarPractice(trackId = "", stage = "") {
  grammarFocusKey.value = null;
  grammarFilter.value = { trackId, stage };
  grammarViewMode.value = "practice";
  activeTab.value = "grammar";
  if (window.innerWidth <= 960) {
    inspectorOpen.value = false;
  }
}

export function jumpToStrokePractice(ch) {
  strokeTargetChar.value = ch;
  strokeViewMode.value = "practice";
  activeTab.value = "stroke";
  if (window.innerWidth <= 960) {
    inspectorOpen.value = false;
  }
}

export function jumpToCharacterExplorer(ch) {
  charExplorerTarget.value = { mode: "char", char: ch };
  strokeViewMode.value = "guide";
  activeTab.value = "stroke";
  if (window.innerWidth <= 960) {
    inspectorOpen.value = false;
  }
}

export function jumpToComponentExplorer(componentId) {
  charExplorerTarget.value = { mode: "component", componentId };
  strokeViewMode.value = "guide";
  activeTab.value = "stroke";
  if (window.innerWidth <= 960) {
    inspectorOpen.value = false;
  }
}

export function jumpToStrokeTrack(trackId, stage = "") {
  strokeTargetChar.value = null;
  strokeFilter.value = { trackId, stage };
  strokeViewMode.value = "practice";
  activeTab.value = "stroke";
}

export function jumpToStudyTrack(trackId, stage = "", skill = "reading") {
  studyFilter.value = { skill, trackId, stage };
  activeTab.value = "study";
}

export async function checkAuth() {
  try {
    const res = await api.authMe();
    authState.value = {
      loading: false,
      authEnabled: Boolean(res.auth_enabled),
      authenticated: Boolean(res.authenticated),
      user: res.user || null,
      env: res.env || "local",
      devBackend: res.dev_backend || null,
      devLabel: res.dev_label || null,
    };
    if (res.authenticated) {
      flushEventQueue();
    }
  } catch {
    authState.value = {
      ...authState.value,
      loading: false,
    };
  }
}

export async function signOut() {
  try {
    await api.logout();
  } catch {
    // clear client state regardless
  }
  authState.value = {
    ...authState.value,
    authenticated: false,
    user: null,
  };
}

// Wire offline queue auto-flush hooks & global 401 handler
if (typeof window !== "undefined") {
  setUnauthorizedHandler(() => {
    authState.value = {
      ...authState.value,
      authEnabled: true,
      authenticated: false,
      user: null,
    };
  });
  window.addEventListener("online", () => {
    if (authState.value.authenticated) flushEventQueue();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && authState.value.authenticated) {
      flushEventQueue();
    }
  });
}
