// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// /assistant/tools/pack/<id>/. The server passes only the requested pack id, in a JSON data
// island; the rest comes from the list page's catalog JSON.

import { getJSON, postJSON, startPolling } from "/assets/shared/js/http.js";
import { jtsAlert } from "/assets/shared/js/dialog.js";
import { holdInput, redraw } from "/assets/shared/js/dom.js";
import { escapeHtml } from "/assets/shared/js/escape.js";
import { createToolActions } from "./actions.js";
import { EMPTY_CATALOG, nextCatalog } from "./catalog.js";
import {
  packActions, packDetail, toolControl, toolRow, toolsForPack, toolTitle,
} from "./render.js";

const mount = document.getElementById("tool-detail");
const statusEl = document.getElementById("status");
const applyBar = document.getElementById("tools-apply");
const applyBtn = document.getElementById("tools-apply-btn");

let catalog = EMPTY_CATALOG;

function requestedPackId() {
  const island = document.getElementById("tool-detail-data");
  if (!island) return "";
  try {
    const data = JSON.parse(island.textContent || "{}");
    return typeof data.pack_id === "string" ? data.pack_id : "";
  } catch (_) {
    return "";
  }
}

function unavailable(message) {
  return (
    '<div class="info-card tool-empty">' +
    "<p>" + escapeHtml(message) + ' <a href="/assistant/tools/">Back to tools</a>.</p>' +
    "</div>"
  );
}

function render() {
  applyBar.hidden = !catalog.pending;
  const id = requestedPackId();
  const pack = catalog.packs.find((p) => p.id === id);
  if (!pack) {
    mount.innerHTML = unavailable(catalog.unavailable
      ? "Tool catalog is not ready yet." : "Tool pack not found.");
    return;
  }
  const tools = toolsForPack(catalog, pack);
  const actions = mount.querySelector(".tool-detail__actions");
  if (!actions) {
    mount.innerHTML = packDetail(pack, tools);
    return;
  }
  // Only the switches and badges: a prompt editor on the page may hold typed text.
  redraw(mount, () => {
    actions.innerHTML = packActions(pack);
    for (const tool of tools) {
      const row = rowFor(tool.name);
      if (!row) continue;
      row.querySelector(".tool-row__summary-title").innerHTML = toolTitle(tool);
      row.querySelector(".tool-row__actions").innerHTML = toolControl(tool);
    }
  });
}

async function load({ keepStale = false } = {}) {
  try {
    const next = await getJSON("/assistant/tools/catalog.json");
    catalog = nextCatalog(catalog, next, true);
    render();
    return next;
  } catch (err) {
    const message = "Could not load the tool catalog: " + err.message;
    if (catalog.unavailable) {
      mount.innerHTML = unavailable(message);
    } else if (!keepStale) {
      // This read follows a good save, which can wait for Apply.
      applyBar.hidden = false;
      statusEl.textContent = "Saved. Reload the page. " + message;
    }
    return null;
  } finally {
    mount.removeAttribute("aria-busy");
  }
}

function rowFor(toolName) {
  return mount.querySelector('[data-tool-row="' + CSS.escape(toolName) + '"]');
}

// A saved or reset prompt changes its own row only.
async function reloadRow(toolName) {
  const view = await load();
  if (!view || view.unavailable) return;
  rowFor(toolName).outerHTML = toolRow(catalog.tools.find((t) => t.name === toolName));
  rowFor(toolName).querySelector(".tool-row__details").open = true;
}

function editorFor(toolName) {
  return mount.querySelector('.prompt-editor[data-tool="' + CSS.escape(toolName) + '"]');
}

function updatePromptSaveState(editor) {
  if (!editor) return;
  const save = editor.querySelector('[data-action="save-prompt"]');
  const textarea = editor.querySelector(".prompt-edit");
  if (!save || !textarea || textarea.hidden) return;
  save.disabled = textarea.value === (editor.dataset.originalPrompt || "");
}

function setEditing(editor, editing) {
  if (!editor) return;
  const view = editor.querySelector(".prompt-view");
  const textarea = editor.querySelector(".prompt-edit");
  const edit = editor.querySelector('[data-action="edit-prompt"]');
  const reset = editor.querySelector('[data-action="reset-prompt"]');
  const save = editor.querySelector('[data-action="save-prompt"]');
  const cancel = editor.querySelector('[data-action="cancel-prompt"]');
  if (view) view.hidden = editing;
  if (textarea) textarea.hidden = !editing;
  if (edit) edit.hidden = editing;
  if (reset) reset.hidden = editing;
  if (save) {
    save.hidden = !editing;
    save.disabled = true;
  }
  if (cancel) cancel.hidden = !editing;
  if (!editing) delete editor.dataset.originalPrompt;
  updatePromptSaveState(editor);
}

async function onPromptClick(e) {
  const btn = e.target.closest("button[data-action][data-tool]");
  if (!btn) return;
  const tool = btn.dataset.tool;
  const editor = editorFor(tool);
  if (!editor) return;
  const action = btn.dataset.action;
  const textarea = editor.querySelector(".prompt-edit");
  const view = editor.querySelector(".prompt-view");
  if (action === "edit-prompt") {
    textarea.value = view.textContent || "";
    editor.dataset.originalPrompt = textarea.value;
    setEditing(editor, true);
    textarea.focus();
    return;
  }
  if (action === "cancel-prompt") {
    textarea.value = editor.dataset.originalPrompt || view.textContent || "";
    setEditing(editor, false);
    return;
  }
  if (action === "save-prompt") {
    const prompt = textarea.value;
    if (prompt === (editor.dataset.originalPrompt || "")) return;
    btn.disabled = true;
    try {
      await postJSON("/assistant/tools/prompt", { name: tool, prompt });
      statusEl.textContent = "Saved prompt override - Apply to restart the assistant.";
      await reloadRow(tool);
    } catch (err) {
      btn.disabled = false;
      await jtsAlert("Couldn't save prompt: " + err.message);
    }
    return;
  }
  if (action === "reset-prompt") {
    try {
      await postJSON("/assistant/tools/prompt-reset", { name: tool });
      statusEl.textContent = "Reset prompt override - Apply to restart the assistant.";
      await reloadRow(tool);
    } catch (err) {
      await jtsAlert("Couldn't reset prompt: " + err.message);
    }
  }
}

function onPromptInput(e) {
  if (!e.target.matches(".prompt-edit")) return;
  updatePromptSaveState(e.target.closest(".prompt-editor"));
}

const { onToggle, onApply } = createToolActions({
  basePath: "/assistant/tools/",
  statusEl,
  applyBtn,
  reload: load,
  postJSON,
  showAlert: jtsAlert,
});

mount.addEventListener("change", (e) => holdInput(mount, () => onToggle(e)));
mount.addEventListener("click", onPromptClick);
mount.addEventListener("input", onPromptInput);
applyBtn.addEventListener("click", onApply);

// The assistant writes the catalog when it starts.
const stopWaiting = startPolling(async () => {
  await load();
  if (!catalog.unavailable) stopWaiting();
}, { intervalMs: 3000 });
