// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// /assistant/tools/ catalog behaviour.
//
// A toggle only STAGES (tools_setup.py says why); Apply restarts jasper-voice once. During that
// ~10s window catalog.json briefly reads "unavailable" (the daemon wipes and rewrites
// /run/jasper), so the last-known list stays on screen and the page polls until it reflects
// the change.

import { getJSON, postJSON, startPolling } from "/assets/shared/js/http.js";
import { jtsAlert } from "/assets/shared/js/dialog.js";
import { holdInput, redraw } from "/assets/shared/js/dom.js";
import { createToolActions } from "./actions.js";
import { EMPTY_CATALOG, nextCatalog } from "./catalog.js";
import { toolList } from "./render.js";

const listEl = document.getElementById("tools-list");
const searchEl = document.getElementById("tools-search");
const statusEl = document.getElementById("status");
const applyBar = document.getElementById("tools-apply");
const applyBtn = document.getElementById("tools-apply-btn");

let catalog = EMPTY_CATALOG;

function render() {
  const q = (searchEl.value || "").trim().toLowerCase();
  redraw(listEl, () => { listEl.innerHTML = toolList(catalog, { query: q }); });
  listEl.removeAttribute("aria-busy");
  applyBar.hidden = !catalog.pending;
}

// An unavailable or failed read KEEPS the last-known tools but surfaces the unavailable flag,
// so the empty state shows only when we never had anything. Returns the freshly-read view (or
// null on failure).
async function load({ keepStale = false } = {}) {
  try {
    const next = await getJSON("/assistant/tools/catalog.json");
    catalog = nextCatalog(catalog, next, keepStale);
    render();
    return next;
  } catch (e) {
    if (!keepStale) {
      catalog = EMPTY_CATALOG;
      statusEl.textContent = "Couldn't load the catalog: " + e.message;
    }
    render();
    return null;
  }
}

const { onToggle, onApply } = createToolActions({
  basePath: "/assistant/tools/",
  statusEl,
  applyBtn,
  reload: load,
  postJSON,
  showAlert: jtsAlert,
});

searchEl.addEventListener("input", render);
listEl.addEventListener("change", (e) => holdInput(listEl, () => onToggle(e)));
applyBtn.addEventListener("click", onApply);

// The assistant writes the catalog when it starts.
const stopWaiting = startPolling(async () => {
  await load();
  if (catalog.unavailable) return;
  statusEl.textContent = "";
  stopWaiting();
}, { intervalMs: 3000 });
