// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The page's mutating interactions. Each surfaces failure in the button label or status text.

import { h } from "/assets/shared/js/dom.js";
import { postControlAction, postJSON } from "/assets/shared/js/http.js";
import { jtsConfirm } from "/assets/shared/js/dialog.js";

// confirm (one or two prompts) → POST → reflect Working…/Sent/Failed → restore. `sentMessage`
// goes into the aria-live `statusEl`: after a reboot the page goes away, so the button label
// alone isn't enough.
export async function postAction(path, btn, confirmLines, opts = {}) {
  for (const line of confirmLines) {
    if (!await jtsConfirm(line, { danger: opts.danger })) return;
  }
  if (!btn) return;
  const { statusEl, sentMessage } = opts;
  btn.disabled = true;
  const original = btn.textContent;
  btn.textContent = "Working…";
  if (statusEl) statusEl.textContent = "";
  try {
    const { ok, status, body } = await postControlAction(path);
    if (ok) {
      btn.textContent = "Sent";
      if (statusEl && sentMessage) statusEl.textContent = sentMessage;
    } else {
      console.error("system: action '" + path + "' failed", body);
      btn.textContent = "Failed: " + (body.message || body.error || status);
    }
  } catch (e) {
    console.error("system: action '" + path + "' failed", e);
    btn.textContent = "Failed: " + e.message;
  }
  setTimeout(() => { btn.disabled = false; btn.textContent = original; }, 3000);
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
  out.style.display = "block";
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
