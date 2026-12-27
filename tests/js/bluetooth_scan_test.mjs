// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import { aliasGlobals, flatten, h, loadEsm } from "./_loader.mjs";
import { installFixedDocument } from "./_dom.mjs";
import { isLostAnswer } from "../../deploy/assets/shared/js/http.js";

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

let pagesOpened = 0;
async function openPage() {
  const listeners = {};
  const elements = installFixedDocument([
    "sw-power", "sw-disc", "bt-hint", "scan-btn", "paired-list", "other-list",
  ], { addEventListener(event, fn) { listeners[event] = fn; } });
  const page = { elements, listeners, sources: [], timers: [], posts: [], alerts: [] };
  Object.assign(globalThis, {
    __h: h,
    __appendChildren() {},
    __cssIdSafe: String,
    __isLostAnswer: isLostAnswer,
    __postJSON: async (path, body) => {
      page.posts.push([path, body]);
      if (page.refusal) throw page.refusal;
      return { stream: body.mutationId };
    },
    __jtsAlert: async (message) => { page.alerts.push(message); },
    __jtsConfirm: async (message) => { page.asked = message; return false; },
    __startPolling: () => () => {},
    __getJSON: async () => page.state || {powered: true, desired: true},
    __setTimeout: (fn) => page.timers.push(fn),
    __EventSource: class {
      constructor(url) { this.url = url; page.sources.push(this); }
      close() { this.closed = true; }
    },
  });
  globalThis.__renderSection = (await loadEsm("deploy/assets/shared/js/ui.js", {
    stripImports: true, prelude: aliasGlobals(["h"]),
  })).renderSection;
  const loaded = await loadEsm(process.argv[2], {
    stripImports: true,
    guardNoImports: true,
    prelude: aliasGlobals([
      "h", "appendChildren", "cssIdSafe", "isLostAnswer", "postJSON", "jtsAlert", "jtsConfirm",
      "startPolling", "getJSON", "setTimeout", "EventSource", "renderSection",
    // Node caches a module by its text, and each page needs a fresh one.
    ]) + `// page ${pagesOpened += 1}\n`,
    truncateBefore: "// -------- bootstrap --------",
    exportNames: ["applyDeviceEvent", "deviceActionDisabled", "deviceSection", "devices",
      "fetchState", "renderDevices", "startPair", "togglePower", "visibleDeviceRows"],
  });
  const text = (node) => (node && node.children
    ? flatten(node.children).map(text).join(" ") : String(node));
  page.nearby = () => text(elements.get("other-list"));
  page.paired = () => text(elements.get("paired-list"));
  return Object.assign(page, loaded);
}

const {
  applyDeviceEvent, deviceActionDisabled, deviceSection, devices: live, visibleDeviceRows,
} = await openPage();

{
  const poweredOff = {
    powered: false, desired: false, available: true, parked: false,
  };
  for (const action of ["disconnect", "forget", "connect", "pair"]) {
    assert(deviceActionDisabled(action, poweredOff, false),
      `${action} must be disabled while adapter power is known off`);
  }

  const ready = {
    powered: true, desired: true, available: true, parked: false,
  };
  for (const action of ["disconnect", "forget", "connect", "pair"]) {
    assert(!deviceActionDisabled(action, ready, false),
      `${action} must be enabled when the adapter is ready`);
  }

  const degradedButPowered = {
    powered: true, desired: true, available: false, parked: false,
  };
  assert(!deviceActionDisabled("disconnect", degradedButPowered, false),
    "generic unavailability must not trap disconnect cleanup");
  assert(!deviceActionDisabled("forget", degradedButPowered, false),
    "generic unavailability must not trap forget cleanup");
  assert(deviceActionDisabled("connect", degradedButPowered, false),
    "generic unavailability must still block connect activation");
  assert(deviceActionDisabled("pair", degradedButPowered, false),
    "generic unavailability must still block pair activation");

  const startupState = {
    powered: null, desired: false, available: true, parked: false,
  };
  assert(!deviceActionDisabled("forget", startupState, false),
    "startup must keep cleanup available until adapter power is known");
  assert(deviceActionDisabled("forget", degradedButPowered, true),
    "an active mutation must block every device action");

  // Only forming a NEW bond needs the pairing agent. Reconnecting an
  // existing one does not, and cleanup must never be trapped behind it.
  const agentStopped = {
    powered: true, desired: true, available: true, parked: false,
    pairingReady: false,
  };
  assert(deviceActionDisabled("pair", agentStopped, false),
    "a stopped pairing agent must block pair");
  for (const action of ["connect", "disconnect", "forget"]) {
    assert(!deviceActionDisabled(action, agentStopped, false),
      `a stopped pairing agent must not block ${action}`);
  }

  // Absent verdict (parked, or a probe that could not read unit state) is
  // not evidence of a stopped agent -- it must not disable anything.
  const noVerdict = {
    powered: true, desired: true, available: true, parked: false,
  };
  assert(!deviceActionDisabled("pair", noVerdict, false),
    "a missing pairingReady verdict must not block pair");
}

{
  const device = {path: "/device/1", address: "AA:BB:CC:DD:EE:FF"};
  live.set(device.path, device);
  assert(applyDeviceEvent({action: "reset"}),
    "stream reset event was ignored");
  assert(live.size === 0, "stream reconnect kept stale device rows");
  assert(applyDeviceEvent({action: "add", device}),
    "device seed event was ignored after reset");

  const pending = new Map([[device.address, {device}]]);
  live.clear();
  assert(visibleDeviceRows(live, pending)[0] === device,
    "observer removal hid the acted row before mutation terminal");
  pending.clear();
  assert(visibleDeviceRows(live, pending).length === 0,
    "terminal mutation kept the removed device snapshot");
}

{
  const cases = [
    [{paired: true}, false, 'mine'],
    [{paired: false, rssi: -60}, false, 'nearby'],
    [{paired: false, connected: true}, false, 'nearby'],
    [{paired: false, trusted: true}, false, 'nearby'],
    [{paired: false}, false, null],
    [{paired: false}, true, 'nearby'],
  ];
  for (const [device, pending, want] of cases) {
    assert(deviceSection(device, pending) === want,
      `deviceSection(${JSON.stringify(device)}, ${pending}) expected ${want}`);
  }
}

{
  // The scan ends during the pair, so BlueZ clears RSSI, and then it drops the
  // device. The row and the server's reason must still be on the page.
  const mac = "AA:BB:CC:DD:EE:FF";
  const device = {path: "/device/1", address: mac, name: "Phone", rssi: -50};
  const { applyDeviceEvent: apply, nearby, sources, startPair, timers } = await openPage();

  apply({action: "add", device});
  await startPair(mac);
  apply({action: "change", device: {...device, rssi: null}});
  await sources[0].onmessage({data: JSON.stringify({stage: "pairing"})});
  assert(nearby().includes("Phone"), "the pairing row left the page when the scan ended");
  apply({action: "remove", device});
  await sources[0].onmessage({
    data: JSON.stringify({stage: "error", message: "reason from the server"}),
  });
  assert(nearby().includes("reason from the server"),
    "a failed pair did not show the server's reason");
  timers.forEach((fn) => fn());
  assert(!nearby().includes("Phone"), "the failed pair never left the page");
}

{
  // A tap must reach the device that the finger went down on.
  const { applyDeviceEvent: apply, listeners, nearby, posts, renderDevices } = await openPage();
  const tv = {path: "/device/1", address: "AA:00:00:00:00:01", name: "Neighbour", rssi: -60};
  const phone = {path: "/device/2", address: "AA:00:00:00:00:02", name: "Phone", rssi: -70};
  for (const device of [tv, phone, {...phone, rssi: -50}]) apply({action: "add", device});
  renderDevices();
  assert(nearby().indexOf("Neighbour") < nearby().indexOf("Phone"),
    "a signal change moved a row");

  const pairButton = (mac) => ({ closest: () => ({dataset: {action: "pair", mac}}) });
  listeners.pointerdown({target: pairButton(phone.address)});
  listeners.click({target: pairButton(tv.address), detail: 1});
  assert(posts.length === 0, "the tap paired the device that moved under the finger");
  listeners.click({target: pairButton(phone.address), detail: 1});
  assert(posts.length === 1 && posts[0][1].mac === phone.address,
    "the tap did not pair the device under the finger");
}

{
  // A new row loses the press and the keyboard focus of the old one.
  const page = await openPage();
  const phone = {path: "/device/1", address: "AA:00:00:00:00:01", name: "Phone", rssi: -61};
  const row = () => page.elements.get("other-list").children[0];
  const feed = (device) => {
    page.applyDeviceEvent({action: "change", device});
    page.renderDevices();
  };
  await page.fetchState();
  feed(phone);
  const first = row();
  feed({...phone, rssi: -70});
  await page.fetchState();
  assert(row() === first, "a poll or a signal change that shows nothing new built the row again");
  for (const change of [{rssi: -80}, {name: "Phone 2"}, {trusted: true}, {battery: 5}]) {
    const before = row();
    feed({...phone, ...change});
    assert(row() !== before, `${JSON.stringify(change)} does not show`);
  }
  const before = row();
  page.state = {powered: false, desired: true};
  await page.fetchState();
  assert(row() !== before, "the buttons do not follow the radio");
}

// Press one button of a device by keyboard, and give the page with that row.
async function press(action, refusal) {
  const page = await openPage();
  const device = {path: "/device/1", address: "AA:BB:CC:DD:EE:FF", name: "Phone", paired: true};
  page.applyDeviceEvent({action: "add", device});
  page.refusal = refusal;
  const button = { dataset: {action, mac: device.address} };
  page.listeners.click({target: {closest: () => button}, detail: 0});
  await settle();
  return page;
}
const settle = () => new Promise((resolve) => setImmediate(resolve));
const pending = (page) => page.paired().includes("ing…");

{
  const page = await press("disconnect");
  const [stream] = page.sources;
  assert(stream.url === page.posts[0][1].mutationId, "the page did not open the server's stream");
  assert(pending(page), "a running action does not show on its row");
  await stream.onmessage({data: JSON.stringify({status: "pending"})});
  assert(pending(page) && !stream.closed, "the page dropped an action that still runs");
  await stream.onmessage({data: JSON.stringify({status: "failed", message: "BlueZ said no"})});
  assert(stream.closed && !pending(page), "a finished action still shows as running");
  assert(page.alerts.length === 1 && page.alerts[0].includes("BlueZ said no"),
    "the reason for the failed action did not show");
}

{
  const page = await press("connect", Object.assign(new Error("busy"), {status: 409}));
  assert(page.sources.length === 0 && !pending(page), "a refused action still shows as running");
  assert(page.alerts.length === 1 && page.alerts[0].includes("busy"),
    "the reason for the refused action did not show");
}

for (const lost of [new TypeError("lost"), Object.assign(new Error("HTTP 502"), {status: 502})]) {
  const page = await press("connect", lost);
  assert(page.sources[0].url === `actions/${page.posts[0][1].mutationId}/stream`,
    "after a lost answer the page did not ask how its action went");
  assert(pending(page) && page.alerts.length === 0, "a lost answer was taken for a refusal");

  // The service restarted: the controls wait until the page knows the state again.
  let answer;
  page.state = new Promise((resolve) => { answer = resolve; });
  const done = page.sources[0].onmessage({data: JSON.stringify({status: "interrupted"})});
  await settle();
  assert(page.sources[1].url === "devices/stream", "the page did not read the devices again");
  assert(pending(page), "the controls came back before the new state");
  answer({powered: true, desired: true});
  await done;
  assert(!pending(page) && page.alerts.length === 1, "an unknown outcome was not shown");
}

{
  // The button shows a scan before the server confirms it, and a refusal takes that back.
  const page = await openPage();
  await page.fetchState();
  const scan = page.elements.get("scan-btn");
  await scan.click();
  assert(scan.classList.contains("scanning"), "a started scan does not show");
  await scan.click();
  assert(!scan.classList.contains("scanning"), "a stopped scan still shows");
  page.refusal = Object.assign(new Error("controller I/O failure"), { status: 502 });
  await scan.click();
  assert(!scan.classList.contains("scanning"), "a refused scan still shows");
  assert(JSON.stringify(page.posts.map(([, body]) => body.action))
    === JSON.stringify(["start", "stop", "start"]), "the wrong scan action was sent");
  assert(page.alerts.length === 1 && page.alerts[0].includes(page.refusal.message),
    "the reason for the refused scan did not show");
}

{
  // A paired remote stops with Bluetooth, so the page asks first.
  const page = await openPage();
  await page.fetchState();
  page.applyDeviceEvent({action: "add",
    device: {path: "/device/1", address: "AA:00:00:00:00:01", name: "Knob", paired: true, hid: true}});
  const power = page.elements.get("sw-power");
  power.checked = false;
  await page.togglePower();
  assert(page.asked.includes("Knob") && power.checked && page.posts.length === 0,
    "Bluetooth went off under a paired remote without a question");
}

{
  // The change can be done although its answer got lost, so only a read that begins after it
  // moves the switch.
  const page = await openPage();
  await page.fetchState();
  const power = page.elements.get("sw-power");
  let answerOldRead;
  page.state = new Promise((resolve) => { answerOldRead = resolve; });
  page.fetchState();
  power.checked = false;
  page.refusal = Object.assign(new Error("lost"), { status: 504, body: null });
  page.state = new Promise(() => {});
  page.togglePower();
  await settle();
  assert(page.alerts.length === 1 && !power.checked, "a lost answer put the switch back");
  answerOldRead({powered: true, desired: true});
  await settle();
  assert(!power.checked, "a read from before the change put the switch back");
}

console.log(JSON.stringify({ ok: true }));
