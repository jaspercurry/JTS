// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// Staged-toggle and Apply behaviour shared by the tools catalog and detail pages.

function endpoint(basePath, action) {
  return basePath.replace(/\/?$/, "/") + action;
}

export function createToolActions({
  basePath,
  statusEl,
  applyBtn,
  reload,
  postJSON,
  showAlert,
  sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
}) {
  async function onToggle(e) {
    const input = e.target;
    if (!input.matches(
      "input[type=checkbox][data-tool], input[type=checkbox][data-pack]",
    )) {
      return;
    }
    const { pack, tool, title = tool } = input.dataset;
    const enabled = input.checked;
    statusEl.textContent = (enabled ? "Enabling " : "Disabling ") + title + "…";
    try {
      await postJSON(endpoint(basePath, pack ? "toggle-pack" : "toggle"), pack
        ? { id: pack, enabled }
        : { name: tool, enabled });
      const view = await reload();
      if (!view) return;  // reload() says why
      statusEl.textContent = view.pending
        ? (enabled ? "Enabled " : "Disabled ") + title +
          " — Apply to restart the assistant."
        : "Saved.";
    } catch (err) {
      input.checked = !enabled;
      statusEl.textContent = "";
      await showAlert("Couldn't save: " + err.message);
    }
  }

  async function onApply() {
    applyBtn.disabled = true;
    statusEl.textContent = "Applying…";
    let res;
    try {
      res = await postJSON(endpoint(basePath, "apply"), {});
    } catch (err) {
      applyBtn.disabled = false;
      statusEl.textContent = "";
      await showAlert("Couldn't apply: " + err.message);
      return;
    }
    if (!res || res.restarted !== true) {
      applyBtn.disabled = false;
      statusEl.textContent = (res && res.message) || "Saved.";
      return;
    }
    statusEl.textContent =
      "Restarting the assistant to apply your changes — about 10–15 seconds…";
    for (let i = 0; i < 20; i++) {
      await sleep(1500);
      const view = await reload({ keepStale: true });
      if (view && !view.unavailable && view.pending === false) {
        statusEl.textContent = "Changes applied.";
        applyBtn.disabled = false;
        return;
      }
    }
    applyBtn.disabled = false;
    statusEl.textContent =
      "Still applying. If the assistant does not come back, open the " +
      "Status page and press Reboot speaker.";
  }

  return { onToggle, onApply };
}
