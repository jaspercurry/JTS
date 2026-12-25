// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import { h } from "/assets/shared/js/dom.js";
import { collapsible } from "./components.js";
import { getJSON, postJSON } from "/assets/shared/js/http.js";
import { jtsConfirm } from "/assets/shared/js/dialog.js";

export function buildDebugCard() {
  const rows = h("div.debug-rows");
  const countdown = h("p.info-card__note", { "attr:aria-live": "polite" });
  const body = h("div.info-card", null,
    h("p.info-card__note", null,
      "Raise one subsystem's logging to DEBUG for troubleshooting. " +
      "Most daemons restart briefly to apply; it auto-expires on its own."),
    rows,
    countdown);
  const card = collapsible({ title: "Debug logging", open: false, body });

  let timer = null;

  function render(state) {
    rows.replaceChildren(...(state.subsystems || []).map(rowFor));
    startCountdown(state.remaining_sec, state.any_active);
  }

  function rowFor(s) {
    const status = h("span.debug-row__status.muted");
    const cb = h("input.debug-row__cb", {
      type: "checkbox", checked: s.enabled,
      "attr:aria-label": "Debug logging for " + s.label,
      onchange: (e) => toggle(s, e.target, status),
    });
    return h("label.debug-row", null,
      cb, h("span.debug-row__label", null, s.label), status);
  }

  async function toggle(s, cb, status) {
    const on = cb.checked;
    const applyText = s.apply_policy === "in_process"
      ? "Applies immediately."
      : "This restarts " + s.label + " briefly to apply.";
    const msg = on
      ? "Turn on DEBUG logging for " + s.label + "? " +
        applyText
      : "Turn off DEBUG logging for " + s.label + "?";
    if (!await jtsConfirm(msg)) { cb.checked = !on; return; }
    cb.disabled = true;
    status.textContent = "Applying…";
    try {
      // POST returns the fresh snapshot; rebuilds the rows
      render(await postJSON("/debug", { subsystem: s.id, enabled: on }));
    } catch (e) {
      console.error("system: debug toggle failed", e);
      const saved = e.body && e.body.intent_saved === true;
      status.textContent = (saved ? "Saved; restart refused: " : "Failed: ") + e.message;
      if (!saved) cb.checked = !on;       // revert the optimistic flip
      cb.disabled = false;
    }
  }

  function startCountdown(remaining, anyActive) {
    if (timer) { clearInterval(timer); timer = null; }
    if (!anyActive || !remaining) { countdown.textContent = ""; return; }
    let left = Math.round(remaining);
    const tick = () => {
      if (left <= 0) {
        clearInterval(timer); timer = null;
        countdown.textContent = "";
        load();  // re-sync: control should have auto-quieted by now
        return;
      }
      const m = Math.floor(left / 60);
      const s = String(left % 60).padStart(2, "0");
      countdown.textContent = "Debug auto-expires in " + m + ":" + s + ".";
      left -= 1;
    };
    tick();
    timer = setInterval(tick, 1000);
  }

  async function load() {
    try {
      render(await getJSON("/debug"));
    } catch (e) {
      console.error("system: debug state load failed", e);
      rows.replaceChildren(h("p.info-card__note", null,
        "Couldn't load debug state — see the console."));
    }
  }

  load();
  return card;
}
