// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import { getJSON, isLostAnswer, postJSON, startPolling } from "/assets/shared/js/http.js";
import { jtsAlert, jtsConfirm } from "/assets/shared/js/dialog.js";

const POLL_MS = 4000;
const SOURCES = ["airplay", "bluetooth", "spotify", "usbsink"];
let latestState = {};
let stateKnown = false;
let postInFlight = false;
let stateFetchPromise = null;

const el = (id) => document.getElementById(id);

function applyState(state) {
  stateKnown = true;
  latestState = state;
  if (el("sources-state-error")) {
    el("sources-state-error").hidden = true;
  }
  // A bonded follower parks every local source; POST /set 409s regardless.
  const parked = !!(state.pair && state.pair.parked);
  if (el("pair-note")) el("pair-note").hidden = !parked;
  for (const name of SOURCES) {
    const s = state[name] || {};
    const input = el("t-" + name);
    if (!input) continue;
    input.checked = !!s.enabled;
    // Missing hardware/install pieces block On, never the safer Off repair.
    input.disabled =
      postInFlight || parked || (s.available === false && !s.enabled);
    const note = el(name + "-unavailable-note");
    note.textContent = s.degradedReason || s.unavailableReason || "";
    note.hidden = !note.textContent;
  }
  // A warning takes the place of the ordinary "plug a computer in" note.
  el("usbsink-note").hidden = !el("usbsink-unavailable-note").hidden;
  const airplay = state.airplay || {};
  el("airplay-reset").disabled = postInFlight || parked ||
    !airplay.enabled || airplay.available === false;
}

function disableControls() {
  for (const name of SOURCES) {
    const input = el("t-" + name);
    if (input) input.disabled = true;
  }
  el("airplay-reset").disabled = true;
}

function showStateError(message) {
  const error = el("sources-state-error");
  if (error) {
    error.textContent = message;
    error.hidden = false;
  }
  disableControls();
}

async function fetchState() {
  if (postInFlight) return;
  if (stateFetchPromise !== null) return stateFetchPromise;
  stateFetchPromise = (async () => {
    try {
      const state = await getJSON("./state");
      if (!postInFlight) applyState(state);
    } catch (err) {
      // Keep a previously-authoritative snapshot through a transient network miss. On initial
      // load there is none, so say so plainly.
      if (err.status) {
        showStateError(err.message);
      } else if (!stateKnown) {
        showStateError(
          "Source settings are unavailable. Check the speaker connection and retry."
        );
      }
    }
  })();
  try {
    return await stateFetchPromise;
  } finally {
    stateFetchPromise = null;
  }
}

async function refreshAfterMutation() {
  // A GET may have started just before the mutation gate closed: join it, then issue one fresh
  // read.
  if (stateFetchPromise !== null) {
    try {
      await stateFetchPromise;
    } catch (_) {
      // fetchState already owns user-facing failure policy.
    }
  }
  // Clear the gate and start the fresh GET in this same JavaScript turn, so no second change
  // event can enter between them.
  postInFlight = false;
  return fetchState();
}

async function postToggle(name, want) {
  if (postInFlight) return;
  postInFlight = true;
  disableControls();
  try {
    applyState(await postJSON("./set", { source: name, enabled: want }));
  } catch (error) {
    if (isLostAnswer(error)) {
      // The POST may have committed before its response was lost, so rolling back would be a
      // guess: keep the optimistic position until a GET supplies truth.
      showStateError("The update result is unknown. Refreshing source state…");
    } else if (error.body?.state) {
      // The choice is stored but the reconcile failed: show the choice and the mismatch.
      applyState(error.body.state);
    } else {
      el("t-" + name).checked = error.body?.intentRecorded ? error.body.desired : !want;
    }
    await jtsAlert(error.message);
  } finally {
    await refreshAfterMutation();
  }
}

el("airplay-reset").addEventListener("click", async () => {
  if (postInFlight) return;
  postInFlight = true;
  disableControls();
  const button = el("airplay-reset");
  button.textContent = "Resetting…";
  try {
    const payload = await postJSON("./airplay/reset");
    await jtsAlert(payload.airplay_session_cleanup.reason === "receiver_absent"
      ? "AirPlay is not running. Turn AirPlay off and on, then connect again."
      : "AirPlay connection reset. Select this speaker again on your device.");
  } catch (error) {
    await jtsAlert(error.message || "Could not reset AirPlay. Check the speaker connection and try again.");
  } finally {
    button.textContent = "Reset";
    await refreshAfterMutation();
  }
});

for (const name of SOURCES) {
  const input = el("t-" + name);
  if (!input) continue;
  input.addEventListener("change", async () => {
    // Capture the user's transition now: a poll may reconcile the checkbox while the dialog is
    // open.
    const want = !!input.checked;
    const current = latestState[name] || {};
    const previous = typeof current.enabled === "boolean"
      ? current.enabled
      : !want;
    // A paired wireless remote silently stops working while Bluetooth is off.
    if (
      name === "bluetooth" &&
      !want &&
      latestState.bluetooth &&
      latestState.bluetooth.hasPairedHid
    ) {
      const ok = await jtsConfirm(
        "Turning Bluetooth off will also disconnect paired wireless remotes " +
          "(volume knob, etc.). They will not work again until Bluetooth is " +
          "turned back on.\n\nTurn Bluetooth off anyway?",
        { danger: true }
      );
      if (!ok) {
        input.checked = previous;
        return;
      }
    }
    // A state poll may have redrawn this control during confirmation.
    input.checked = want;
    await postToggle(name, want);
  });
}

startPolling(fetchState, { intervalMs: POLL_MS });
