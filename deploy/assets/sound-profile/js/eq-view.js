// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The tabs and the body of the EQ page, drawn from the eqEditor record.
import { redraw } from "/assets/shared/js/dom.js";
import { escapeHtml } from "/assets/shared/js/escape.js";
import { FREQUENCY_SLIDER_STEPS, freqToSlider } from "/assets/shared/js/frequency-scale.js";
import { specActive } from "/assets/sound-profile/js/eq-curve.js";
import { renderLiveGraph } from "/assets/sound-profile/js/eq-graph.js";
import { GAINLESS_TYPES } from "/assets/sound-profile/js/eq-math.js";
import {
  bandQMax,
  draftModified,
  normalizeProfile,
  presetEntries,
  selectedSavedEntry,
  userEntries,
} from "/assets/sound-profile/js/eq-profile.js";
import {
  clamp,
  fmtDb,
  fmtFreq,
  fmtFreqShort,
  fmtQ,
  ico,
} from "/assets/sound-profile/js/format.js";
import { ACTIVE_GAIN_EPSILON_DB, EQ_BLOCKED_MESSAGE, el, eqEditor } from "/assets/sound-profile/js/state.js";

function renderTabs() {
  ['off', 'saved', 'draft'].forEach(function(v) {
    var btn = el('tab-' + v);
    btn.setAttribute('aria-pressed', v === eqEditor.view ? 'true' : 'false');
    btn.classList.toggle('is-live', v === eqEditor.view);
  });
}
function render() {
  // The tab strip and the now-playing plot describe an editor this page is
  // not showing, and the plot would sit empty, so both go with it.
  ['eq-tabs', 'now-playing'].forEach(function(id) {
    var node = el(id);
    if (node) node.hidden = !!eqEditor.carrierBlock;
  });
  if (eqEditor.carrierBlock) {
    renderEqCarrierBlocked();
    return;
  }
  renderTabs();
  renderLiveGraph();
  if (eqEditor.view === 'off') renderOff();
  else if (eqEditor.view === 'saved') renderSaved();
  else renderDraft();
}

// The whole page when the loaded graph cannot host EQ: every save would be refused.
function renderEqCarrierBlocked() {
  el('view-body').innerHTML =
    '<div class="saved-stack"><section class="info-card" role="status">' +
      '<p>' + escapeHtml(eqEditor.carrierBlock.message || EQ_BLOCKED_MESSAGE) + '</p>' +
      '<div class="form-actions">' +
        '<a class="btn btn--primary" href="/sound/speaker/">Open Speaker setup</a>' +
      '</div>' +
    '</section></div>';
}

function renderOff() {
  el('view-body').innerHTML =
    '<div class="saved-stack">' +
    '<section class="off-card">' +
      '<div class="off-card__icon">' + ico('spark') + '</div>' +
      '<p class="off-card__text">Create a sound profile that changes how your speaker sounds.</p>' +
      '<div class="form-actions">' +
        '<button type="button" class="btn btn--ghost" data-act="browse-presets">Try a stock profile</button>' +
        '<button type="button" class="btn btn--primary" data-act="new-draft">Create custom profile</button>' +
      '</div>' +
    '</section>' +
    '</div>';
}

function profileRow(entry, live, deletable) {
  return '<div class="profile-row">' +
    '<button type="button" class="profile-row__select" data-act="select" data-id="' + escapeHtml(entry.id) + '">' +
      '<span class="profile-row__dot' + (live ? ' profile-row__dot--on' : '') + '"></span>' +
      '<span style="min-width:0">' +
        '<p class="profile-row__name">' + escapeHtml(entry.name) + '</p>' +
        '<p class="profile-row__meta">' + (live ? 'Now playing · ' : '') +
          bandCountLabel(entry.profile) + '</p>' +
      '</span>' +
    '</button>' +
    '<span class="profile-row__actions">' +
      '<button type="button" class="profile-row__action" data-act="edit" data-id="' + escapeHtml(entry.id) +
        '" aria-label="Edit ' + escapeHtml(entry.name) + '">' + ico('pencil') + '</button>' +
      (deletable ? '<button type="button" class="profile-row__action profile-row__action--danger" data-act="delete" data-id="' +
        escapeHtml(entry.id) + '" aria-label="Delete ' + escapeHtml(entry.name) + '">' + ico('trash') + '</button>' : '') +
    '</span>' +
  '</div>';
}
function bandCountLabel(profile) {
  profile = normalizeProfile(profile);
  var n = 0;
  Object.keys(profile.simple_eq).forEach(function(k) {
    if (Math.abs(profile.simple_eq[k]) >= ACTIVE_GAIN_EPSILON_DB) n += 1;
  });
  n += profile.parametric_bands.filter(function(b) { return b.enabled !== false && specActive(b); }).length;
  if (profile.curve_id && profile.curve_id !== 'flat') n += 1;
  return n === 0 ? 'Flat' : n + ' band' + (n === 1 ? '' : 's');
}
function renderSaved() {
  selectedSavedEntry();
  var users = userEntries(), presets = presetEntries();
  var userSection = '<section><div class="section-header">' +
    '<h2 class="eyebrow">Your profiles</h2>' +
    '<button type="button" class="text-button" data-act="new-draft">' + ico('plus') + 'New</button></div>' +
    (users.length
      ? '<div class="list-card"><div class="list-card__rows">' +
          users.map(function(e) { return profileRow(e, e.id === eqEditor.selectedId, true); }).join('') + '</div></div>'
      : '<div class="empty-card"><p>No profiles yet.</p>' +
          '<button type="button" class="btn btn--primary" data-act="new-draft">Create your first</button></div>') +
    '</section>';
  var presetSection = '<section><div class="section-header"><h2 class="eyebrow">Presets</h2></div>' +
    '<div class="list-card"><div class="list-card__rows">' +
      presets.map(function(e) { return profileRow(e, e.id === eqEditor.selectedId, false); }).join('') + '</div></div></section>';
  el('view-body').innerHTML = '<div class="saved-stack">' + userSection + presetSection + '</div>';
}
function rangeRow(label, value, min, max, opts) {
  opts = opts || {};
  var pct, thumb;
  if (opts.log) {
    var lmin = Math.log(min), lmax = Math.log(max);
    pct = (Math.log(clamp(value, min, max)) - lmin) / (lmax - lmin) * 100;
  } else {
    pct = (clamp(value, min, max) - min) / (max - min) * 100;
  }
  if (opts.variant === 'thumb') {
    thumb = '<div class="range__track"></div><div class="range__thumb" style="left:calc(' + pct + '% - 6px)"></div>';
  } else {
    thumb = '<div class="range__fill-track"><div class="range__fill" style="width:' + pct + '%"></div></div>';
  }
  return '<div class="range-row">' +
    '<span class="range-row__label">' + escapeHtml(label) + '</span>' +
    '<div class="range">' + thumb +
      '<input type="range" class="range__input" min="' + (opts.log ? 0 : min) + '" max="' + (opts.log ? FREQUENCY_SLIDER_STEPS : max) +
        '" step="' + (opts.step || 0.1) + '" value="' + (opts.log ? freqToSlider(value, min, max) : value) +
        '" data-range="' + opts.kind + '" aria-label="' + escapeHtml(label) + '"></div>' +
    '<div class="range__readout"><span class="range__readout-value" data-readout="' + opts.kind + '">' +
      escapeHtml(opts.format(value)) + '</span></div>' +
  '</div>';
}
function bandRow(band, index) {
  var open = !eqEditor.allCollapsed && index === eqEditor.activeBand;
  var type = band.type || 'Peaking';
  var shelf = type === 'Lowshelf' || type === 'Highshelf';
  var gainless = GAINLESS_TYPES.indexOf(type) >= 0;
  var body = '';
  if (open) {
    // No gain term for cut/notch, and no Width for shelves: every shelf uses the fixed
    // SHELF_Q (see eq-math.js).
    body = '<div class="band-row__body">' +
      '<div class="range-row"><span class="range-row__label">Type</span>' +
        '<div class="segmented" data-band="' + index + '">' +
          typeBtn('Lowshelf', 'Low', type) + typeBtn('Peaking', 'Peak', type) +
          typeBtn('Highshelf', 'High', type) + typeBtn('Highpass', 'HP', type) +
          typeBtn('Lowpass', 'LP', type) + typeBtn('Notch', 'Notch', type) + '</div></div>' +
      rangeRow('Freq', band.freq_hz, eqEditor.limits.min_freq_hz, eqEditor.limits.max_freq_hz,
        {kind: 'freq', log: true, variant: 'thumb', step: 1, format: function(v) { return fmtFreq(v); }}) +
      (gainless ? '' : rangeRow('Gain', band.gain_db, -eqEditor.limits.advanced_gain_db, eqEditor.limits.advanced_gain_db,
        {kind: 'gain', step: 0.1, format: function(v) { return fmtDb(v) + ' dB'; }})) +
      (shelf ? '' : rangeRow('Width', band.q, eqEditor.limits.min_q, bandQMax(type),
        {kind: 'q', step: 0.1, format: function(v) { return fmtQ(v); }})) +
      '<button type="button" class="band-row__delete" data-act="del-band" data-index="' + index + '">' +
        ico('trash') + 'Delete band</button>' +
    '</div>';
  }
  var meta = escapeHtml(type) + ' · ' + Math.round(band.freq_hz) + ' Hz';
  if (!gainless) meta += ' · ' + band.gain_db.toFixed(1) + ' dB';
  if (!shelf) meta += ' · Q ' + band.q.toFixed(1);
  return '<div class="band-row" data-index="' + index + '" data-open="' + (open ? 'true' : 'false') + '">' +
    '<button type="button" class="band-row__header" data-act="toggle-band" data-index="' + index + '">' +
      '<span class="band-row__title">' +
        '<span class="band-dot' + (open ? ' band-dot--active' : '') + '">' + (index + 1) + '</span>' +
        '<span><p class="band-row__name">Band ' + (index + 1) + '</p>' +
          '<p class="band-row__meta">' + meta + '</p></span>' +
      '</span>' + ico('chevron', 'band-row__chev') +
    '</button>' + body + '</div>';
}
function typeBtn(value, label, current) {
  return '<button type="button" class="segmented__btn" data-band-type="' + value + '" aria-pressed="' +
    (current === value ? 'true' : 'false') + '">' + label + '</button>';
}
function simpleColumn(slot, value) {
  var min = -eqEditor.limits.simple_gain_db, max = eqEditor.limits.simple_gain_db;
  var pct = (clamp(value, min, max) - min) / (max - min) * 100;
  return '<div class="simple-col" data-field="' + escapeHtml(slot.field) + '">' +
    '<div class="simple-col__readout"><span class="simple-col__readout-value" data-readout-field="' +
      escapeHtml(slot.field) + '">' + fmtDb(value) + '</span></div>' +
    '<div class="vrange"><div class="vrange__track"></div><div class="vrange__zero"></div>' +
      '<div class="vrange__thumb" style="bottom:calc(' + pct + '% - 6px)"></div>' +
      '<input type="range" class="vrange__input" min="' + min + '" max="' + max + '" step="0.1" value="' + value +
        '" data-field="' + escapeHtml(slot.field) + '" aria-label="' + escapeHtml(slot.label) + ' gain"></div>' +
    '<div class="band-dot">' + (slot.idx + 1) + '</div>' +
    '<div class="simple-col__caption"><p>' + escapeHtml(slot.label) + '</p><p>' + fmtFreqShort(slot.freq_hz) + ' Hz</p></div>' +
  '</div>';
}
function activeCount() {
  return eqEditor.mode === 'simple'
    ? Object.keys(eqEditor.draft.simple_eq).filter(function(k) {
      return Math.abs(eqEditor.draft.simple_eq[k]) >= ACTIVE_GAIN_EPSILON_DB;
    }).length
    : eqEditor.draft.parametric_bands.filter(function(b) { return b.enabled !== false; }).length;
}
function renderDraft() {
  var modeSection = '<section class="mode-toggle"><div class="section-header"><h2 class="eyebrow">Mode</h2></div>' +
    '<div class="segmented" id="mode-tabs">' +
      '<button type="button" class="segmented__btn" data-mode="simple" aria-pressed="' + (eqEditor.mode === 'simple' ? 'true' : 'false') + '">Simple</button>' +
      '<button type="button" class="segmented__btn" data-mode="peq" aria-pressed="' + (eqEditor.mode === 'peq' ? 'true' : 'false') + '">PEQ</button>' +
    '</div></section>';

  var bandsContent;
  if (eqEditor.mode === 'simple') {
    var cols = eqEditor.limits.simple_bands.map(function(slot, i) {
      return simpleColumn(Object.assign({idx: i}, slot), eqEditor.draft.simple_eq[slot.field] || 0);
    }).join('');
    bandsContent = '<div class="bands-card bands-card--simple"><div class="simple-grid">' + cols + '</div></div>';
  } else {
    var rows = (eqEditor.draft.parametric_bands || []).map(bandRow).join('');
    bandsContent = '<div class="bands-card"><div class="bands-card__rows">' + rows +
      '<button type="button" class="add-band" data-act="add-band"' +
      (eqEditor.draft.parametric_bands.length >= eqEditor.limits.max_parametric_bands ? ' disabled' : '') + '>' +
      ico('plus') + 'Add band</button></div></div>';
  }
  var bandsSection = '<section class="bands-section"><div class="row-between">' +
    '<h2 class="eyebrow">Bands</h2>' +
    '<div class="bands-meta"><span id="active-count">' + activeCount() + ' active</span>' +
    (eqEditor.mode === 'peq' ? '<button type="button" class="text-button text-button--muted" data-act="toggle-collapse">' +
      (eqEditor.allCollapsed ? 'Expand all' : 'Collapse all') + '</button>' : '') +
    '</div></div>' + bandsContent + '</section>';

  redraw(el('view-body'), () => {
    el('view-body').innerHTML = '<div>' + modeSection + bandsSection +
      '<section class="draft-footer">' + footerHtml() + '</section></div>';
  });
}
function footerHtml() {
  if (eqEditor.naming) {
    var isRename = eqEditor.nameMode === 'rename';
    return '<div class="naming-card">' +
      '<label class="eyebrow" for="name-input">' + (isRename ? 'Rename profile' : 'Name your profile') + '</label>' +
      '<input type="text" id="name-input" maxlength="48" autocomplete="off" value="' + escapeHtml(eqEditor.nameDraft) + '">' +
      '<div class="form-actions">' +
        '<button type="button" class="btn btn--primary" data-act="finalize-name">' +
          (isRename ? 'Rename' : 'Save profile') + '</button>' +
        '<button type="button" class="btn btn--ghost" data-act="cancel-name">Cancel</button>' +
      '</div></div>';
  }
  var dirty = draftModified();
  if (eqEditor.editing.kind === 'user') {
    return '<div class="form-actions">' +
        '<button type="button" class="btn btn--primary" data-act="overwrite" data-dirty-action' + (dirty ? '' : ' disabled') + '>Overwrite</button>' +
        '<button type="button" class="btn btn--ghost" data-act="begin-name">Save as new</button></div>' +
      '<div class="form-actions">' +
        '<button type="button" class="btn btn--ghost" data-act="begin-rename">Rename</button>' +
        '<button type="button" class="btn btn--ghost" data-act="reset-draft" data-dirty-action' +
          (dirty ? '' : ' disabled') + '>Reset draft</button></div>';
  }
  if (eqEditor.editing.kind === 'preset') {
    return '<div class="form-actions">' +
        '<button type="button" class="btn btn--primary" data-act="begin-name">Save as new</button>' +
        '<button type="button" class="btn btn--ghost" data-act="reset-draft" data-dirty-action' + (dirty ? '' : ' disabled') + '>Reset draft</button></div>';
  }
  return '<div class="form-actions">' +
      '<button type="button" class="btn btn--primary" data-act="begin-name">Save profile</button>' +
      '<button type="button" class="btn btn--ghost" data-act="reset-draft" data-dirty-action' + (dirty ? '' : ' disabled') + '>Reset draft</button></div>';
}

function refreshDraftActionState() {
  var dirty = draftModified();
  el('view-body').querySelectorAll('[data-dirty-action]').forEach(function(btn) {
    btn.disabled = !dirty;
  });
}
function refreshActiveCount() {
  var e = el('active-count');
  if (e) e.textContent = activeCount() + ' active';
}
// During a drag the DOM is patched in place, so the <input> keeps focus. The visible
// thumb/fill is a separate element, so move it here too.
function positionThumb(input) {
  var min = parseFloat(input.min), max = parseFloat(input.max);
  if (!(max > min)) return;
  var pct = (clamp(parseFloat(input.value), min, max) - min) / (max - min) * 100;
  var wrap = input.parentNode, hit;
  if ((hit = wrap.querySelector('.vrange__thumb'))) hit.style.bottom = 'calc(' + pct + '% - 6px)';
  else if ((hit = wrap.querySelector('.range__thumb'))) hit.style.left = 'calc(' + pct + '% - 6px)';
  else if ((hit = wrap.querySelector('.range__fill'))) hit.style.width = pct + '%';
}

export {
  positionThumb,
  refreshActiveCount,
  refreshDraftActionState,
  render,
  renderDraft,
};
