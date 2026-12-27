// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import { jtsConfirm } from "/assets/shared/js/dialog.js";
import { sliderToFreq } from "/assets/shared/js/frequency-scale.js";
import { getJSON, postJSON } from "/assets/shared/js/http.js";
import { initCardioidCompare } from "/assets/sound-profile/js/cardioid-compare.js";
import { renderLiveGraph } from "/assets/sound-profile/js/eq-graph.js";
import {
  applied,
  ingestState,
  profileMutate,
  requestLiveSource,
  scheduleLiveDraft,
} from "/assets/sound-profile/js/eq-live.js";
import { GAINLESS_TYPES } from "/assets/sound-profile/js/eq-math.js";
import {
  bandQMax,
  entryById,
  fallbackSavedId,
  findIdFor,
  flatProfile,
  nearestSimple,
  normalizeProfile,
  simpleAsBands,
  sourceProfile,
  withIdentity,
  zeroSimple,
} from "/assets/sound-profile/js/eq-profile.js";
import {
  positionThumb,
  refreshActiveCount,
  refreshDraftActionState,
  render,
  renderDraft,
} from "/assets/sound-profile/js/eq-view.js";
import { clamp, fmtDb, fmtFreq, fmtQ } from "/assets/sound-profile/js/format.js";
import { el, eqEditor, resetEqEditor, status } from "/assets/sound-profile/js/state.js";

var ZERO_DETENT_DB = 0.1;
var peqDraft = null;         // the draft's PEQ settings while Simple shows and no slider moved

initCardioidCompare(el('now-playing'));

function setView(v) {
  eqEditor.view = v;
  render();
  // Off and Saved are durable applies. Draft is a live preview until Save commits it.
  requestLiveSource({immediate: true});
}
function selectSaved(id) {
  eqEditor.selectedId = id;
  render();
  requestLiveSource({immediate: true});
}
function newDraft() {
  eqEditor.draft = flatProfile(); peqDraft = null; eqEditor.editing = {kind: 'new'}; eqEditor.mode = 'simple'; eqEditor.activeBand = 0; resetEqEditor();
  eqEditor.view = 'draft'; status(''); render(); requestLiveSource({immediate: true});
}
function editEntry(id) {
  var entry = entryById(id);
  if (!entry) return;
  eqEditor.draft = normalizeProfile(entry.profile); peqDraft = null;
  eqEditor.editing = {kind: entry.kind === 'custom' ? 'user' : 'preset', id: entry.id, name: entry.name};
  eqEditor.mode = eqEditor.draft.parametric_bands.length ? 'peq' : 'simple';
  eqEditor.activeBand = 0; resetEqEditor(); eqEditor.view = 'draft';
  status('Editing ' + entry.name + '.'); render(); requestLiveSource({immediate: true});
}
function onDraftChanged(immediate) { renderDraft(); renderLiveGraph(); requestLiveSource({immediate: immediate}); }

el('view-body').addEventListener('click', function(ev) {
  var t = ev.target.closest('[data-act]');
  if (!t) return;
  var act = t.getAttribute('data-act');
  var id = t.getAttribute('data-id');
  var index = Number(t.getAttribute('data-index'));
  if (act === 'browse-presets') { setView('saved'); }
  else if (act === 'new-draft') { newDraft(); }
  else if (act === 'select') { selectSaved(id); }
  else if (act === 'edit') { editEntry(id); }
  else if (act === 'delete') { deleteEntry(id); }
  else if (act === 'add-band') { addBand(); }
  else if (act === 'del-band') { delBand(index); }
  else if (act === 'toggle-band') { eqEditor.activeBand = (eqEditor.activeBand === index && !eqEditor.allCollapsed) ? -1 : index; eqEditor.allCollapsed = false; renderDraft(); renderLiveGraph(); }
  else if (act === 'toggle-collapse') { eqEditor.allCollapsed = !eqEditor.allCollapsed; renderDraft(); }
  else if (act === 'begin-name') { eqEditor.naming = true; eqEditor.nameMode = 'save'; eqEditor.nameDraft = defaultName(); renderDraft(); focusNameInput(); }
  else if (act === 'begin-rename') { eqEditor.naming = true; eqEditor.nameMode = 'rename'; eqEditor.nameDraft = eqEditor.editing.name || ''; renderDraft(); focusNameInput(); }
  else if (act === 'cancel-name') { resetEqEditor(); renderDraft(); }
  else if (act === 'finalize-name') { finalizeName(); }
  else if (act === 'overwrite') { overwrite(); }
  else if (act === 'reset-draft') { resetDraft(); }
});
el('view-body').addEventListener('click', function(ev) {
  var modeBtn = ev.target.closest('[data-mode]');
  if (modeBtn) { switchMode(modeBtn.getAttribute('data-mode')); return; }
  var typeBtn = ev.target.closest('[data-band-type]');
  if (typeBtn) {
    var wrap = typeBtn.closest('[data-band]');
    var bi = Number(wrap.getAttribute('data-band'));
    if (eqEditor.draft.parametric_bands[bi]) {
      var nextType = typeBtn.getAttribute('data-band-type');
      var b = eqEditor.draft.parametric_bands[bi];
      var prevType = b.type || 'Peaking';
      b.type = nextType;
      // A stale gain must not linger on a type that carries none.
      if (GAINLESS_TYPES.indexOf(nextType) >= 0) b.gain_db = 0;
      // Snap to Butterworth Q: a band that inherits a high peaking Q would get a large
      // resonant boost at the corner (a q=8 HPF peaks ~+18 dB).
      if ((nextType === 'Highpass' || nextType === 'Lowpass') &&
          prevType !== 'Highpass' && prevType !== 'Lowpass') {
        b.q = 0.707;
      }
      eqEditor.activeBand = bi;
      onDraftChanged(true);
    }
  }
});
el('view-body').addEventListener('input', function(ev) {
  var field = ev.target.getAttribute('data-field');
  var range = ev.target.getAttribute('data-range');
  // Every tick updates the draft and the local graph only. The live draft goes out on
  // 'change' (release or keyboard step): one per tick would duck audio per tick (#3309).
  if (field) {
    peqDraft = null;
    eqEditor.draft.simple_eq[field] = clamp(ev.target.value, -eqEditor.limits.simple_gain_db, eqEditor.limits.simple_gain_db);
    var readout = el('view-body').querySelector('[data-readout-field="' + field + '"]');
    if (readout) readout.textContent = fmtDb(eqEditor.draft.simple_eq[field]);
    positionThumb(ev.target);
    refreshActiveCount();
    refreshDraftActionState();
    renderLiveGraph();
  } else if (range) {
    var row = ev.target.closest('.band-row');
    var bi = Number(row.getAttribute('data-index'));
    var band = eqEditor.draft.parametric_bands[bi];
    if (!band) return;
    eqEditor.activeBand = bi;
    if (range === 'freq') band.freq_hz = sliderToFreq(ev.target.value, eqEditor.limits.min_freq_hz, eqEditor.limits.max_freq_hz);
    if (range === 'gain') band.gain_db = clamp(ev.target.value, -eqEditor.limits.advanced_gain_db, eqEditor.limits.advanced_gain_db);
    if (range === 'q') band.q = clamp(ev.target.value, eqEditor.limits.min_q, bandQMax(band.type));
    var ro = row.querySelector('[data-readout="' + range + '"]');
    if (ro) ro.textContent = range === 'freq' ? fmtFreq(band.freq_hz) : (range === 'gain' ? fmtDb(band.gain_db) + ' dB' : fmtQ(band.q));
    positionThumb(ev.target);
    refreshDraftActionState();
    renderLiveGraph();
  }
});
el('view-body').addEventListener('input', function(ev) {
  if (ev.target.id === 'name-input') { eqEditor.nameDraft = ev.target.value; return; }
});
el('view-body').addEventListener('change', function(ev) {
  var field = ev.target.getAttribute('data-field');
  var range = ev.target.getAttribute('data-range');
  if (field) {
    var next = clamp(ev.target.value, -eqEditor.limits.simple_gain_db, eqEditor.limits.simple_gain_db);
    if (Math.abs(next) <= ZERO_DETENT_DB) next = 0;
    eqEditor.draft.simple_eq[field] = next;
    ev.target.value = next;
    var readout = el('view-body').querySelector('[data-readout-field="' + field + '"]');
    if (readout) readout.textContent = fmtDb(next);
    positionThumb(ev.target);
    refreshActiveCount();
    refreshDraftActionState();
    renderLiveGraph(); requestLiveSource({immediate: false});
    return;
  }
  if (range) {
    renderLiveGraph(); requestLiveSource({immediate: false});
  }
});
el('view-body').addEventListener('keydown', function(ev) {
  if (ev.target.id !== 'name-input') return;
  if (ev.key === 'Enter') { ev.preventDefault(); finalizeName(); }
  else if (ev.key === 'Escape') { ev.preventDefault(); resetEqEditor(); renderDraft(); }
});

function switchMode(next) {
  if (next === eqEditor.mode) return;
  if (next === 'simple') {
    var simple = nearestSimple(eqEditor.draft);
    peqDraft = {simple_eq: eqEditor.draft.simple_eq, parametric_bands: eqEditor.draft.parametric_bands};
    eqEditor.draft.simple_eq = simple;
    eqEditor.draft.parametric_bands = [];
  } else {
    Object.assign(eqEditor.draft, peqDraft || {simple_eq: zeroSimple(), parametric_bands: simpleAsBands(eqEditor.draft)});
    eqEditor.activeBand = 0;
  }
  eqEditor.mode = next;
  onDraftChanged(true);
}
function addBand() {
  if (eqEditor.draft.parametric_bands.length >= eqEditor.limits.max_parametric_bands) {
    status('Advanced EQ is limited to ' + eqEditor.limits.max_parametric_bands + ' bands.', true);
    return;
  }
  eqEditor.draft.parametric_bands.push({enabled: true, type: 'Peaking', freq_hz: 1000, gain_db: 0, q: 1});
  eqEditor.activeBand = eqEditor.draft.parametric_bands.length - 1;
  onDraftChanged(true);
  focusActiveBand();
}
function delBand(index) {
  eqEditor.draft.parametric_bands.splice(index, 1);
  eqEditor.activeBand = Math.max(0, Math.min(eqEditor.activeBand, eqEditor.draft.parametric_bands.length - 1));
  onDraftChanged(true);
  focusActiveBand();
}
// On “Add band” or “Delete band”, a held Enter would add or delete one band after the other.
function focusActiveBand() {
  var body = el('view-body');
  (body.querySelector('[data-act="toggle-band"][data-index="' + eqEditor.activeBand + '"]') ||
    body.querySelector('[data-act="add-band"]')).focus();
}
function resetDraft() {
  eqEditor.draft = sourceProfile(); peqDraft = null;
  if (eqEditor.editing.kind !== 'new') eqEditor.draft = withIdentity(eqEditor.draft, eqEditor.editing.id, eqEditor.editing.name);
  eqEditor.mode = eqEditor.draft.parametric_bands.length ? 'peq' : 'simple';
  eqEditor.activeBand = 0; resetEqEditor();
  onDraftChanged(true);
}
function defaultName() {
  var d = new Date();
  var months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  return 'Profile · ' + months[d.getMonth()] + ' ' + d.getDate();
}
function focusNameInput() { var n = el('name-input'); if (n) { n.focus(); n.select(); } }
async function finalizeName() {
  if (eqEditor.nameMode === 'rename' && eqEditor.editing.kind === 'user') {
    var newName = (eqEditor.nameDraft || '').trim() || eqEditor.editing.name || defaultName();
    var rp = await profileMutate('./profiles/rename', {id: eqEditor.editing.id, name: newName});
    if (rp && rp.profile_entry) {
      resetEqEditor();
      if (eqEditor.selectedId === eqEditor.editing.id) eqEditor.selectedId = rp.profile_entry.id;
      eqEditor.editing = {kind: 'user', id: rp.profile_entry.id, name: rp.profile_entry.name};
      status('Renamed to ' + rp.profile_entry.name + '.');
    }
    render();
    return;
  }
  var name = (eqEditor.nameDraft || '').trim() || defaultName();
  var payload = await profileMutate('./profiles/save', {id: null, name: name, profile: eqEditor.draft});
  if (payload && payload.profile_entry) {
    resetEqEditor();
    var entry = payload.profile_entry;
    eqEditor.library = payload.profile_library || eqEditor.library;
    eqEditor.selectedId = entry.id; eqEditor.view = 'saved';
    await requestLiveSource({okMsg: 'Saved ' + entry.name + '.', immediate: true});
    render();
  } else { render(); }
}
async function overwrite() {
  if (eqEditor.editing.kind !== 'user') return;
  var payload = await profileMutate('./profiles/save', {id: eqEditor.editing.id, name: eqEditor.editing.name, profile: eqEditor.draft});
  if (payload && payload.profile_entry) {
    var entry = payload.profile_entry;
    eqEditor.selectedId = entry.id; eqEditor.view = 'saved';
    await requestLiveSource({okMsg: 'Updated ' + entry.name + '.', immediate: true});
    render();
  }
}
async function deleteEntry(id) {
  var entry = entryById(id);
  if (!entry || entry.kind !== 'custom') return;
  if (!await jtsConfirm('Delete profile "' + entry.name + '"?', { danger: true })) return;
  var payload = await profileMutate('./profiles/delete', {id: id});
  if (payload) {
    status('Deleted ' + entry.name + '.');
    if (eqEditor.selectedId === id) {
      eqEditor.selectedId = fallbackSavedId();
      render();
      requestLiveSource({immediate: true});
    } else {
      render();
    }
  }
}
async function loadState() {
  try {
    var payload = await getJSON('./state');
    ingestState(payload);
    eqEditor.draft = flatProfile();
    eqEditor.selectedId = findIdFor(applied);
    // Off when nothing plays: filter_count is 0 for a disabled or flat profile.
    if (payload.filter_count > 0) {
      eqEditor.view = 'saved';
    } else {
      eqEditor.view = 'off';
    }
    render();
    bindPage();
  } catch (e) {
    el('eq-tabs').hidden = true;
    status('Could not load sound profile: ' + e.message, true);
  }
}
// Before the first good state every tab would post an empty profile over the stored one.
function bindPage() {
  ['off', 'saved', 'draft'].forEach(function(v) {
    el('tab-' + v).addEventListener('click', function() { if (eqEditor.view !== v) setView(v); });
  });
  window.addEventListener('resize', renderLiveGraph);
  window.addEventListener('pagehide', function() {
    // A Draft is live in CamillaDSP but persisted nowhere, so leaving the page would keep it
    // audible with no surface that shows it. Never gated on the page really going away:
    // bfcache freezes a page instead of unloading it.
    if (eqEditor.view === 'draft') {
      postJSON('./apply', normalizeProfile(applied), {keepalive: true})
        .catch(function() {});
    }
  });
  // Back from bfcache, still showing the Draft: the pagehide above put the persisted profile
  // back, so this page's epoch is stale. The server answers `stale`, which adopts the fresh
  // epoch and asks for a control move.
  window.addEventListener('pageshow', function(event) {
    if (event && event.persisted && eqEditor.view === 'draft') scheduleLiveDraft(true);
  });
}
loadState();
