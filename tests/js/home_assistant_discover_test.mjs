// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// A refused network scan or connection test shows its reason; it does not look like a good one.
//
//   node tests/js/home_assistant_discover_test.mjs [path/to/main.js]

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { installFixedDocument } from "./_dom.mjs";
import { loadEsm, repoPath } from "./_loader.mjs";

const elements = installFixedDocument(
  ["discover-btn", "discover-status", "discover-results", "url", "test-btn", "test-status"],
  { createTextNode: String, querySelector: () => null },
);
const http = pathToFileURL(repoPath("deploy/assets/shared/js/http.js")).href;
await loadEsm(process.argv[2] || repoPath("deploy/assets/home-assistant/js/main.js"), {
  rewrite: [['"/assets/shared/js/http.js"', `"${http}"`], [/^import .*(copy|confirm-forms)\.js";$/gm, ""]],
  prelude: "const wireConfirmForms = () => {};\n",
});

const instance = { location_name: "Home", url: "http://ha.local:8123" };
for (const [status, body, rows, text] of [
  [200, { instances: [instance] }, 1, ""],
  [200, { instances: [] }, 1, ""],
  [502, { error: "the scan could not start" }, 0, "the scan could not start"],
]) {
  globalThis.fetch = async () => ({ ok: status === 200, status, json: async () => body });
  await elements.get("discover-btn").click();
  assert.equal(elements.get("discover-results").children.length, rows);
  assert.ok(elements.get("discover-status").textContent.includes(text));
  assert.equal(elements.get("discover-btn").disabled, false);
}

globalThis.fetch = async () => ({ ok: false, status: 502, json: async () => ({ error: "bad gateway" }) });
await elements.get("test-btn").click();
assert.match(elements.get("test-status").className, /ha-err/);

console.log(JSON.stringify({ ok: true }));
