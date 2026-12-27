// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The page's mutating interactions. Each shows a failure in its status text.

import { h, holdInput } from "/assets/shared/js/dom.js";
import { postJSON } from "/assets/shared/js/http.js";
import { jtsConfirm } from "/assets/shared/js/dialog.js";

// One or two prompts, then the POST. The result stays in the aria-live `statusEl`: after a
// reboot the page goes away.
export async function postAction(path, btn, confirmLines, { statusEl, sentMessage, danger }) {
  for (const line of confirmLines) {
    if (!await jtsConfirm(line, { danger })) return;
  }
  const label = btn.textContent;
  btn.textContent = "Working…";
  statusEl.textContent = "";
  try {
    await holdInput(btn, () => postJSON(path));
    statusEl.textContent = sentMessage;
  } catch (e) {
    console.error("system: action '" + path + "' failed", e);
    statusEl.textContent = label + " failed: " + e.message;
  }
  btn.textContent = label;
}

export async function setLatencyMode(refs, mode, onApplied) {
  const latency = refs.latency;
  latency.buttons.forEach((button) => {
    button.el.disabled = true;
    button.el.dataset.applying = "1";
  });
  latency.status.textContent = "Applying… Audio will pause briefly.";
  try {
    await postJSON("/system/usb-latency", { mode });
    latency.preference.textContent = mode[0].toUpperCase() + mode.slice(1);
    latency.status.textContent = "Preference saved. Checking the live buffer…";
    if (onApplied) onApplied(mode);
  } catch (e) {
    console.error("system: USB latency apply failed", e);
    latency.status.textContent = "Could not apply: " + e.message;
  } finally {
    latency.buttons.forEach((button) => {
      delete button.el.dataset.applying;
      button.el.disabled = false;
    });
  }
}

function renderDiagnostics(out, body) {
  const mark = (s) =>
    (s === "fail" ? "✗" : s === "warn" ? "!" : s === "skipped" ? "–" : "✓");
  // "skipped" never ran, so it is muted, not green.
  const tone = (s) =>
    (s === "skipped"
      ? "var(--muted-faint)"
      : "var(--status-" + (s === "fail" ? "danger" : s === "warn" ? "warn" : "ok") + ")");
  // Worst-first is the doctor's own order (jasper/cli/doctor/_cli.py).
  const rows = (body.results || []).map((c) =>
    h("tr", null,
      h("td.diag-mark", { style: { color: tone(c.status) } }, mark(c.status)),
      h(c.status === "skipped" ? "td.muted" : "td", null, c.name),
      h("td.diag-reason", null, c.reason || ""),
      h("td.muted", null, c.detail || "",
        c.remedy ? h("div", null, "Remedy: " + c.remedy) : null)));
  const meta = [];
  if (typeof body.cache_age_seconds === "number") {
    meta.push("snapshot age " + Math.round(body.cache_age_seconds) + "s");
  }
  if (body.stale) meta.push("stale");
  if (body.refreshing) meta.push("refreshing");
  const nodes = [];
  // An `error` rides ALONGSIDE the rows, never instead of them.
  if (body.error) nodes.push(h("p.muted.diag-error", null, "Error: " + body.error));
  nodes.push(
    h("p.info-card__note", null,
      (body.speaker_silent ? "the speaker is silent — " : "") +
      body.fails + " failed, " + body.warns + " warning(s)." +
      (meta.length ? " " + meta.join(" - ") + "." : "")),
    h("div.table-wrap", null, h("table.table.table--diag", null, h("tbody", null, ...rows))));
  out.replaceChildren(...nodes);
}

export async function runDiagnostics(btn, out) {
  btn.disabled = true;
  out.hidden = false;
  out.replaceChildren(h("span.muted", null, "Loading diagnostics snapshot…"));
  try {
    for (let attempt = 0; attempt < 12; attempt += 1) {
      const r = await fetch("/system/diagnostics.json", { cache: "no-store" });
      const body = await r.json().catch(() => ({}));
      // Not every answer is a report: the overload and auth refusals carry an `error` and no
      // rows, and nginx's own error page is not JSON.
      if (!Array.isArray(body.results)) {
        out.replaceChildren(h("span.muted", null,
          "Failed: " + (body.error || r.status)));
        break;
      }
      renderDiagnostics(out, body);
      // Only the in-flight flag ends the poll. An `error` is part of the snapshot (a crashed
      // doctor run bakes one into the cached file), so stopping on it would strand the view on
      // the very report a refresh is replacing.
      if (!body.refreshing) break;
      await new Promise((resolve) => setTimeout(resolve, 2000));
    }
  } catch (e) {
    console.error("system: diagnostics failed", e);
    out.replaceChildren(h("span.muted", null, "Failed: " + e.message));
  }
  btn.disabled = false;
}
