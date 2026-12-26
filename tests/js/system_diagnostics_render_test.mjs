// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// Pins SYS-2 on the /system/ diagnostics disclosure (actions.js): the
// verdict node leads the table node. Worst-first row order is the doctor's
// own sort (jasper/cli/doctor/_cli.py, pinned in tests/cli/test_doctor_core.py)
// — the payload arrives pre-sorted, so this harness does not re-pin it.
//
//   node tests/js/system_diagnostics_render_test.mjs <actions.js>

import assert from "node:assert/strict";
import { buildFunction, h, loadEsm, repoPath } from "./_loader.mjs";

const modulePath = process.argv[2];
if (!modulePath) {
  throw new Error("usage: node system_diagnostics_render_test.mjs <actions.js>");
}

const { runDiagnostics } = buildFunction(modulePath, {
  stripImports: true,
  stripExports: true,
  guardNoImports: true,
  params: ["h"],
  returns: ["runDiagnostics"],
})(h);

function makeOut() {
  return {
    style: {},
    lastChildren: null,
    replaceChildren(...children) { this.lastChildren = children; },
  };
}

const btn = { disabled: false };
const out = makeOut();

globalThis.fetch = async () => ({
  json: async () => ({
    results: [{
      name: "bravo", status: "fail", detail: "down", reason: "bravo_down", remedy: "restart bravo",
    }],
    fails: 1,
    warns: 0,
    speaker_silent: false,
  }),
});
await runDiagnostics(btn, out);

const [first, second] = out.lastChildren;
assert.equal(first.tag, "p.info-card__note", "the verdict leads the diagnostics panel");
assert.equal(second.tag, "div.table-wrap", "the row table follows the verdict");
assert.match(JSON.stringify(second), /restart bravo/, "a failing row shows its remedy");

// With jasper-control down, nginx answers with its own HTML page.
globalThis.fetch = async () => new Response("<html>", { status: 502 });
await runDiagnostics(btn, out);
assert.match(out.lastChildren[0].children[0], /502/);

// So does a debug toggle on the same page.
globalThis.document = { querySelector: () => null };
const http = await loadEsm(repoPath("deploy/assets/shared/js/http.js"));
const { buildDebugCard } = buildFunction(repoPath("deploy/assets/system-status/js/debug-card.js"), {
  stripImports: true,
  stripExports: true,
  guardNoImports: true,
  params: ["h", "collapsible", "getJSON", "postJSON", "jtsConfirm"],
  returns: ["buildDebugCard"],
})(
  (tag, props, ...children) => Object.assign(h(tag, props, ...children), {
    replaceChildren(...nodes) { this.children = nodes; },
  }),
  ({ body }) => body,
  async () => ({ subsystems: [{ id: "voice", label: "Voice", enabled: false }] }),
  http.postJSON, async () => true,
);
const card = buildDebugCard();
await new Promise((resolve) => setTimeout(resolve, 0));
const [checkbox, , status] = card.children[1].children[0].children;
checkbox.checked = true;
await checkbox.props.onchange({ target: checkbox });
assert.equal(status.textContent, "Failed: HTTP 502");
assert.equal(checkbox.checked, false);

console.log(JSON.stringify({ ok: true }));
