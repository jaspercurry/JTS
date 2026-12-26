// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// /assistant/tools/ catalog behaviour.
//
// A toggle only STAGES (tools_setup.py says why); Apply restarts jasper-voice once. During that
// ~10s window catalog.json briefly reads "unavailable" (the daemon wipes and rewrites
// /run/jasper), so the last-known list stays on screen and the page polls until it reflects
// the change.

import { getJSON, postJSON } from "/assets/shared/js/http.js";
import { jtsAlert } from "/assets/shared/js/dialog.js";
import { createToolActions } from "./actions.js";
import { toolList } from "./render.js";

const listEl = document.getElementById("tools-list");
const searchEl = document.getElementById("tools-search");
const statusEl = document.getElementById("status");
const applyBar = document.getElementById("tools-apply");
const applyBtn = document.getElementById("tools-apply-btn");

// Last GOOD catalog (tools + pending).
let catalog = { tools: [], packs: [], pending: false, unavailable: true };

function toolsOf(c) {
  // Valid JSON of the wrong shape ({}, {tools:null}, {tools:"..."}) must not throw and freeze
  // the page.
  return Array.isArray(c.tools) ? c.tools : [];
}

function packsOf(c) {
  return Array.isArray(c.packs) ? c.packs : [];
}

function render() {
  const q = (searchEl.value || "").trim().toLowerCase();
  listEl.innerHTML = toolList(catalog, {
    query: q,
    unavailable: catalog.unavailable,
  });
  listEl.removeAttribute("aria-busy");
  applyBar.hidden = !catalog.pending;
}

function interactiveTarget(target) {
  return !!target.closest(
    "a, button, input, label, select, textarea, summary, details",
  );
}

function onCardClick(e) {
  const card = e.target.closest("[data-pack-href]");
  if (!card || interactiveTarget(e.target)) return;
  window.location.href = card.dataset.packHref;
}

function onCardKeydown(e) {
  if (e.key !== "Enter" && e.key !== " ") return;
  const card = e.target.closest("[data-pack-href]");
  if (!card || e.target !== card) return;
  e.preventDefault();
  window.location.href = card.dataset.packHref;
}

// An unavailable or failed read KEEPS the last-known tools but surfaces the unavailable flag,
// so the empty state shows only when we never had anything. Returns the freshly-read view (or
// null on failure).
async function load({ keepStale = false } = {}) {
  try {
    const next = await getJSON("/assistant/tools/catalog.json");
    if (next && next.unavailable && keepStale && toolsOf(catalog).length) {
      catalog = { ...catalog, pending: !!next.pending };
    } else {
      catalog = {
        tools: toolsOf(next),
        packs: packsOf(next),
        pending: !!(next && next.pending),
        unavailable: !!(next && next.unavailable),
      };
    }
    render();
    return next;
  } catch (e) {
    if (!keepStale) {
      catalog = { tools: [], packs: [], pending: false, unavailable: true };
      statusEl.textContent = "Couldn't load the catalog (" + e.message + ").";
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
listEl.addEventListener("change", onToggle);
listEl.addEventListener("click", onCardClick);
listEl.addEventListener("keydown", onCardKeydown);
applyBtn.addEventListener("click", onApply);
load();
