// @ts-check
import { useState } from "preact/hooks";
import { html } from "../html.js";
import { api } from "../api.js";
import { authState, flushEventQueue } from "../state.js";

export function LoginView() {
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const env = authState.value.env;
  const devBackend = authState.value.devBackend;
  const isDev = env === "dev";
  const isBranch = isDev && devBackend && devBackend !== "main";

  async function onSubmit(e) {
    e.preventDefault();
    if (!password) return;
    setSubmitting(true);
    setError("");
    try {
      const res = await api.login(password);
      authState.value = {
        loading: false,
        authEnabled: Boolean(res.auth_enabled),
        authenticated: Boolean(res.authenticated),
        user: res.user || null,
        env: res.env || env,
        devBackend: res.dev_backend || devBackend || null,
        devLabel: res.dev_label || authState.value.devLabel || null,
      };
      setPassword("");
      flushEventQueue();
    } catch (err) {
      setError(err.message || "Sign in failed");
    } finally {
      setSubmitting(false);
    }
  }

  return html`
    <div class="login-shell">
      <form class="login-card" onSubmit=${onSubmit}>
        <div class="login-header">
          <div class="brand">
            <span class=${`brand-mark ${isDev ? "brand-dev" : ""} ${isBranch ? "brand-dev-branch" : ""}`}>
              <span class="brand-glyph">字</span>
              ${isBranch && html`<span class="brand-branch-star" aria-hidden="true">*</span>`}
            </span>
            <span>zwpy</span>
          </div>
          <p class="login-subtitle">Enter your password to continue.</p>
        </div>

        <label class="login-label" for="zwpy-password">Password</label>
        <input
          id="zwpy-password"
          type="password"
          class="login-input"
          autocomplete="current-password"
          placeholder="Password"
          value=${password}
          disabled=${submitting}
          autoFocus
          onInput=${(e) => setPassword(e.currentTarget.value)}
        />

        ${error && html`<div class="login-error" role="alert">${error}</div>`}

        <button
          type="submit"
          class="btn btn-primary login-submit"
          disabled=${submitting || !password}
        >
          ${submitting ? "Signing in..." : "Sign in"}
        </button>
      </form>
    </div>
  `;
}
