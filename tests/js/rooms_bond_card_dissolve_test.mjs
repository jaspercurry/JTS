// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { element } from "./_dom.mjs";
import { loadEsm, repoPath } from "./_loader.mjs";

class El {
  constructor(tag) {
    Object.assign(this, {
      tagName: tag, children: [], attributes: {}, listeners: {}, className: "",
      style: { setProperty() {} }, hidden: false, disabled: false, checked: false, text: "",
    });
  }
  get textContent() {
    return this.children.length ? this.children.map((c) => c.textContent).join("") : this.text;
  }
  set textContent(value) { this.text = String(value); this.children = []; }
  addEventListener(event, fn) { this.listeners[event] = fn; }
  fire(event) { return this.listeners[event](); }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...children) { this.children = children; }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  getAttribute(key) {
    return Object.prototype.hasOwnProperty.call(this.attributes, key)
      ? this.attributes[key] : null;
  }
}

const timers = new Map();
let nextTimer = 0;
globalThis.setTimeout = (fn, ms) => { timers.set(++nextTimer, { fn, ms }); return nextTimer; };
globalThis.clearTimeout = (id) => timers.delete(id);
async function fire(ms) {
  const runs = [];
  for (const [id, timer] of [...timers]) {
    if (timer.ms !== ms) continue;
    timers.delete(id);
    runs.push(timer.fn());
  }
  await Promise.all(runs);
}
const flush = () => new Promise(setImmediate);
const pending = [];
let gets = 0;
globalThis.__getJSON = (url) => {
  assert.equal(url, "rooms.json");
  gets++;
  return new Promise((resolve) => pending.push(resolve));
};
const posts = [];
let answer = { ok: true };
globalThis.__postJSON = async (...args) => { posts.push(args); return answer; };
const appRoot = new El("div");
globalThis.Node = El;
globalThis.location = { hostname: "test-speaker.local" };
globalThis.document = {
  body: element(), visibilityState: "visible", addEventListener() {},
  createElement: (tag) => new El(tag),
  createElementNS: (_ns, tag) => new El(tag),
  createTextNode: (text) => Object.assign(new El("#text"), { textContent: String(text) }),
  getElementById: (id) => (id === "app" ? appRoot : null),
};

const httpUrl = pathToFileURL(repoPath("deploy/assets/shared/js/http.js")).href;
const domUrl = pathToFileURL(repoPath("deploy/assets/shared/js/dom.js")).href;
globalThis.__ui = await loadEsm(repoPath("deploy/assets/shared/js/ui.js"), {
  rewrite: [[/"\/assets\/shared\/js\/dom\.js"/, `"${domUrl}"`]],
});
const pbcUrl = pathToFileURL(repoPath("deploy/assets/rooms/js/pair-balance-controller.js")).href;
const groupingUrl = pathToFileURL(repoPath("deploy/assets/rooms/js/grouping-view.js")).href;

const { refs } = await loadEsm(repoPath("deploy/assets/rooms/js/main.js"), {
  rewrite: [
    [/^import \{ getJSON, postJSON, startPolling \} from "\/assets\/shared\/js\/http\.js";\n/m, `import { startPolling } from "${httpUrl}";\n`],
    [/^import \{ jtsConfirm \} from "\/assets\/shared\/js\/dialog\.js";\n/m, ""],
    [/^import \{ localWebHost \} from "\/assets\/shared\/js\/local-web-host\.js";\n/m, ""],
    [/"\/assets\/shared\/js\/dom\.js"/, `"${domUrl}"`],
    [/^import \{ badge, renderSection, titledCard \} from "\/assets\/shared\/js\/ui\.js";\n/m,
      "const { badge, renderSection, titledCard } = globalThis.__ui;\n"],
    [/"\.\/pair-balance-controller\.js"/, `"${pbcUrl}"`],
    [/"\.\/grouping-view\.js"/, `"${groupingUrl}"`],
  ],
  prelude:
    "const getJSON = globalThis.__getJSON;\n" +
    "const postJSON = globalThis.__postJSON;\n" +
    "const jtsConfirm = async () => true;\n" +
    "const localWebHost = () => '';\n",
  exportNames: ["refs"],
});

function find(node, match) {
  return [node, ...node.children.flatMap((child) => find(child, match))].filter(match);
}
const button = (label) =>
  find(appRoot, (el) => el.tagName === "button" && el.textContent === label)[0];
const byClass = (name) => find(appRoot, (el) => el.className.split(" ").includes(name))[0];
const dissolve = button("Dissolve group");
await dissolve.fire("click");
await dissolve.fire("click");
assert.deepEqual(posts, [["unbond", {}], ["unbond", {}]]);
assert.equal([...timers.values()].filter((t) => t.ms === 1200).length, 2);
const actions = fire(1200);
assert.equal(gets, 1);
assert.equal(pending.length, 1);
pending.shift()({});
await flush();
pending.shift()({});  // the first read began before the saves, so it is done again
await actions;
await Promise.resolve();
assert.deepEqual([...timers.values()].map((t) => t.ms), [7000]);
const tick = fire(7000);
await dissolve.fire("click");
const action = fire(1200);
assert.equal(gets, 3);
assert.equal(pending.length, 1);
pending.shift()({});
await flush();
pending.shift()({});
await Promise.all([tick, action]);
assert.deepEqual([...timers.values()].map((t) => t.ms), [7000]);

async function poll(snap) {
  const tick = fire(7000);
  pending.shift()(snap);
  await tick;
}
const DEN = { address: "192.168.1.9", name: "Den" };
const solo = (...peers) => ({
  self: { address: "192.168.1.5", peering: { enabled: true } }, peers,
});
const paired = {
  self: {
    address: "192.168.1.5",
    grouping: {
      enabled: true, bond_id: "bond-1", role: "leader", channel: "left",
      balance: { applicable: true, ok: true, balance_db: 3, left_trim_db: -3, right_trim_db: 0 },
    },
  },
  peers: [DEN],
};

// A poll with the same speakers leaves the list and the picker alone: a rebuild takes the
// keyboard focus from the list, and closes the picker on a phone.
const picker = byClass("bond-select");
await poll(solo(DEN));
const [option] = picker.children;
const row = byClass("room-row");
picker.value = DEN.address;
await poll(solo(DEN));
assert.equal(picker.children[0], option);
assert.equal(byClass("room-row"), row);
await poll(solo({ address: "192.168.1.20", name: "Attic" }, DEN));
assert.deepEqual(picker.children.map((el) => el.value ?? el.attributes.value),
  ["192.168.1.20", DEN.address]);
assert.equal(picker.value, DEN.address);

// Two speakers in one room stay apart in the list.
const room = "Living Room";
await poll(solo({ ...DEN, room }, { address: "192.168.1.20", name: "Attic", room }));
const labels = find(appRoot, (el) => el.className === "room-row__name").map((el) => el.textContent);
assert.equal(new Set(labels).size, 2);
assert.ok(labels.every((label) => label.includes(room)));

// The result of an action stays on the page when the poll shows the new pair state.
const result = byClass("bond-status");
await button("Create stereo pair").fire("click");
assert.deepEqual(posts.pop(), ["bond", { peer_addr: DEN.address }]);
const created = result.textContent;
await poll(paired);
assert.equal(byClass("bond-current").textContent.includes("left"), true);
assert.equal(result.textContent, created);
assert.notEqual(created, "");
assert.match(byClass("balance-trims").textContent, /-3\.0.* 0\.0/);

// A balance that was not available shows why, until it is.
const offline = structuredClone(paired);
offline.self.grouping.balance = { applicable: true, ok: false, error: "Den is offline" };
await poll(offline);
assert.match(byClass("balance-status").textContent, /Den is offline/);
await poll(paired);
assert.equal(byClass("balance-status").textContent, "");

// The page names a speaker that did not confirm the dissolve.
answer = { ok: true, unconfirmed: "Den" };
await dissolve.fire("click");
assert.ok(result.textContent.includes("Den"));

// A read that began before a save does not turn the switch back.
answer = { ok: true, peering: { enabled: false } };
const [wakeToggle] = byClass("toggle").children;
const late = fire(7000);
wakeToggle.checked = false;
await wakeToggle.fire("change");
pending.shift()(solo());
await flush();
assert.equal(wakeToggle.checked, false);
pending.shift()({});
await late;

// "Restarting" goes away when the restart is over.
assert.notEqual(byClass("wake-status").textContent, "");
await fire(5000);
assert.equal(byClass("wake-status").textContent, "");

console.log(JSON.stringify({ ok: true }));
