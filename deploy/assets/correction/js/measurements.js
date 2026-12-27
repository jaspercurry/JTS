// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import { h, svg } from '/assets/shared/js/dom.js';
import { getJSON } from '/assets/shared/js/http.js';
import { cssColor, drawFrequencyChart } from './crossover/frequency-chart.js';
import { frequencyWindow } from './measurement-frequency-window.js';

const els = {
  runA: document.getElementById('measurement-run-a'),
  runB: document.getElementById('measurement-run-b'),
  runBSource: document.getElementById('measurement-run-b-source'),
  plot: document.getElementById('measurement-plot'),
  canvas: document.getElementById('measurement-chart'),
  status: document.getElementById('measurement-chart-status'),
  series: document.getElementById('measurement-series'),
  metadata: document.getElementById('measurement-metadata'),
};

const LINE_DASHES = [
  [],
  [2, 3],
  [7, 3],
  [7, 3, 2, 3],
  [12, 3],
  [12, 3, 2, 3],
  [12, 3, 2, 3, 2, 3],
];
const LINE_WIDTHS = [1.25, 2.25, 3.25];

// A chosen "None" sends this, so it wins over run A's comparand like a chosen run.
const NO_RUN_B = 'none';

let currentView = null;
let visibleSeries = new Set();
let resizeTimer = null;
// The viewer's run B: null until chosen, so B follows run A's comparand; '' is "None".
let chosenB = null;
const selectedRange = frequencyWindow(document.getElementById('measurement-frequency-window'), draw);

function seriesKey(run, series) {
  return `${run.slot}:${series.id}`;
}

function formatDate(value) {
  if (value == null || value === '') return 'Unknown time';
  const date = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
  return Number.isNaN(date.getTime()) ? 'Unknown time' : date.toLocaleString();
}

function optionLabel(run) {
  return `${formatDate(run.started_at)} · ${run.origin} ${run.name}`;
}

function fillRunPicker(select, catalog, selected, optional) {
  const options = optional ? [h('option', { value: '' }, 'None')] : [];
  for (const run of catalog) {
    options.push(h('option', { value: run.id }, optionLabel(run)));
  }
  select.replaceChildren(...options);
  select.value = selected || '';
}

function dataUrl(runA, runB) {
  const query = new URLSearchParams();
  if (runA) query.set('a', runA);
  if (runB != null) query.set('b', runB || NO_RUN_B);
  const suffix = query.toString();
  return suffix ? `data?${suffix}` : 'data';
}

function angleLabel(value) {
  if (typeof value !== 'number') return '';
  return value === 0 ? '0°' : `${value > 0 ? '+' : ''}${value}°`;
}

function runColor(run) {
  return run.slot === 'a'
    ? cssColor(els.canvas, '--measurement-run-a', '#4f5965')
    : cssColor(els.canvas, '--measurement-run-b', '#356c91');
}

// The first 21 curves each have their own dash and width, so the chart reads without color. Run B goes on where run A ends.
function lineStyle(run, seriesIndex) {
  const index = seriesIndex + (run.slot === 'b' ? currentView.runs[0].series.length : 0);
  const turn = Math.floor(index / LINE_DASHES.length);
  return { dash: LINE_DASHES[index % LINE_DASHES.length], lineWidth: LINE_WIDTHS[turn % LINE_WIDTHS.length] };
}

function seriesSwatch(run, index) {
  const { dash, lineWidth } = lineStyle(run, index);
  return svg('svg.measurement-series__swatch', {
    viewBox: '0 0 24 4',
    'aria-hidden': 'true',
  }, svg('line', {
    x1: 0, y1: 2, x2: 24, y2: 2,
    stroke: runColor(run),
    'stroke-width': lineWidth,
    'stroke-dasharray': dash.join(' '),
  }));
}

function curvesNotice(runs) {
  return runs
    .filter((run) => (run.metadata || {}).curves)
    .map((run) => `${run.label}: no curves were saved with its takes.`)
    .join(' ');
}

function draw() {
  if (!currentView) return;
  const chartSeries = [];
  for (const run of currentView.runs) {
    run.series.forEach((series, index) => {
      chartSeries.push({
        curve: series,
        color: runColor(run),
        alpha: 0.55,
        ...lineStyle(run, index),
        draw: visibleSeries.has(seriesKey(run, series)),
      });
    });
  }
  els.plot.hidden = !chartSeries.length;
  const visibleCount = chartSeries.filter((series) => series.draw).length;
  const range = selectedRange();
  const untrusted = chartSeries.some(({ curve, draw }) => draw &&
    curve.display.untrusted_intervals_hz.some(([lo, hi]) => hi > range[0] && lo < range[1]));
  const drew = drawFrequencyChart(els.canvas, {
    series: chartSeries,
    frequencyRangeHz: range,
    minSpanDb: 10,
    padDb: 1,
    theme: {
      grid: cssColor(els.canvas, '--border-strong', '#ccc'),
      text: cssColor(els.canvas, '--muted', '#888'),
      excluded: cssColor(els.canvas, '--muted', '#888'),
    },
  });
  const notice = curvesNotice(currentView.runs);
  const summary = drew
    ? `${visibleCount} of ${chartSeries.length} curves shown · relative to the stored reference frame${
      untrusted ? ' · shaded areas are untrusted' : ''
    }`
    : (chartSeries.length || !notice) && 'No visible response data in this frequency range. Select a curve or widen the range.';
  els.status.textContent = [summary, notice].filter(Boolean).join(' · ');
}

function renderSeriesControls() {
  const groups = currentView.runs.filter((run) => run.series.length).map((run) => {
    const controls = run.series.map((series, index) => {
      const key = seriesKey(run, series);
      const input = h('input', {
        type: 'checkbox',
        checked: visibleSeries.has(key),
        onchange: (event) => {
          if (event.currentTarget.checked) visibleSeries.add(key);
          else visibleSeries.delete(key);
          draw();
        },
      });
      const octave = series.smoothing_fractional_octave;
      return h('label.measurement-series__item', null,
        input,
        seriesSwatch(run, index),
        h('span', null, series.label),
        octave ? h('small', null, `1/${octave} octave`) : null,
      );
    });
    return h('fieldset.measurement-series__group', null,
      h('legend', null, run.label),
      controls,
    );
  });
  els.series.replaceChildren(...groups);
}

function detailRows(run) {
  const metadata = run.metadata || {};
  const angles = (metadata.angles_deg || []).map(angleLabel).join(', ') || 'Not recorded';
  const result = (metadata.adoption && metadata.adoption.outcome)
    || (metadata.verification && metadata.verification.spec)
    || run.state || 'Unknown';
  const storedFloor = metadata.trusted_floor_hz;
  const floor = Number(storedFloor);
  const graph = metadata.applied_graph_fingerprint || (metadata.graph_fingerprints || [])[0];
  const phases = (metadata.phases || []).map((phase) => String(phase).replaceAll('_', ' ')).join(', ');
  return [
    ['Captured', formatDate(run.started_at)],
    ['Result', String(result)],
    ['Type', String(run.measurement_family || 'speaker response').replaceAll('_', ' ')],
    ['Positions', String(metadata.position_count || 0)],
    ['Angles', angles],
    ['Phases', phases || 'Not recorded'],
    ['Trusted range', storedFloor != null && Number.isFinite(floor) ? `${Math.round(floor)} Hz–20 kHz` : 'Not recorded'],
    ['Graph', graph ? String(graph).slice(0, 12) : 'Not recorded'],
    ['Mic calibration', metadata.mic_calibration_id || 'Not recorded'],
  ];
}

function renderMetadata() {
  const cards = currentView.runs.map((run) => {
    const rows = detailRows(run).flatMap(([name, value]) => [
      h('dt', null, name), h('dd', null, value),
    ]);
    return h('section.info-card', null,
      h('p.eyebrow', null, run.label),
      h('h2.section__title', null, formatDate(run.started_at)),
      h('dl.deflist', null, rows),
    );
  });
  els.metadata.replaceChildren(...cards);
}

function clearView(message) {
  currentView = null;
  visibleSeries = new Set();
  els.series.replaceChildren();
  els.metadata.replaceChildren();
  els.plot.hidden = true;
  els.status.textContent = message;
}

function render(payload) {
  fillRunPicker(els.runA, payload.catalog, payload.selected.a, false);
  fillRunPicker(els.runB, payload.catalog, payload.selected.b, true);
  els.runBSource.hidden = payload.selected.b_source !== 'comparand';
  currentView = payload.view;
  visibleSeries = new Set();
  if (!currentView) {
    clearView('No saved speaker measurements are available yet.');
    return;
  }
  for (const run of currentView.runs) {
    for (const series of run.series) {
      if (series.visible_by_default) visibleSeries.add(seriesKey(run, series));
    }
  }
  renderSeriesControls();
  renderMetadata();
  draw();
}

function refusalName(body) {
  if (!body || !body.code) return '';
  const field = body.detail && body.detail.field;
  return ` (${field ? `${body.code}: ${field}` : body.code})`;
}

let loadSeq = 0;
async function load(runA = '', runB = null) {
  const seq = ++loadSeq;
  els.status.textContent = 'Loading measurements…';
  try {
    const view = await getJSON(dataUrl(runA, runB));
    if (seq === loadSeq) render(view);
  } catch (error) {
    if (seq !== loadSeq) return;
    clearView(error && error.message
      ? `${error.message}${refusalName(error.body)}` : 'The saved measurements could not be loaded.');
  }
}

els.runA.addEventListener('change', () => load(els.runA.value, chosenB));
els.runB.addEventListener('change', () => {
  chosenB = els.runB.value;
  load(els.runA.value, chosenB);
});
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(draw, 120);
});

load();
