// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import { h } from "/assets/shared/js/dom.js";

// Pulsing "Live · …" indicator.
export function livePill(initial = "Loading…") {
  const label = h("p.eyebrow", null, initial);
  const el = h("div.live-pill", null,
    h("span.live-pill__dot", { "attr:aria-hidden": "true" }),
    label,
  );
  return { el, label };
}

// `tone` is one of ok/warn/danger/idle and names the app.css modifier that sets --tone.
export function badge(text, tone = "ok") {
  return h(`span.badge.badge--${tone}`, null, text);
}

export function actionButton(label, opts = {}) {
  const { variant = "default", onClick } = opts;
  return h(`button.btn.btn--${variant}`, { type: "button", onclick: onClick }, label);
}

// Returns the section plus its empty body, so a poll can re-render only the body.
export function titledCard(title, opts = {}) {
  const body = h(`div.info-card${opts.accent ? ".info-card--accent" : ""}`);
  const section = h("section.section", null,
    h("div.section__head", null, h("h2.section__title", null, title)),
    body,
  );
  return { section, body };
}

// Refresh one poll-driven section: a malformed block must not blank the page. The JSON memo
// preserves text selection when a slice is unchanged.
export function renderSection(refs, key, container, data, build) {
  let json = null;
  try { json = JSON.stringify(data) ?? null; } catch { /* unserialisable -> always render */ }
  if (json !== null && refs._memo[key] === json) return;
  try {
    const out = build();
    container.replaceChildren(...(Array.isArray(out) ? out : [out]));
    refs._memo[key] = json;
  } catch (e) {
    console.error(`rendering section '${key}' failed`, e);
    refs._memo[key] = null;
    container.replaceChildren(
      h("p.info-card__note", null, "Couldn't render this section; see the console."));
  }
}
