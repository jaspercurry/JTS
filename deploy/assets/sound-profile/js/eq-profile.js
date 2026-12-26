// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The EQ profile model: what a profile holds, the library, and its response curve.
import { advancedSpecs, pointsFor } from "/assets/sound-profile/js/eq-curve.js";
import { clamp, clone } from "/assets/sound-profile/js/format.js";
import { ACTIVE_GAIN_EPSILON_DB, eqEditor } from "/assets/sound-profile/js/state.js";

var DEFAULT_SAVED_ID = 'stock:flat';

function zeroSimple() {
  var out = {};
  eqEditor.limits.simple_bands.forEach(function(b) { out[b.field] = 0; });
  return out;
}
function flatProfile() {
  return {enabled: true, curve_id: 'flat',
          simple_eq: zeroSimple(), parametric_bands: [],
          profile_id: '', profile_name: ''};
}
function normalizeProfile(raw) {
  raw = raw || {};
  var simple = raw.simple_eq || {};
  var normSimple = {};
  eqEditor.limits.simple_bands.forEach(function(b) { normSimple[b.field] = Number(simple[b.field] || 0); });
  return {
    enabled: raw.enabled !== false,
    curve_id: raw.curve_id || 'flat',
    simple_eq: normSimple,
    parametric_bands: (raw.parametric_bands || []).map(function(b) {
      return {
        enabled: b.enabled !== false,
        type: b.type || b.biquad_type || 'Peaking',
        freq_hz: Number(b.freq_hz || b.freq || 1000),
        gain_db: Number(b.gain_db || b.gain || 0),
        q: Number(b.q || 1)
      };
    }),
    profile_id: raw.profile_id || '',
    profile_name: raw.profile_name || ''
  };
}
function profileKey(profile) {
  profile = normalizeProfile(profile);
  return JSON.stringify({
    enabled: profile.enabled, curve_id: profile.curve_id,
    simple_eq: profile.simple_eq, parametric_bands: profile.parametric_bands
  });
}
function entryById(id) {
  return eqEditor.library.find(function(e) { return e.id === id; }) || null;
}
function userEntries() { return eqEditor.library.filter(function(e) { return e.kind === 'custom'; }); }
function presetEntries() { return eqEditor.library.filter(function(e) { return e.kind === 'stock'; }); }
function fallbackSavedId() {
  if (entryById(DEFAULT_SAVED_ID)) return DEFAULT_SAVED_ID;
  return eqEditor.library.length ? eqEditor.library[0].id : null;
}
function selectedSavedEntry() {
  var entry = entryById(eqEditor.selectedId);
  if (entry) return entry;
  eqEditor.selectedId = fallbackSavedId();
  return eqEditor.selectedId ? entryById(eqEditor.selectedId) : null;
}
function selectedSavedProfile() {
  var entry = selectedSavedEntry();
  return entry ? withIdentity(normalizeProfile(entry.profile), entry.id, entry.name) : null;
}
function findIdFor(profile) {
  profile = normalizeProfile(profile);
  if (profile.profile_id && entryById(profile.profile_id)) return profile.profile_id;
  var key = profileKey(profile);
  var stock = eqEditor.library.find(function(e) { return e.kind === 'stock' && profileKey(e.profile) === key; });
  if (stock) return stock.id;
  var custom = eqEditor.library.find(function(e) { return e.kind === 'custom' && profileKey(e.profile) === key; });
  if (custom) return custom.id;
  return 'stock:' + (profile.curve_id || 'flat');
}
function sourceProfile() {
  if (eqEditor.editing.kind === 'new') return flatProfile();
  var entry = entryById(eqEditor.editing.id);
  return entry ? normalizeProfile(entry.profile) : flatProfile();
}
function draftModified() {
  return profileKey(eqEditor.draft) !== profileKey(sourceProfile());
}
function withIdentity(profile, id, name) {
  profile = clone(profile);
  profile.profile_id = id || '';
  profile.profile_name = name || '';
  return profile;
}
function previewFreqs() {
  var out = [];
  for (var i = 0; i <= 120; i += 1) {
    out.push(eqEditor.limits.min_freq_hz * Math.pow(eqEditor.limits.max_freq_hz / eqEditor.limits.min_freq_hz, i / 120));
  }
  return out;
}
// Cut filters (HP/LP) get a tighter Q ceiling — a high-Q cut is a big
// resonant boost at the corner. Mirrors CUT_MAX_Q in jasper/sound/profile.py.
function bandQMax(type) {
  return (type === 'Highpass' || type === 'Lowpass') ? eqEditor.limits.cut_max_q : eqEditor.limits.max_q;
}
function curveSpecs(profile) { return (eqEditor.curvesById[profile.curve_id] || {}).filters || []; }
function simpleSpecs(profile) {
  var simple = profile.simple_eq || {};
  return eqEditor.limits.simple_bands.map(function(b) {
    return {type: b.type, freq_hz: b.freq_hz, gain_db: simple[b.field] || 0,
            q: b.type === 'Peaking' ? 1.0 : undefined};
  });
}
function responsePoints(profile) {
  profile = normalizeProfile(profile);
  if (!profile.enabled) return [];
  var all = curveSpecs(profile).concat(simpleSpecs(profile), advancedSpecs(profile));
  return pointsFor(all, previewFreqs(), false);
}

// The Simple gains of a PEQ profile: the nearest band by log-frequency.
function nearestSimple(profile) {
  var simple = zeroSimple();
  eqEditor.limits.simple_bands.forEach(function(slot) {
    var nearest = null, best = 1.2;
    profile.parametric_bands.filter(function(b) { return b.enabled !== false; }).forEach(function(b) {
      var dist = Math.abs(Math.log(b.freq_hz / slot.freq_hz) / Math.log(2));
      if (dist < best) { best = dist; nearest = b; }
    });
    if (nearest) simple[slot.field] = clamp(nearest.gain_db, -eqEditor.limits.simple_gain_db, eqEditor.limits.simple_gain_db);
  });
  return simple;
}
function simpleAsBands(profile) {
  return eqEditor.limits.simple_bands.filter(function(s) {
    return Math.abs(profile.simple_eq[s.field] || 0) >= ACTIVE_GAIN_EPSILON_DB;
  }).map(function(s) {
    // Shelves ignore Q; a stable value keeps a converted band predictable if its type
    // changes.
    return {enabled: true, type: s.type, freq_hz: s.freq_hz,
            gain_db: profile.simple_eq[s.field], q: 1.0};
  });
}

export {
  bandQMax,
  draftModified,
  entryById,
  fallbackSavedId,
  findIdFor,
  flatProfile,
  nearestSimple,
  normalizeProfile,
  presetEntries,
  responsePoints,
  selectedSavedEntry,
  selectedSavedProfile,
  simpleAsBands,
  sourceProfile,
  userEntries,
  withIdentity,
  zeroSimple,
};
