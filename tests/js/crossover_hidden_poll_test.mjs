// SPDX-FileCopyrightText: 2026 Jasper Curry
// SPDX-License-Identifier: Apache-2.0


import assert from "node:assert/strict";
import { crossoverMainModule } from "./_dom.mjs";

const visibilityListeners = [];

const timers = [];
let nextTimerId = 1;
globalThis.setTimeout = (fn, delay) => {
  const id = nextTimerId++;
  timers.push({ id, fn, delay });
  return id;
};
globalThis.clearTimeout = (id) => {
  const idx = timers.findIndex((t) => t.id === id);
  if (idx !== -1) timers.splice(idx, 1);
};

let served = {};
let fetches = 0;
const { schedulePoll, render, refresh, elements } = await crossoverMainModule({
  documentOptions: {
    addEventListener(name, fn) {
      if (name === "visibilitychange") visibilityListeners.push(fn);
    },
  },
  extraStubs: {
    getJSON: async () => { fetches += 1; return structuredClone(served); },
    postJSON: async () => ({}),
  },
  exportNames: ["schedulePoll", "render", "refresh"],
});

schedulePoll(1500);
assert.equal(timers.length, 1, "exactly one timer scheduled");
assert.equal(timers[0].delay, 1500, "visible tab polls at the requested cadence");

document.visibilityState = "hidden";
schedulePoll(1500);
assert.equal(timers.length, 1, "old timer cleared, exactly one new one scheduled");
assert.ok(
  timers[0].delay >= 8000,
  `hidden tab should poll far less often than 1500ms, got ${timers[0].delay}`,
);

document.visibilityState = "visible";
schedulePoll(1500);
assert.equal(timers[0].delay, 1500, "cadence returns to normal once visible");

document.visibilityState = "hidden";
assert.equal(visibilityListeners.length, 1, "one visibilitychange listener registered");
visibilityListeners[0]();
assert.ok(
  timers[0].delay >= 8000,
  "going hidden mid-poll re-schedules slower instead of stopping",
);

document.visibilityState = "visible";
schedulePoll(null);
assert.equal(timers.length, 0, "null intent means no polling regardless of visibility");

// A passive screen keeps the run cadence, and the hidden cadence while hidden.
for (const screen of ["awaiting_plan", "finished"]) {
  render({screen});
  assert.equal(timers.length, 1);
  assert.equal(timers[0].delay, 1500);
  document.visibilityState = "hidden";
  visibilityListeners[0]();
  assert.ok(timers.length === 1 && timers[0].delay >= 8000, "a hidden passive page still polls");
  document.visibilityState = "visible";
}

// Any other screen with no run in flight: a slow cadence while visible, none while hidden.
render({screen: "not_applicable"});
assert.equal(timers.length, 1);
assert.equal(timers[0].delay, 5000);
document.visibilityState = "hidden";
visibilityListeners[0]();
assert.equal(timers.length, 0, "an idle hidden page does not poll");
document.visibilityState = "visible";

// An unchanged envelope renders nothing; a changed one renders.
served = {screen: "not_applicable", active: false, verdict_text: "one", steps: [], nudges: []};
await refresh();
elements.get("crossover-verdict").textContent = "touched";
await refresh();
assert.equal(elements.get("crossover-verdict").textContent, "touched", "same envelope: no render");
assert.equal(timers.length, 1, "same envelope keeps the cadence");
served = {...served, verdict_text: "two"};
await refresh();
assert.equal(elements.get("crossover-verdict").textContent, "two", "changed envelope renders");
assert.equal(fetches, 3);

console.log(JSON.stringify({ ok: true, passed: 21 }));
