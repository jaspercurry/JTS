// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import { element } from "./_dom.mjs";
import { aliasGlobals, loadEsm, repoPath } from "./_loader.mjs";

// ---- confirm-forms.js ------------------------------------------------------

const listeners = {};
globalThis.window = {
  addEventListener: (type, fn) => { listeners[type] = fn; },
};
globalThis.__jtsConfirm = async (message, options) => {
  asked.push({ message, options });
  return answer;
};
let asked, answer;
const { wireConfirmForms } = await loadEsm(repoPath("deploy/assets/shared/js/confirm-forms.js"), {
  stripImports: true, guardNoImports: true, prelude: aliasGlobals(["jtsConfirm"]),
});

for (const { dataset = {}, method = "post", ok, prevented = false, posts, busy } of [
  { posts: "native", busy: true },
  { method: "get", posts: "native", busy: false },
  { prevented: true, posts: "none", busy: false },
  { dataset: { confirm: "Sure?", confirmDanger: "1" }, ok: true, posts: "submit()", busy: true },
  { dataset: { confirm: "Sure?" }, ok: false, posts: "none", busy: false },
]) {
  asked = [];
  answer = ok;
  const label = { nodeName: "#text" };
  const btn = {
    disabled: false, dataset: {}, childNodes: [label], textContent: "Save",
    replaceChildren(...nodes) { this.childNodes = nodes; this.textContent = "Save"; },
  };
  let submitted = false;
  const form = { dataset, method, submit() { submitted = true; } };
  let wired;
  wireConfirmForms({ addEventListener: (_type, fn) => { wired = fn; } });
  const event = {
    target: form, submitter: btn, defaultPrevented: prevented,
    preventDefault() { this.defaultPrevented = true; },
  };
  await wired(event);
  const sent = submitted ? "submit()" : event.defaultPrevented ? "none" : "native";
  assert.equal(sent, posts);
  assert.equal(btn.disabled, busy);
  assert.equal(btn.textContent !== "Save", busy);
  assert.deepEqual(asked, dataset.confirm
    ? [{ message: "Sure?", options: { danger: dataset.confirmDanger === "1" } }] : []);
  if (busy) {
    // Back shows the same document again: the button must work.
    listeners.pageshow();
    assert.equal(btn.disabled, false);
    assert.deepEqual(btn.childNodes, [label]);
  }
}

// ---- the speaker page asks before a rename, also after a refused save --------

let onSubmit;
const nameForm = {
  dataset: {}, addEventListener: (_type, fn) => { onSubmit = fn; },
};
const nameBox = { value: "Den", defaultValue: "Den" };
globalThis.document = {
  getElementById: (id) => (id === "speaker-name" ? nameBox : nameForm),
};
await loadEsm(repoPath("deploy/assets/speaker/js/main.js"), {
  stripImports: true, guardNoImports: true, prelude: "const wireConfirmForms = () => {};",
});
for (const [saved, typed, asks] of [["JTS", "Den", true], ["Den", "Den", false], ["Den", " ", false]]) {
  nameForm.dataset.saved = saved;
  nameBox.value = typed;
  onSubmit();
  assert.equal("confirm" in nameForm.dataset, asks);
}

// ---- copy.js ----------------------------------------------------------------

const sourceInput = { value: "hello world", select() {} };
globalThis.document = { getElementById: (id) => (id === "src" ? sourceInput : null) };
// Node's own `navigator` global is a getter-only accessor — redefine it.
Object.defineProperty(globalThis, "navigator", {
  value: { clipboard: { writeText: async () => {} } },
  configurable: true,
});

const { copyText, wireCopyButtons } = await loadEsm(repoPath("deploy/assets/shared/js/copy.js"));

{
  const listeners = [];
  const btn = {
    dataset: { copy: "src" },
    textContent: "Copy",
    addEventListener: (type, fn) => listeners.push(fn),
    closest: () => btn,
  };
  wireCopyButtons(btn);
  for (const fn of listeners) await fn({ target: btn });
  assert.equal(btn.textContent, "Copied", "successful copy must swap the button label");
}

const attached = new Set();
const writes = [];
let command, selectionFails = false;
Object.assign(document, {
  body: { appendChild: (el) => attached.add(el) },
  createElement: (tag) => {
    assert.equal(tag, "textarea");
    return { style: {}, setAttribute() {},
      select() { if (selectionFails) throw new Error("selection unavailable"); },
      remove() { attached.delete(this); },
    };
  },
  execCommand: (name) => {
    assert.equal(name, "copy");
    if (command === "throw") throw new Error("copy unavailable");
    return command;
  },
});
for (const clipboard of [undefined, { writeText: async () => { throw new Error("denied"); } }]) {
  navigator.clipboard = clipboard;
  for (const value of [sourceInput, "dummy credential"]) {
    for (command of [true, false, "throw"]) {
      assert.equal(await copyText(value), command === true);
      assert.equal(attached.size, 0);
    }
  }
}
selectionFails = true;
assert.equal(await copyText("dummy credential"), false);
assert.equal(attached.size, 0);
navigator.clipboard = { writeText: async (text) => { writes.push(text); } };
assert.equal(await copyText("dummy credential"), true);
assert.deepEqual(writes, ["dummy credential"]);
assert.equal(attached.size, 0);

const nodes = new Map(["copy-voice-prompt-btn", "copy-voice-prompt-feedback"]
  .map((id) => [id, element(id)]));
document.getElementById = (id) => nodes.get(id);
globalThis.__copyText = copyText;
const ha = await loadEsm(repoPath("deploy/assets/home-assistant/js/main.js"), {
  stripImports: true, guardNoImports: true,
  prelude: "const copyText = globalThis.__copyText; const csrfHeaders = () => ({});",
  truncateBefore: "\nwireDiscover();", exportNames: ["wireCopyButton"],
});
ha.wireCopyButton("{HA_URL_PLACEHOLDER} {HA_TOKEN_PLACEHOLDER}");
writes.length = 0;
await nodes.get("copy-voice-prompt-btn").click();
assert.match(writes[0], /<your HA URL/);
assert.match(writes[0], /<paste a long-lived access token/);
assert.equal(nodes.get("copy-voice-prompt-feedback").classList.contains("ha-ok"), true);
console.log(JSON.stringify({ ok: true }));
