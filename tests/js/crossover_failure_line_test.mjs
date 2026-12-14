// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// A speaker with no active crossover: a session served failed (`ok: false`,
// even when its status reads complete) shows a failure line, and a stored
// failure's next step keeps the run card shown after the capture slot empties.

import assert from "node:assert/strict";
import { crossoverMainModule } from "./_dom.mjs";

globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const { elements, render } = await crossoverMainModule({ exportNames: ["render"] });
const base = { active: false, screen: "not_applicable", steps: [], nudges: [], next_action: null, alternate_actions: [] };

for (const [capture, tone] of [
  [{ status: "complete", ok: false, code: "locate_failed", error: "x" }, "bad"],
  [{ status: "failed", code: "spl_ceiling_exceeded", error: "x" }, "bad"],
  [{ status: "complete" }, "ok"],
]) {
  render({ ...base, capture });
  assert.equal(elements.get("capture-status").dataset.tone, tone, JSON.stringify(capture));
  assert.equal(elements.get("crossover-run").hidden, false);
}

const restart = { id: "restart_session", label: "Start over", endpoint: "/sound/speaker/crossover/reset", body: {} };
render({ ...base, capture: null, next_action: restart });
assert.equal(elements.get("crossover-run").hidden, false, "a stored failure's action keeps the run card");
assert.equal(elements.get("crossover-action").children.length, 1);

render({ ...base, capture: null });
assert.equal(elements.get("crossover-run").hidden, true, "no run and nothing to do hides the run card");

console.log(JSON.stringify({ ok: true, passed: 5 }));
