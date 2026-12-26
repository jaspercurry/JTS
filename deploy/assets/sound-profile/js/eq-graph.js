// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The "Now playing" graph.
import {
  H,
  MAXDB,
  MINDB,
  W,
  drawArea,
  drawPath,
  gx,
  gy,
  padB,
  padL,
  padR,
  padT,
  setWidth,
  summedDbAt,
} from "/assets/sound-profile/js/eq-curve.js";
import {
  draftModified,
  normalizeProfile,
  responsePoints,
  selectedSavedEntry,
} from "/assets/sound-profile/js/eq-profile.js";
import { clamp, fmtDb } from "/assets/sound-profile/js/format.js";
import { el, eqEditor } from "/assets/sound-profile/js/state.js";

function liveProfile() {
  if (eqEditor.view === 'off') return null;
  if (eqEditor.view === 'saved') {
    var entry = selectedSavedEntry();
    return entry ? normalizeProfile(entry.profile) : null;
  }
  return eqEditor.draft;
}
function liveLabel() {
  if (eqEditor.view === 'off') return 'Bypass';
  if (eqEditor.view === 'saved') {
    var entry = selectedSavedEntry();
    return entry ? entry.name : 'No profile selected';
  }
  if (eqEditor.editing.kind === 'new') return 'New profile' + (draftModified() ? ' · edited' : '');
  var lead = eqEditor.editing.kind === 'preset' ? 'From preset: ' : 'Editing: ';
  return lead + eqEditor.editing.name + (draftModified() ? ' · edited' : '');
}

// One dot per band, sitting on the summed curve. Only the expanded band adds a frequency
// guide line (+ width shading for Peaking).
function drawBandMarkers(summed) {
  if (eqEditor.view !== 'draft' || eqEditor.mode !== 'peq') return '';
  var expandedBand = expandedPeqBandIndex();
  var html = '';
  (eqEditor.draft.parametric_bands || []).forEach(function(b, i) {
    if (!b || b.enabled === false) return;
    var sel = i === expandedBand;
    var fx = clamp(b.freq_hz, 20, 20000);
    var cx = gx(fx), cy = gy(clamp(summedDbAt(summed, fx), MINDB, MAXDB));
    if (sel) {
      if ((b.type || 'Peaking') === 'Peaking') {
        var q = Math.max(Number(b.q || 1), 0.2);
        var lo = gx(clamp(b.freq_hz / Math.pow(2, 1 / q), 20, 20000));
        var hi = gx(clamp(b.freq_hz * Math.pow(2, 1 / q), 20, 20000));
        html += '<rect class="band-width" x="' + Math.min(lo, hi).toFixed(1) +
                '" y="' + padT + '" width="' + Math.abs(hi - lo).toFixed(1) +
                '" height="' + (H - padB - padT) + '"></rect>';
      }
      html += '<line class="band-guide" x1="' + cx.toFixed(1) + '" x2="' + cx.toFixed(1) +
              '" y1="' + cy.toFixed(1) + '" y2="' + (H - padB) + '"></line>';
    }
    html += '<circle class="band-dot' + (sel ? ' selected' : '') + '" cx="' + cx.toFixed(1) +
            '" cy="' + cy.toFixed(1) + '" r="' + (sel ? 4.5 : 3.5) + '"></circle>';
  });
  return html;
}
function expandedPeqBandIndex() {
  if (eqEditor.view !== 'draft' || eqEditor.mode !== 'peq' || eqEditor.allCollapsed || eqEditor.activeBand < 0) return -1;
  return eqEditor.activeBand;
}
function renderGraph(points, enabled) {
  var svg = el('plot');
  if (!svg) return;
  svg.classList.toggle('off', !enabled);
  setWidth(svg.clientWidth || 620);  // 0 while the card is hidden
  svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
  var html = '';
  [-6, 0, 6].forEach(function(db) {
    html += '<line class="' + (db === 0 ? 'zero' : 'grid') + '" x1="' + padL + '" x2="' + (W - padR) +
            '" y1="' + gy(db).toFixed(1) + '" y2="' + gy(db).toFixed(1) + '"></line>';
    html += '<text x="6" y="' + (gy(db) + 3).toFixed(1) + '">' + fmtDb(db) + '</text>';
  });
  [20, 100, 1000, 10000, 20000].forEach(function(f) {
    html += '<line class="grid" y1="' + padT + '" y2="' + (H - padB) + '" x1="' + gx(f).toFixed(1) +
            '" x2="' + gx(f).toFixed(1) + '"></line>';
    html += '<text text-anchor="middle" x="' + gx(f).toFixed(1) + '" y="' + (H - 8) + '">' +
            (f >= 1000 ? (f / 1000) + 'k' : f) + '</text>';
  });
  if (enabled) {
    html += drawArea(points);
  }
  var curvePts = enabled
    ? points
    : [{freq_hz: 20, db: 0}, {freq_hz: 20000, db: 0}];
  html += drawPath(curvePts, 'curve');
  if (enabled) html += drawBandMarkers(curvePts);
  svg.innerHTML = html;
  var peak = points.reduce(function(m, p) { return Math.max(m, p.db); }, 0);
  var summary = el('plot-summary');
  if (summary) {
    summary.textContent = enabled
      ? 'EQ response preview. Peak boost ' + fmtDb(peak) + ' dB.'
      : 'EQ bypassed. Flat response.';
  }
}
function renderLiveGraph() {
  var profile = liveProfile();
  if (!el('live-label')) return;
  el('live-label').textContent = liveLabel();
  if (!profile) { renderGraph([], false); return; }
  renderGraph(responsePoints(profile), profile.enabled !== false);
}

export { renderLiveGraph };
