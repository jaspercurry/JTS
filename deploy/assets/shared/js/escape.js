// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// HTML-entity + DOM-id escapers, for untrusted strings (SSIDs, device names, profile names,
// mic labels) that land in innerHTML. The five characters are what matters in both
// element content and double-quoted attributes. `?? ''` keeps 0 and false.

export function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

// Reads correctly at an attribute call site.
export { escapeHtml as escapeAttr };

// A token safe in a DOM id or class fragment, e.g. `av-panel-${cssIdSafe(ssid)}`. Two different
// strings never give the same token.
export function cssIdSafe(s) {
  return String(s).replace(/[^a-zA-Z0-9]/g, (c) => `_${c.charCodeAt(0).toString(16)}_`);
}
