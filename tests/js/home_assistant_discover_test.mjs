// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// A refused network scan shows its reason; it is not an empty network.
//
//   node tests/js/home_assistant_discover_test.mjs [path/to/main.js]

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { installFixedDocument } from "./_dom.mjs";
import { loadEsm, repoPath } from "./_loader.mjs";

const elements = installFixedDocument(
  ["discover-btn", "discover-status", "discover-results", "url"],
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

console.log(JSON.stringify({ ok: true }));
