// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import { aliasGlobals, flatten, h, loadEsm } from "./_loader.mjs";
import { installFixedDocument } from "./_dom.mjs";

const {
  applyDeviceEvent,
  bindDeviceMutationStream,
  deviceActionDisabled,
  deviceMutationLabel,
  deviceMutationOutcome,
  deviceSection,
  recoverUnknownDeviceMutation,
  submitDeviceMutation,
  visibleDeviceRows,
} = await loadEsm(process.argv[2], {
  stripImports: true,
  guardNoImports: true,
  truncateBefore: "// -------- pair flow --------",
  exportNames: [
    "applyDeviceEvent",
    "bindDeviceMutationStream",
    "deviceActionDisabled",
    "deviceMutationLabel",
    "deviceMutationOutcome",
    "deviceSection",
    "recoverUnknownDeviceMutation",
    "submitDeviceMutation",
    "visibleDeviceRows",
  ],
});

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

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
  const updates = [];
  const terminal = [];
  const stream = {
    closed: false,
    close() { this.closed = true; },
  };
  const mutation = {stream: "actions/forget/device/stream"};
  bindDeviceMutationStream(mutation, {
    openStream(path) {
      assert(path === mutation.stream, "accepted stream path drifted");
      return stream;
    },
    onStatus(event) { updates.push(event.status); },
    onTerminal(event) { terminal.push(event.status); },
  });

  await stream.onmessage({data: JSON.stringify({status: "pending"})});
  stream.onerror();
  assert(stream.closed === false,
    "transport loss must leave the server-owned action resumable");
  assert(terminal.length === 0,
    "transport loss must not be treated as an action failure");

  await stream.onmessage({data: JSON.stringify({status: "succeeded"})});
  assert(stream.closed === true, "terminal state must close the progress stream");
  assert(JSON.stringify(updates) === JSON.stringify(["pending", "succeeded"]),
    "mutation status events drifted");
  assert(JSON.stringify(terminal) === JSON.stringify(["succeeded"]),
    "terminal action state was not delivered once");
  assert(deviceMutationLabel("forget", true) === "Removing…",
    "forget row must remain visibly pending");
  assert(deviceMutationOutcome("interrupted") === "unknown",
    "service restart must not be reported as device failure");
}

{
  const order = [];
  await recoverUnknownDeviceMutation({action: "connect"}, {
    refreshDevices() { order.push("devices"); },
    async drainState() { order.push("drain"); },
    async refreshState() { order.push("state"); },
    release() { order.push("release"); },
    notify() { order.push("notify"); },
  });
  assert(JSON.stringify(order)
    === JSON.stringify(["devices", "drain", "state", "release", "notify"]),
  "unknown outcome released controls before authoritative state refresh");
}

{
  const device = {path: "/device/1", address: "AA:BB:CC:DD:EE:FF"};
  const live = new Map([[device.path, device]]);
  assert(applyDeviceEvent({action: "reset"}, live),
    "stream reset event was ignored");
  assert(live.size === 0, "stream reconnect kept stale device rows");
  assert(applyDeviceEvent({action: "add", device}, live),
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
  const mutation = {
    action: "connect",
    mac: "AA:BB:CC:DD:EE:FF",
    mutationId: "fixed-mutation-id",
  };
  let posts = 0;
  let accepted = 0;
  let rejected = 0;
  const options = {
    async post(current) {
      posts += 1;
      assert(current.mutationId === "fixed-mutation-id",
        "response-loss retry changed the idempotency key");
      throw new TypeError("response lost");
    },
    onAccepted() { accepted += 1; },
    onRejected() { rejected += 1; },
  };

  assert(await submitDeviceMutation(mutation, options) === "probing",
    "ambiguous response loss was treated as terminal");
  assert(accepted === 1 && rejected === 0 && posts === 1,
    "ambiguous response loss cleared or failed the pending action");
  assert(mutation.stream === "actions/fixed-mutation-id/stream",
    "response-loss recovery did not probe the accepted mutation id");
}

{
  const mutation = {
    action: "disconnect",
    mac: "AA:BB:CC:DD:EE:FF",
    mutationId: "new-action-id",
  };
  let accepted = 0;
  let rejected = 0;
  let rejection = '';
  const result = await submitDeviceMutation(mutation, {
    async post() {
      return {
        ok: false,
        status: 409,
        data: {
          code: "device_busy",
          status: "pending",
          action: "connect",
          mutationId: "active-action-id",
          stream: "actions/active-action-id/stream",
        },
      };
    },
    onAccepted() { accepted += 1; },
    onRejected(current, message) {
      rejected += 1;
      rejection = message;
      assert(current === mutation, "busy rejection replaced the requested action");
    },
  });
  assert(result === "rejected" && accepted === 0 && rejected === 1,
    "device_busy attached to a conflicting progress stream");
  assert(rejection === 409, "device_busy rejection did not preserve its status");
  assert(mutation.action === "disconnect"
    && mutation.mutationId === "new-action-id" && !mutation.stream,
  "busy rejection rewrote the requested action identity");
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
    __postJSON: async (path, body) => {
      page.posts.push([path, body]);
      if (page.refusal) throw page.refusal;
      return {};
    },
    __jtsAlert: async (message) => { page.alerts.push(message); },
    __startPolling: () => () => {},
    __getJSON: async () => ({powered: true, desired: true}),
    __setTimeout: (fn) => page.timers.push(fn),
    __EventSource: class {
      constructor(url) { this.url = url; page.sources.push(this); }
      close() {}
    },
  });
  const loaded = await loadEsm(process.argv[2], {
    stripImports: true,
    guardNoImports: true,
    prelude: aliasGlobals([
      "h", "appendChildren", "cssIdSafe", "postJSON", "jtsAlert", "startPolling", "getJSON",
      "setTimeout", "EventSource",
    // Node caches a module by its text, and each page needs a fresh one.
    ]) + `// page ${pagesOpened += 1}\n`,
    truncateBefore: "// -------- bootstrap --------",
    exportNames: ["applyDeviceEvent", "devices", "fetchState", "renderDevices", "startPair"],
  });
  const text = (node) => (node && node.children
    ? flatten(node.children).map(text).join(" ") : String(node));
  page.nearby = () => text(elements.get("other-list"));
  return Object.assign(page, loaded);
}

{
  // The scan ends during the pair, so BlueZ clears RSSI, and then it drops the
  // device. The row and the server's reason must still be on the page.
  const mac = "AA:BB:CC:DD:EE:FF";
  const device = {path: "/device/1", address: mac, name: "Phone", rssi: -50};
  const { applyDeviceEvent: apply, devices, nearby, sources, startPair, timers } = await openPage();

  apply({action: "add", device}, devices);
  await startPair(mac);
  apply({action: "change", device: {...device, rssi: null}}, devices);
  await sources[0].onmessage({data: JSON.stringify({stage: "pairing"})});
  assert(nearby().includes("Phone"), "the pairing row left the page when the scan ended");
  apply({action: "remove", device}, devices);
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
  const { applyDeviceEvent: apply, devices, listeners, nearby, posts, renderDevices } = await openPage();
  const tv = {path: "/device/1", address: "AA:00:00:00:00:01", name: "Neighbour", rssi: -60};
  const phone = {path: "/device/2", address: "AA:00:00:00:00:02", name: "Phone", rssi: -70};
  for (const device of [tv, phone, {...phone, rssi: -50}]) apply({action: "add", device}, devices);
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

console.log(JSON.stringify({ ok: true }));
