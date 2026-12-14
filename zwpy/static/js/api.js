// @ts-check
/** Thin fetch client for zwpy's UI-agnostic /api/v1/ JSON endpoints. */

let unauthorizedHandler = null;

export function setUnauthorizedHandler(fn) {
  unauthorizedHandler = fn;
}

async function request(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    cache: "no-store",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (body && body.detail) detail = body.detail;
    } catch {
      // ignore non-json error body
    }
    if (res.status === 401 && unauthorizedHandler && !path.startsWith("/api/v1/auth/")) {
      unauthorizedHandler();
    }
    const err = /** @type {Error & { status?: number }} */ (new Error(detail));
    err.status = res.status;
    throw err;
  }
  return res.json();
}

export const api = {
  authMe: () => request("/api/v1/auth/me"),
  login: (password, username = null) =>
    request("/api/v1/auth/login", {
      method: "POST",
      body: JSON.stringify(username ? { password, username } : { password }),
    }),
  logout: () => request("/api/v1/auth/logout", { method: "POST" }),
  health: () => request("/api/v1/health"),
  stats: () => request("/api/v1/stats"),
  getSettings: () => request("/api/v1/settings"),
  patchSettings: (updates) =>
    request("/api/v1/settings", {
      method: "PATCH",
      body: JSON.stringify({ updates }),
    }),
  getSession: ({ skill = "reading", trackId = "", stage = "", limit = null } = {}) => {
    const params = new URLSearchParams({ skill });
    if (limit != null) params.set("limit", String(limit));
    if (trackId) params.set("track_id", trackId);
    if (stage) params.set("stage", stage);
    return request(`/api/v1/session?${params.toString()}`);
  },
  postEvents: (events) =>
    request("/api/v1/events", {
      method: "POST",
      body: JSON.stringify({ events }),
    }),
  searchDictionary: (q, limit = 25) =>
    request(`/api/v1/dictionary/search?q=${encodeURIComponent(q)}&limit=${limit}`),
  getWord: (word) =>
    request(`/api/v1/dictionary/word/${encodeURIComponent(word)}`),
  listGrammar: ({ stage = "", category = "", status = "all", q = "", readyOnly = false } = {}) => {
    const params = new URLSearchParams();
    if (stage) params.set("stage", String(stage));
    if (category) params.set("category", category);
    if (status && status !== "all") params.set("status", status);
    if (q) params.set("q", q);
    if (readyOnly) params.set("ready_only", "true");
    const qs = params.toString();
    return request(`/api/v1/grammar${qs ? `?${qs}` : ""}`);
  },
  tapLookup: (text, index) =>
    request("/api/v1/dictionary/lookup", {
      method: "POST",
      body: JSON.stringify({ text, index }),
    }),
  getConcept: (conceptKey) =>
    request(`/api/v1/concepts/${encodeURIComponent(conceptKey)}`),
  getCharacterDetail: (ch) =>
    request(`/api/v1/characters/${encodeURIComponent(ch)}`),
  listComponents: ({ category = "", kind = "", q = "", minChars = 0, sort = "usage" } = {}) => {
    const params = new URLSearchParams();
    if (category) params.set("category", category);
    if (kind) params.set("kind", kind);
    if (q) params.set("q", q);
    if (minChars > 0) params.set("min_chars", String(minChars));
    if (sort) params.set("sort", sort);
    const qs = params.toString();
    return request(`/api/v1/components${qs ? `?${qs}` : ""}`);
  },
  getComponentDetail: (componentId) =>
    request(`/api/v1/components/detail?id=${encodeURIComponent(componentId)}`),
  saveNote: (conceptKey, noteMd) =>
    request(`/api/v1/concepts/${encodeURIComponent(conceptKey)}/note`, {
      method: "PUT",
      body: JSON.stringify({ note_md: noteMd }),
    }),
  listTracks: () => request("/api/v1/tracks"),
  getTrackItems: (trackId, { stage = "", status = "all", q = "", offset = 0, limit = 100 } = {}) => {
    const params = new URLSearchParams({
      status,
      offset: String(offset),
      limit: String(limit),
    });
    if (stage) params.set("stage", stage);
    if (q) params.set("q", q);
    return request(`/api/v1/tracks/${encodeURIComponent(trackId)}/items?${params.toString()}`);
  },
  bulkTrackAction: (trackId, payload) =>
    request(`/api/v1/tracks/${encodeURIComponent(trackId)}/bulk-action`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  createCustomTrack: (name, description = "") =>
    request("/api/v1/tracks/custom", {
      method: "POST",
      body: JSON.stringify({ name, description }),
    }),
  addCustomTrackItem: (trackId, conceptKey, targetSkill = "reading") =>
    request(`/api/v1/tracks/${encodeURIComponent(trackId)}/items`, {
      method: "POST",
      body: JSON.stringify({ concept_key: conceptKey, target_skill: targetSkill }),
    }),
};
