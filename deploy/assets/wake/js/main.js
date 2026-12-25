// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import { getJSON, postJSON, startPolling } from "/assets/shared/js/http.js";
import { jtsConfirm, jtsAlert } from "/assets/shared/js/dialog.js";

const POLL_MS = 3000;

let ignorePollUntil = 0;
let lastServerThreshold = null;
let firmwareUpdateBusy = false;
let usbMicBusy = false;
let usbMicLegBusy = false;
let commissionBusy = false;

const el = (id) => document.getElementById(id);

const commissionButtonEl = el("echo-commission-button");
// The idle label is single-sourced from the server-rendered markup.
const COMMISSION_LABEL = commissionButtonEl ? commissionButtonEl.textContent : "";
const COMMISSION_RUNNING_LABEL = "Aligning…";

function setText(id, value) {
  const node = el(id);
  if (node) node.textContent = value || "—";
}

function setUsbMicSourceDescription(description, comparisonOnly = false) {
  const node = el("usb-mic-leg-description");
  if (!node) return;
  node.textContent = description || "—";
  node.classList.toggle("is-comparison", comparisonOnly);
}

function firmwareMeta(fw) {
  const target = fw.target || {};
  const current = fw.current || {};
  const bits = [];
  if (current.geometry) bits.push("Detected " + current.geometry + " geometry");
  if (target.filename) bits.push("Downloads " + target.filename);
  if (target.sha256) bits.push("SHA256 " + target.sha256.slice(0, 12) + "...");
  return bits.join(" · ") || "—";
}

function applyFirmwareUpdateStatus(s) {
  const fw = s.firmware_update || {};
  const card = el("firmware-update-card");
  const button = el("firmware-update-button");
  if (!card || !button) return;
  const state = fw.state || "unknown";
  const show = ["update_required", "updating", "failed", "unknown", "unsupported", "current"].includes(state);
  card.hidden = !show;
  card.dataset.state = state;
  setText("firmware-update-title", fw.title || "Microphone firmware");
  setText("firmware-update-detail", fw.detail || "—");
  setText("firmware-update-meta", firmwareMeta(fw));
  const action = fw.action || {};
  button.textContent = action.label || "Download and update firmware";
  button.disabled = firmwareUpdateBusy || !action.enabled;
  if (state === "updating") {
    button.textContent = "Updating…";
    button.disabled = true;
  }
}

function commissionLine(commission, running) {
  if (running) return "Running…";
  if (commission.state === "failed") {
    return "Last alignment failed: " + (commission.detail || "see the journal");
  }
  return commission.state === "passed" ? "Aligned." : "";
}

function applyEchoStatus(s) {
  const settings = s.mic_settings || {};
  const echo = settings.echo || {};
  const profile = s.audio_profile || {};

  setText("echo-status-title", echo.title || "Microphone input");
  setText("echo-status-detail", echo.detail || profile.reason || "—");
  const actionText = echo.action || "";
  // Alignment is an affordance of the array, not of a remedy the reconciler
  // happens to be recommending, so the button follows the hardware fact.
  const chipCapable = !!(settings.mic || {}).chip_aec_capable;
  const commission = s.commission || {};
  const running = !!commission.running;
  const action = el("echo-status-action");
  if (action) {
    action.hidden = !actionText;
    action.textContent = actionText;
  }
  if (commissionButtonEl && !commissionBusy) {
    commissionButtonEl.hidden = !chipCapable;
    commissionButtonEl.disabled = running;
    commissionButtonEl.textContent = running ? COMMISSION_RUNNING_LABEL : COMMISSION_LABEL;
  }
  const commissionDetail = el("echo-commission-detail");
  if (commissionDetail) {
    const text = chipCapable ? commissionLine(commission, running) : "";
    commissionDetail.hidden = !text;
    commissionDetail.textContent = text;
  }
}

function wakePhraseText(wakeWord, threshold) {
  if (!wakeWord) return "—";
  const bits = [];
  if (wakeWord.label) bits.push(wakeWord.label);
  if (wakeWord.pronunciation) bits.push(wakeWord.pronunciation);
  if (typeof threshold === "number") bits.push("threshold " + threshold.toFixed(2));
  return bits.join(" · ") || "—";
}

function applyMicStatus(s) {
  const settings = s.mic_settings || {};
  const micView = settings.mic || {};
  const mic = s.microphone || {};
  const firmware = mic.firmware || {};
  setText("mic-status-name", micView.title || mic.name || "unknown");
  setText("mic-status-firmware", micView.subtitle || firmware.label || "unknown");
  setText("mic-status-mode", mic.processing_mode || "unknown");
  setText("mic-status-session-source", mic.session_source || "unknown");
  setText("mic-status-wake-word", wakePhraseText(s.wake_word, s.threshold));

  const warning = el("mic-status-warning");
  const warnings = Array.isArray(mic.warnings) ? mic.warnings : [];
  if (warning) {
    warning.hidden = warnings.length === 0;
    warning.textContent = warnings.join(" ");
  }
}

function applyUsbMicStatus(s) {
  const usbMic = s.usb_mic || {};
  const input = el("usb-mic-toggle");
  const row = el("usb-mic-row");
  if (!input || !row) return;
  if (!usbMicBusy) {
    input.checked = !!usbMic.enabled;
    input.disabled = !usbMic.toggle_enabled;
  }
  row.classList.toggle("is-disabled", input.disabled);
  const state = usbMic.state ? usbMic.state.replaceAll("_", " ") : "unknown";
  setText(
    "usb-mic-status",
    state.charAt(0).toUpperCase() + state.slice(1) + " · " + (usbMic.detail || "—"),
  );
  setText("usb-mic-notice", usbMic.notice || "—");

  const source = usbMic.source_selection || {};
  const select = el("usb-mic-leg-select");
  const choices = Array.isArray(source.choices) ? source.choices : [];
  const requested = typeof source.requested === "string" ? source.requested : "";
  if (select && !usbMicLegBusy) {
    select.replaceChildren();
    choices.forEach((choice) => {
      if (!choice || typeof choice.value !== "string") return;
      const option = document.createElement("option");
      option.value = choice.value;
      option.textContent = choice.label || choice.value;
      if (choice.description) {
        option.title = choice.description;
        option.dataset.description = choice.description;
      }
      option.dataset.comparisonOnly = choice.comparison_only ? "true" : "false";
      select.appendChild(option);
    });
    if (requested && !choices.some((choice) => choice && choice.value === requested)) {
      const unavailable = document.createElement("option");
      unavailable.value = requested;
      unavailable.textContent = requested + " (unavailable)";
      unavailable.disabled = true;
      select.appendChild(unavailable);
    }
    select.value = requested;
    select.dataset.requested = requested;
    select.disabled = choices.length === 0;
  }
  const requestedChoice = choices.find(
    (choice) => choice && choice.value === requested,
  );
  const requestedLabel = (requestedChoice && requestedChoice.label) || requested || "—";
  setUsbMicSourceDescription(
    requestedChoice
      ? requestedChoice.description
      : requested
        ? "This saved source is unavailable. Reconnect the supported six-channel XVF microphone or choose another source."
        : "Choose what the connected computer records as JTS Mic.",
    !!(requestedChoice && requestedChoice.comparison_only),
  );
  const applied = source.applied;
  setText(
    "usb-mic-leg-status",
    applied
      ? "Requested " + requestedLabel + " · Applied " +
        (applied.effective_label || applied.leg || "—")
      : "Requested " + requestedLabel + " · Waiting for the microphone bridge",
  );
}

// Reconcile server state into the cards + slider. Leaves the slider alone
// while it holds an unsaved change.
function applyState(s) {
  applyEchoStatus(s);
  applyMicStatus(s);
  applyUsbMicStatus(s);
  applyFirmwareUpdateStatus(s);

  // Sensitivity — only overwrite from the server when the user isn't mid-drag
  // and hasn't queued an unsaved change.
  const slider = el("sensitivity-input");
  const valueLabel = el("sensitivity-value");
  const saveBtn = el("sensitivity-save");
  const serverThr = typeof s.threshold === "number" ? s.threshold : 0.5;
  slider.disabled = false;
  if (
    lastServerThreshold === null ||
    (Math.abs(parseFloat(slider.value) - lastServerThreshold) < 0.001 &&
      !saveBtn.classList.contains("is-dirty"))
  ) {
    slider.value = serverThr.toFixed(2);
    valueLabel.textContent = serverThr.toFixed(2);
    saveBtn.disabled = true;
    saveBtn.classList.remove("is-dirty");
  }
  lastServerThreshold = serverThr;
}

async function pollDetection() {
  if (Date.now() < ignorePollUntil) return;
  try {
    applyState(await getJSON("/aec"));
  } catch (e) {
    setText("echo-status-title", "Disconnected");
    setText("echo-status-detail", "Could not reach jasper-control.");
    const echoAction = el("echo-status-action");
    if (echoAction) {
      echoAction.hidden = true;
      echoAction.textContent = "";
    }
    if (commissionButtonEl) {
      commissionButtonEl.hidden = true;
      commissionButtonEl.disabled = true;
    }
    const commissionDetail = el("echo-commission-detail");
    if (commissionDetail) commissionDetail.hidden = true;
    const fwCard = el("firmware-update-card");
    const fwButton = el("firmware-update-button");
    if (fwCard) fwCard.hidden = true;
    if (fwButton) fwButton.disabled = true;
    setText("mic-status-name", "Disconnected");
    setText("mic-status-firmware", "—");
    setText("mic-status-mode", "—");
    setText("mic-status-session-source", "—");
    setText("mic-status-wake-word", "—");
    const usbMic = el("usb-mic-toggle");
    if (usbMic) usbMic.disabled = true;
    const usbMicRow = el("usb-mic-row");
    if (usbMicRow) usbMicRow.classList.add("is-disabled");
    setText("usb-mic-status", "Disconnected");
    const usbMicLeg = el("usb-mic-leg-select");
    if (usbMicLeg) usbMicLeg.disabled = true;
    setUsbMicSourceDescription("Disconnected");
    setText("usb-mic-leg-status", "Disconnected");
    const warning = el("mic-status-warning");
    if (warning) {
      warning.hidden = false;
      warning.textContent = "Could not reach jasper-control.";
    }
  }
}

async function postUsbMic(wanted) {
  const input = el("usb-mic-toggle");
  usbMicBusy = true;
  input.disabled = true;
  setText("usb-mic-status", wanted ? "Adding microphone…" : "Removing microphone…");
  try {
    const body = await postJSON("/aec/usb-mic", { enabled: wanted });
    usbMicBusy = false;
    applyState(body);
    // Re-enumeration may briefly take this page's USB network path down.
    ignorePollUntil = Date.now() + 2500;
  } catch (err) {
    usbMicBusy = false;
    input.checked = !wanted;
    await jtsAlert("USB microphone change failed: " + err.message);
    setTimeout(pollDetection, 500);
  }
}

async function postUsbMicLeg(leg) {
  const select = el("usb-mic-leg-select");
  usbMicLegBusy = true;
  select.disabled = true;
  setText("usb-mic-leg-status", "Applying computer microphone source…");
  try {
    const body = await postJSON("/aec/usb-mic-leg", { leg });
    usbMicLegBusy = false;
    applyState(body);
    ignorePollUntil = Date.now() + 1500;
  } catch (err) {
    usbMicLegBusy = false;
    await jtsAlert("Computer microphone source change failed: " + err.message);
    setTimeout(pollDetection, 250);
  }
}

const usbMicToggle = el("usb-mic-toggle");
if (usbMicToggle) {
  usbMicToggle.addEventListener("change", () => {
    postUsbMic(usbMicToggle.checked);
  });
}

const usbMicLegSelect = el("usb-mic-leg-select");
if (usbMicLegSelect) {
  usbMicLegSelect.addEventListener("change", () => {
    const option = usbMicLegSelect.selectedOptions[0];
    setUsbMicSourceDescription(
      option && option.dataset.description,
      !!option && option.dataset.comparisonOnly === "true",
    );
    postUsbMicLeg(usbMicLegSelect.value);
  });
}

// Sensitivity slider: track unsaved changes, save on explicit click.
const slider = el("sensitivity-input");
const valueLabel = el("sensitivity-value");
const saveBtn = el("sensitivity-save");

slider.addEventListener("input", () => {
  const v = parseFloat(slider.value);
  valueLabel.textContent = v.toFixed(2);
  const changed =
    lastServerThreshold === null || Math.abs(v - lastServerThreshold) > 0.001;
  saveBtn.disabled = !changed;
  saveBtn.classList.toggle("is-dirty", changed);
});

saveBtn.addEventListener("click", async () => {
  const v = parseFloat(slider.value);
  saveBtn.disabled = true;
  saveBtn.textContent = "…";
  try {
    await postJSON("/aec/threshold", { threshold: v });
    saveBtn.classList.remove("is-dirty");
  } catch (err) {
    await jtsAlert("Save failed: " + err.message);
  }
  saveBtn.textContent = "Save";
  setTimeout(pollDetection, 500);
});

const firmwareButton = el("firmware-update-button");
if (firmwareButton) {
  firmwareButton.addEventListener("click", async () => {
    if (!(await jtsConfirm(
      "Update microphone firmware?\n\n" +
        "JTS will download the hash-pinned firmware from Seeed's GitHub, " +
        "stop voice briefly, flash the microphone over DFU, then reconcile AEC. " +
        "Keep the microphone plugged in until the update finishes.",
      { danger: true },
    ))) {
      return;
    }
    firmwareUpdateBusy = true;
    firmwareButton.disabled = true;
    firmwareButton.textContent = "Starting…";
    try {
      const body = await postJSON("/aec/firmware/update", {});
      applyState(body);
    } catch (err) {
      await jtsAlert("Firmware update failed to start: " + err.message);
    }
    firmwareUpdateBusy = false;
    setTimeout(pollDetection, 500);
  });
}

if (commissionButtonEl) {
  commissionButtonEl.addEventListener("click", async () => {
    if (!(await jtsConfirm(
      "The speaker will play short test chirps for about a minute. " +
        "Music stops now and starts again when the run ends. " +
        "Keep every speaker in the room quiet.",
      { title: "Play the calibration tones?" },
    ))) {
      return;
    }
    commissionBusy = true;
    commissionButtonEl.disabled = true;
    commissionButtonEl.textContent = "Starting…";
    let alertMessage = "";
    try {
      applyState(await postJSON("/aec/commission", {}));
    } catch (err) {
      if (err && err.status === 409 && err.body && err.body.commission) {
        // Another client already started the run — reflect it calmly; the
        // poll below re-renders from truth.
        commissionButtonEl.textContent = COMMISSION_RUNNING_LABEL;
      } else {
        commissionButtonEl.textContent = COMMISSION_LABEL;
        commissionButtonEl.disabled = false;
        alertMessage = "Alignment failed to start: " + err.message;
      }
    }
    commissionBusy = false;
    if (alertMessage) await jtsAlert(alertMessage);
    setTimeout(pollDetection, 500);
  });
}

// Model-picker form: disable submit so the restart-in-progress is visible
// before the redirect (the redirect fires before the daemon is back up).
const wakeForm = document.getElementById("wake-form");
if (wakeForm) {
  wakeForm.addEventListener("submit", () => {
    const btn = document.getElementById("wake-save");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Saving…";
    }
  });
}

startPolling(pollDetection, { intervalMs: POLL_MS });
