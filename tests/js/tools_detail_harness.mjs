// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// Exercises the pack page of /assistant/tools/ without a browser: the prompt editor state
// machine, and what a later catalog read may change. render.js has its own HTML/XSS harness.
import { buildFunction, repoPath } from "./_loader.mjs";

function fail(message, extra = {}) {
  throw new Error(message + " " + JSON.stringify(extra));
}

function button(action) {
  return {
    dataset: { action, tool: "spotify_play" },
    hidden: false,
    disabled: false,
    closest(selector) {
      return selector === "button[data-action][data-tool]" ? this : null;
    },
  };
}

function makeEditor() {
  const view = { hidden: false, textContent: "Original prompt" };
  const textarea = {
    hidden: true,
    value: "Original prompt",
    focused: false,
    focus() { this.focused = true; },
    matches(selector) { return selector === ".prompt-edit"; },
    closest(selector) { return selector === ".prompt-editor" ? editor : null; },
  };
  const nodes = {
    ".prompt-view": view,
    ".prompt-edit": textarea,
    '[data-action="edit-prompt"]': button("edit-prompt"),
    '[data-action="reset-prompt"]': button("reset-prompt"),
    '[data-action="save-prompt"]': button("save-prompt"),
    '[data-action="cancel-prompt"]': button("cancel-prompt"),
  };
  const editor = {
    dataset: {},
    querySelector(selector) {
      return nodes[selector] || null;
    },
  };
  return { editor, view, textarea, nodes };
}

const rows = { spotify_play: { title: {}, actions: {} }, spotify_next: { title: {}, actions: {} } };
const packActionsEl = {};
const mount = {
  listeners: {},
  builds: 0,
  set innerHTML(html) { if (html.includes("tool-detail__actions")) this.builds += 1; },
  querySelector(selector) {
    if (selector === ".tool-detail__actions") return this.builds ? packActionsEl : null;
    const row = rows[(selector.match(/^\[data-tool-row="(.*)"\]$/) || [])[1]];
    if (!row) return current.editor;
    return { querySelector: (part) => (part === ".tool-row__actions" ? row.actions : row.title) };
  },
  querySelectorAll: () => [],
  addEventListener(event, fn) { this.listeners[event] = fn; },
  removeAttribute() {},
};
const elements = {
  "tool-detail": mount,
  "tool-detail-data": { textContent: '{"pack_id": "spotify"}' },
  "status": {},
  "tools-apply": { hidden: true },
  "tools-apply-btn": { addEventListener() {} },
};
const document = { getElementById: (id) => elements[id] };
const CSS = { escape: (s) => String(s) };
globalThis.location = new URL("http://jts.local/assistant/tools/pack/spotify/");
const catalog = {
  tools: Object.keys(rows).map((name) => ({ name, status: "active", description: "Original prompt" })),
  packs: [{ id: "spotify", title: "Spotify", status: "active", tool_names: Object.keys(rows) }],
  pending: false,
};
let readFailure = null;
let answer = { ...catalog, tools: [], packs: [], unavailable: true };
const getJSON = async () => { if (readFailure) throw readFailure; return answer; };
let tick;
let waiting = true;
const startPolling = (fn) => { tick = fn; return () => { waiting = false; }; };
const postJSON = async () => ({});
const jtsAlert = async () => {};

const current = makeEditor();
const page = (name) => repoPath(`deploy/assets/tools/js/${name}.js`);
const api = buildFunction(
  [
    repoPath("deploy/assets/shared/js/dom.js"), repoPath("deploy/assets/shared/js/escape.js"),
    page("catalog"), page("actions"), page("render"),
    page("detail"),
  ],
  {
    stripImports: true,
    stripExports: true,
    params: ["document", "CSS", "getJSON", "postJSON", "startPolling", "jtsAlert"],
    returns: ["onPromptClick", "onPromptInput"],
  },
)(document, CSS, getJSON, postJSON, startPolling, jtsAlert);

await tick();
if (!waiting || mount.builds) fail("the page stopped before the assistant wrote the catalog");
answer = catalog;
await tick();
if (waiting || !mount.builds) fail("the page did not show the catalog and stop reading");
await api.onPromptClick({ target: current.nodes['[data-action="edit-prompt"]'] });
if (!current.view.hidden) fail("view should hide in edit mode");
if (current.textarea.hidden) fail("textarea should show in edit mode");
if (!current.textarea.focused) fail("textarea should focus on edit");
if (!current.nodes['[data-action="edit-prompt"]'].hidden) fail("edit should hide in edit mode");
if (!current.nodes['[data-action="reset-prompt"]'].hidden) fail("reset should hide in edit mode");
if (current.nodes['[data-action="save-prompt"]'].hidden) fail("save should show in edit mode");
if (!current.nodes['[data-action="save-prompt"]'].disabled) fail("save should start disabled");
if (current.nodes['[data-action="cancel-prompt"]'].hidden) fail("cancel should show in edit mode");

current.textarea.value = "Changed prompt";
api.onPromptInput({ target: current.textarea });
if (current.nodes['[data-action="save-prompt"]'].disabled) {
  fail("save should enable after a prompt edit");
}

current.textarea.value = "Original prompt";
api.onPromptInput({ target: current.textarea });
if (!current.nodes['[data-action="save-prompt"]'].disabled) {
  fail("save should disable again when the edit matches the original");
}

current.textarea.value = "Changed then cancelled";
await api.onPromptClick({ target: current.nodes['[data-action="cancel-prompt"]'] });
if (current.view.hidden) fail("view should show after cancel");
if (!current.textarea.hidden) fail("textarea should hide after cancel");
if (current.nodes['[data-action="edit-prompt"]'].hidden) fail("edit should show after cancel");
if (current.nodes['[data-action="reset-prompt"]'].hidden) fail("reset should show after cancel");
if (!current.nodes['[data-action="save-prompt"]'].hidden) fail("save should hide after cancel");
if (!current.nodes['[data-action="cancel-prompt"]'].hidden) fail("cancel should hide after cancel");
if (current.textarea.value !== "Original prompt") fail("cancel should restore the original prompt");

// Typed prompt text is in the page's own nodes: a switch must not build the page again.
catalog.pending = true;
catalog.tools[1].status = "off";
await mount.listeners.change({
  target: { matches: () => true, checked: false, dataset: { tool: "spotify_next" } },
});
if (mount.builds !== 1) fail("a switch replaced the page and its typed text");
if (/ checked/.test(rows.spotify_next.actions.innerHTML)) fail("the switched tool should show off");
if (elements["tools-apply"].hidden) fail("a staged change should show Apply");

// The switch is saved, but the catalog read after it fails.
readFailure = new Error("boom");
elements["tools-apply"].hidden = true;
const input = { matches: () => true, checked: true, dataset: { tool: "spotify_next" } };
await mount.listeners.change({ target: input });
if (mount.builds !== 1) fail("a failed read replaced the page and its typed text");
if (mount.inert || !input.checked) fail("the saved switch should stay on and usable", input);
if (elements["tools-apply"].hidden) fail("a failed read should leave Apply on offer");
if (!elements.status.textContent.includes("boom")) fail("a failed read should say why");

console.log(JSON.stringify({ ok: true }));
