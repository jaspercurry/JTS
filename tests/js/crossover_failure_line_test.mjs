// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// A speaker with no active crossover: a failure's line is the verdict, and its
// action keeps the run card shown with no capture in the slot.

import assert from "node:assert/strict";
import { crossoverMainModule } from "./_dom.mjs";

globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const { elements, render } = await crossoverMainModule({ exportNames: ["render"] });
const base = { active: false, screen: "not_applicable", steps: [], nudges: [], next_action: null, alternate_actions: [] };
const restart = { id: "reset", label: "Start over", endpoint: "/sound/speaker/crossover/reset", body: {} };

render({ ...base, capture: null, next_action: restart });
assert.equal(elements.get("crossover-run").hidden, false, "a failure's action keeps the run card");
assert.equal(elements.get("crossover-action").children.length, 1);
assert.equal(elements.get("capture-status").textContent, "", "the failure is not repeated under the card");

render({ ...base, capture: { status: "complete" } });
assert.equal(elements.get("capture-status").dataset.tone, "ok");

render({ ...base, capture: null });
assert.equal(elements.get("crossover-run").hidden, true, "no run and nothing to do hides the run card");

console.log(JSON.stringify({ ok: true, passed: 3 }));
