// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// What the speaker plays: the applies, the live draft, and the state that comes back.
import { holdInput } from "/assets/shared/js/dom.js";
import { postJSON } from "/assets/shared/js/http.js";
import { normalizeProfile, selectedSavedProfile } from "/assets/sound-profile/js/eq-profile.js";
import { render } from "/assets/sound-profile/js/eq-view.js";
import { EQ_BLOCKED_MESSAGE, el, eqEditor, status } from "/assets/sound-profile/js/state.js";

var applied = null;          // persisted profile
var playing = null;          // the {view, selectedId} that the speaker plays
var dspWriteEpoch = 'none';
var applying = false;
var liveSourceSeq = 0, liveSourcePending = false, liveSourceOptions = {};
var liveTimer = null, liveSeq = 0, liveInFlight = false, livePending = false;

function notePlaying(view, selectedId) { playing = {view: view, selectedId: selectedId}; }
// Recorded whatever the request's sequence: a refusal describes the loaded graph, not this
// request.
function noteCarrierRefusal(payload) {
  eqEditor.carrierBlock = {
    status: 'blocked',
    reason_code: payload.reason_code || '',
    message: payload.message || EQ_BLOCKED_MESSAGE
  };
}
function scheduleLiveDraft(immediate) {
  liveSeq += 1; livePending = true;
  window.clearTimeout(liveTimer);
  liveTimer = window.setTimeout(runLiveDraft, immediate ? 0 : 180);
}
function cancelLiveDrafts() { liveSeq += 1; livePending = false; window.clearTimeout(liveTimer); }
async function runLiveDraft() {
  if (!livePending || applying || liveInFlight) return;
  livePending = false; liveInFlight = true;
  var seq = liveSeq;
  try {
    var payload = await postJSON('./live-draft', {profile: eqEditor.draft, dsp_write_epoch: dspWriteEpoch});
    if (seq === liveSeq) {
      if (payload.status === 'blocked') {
        status(payload.message || EQ_BLOCKED_MESSAGE, true);
        noteCarrierRefusal(payload);
        render();
      } else {
        if (payload.dsp_write_epoch) dspWriteEpoch = payload.dsp_write_epoch;
        if (payload.live_status === 'live') {
          notePlaying('draft', eqEditor.selectedId);
          status('Listening to this draft live.');
        } else if (payload.live_status === 'stale') status('The sound changed elsewhere. Move a control again to hear this draft.');
        else status('This draft cannot play live right now. Save it to hear it.', true);
      }
    }
  } catch (e) {
    if (seq === liveSeq) status('Could not update live draft: ' + e.message, true);
  } finally {
    liveInFlight = false;
    if (livePending && !applying) { window.clearTimeout(liveTimer); liveTimer = window.setTimeout(runLiveDraft, 0); }
  }
}
// Tab-driven applies pass no okMsg and stay silent on success. Errors always surface.
function requestLiveSource(options) {
  liveSourceSeq += 1;
  liveSourcePending = true;
  liveSourceOptions = options || {};
  return reconcileLiveSource();
}
async function reconcileLiveSource() {
  if (!liveSourcePending || applying) return;
  var options = liveSourceOptions || {};
  liveSourcePending = false;
  liveSourceOptions = {};
  var seq = liveSourceSeq;
  if (eqEditor.view === 'off') {
    return applyProfile(Object.assign(normalizeProfile(applied), {enabled: false}), options.okMsg, seq);
  }
  if (eqEditor.view === 'saved') {
    return applySavedSelection(options.okMsg, seq);
  }
  scheduleLiveDraft(options.immediate === false ? false : true);
}
async function applyProfile(profile, okMsg, sourceSeq) {
  sourceSeq = sourceSeq || liveSourceSeq;
  var view = eqEditor.view, selectedId = eqEditor.selectedId;
  applying = true; cancelLiveDrafts();
  if (okMsg && sourceSeq === liveSourceSeq) status('Applying…');
  try {
    var payload = await postJSON('./apply', profile);
    if (payload.status === 'blocked') {
      // Skip ingestState: a blocked body carries no profile state.
      if (sourceSeq === liveSourceSeq) status(payload.message || EQ_BLOCKED_MESSAGE, true);
      noteCarrierRefusal(payload);   // the `finally` below renders it
    } else {
      ingestState(payload);
      notePlaying(view, selectedId);
      if (sourceSeq === liveSourceSeq) status(okMsg || '');
    }
  } catch (e) {
    if (sourceSeq === liveSourceSeq) {
      Object.assign(eqEditor, playing);
      status('Could not apply: ' + e.message, true);
    }
  } finally {
    applying = false; render();
    if (liveSourcePending) reconcileLiveSource();
  }
}
async function profileMutate(path, body) {
  applying = true;
  status('Saving…');
  try {
    var payload = await holdInput(el('view-body'), () => postJSON(path, body || {}));
    if (payload.profile_library) eqEditor.library = payload.profile_library;
    return payload;
  } catch (e) {
    status('Could not update profiles: ' + e.message, true);
    return null;
  } finally {
    applying = false;
    if (liveSourcePending) reconcileLiveSource();
  }
}

function ingestState(payload) {
  eqEditor.limits = payload.limits;
  if (payload.curves) { eqEditor.curvesById = {}; payload.curves.forEach(function(c) { eqEditor.curvesById[c.id] = c; }); }
  if (payload.profile_library) eqEditor.library = payload.profile_library;
  if (payload.dsp_write_epoch) dspWriteEpoch = payload.dsp_write_epoch;
  // Every /state and every successful apply carries the field, so a fixed layout drops the
  // block without a reload.
  var carrier = payload.eq_carrier;
  if (carrier) eqEditor.carrierBlock = carrier.status === 'blocked' ? carrier : null;
  applied = normalizeProfile(payload.profile || {});
}
function applySavedSelection(okMsg, sourceSeq) {
  var profile = selectedSavedProfile();
  if (!profile) {
    status('No saved profiles available.', true);
    return;
  }
  return applyProfile(profile, okMsg, sourceSeq);
}

export {
  applied,
  ingestState,
  notePlaying,
  profileMutate,
  requestLiveSource,
  scheduleLiveDraft,
};
