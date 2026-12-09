// @ts-check
import { html } from "../html.js";

export function StatusPill({ state }) {
  const status = state?.status || "unseen";
  const cls = status === "learning" ? "studying" : status;
  const label =
    status === "unseen"
      ? "Unseen"
      : status === "queued"
        ? "Queued"
        : status === "learning"
          ? "Studying"
          : status === "known"
            ? "Known"
            : "Retired";
  const stab =
    state?.stability != null && state.stability >= 1
      ? `${Math.round(state.stability)}d`
      : "";
  return html`
    <span class=${`pill pill-status ${cls}`}>
      <span>${label}</span>
      ${stab && html`<span class="pill-sep">·</span><span class="pill-stab">${stab}</span>`}
    </span>
  `;
}
