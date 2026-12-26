// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

const ACTIVE_GAIN_EPSILON_DB = 0.05;
// Fallback for a `status: "blocked"` body with no message of its own.
const EQ_BLOCKED_MESSAGE = 'Sound EQ is unavailable for this speaker setup.';

// The EQ editor's record (/sound/eq/). resetEqEditor() is for the exits that discard the naming
// UI outright. finalizeName() must not call it: it reads nameMode and nameDraft afterwards to
// choose save vs rename.
var eqEditor = {
  view: 'off',            // off | saved | draft
  mode: 'simple',         // simple | peq
  selectedId: null,       // selected library id on the Saved tab
  editing: {kind: 'new'}, // new | {kind:'user',id,name} | {kind:'preset',id,name}
  draft: null,            // working profile in the Draft tab
  activeBand: 0,
  allCollapsed: false,
  naming: false,
  nameMode: 'save',       // 'save' (new/copy) | 'rename'
  nameDraft: '',
  library: [],            // [{id,name,kind,editable,description,profile,...}]
  limits: null,           // from /state; simple_bands: [{key,field,label,freq_hz,type}]
  curvesById: {},
  // The loaded graph's EQ refusal ({reason_code, message}) from /state, or null. Only a payload
  // that stops refusing clears it, never an editor exit.
  carrierBlock: null
};

function resetEqEditor() {
  eqEditor.naming = false;
  eqEditor.nameMode = 'save';
  eqEditor.nameDraft = '';
}

function el(id) { return document.getElementById(id); }
function status(msg, isErr) {
  var node = el('status');
  if (node) {
    node.textContent = msg || '';
    node.className = 'status-line' + (isErr ? ' status-line--err' : '');
  }
}
export {
  ACTIVE_GAIN_EPSILON_DB,
  EQ_BLOCKED_MESSAGE,
  el,
  eqEditor,
  resetEqEditor,
  status,
};
