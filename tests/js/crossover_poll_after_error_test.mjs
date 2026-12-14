// SPDX-FileCopyrightText: 2026 Jasper Curry
// SPDX-License-Identifier: Apache-2.0

// A failed fetch arms the retry delay; the next fetch that returns the same envelope arms that envelope's own
// cadence again.

import assert from "node:assert/strict";
import { crossoverMainModule } from "./_dom.mjs";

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
let failing = false;
const { refresh } = await crossoverMainModule({
  extraStubs: {
    getJSON: async () => {
      if (failing) throw new Error("down");
      return structuredClone(served);
    },
    postJSON: async () => ({}),
  },
  exportNames: ["refresh"],
});
const fire = async () => { timers.splice(0).at(-1).fn(); await new Promise((resolve) => setImmediate(resolve)); };

let passed = 0;
for (const [env, cadence] of [
  [{ screen: "measure", busy: true, steps: [], nudges: [] }, 1500],
  [{ screen: "finished", steps: [], nudges: [] }, 1500],
  [{ screen: "not_applicable", steps: [], nudges: [] }, 5000],
]) {
  served = env;
  await refresh();
  assert.equal(timers.at(-1).delay, cadence);
  failing = true;
  await fire();
  assert.equal(timers.length, 1);
  assert.equal(timers[0].delay, 5000);
  failing = false;
  await fire();
  assert.equal(timers.length, 1);
  assert.equal(timers[0].delay, cadence);
  passed += 1;
}

console.log(JSON.stringify({ ok: true, passed }));
