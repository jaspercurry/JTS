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
let failing = false;
const { schedulePoll, render, refresh, setStatus, elements } = await crossoverMainModule({
  documentOptions: {
    addEventListener(name, fn) {
      if (name === "visibilitychange") visibilityListeners.push(fn);
    },
  },
  extraStubs: {
    getJSON: async () => {
      if (failing) throw new Error("down");
      fetches += 1;
      return structuredClone(served);
    },
    postJSON: async () => ({}),
  },
  exportNames: ["schedulePoll", "render", "refresh", "setStatus"],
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

// After a failed fetch (retry delay), the same envelope arms its own cadence again, not the retry delay.
const fire = async () => { timers.splice(0).at(-1).fn(); await new Promise((resolve) => setImmediate(resolve)); };
for (const [env, cadence] of [
  [{screen: "measure", busy: true, steps: [], nudges: []}, 1500],
  [{screen: "finished", steps: [], nudges: []}, 1500],
  [{screen: "not_applicable", steps: [], nudges: []}, 5000],
]) {
  served = env;
  await refresh();
  failing = true;
  await fire();
  assert.equal(timers.length, 1);
  assert.equal(timers[0].delay, 5000);
  failing = false;
  await fire();
  assert.equal(timers.length, 1);
  assert.equal(timers[0].delay, cadence);
}

// The kind of wait comes from the rendered envelope, never from the pending delay.
const LIVE = {screen: "measure", busy: true, steps: [], nudges: []};
const tone = () => elements.get("capture-status").dataset.tone;
const hide = (state) => { document.visibilityState = state; visibilityListeners[0](); };
// 1. A failed fetch on a run or a passive screen, then a hide: the hidden cadence.
for (const env of [LIVE, {screen: "finished", steps: [], nudges: []}]) {
  served = env;
  await refresh();
  failing = true;
  await fire();
  hide("hidden");
  assert.equal(timers.length, 1);
  assert.ok(timers[0].delay >= 10000);
  failing = false;
  hide("visible");
  await fire();
}
// 2. Two failed fetches in a row during a run: each arms the retry delay with the status line.
served = LIVE;
await refresh();
failing = true;
for (let i = 0; i < 2; i += 1) {
  elements.get("capture-status").dataset.tone = "";
  await fire();
  assert.equal(timers.length, 1);
  assert.equal(timers[0].delay, 5000);
  assert.equal(tone(), "bad");
}
failing = false;
await fire();
// A good fetch of the same envelope puts back the line the failed fetches covered.
const statusLine = elements.get("capture-status");
setStatus("held", "ok");
failing = true;
await fire();
await fire();
failing = false;
await fire();
assert.deepEqual([statusLine.textContent, tone()], ["held", "ok"]);
// A changed envelope after a failed fetch sets its own line; the covered one does not come back.
setStatus("held", "ok");
failing = true;
await fire();
failing = false;
served = {screen: "finished", capture: {status: "stopped", error: "ended"}, steps: [], nudges: []};
await fire();
assert.deepEqual([statusLine.textContent, tone()], ["ended", "ok"]);
served = LIVE;
await refresh();
// 3. An idle screen: a failed fetch, then a hide: no timer; shown again: one fetch at once.
served = {screen: "not_applicable", steps: [], nudges: []};
await refresh();
failing = true;
await fire();
failing = false;
hide("hidden");
assert.equal(timers.length, 0);
const before = fetches;
hide("visible");
await new Promise((resolve) => setImmediate(resolve));
assert.equal(fetches - before, 1);

console.log(JSON.stringify({ ok: true, passed: 35 }));
