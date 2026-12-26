// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// Issues #1820 / #1821, review item S1. The session-open pre-flight is the
// PRIMARY path for a profile-not-confirmed refusal, and a pre-flight refusal
// can never reach the envelope's hard-stop screen: that screen renders from a
// PERSISTED failure, and the pre-flight refuses before any state is written, on
// purpose (no link minted, no session burned). So the reason's own resolution
// control has to arrive with the 400 and render beside the message — otherwise
// the household reads the exact remedy as flat text and has to go find the
// control themselves.
//
// This drives the real `runAction` against a rejected POST carrying the 400
// body, and asserts:
//   1. the refusal message is shown, `bad` tone;
//   2. the server's next_action renders as a link with its label + href;
//   3. the link SURVIVES the refresh + action-row re-render that follow;
//   4. a refusal with no next_action still renders plain text (no invented
//      button), and a later plain setStatus clears the stale link.

import assert from "node:assert/strict";
import { CROSSOVER_IDS as ids, crossoverMainModule, elementWithLiveText as element } from "./_dom.mjs";

globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};
globalThis.window = { addEventListener() {} };

const baseEnvelope = {
  verdict_text: "",
  steps: [],
  nudges: [],
  capture: null,
  next_action: null,
  alternate_actions: [],
};

let postRejection = null;
let postAnswer = { ...baseEnvelope };
const { elements, render, runAction, setStatus } = await crossoverMainModule({
  ids,
  documentOptions: {
    factory: element,
    // setStatus builds `[textNode, anchor]`, so the harness needs real text
    // nodes rather than the element stub.
    createTextNode: (text) => ({ nodeType: 3, textContent: String(text) }),
  },
  extraStubs: {
    getJSON: async () => ({ ...baseEnvelope }),
    postJSON: async () => {
      if (postRejection) throw postRejection;
      return postAnswer;
    },
  },
  exportNames: ["render", "runAction", "setStatus"],
});

const statusEl = elements.get("capture-status");

function statusText() {
  return statusEl.textContent;
}

function statusLink() {
  return statusEl.children.find((child) => child && child.href) || null;
}

function refusal(message, body) {
  const err = new Error(message);
  err.status = 400;
  err.body = body;
  return err;
}

// Measurement-input refusal from refusal_copy.py.
const MEASUREMENT_COPY =
  "The driver limits needed for measurement are missing or do not fit. " +
  "Check the listed driver issues in speaker setup before measuring.";
const MEASUREMENT_ACTION = {
  id: "review_safety_limits",
  label: "Review driver limits",
  href: "/sound/speaker/#driver-safety-issues",
};

const START_SESSION = {
  id: "start_session",
  label: "Start",
  endpoint: "/sound/speaker/crossover/v2/session",
  body: {},
};

// --- 1/2/3: a coded refusal renders its control, and it survives the refresh
render({ ...baseEnvelope });
postRejection = refusal(MEASUREMENT_COPY, {
  ok: false, error: MEASUREMENT_COPY, next_action: MEASUREMENT_ACTION,
});
await runAction(START_SESSION, element("btn"));

assert.equal(statusEl.dataset.tone, "bad", "a refusal paints the bad tone");
assert.ok(
  statusText().includes("Check the listed driver issues in speaker setup"),
  `the refusal copy must be shown, got: ${statusText()}`,
);
const link = statusLink();
assert.ok(link, "the refusal's resolution control must render as a link");
assert.equal(link.href, MEASUREMENT_ACTION.href, "the link points at the control");
assert.equal(link.textContent, MEASUREMENT_ACTION.label, "the link is labelled");
assert.ok(
  /btn/.test(link.className),
  `the control should look like a button, got class: ${link.className}`,
);
// runAction's catch calls refresh() and then re-renders the action row; the
// status control must not be wiped by either.
assert.ok(statusLink(), "the control must survive the post-failure refresh");

// --- 4a: an UNCODED refusal renders plain text, never an invented button ----
postRejection = refusal("the woofer and tweeter targets are not both active", {
  ok: false, error: "the woofer and tweeter targets are not both active",
});
await runAction(START_SESSION, element("btn"));
assert.equal(
  statusLink(),
  null,
  "a refusal with no server-named action must not grow one",
);
assert.ok(
  statusText().includes("not both active"),
  `the plain refusal copy must still show, got: ${statusText()}`,
);

// --- 4b: an action that points at this page is no way on, so only the message shows
postRejection = refusal(MEASUREMENT_COPY, {
  ok: false, error: MEASUREMENT_COPY,
  next_action: { id: "connect_mic", label: "Connect the measurement microphone", href: "/sound/speaker/crossover/" },
});
await runAction(START_SESSION, element("btn"));
assert.equal(statusLink(), null);
assert.equal(statusText(), MEASUREMENT_COPY);

// --- 4c: a later plain status clears a stale control ------------------------
postRejection = refusal(MEASUREMENT_COPY, {
  ok: false, error: MEASUREMENT_COPY, next_action: MEASUREMENT_ACTION,
});
await runAction(START_SESSION, element("btn"));
assert.ok(statusLink(), "control is present before the plain status");
setStatus("Working…");
assert.equal(
  statusLink(),
  null,
  "a plain setStatus must clear the previous refusal's control",
);
assert.equal(statusText(), "Working…");

// --- 5: an apply that did not load, or that left a job open, says so --------
const NOT_LOADED = "The speaker did not load the graph.";
postRejection = Object.assign(new Error("HTTP 409"), { status: 409, body: { status: "apply_failed", issue: { message: NOT_LOADED } } });
await runAction(START_SESSION, element("btn"));
assert.deepEqual([statusText(), statusEl.dataset.tone], [NOT_LOADED, "bad"]);
postRejection = null;
postAnswer = { status: "needs_attention", issues: [{ message: NOT_LOADED }] };
await runAction(START_SESSION, element("btn"));
assert.deepEqual([statusText(), statusEl.dataset.tone], [NOT_LOADED, "bad"]);

console.log(JSON.stringify({ ok: true, passed: 15 }));
