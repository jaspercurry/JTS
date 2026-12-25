// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The page serves its active-only parts hidden; render() shows them for a
// speaker with an active crossover, and shows the run card to a speaker with
// none only while a run is live (`screen: not_applicable`).

import assert from "node:assert/strict";
import { crossoverMainModule, element } from "./_dom.mjs";

globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const parts = ["eyebrow", "heading", "steps-card", "round-label"].map((id) => {
  const part = element(id);
  part.hidden = true;
  return part;
});
const { elements, render } = await crossoverMainModule({
  documentOptions: { querySelectorAll: (selector) => (selector === "[data-active-only]" ? parts : []) },
  extraStubs: { getJSON: async () => ({}), postJSON: async () => ({}) },
});
const runCard = elements.get("crossover-run");
const base = { verdict_text: "", steps: [], nudges: [], next_action: null, alternate_actions: [] };
const undo = { id: "undo", label: "Undo", endpoint: "/sound/speaker/crossover/v2/apply", body: { undo: true } };
const live = { status: "awaiting_join", join: { mover: "human", actions: [] } };

let passed = 0;
for (const [name, env, partsHidden, runHidden] of [
  ["active", { ...base, active: true, capture: null }, false, false],
  ["normal, no run", { ...base, active: false, screen: "not_applicable", capture: null }, true, true],
  ["normal, undo only", { ...base, active: false, screen: "not_applicable", capture: null, alternate_actions: [undo] }, true, false],
  ["normal, run live", { ...base, active: false, screen: "not_applicable", capture: live }, true, false],
]) {
  for (const part of parts) part.hidden = true;
  runCard.hidden = false;
  render(env);
  assert.deepEqual(parts.map((part) => part.hidden), parts.map(() => partsHidden), `${name}: active-only parts`);
  assert.equal(runCard.hidden, runHidden, `${name}: run card`);
  passed += 1;
}

console.log(JSON.stringify({ ok: true, passed }));
