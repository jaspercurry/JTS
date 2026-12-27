// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import { loadEsm, repoPath } from "./_loader.mjs";

let passed = 0;
function check(condition, message) {
  assert.ok(condition, message);
  passed += 1;
}

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.listeners = {};
    this.textContent = "";
    this.value = "";
    this.checked = false;
    this.style = {};
  }
  addEventListener(type, listener) {
    (this.listeners[type] = this.listeners[type] || []).push(listener);
  }
  async dispatch(type) {
    for (const listener of this.listeners[type] || []) {
      await listener({ currentTarget: this });
    }
  }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this[name] = value; }
}

function h(tag, props, ...children) {
  const element = new Element(tag.split(/[.#]/, 1)[0]);
  for (const [key, value] of Object.entries(props || {})) {
    if (key.startsWith("on") && typeof value === "function") {
      element.addEventListener(key.slice(2).toLowerCase(), value);
    } else {
      element[key] = value;
    }
  }
  element.children = children.flat(Infinity).filter((child) => child != null);
  return element;
}

function descendants(root, tag) {
  const found = [];
  for (const child of root.children || []) {
    if (child && child.tag === tag) found.push(child);
    if (child && typeof child === "object") found.push(...descendants(child, tag));
  }
  return found;
}

const elements = new Map([
  ["measurement-run-a", new Element("select")],
  ["measurement-run-b", new Element("select")],
  ["measurement-run-b-source", new Element("span")],
  ["measurement-plot", new Element("div")],
  ["measurement-chart", new Element("canvas")],
  ["measurement-chart-status", new Element("p")],
  ["measurement-series", new Element("div")],
  ["measurement-metadata", new Element("section")],
  ["measurement-frequency-window", new Element("div")],
]);
globalThis.document = { getElementById: (id) => elements.get(id) };
globalThis.window = { addEventListener() {} };

const responseSeries = (id, kind, visible, extra = {}) => ({
  id,
  label: id,
  kind,
  freqs_hz: [100, 1000, 10000],
  magnitude_db: [-25, -24, -26],
  reference_db: -24,
  display: { deviation_db: [-1, 0, -2], untrusted_intervals_hz: [[0, 200], [900, 1100]] },
  smoothing_fractional_octave: kind === "position" ? 6 : 3,
  visible_by_default: visible,
  ...extra,
});

function responseRun(slot, id) {
  return {
    slot,
    id,
    label: `Run ${slot.toUpperCase()}`,
    started_at: 1000,
    state: "applied",
    metadata: {
      position_count: 2,
      angles_deg: [0, 7, 14],
      trusted_floor_hz: 200,
      excluded_bands_hz: [[900, 1100]],
    },
    series: [
      responseSeries("0-deg", "measurement", true),
      responseSeries("7-deg", "measurement", false, { validity_floor_hz: 250 }),
      responseSeries("14-deg", "analysis", false, { validity_floor_hz: 250 }),
    ],
  };
}

function unbankedRun(slot, id) {
  return { ...responseRun(slot, id), series: [],
    metadata: { curves: { status: "unavailable", reason: "take_curves_not_banked" } } };
}

const catalog = [
  { id: "a", name: "a", origin: "live", started_at: 1000, state: "applied" },
  { id: "round:r3", name: "r3", origin: "banked", started_at: 900, state: "applied" },
];
let mode = "normal";
const requests = [];
let lateAnswer = null;
async function getJSON(url) {
  requests.push(url);
  if (lateAnswer) {
    const answer = lateAnswer;
    lateAnswer = null;
    return answer;
  }
  if (mode === "error") throw new Error("load failed");
  if (mode === "refused") {
    const refusal = new Error("A take in the measurement did not bank a field this view reads.");
    refusal.body = { code: "take_curves_not_banked", detail: { field: "pose_kind" } };
    throw refusal;
  }
  if (mode === "empty") {
    return { catalog: [], selected: { a: null, b: null }, view: null };
  }
  if (mode === "unbanked") {
    return { catalog, selected: { a: "a", b: null }, view: { runs: [unbankedRun("a", "a")] } };
  }
  if (mode === "many") {
    const runs = [["a", "a"], ["b", "round:r3"]].map(([slot, id]) => ({ ...responseRun(slot, id),
      series: Array.from({ length: 10 }, (_, index) => responseSeries(`curve-${index}`, "measurement", false)) }));
    return { catalog, selected: { a: "a", b: "round:r3" }, view: { runs } };
  }
  if (mode === "hidden-and-unbanked") {
    const hidden = responseRun("a", "a");
    hidden.series = hidden.series.map((series) => ({ ...series, visible_by_default: false }));
    return { catalog, selected: { a: "a", b: "round:r3" }, view: { runs: [hidden, unbankedRun("b", "round:r3")] } };
  }
  if (mode === "comparand" && !url.includes("b=")) {
    return { catalog, selected: { a: "a", b: "round:r3", b_source: "comparand" },
      view: { runs: [responseRun("a", "a"), responseRun("b", "round:r3")] } };
  }
  const withB = url.includes("b=") && !url.includes("b=none");
  return {
    catalog,
    selected: { a: "a", b: withB ? "round:r3" : null },
    view: { runs: withB ? [responseRun("a", "a"), responseRun("b", "b")] : [responseRun("a", "a")] },
  };
}

const chartPayloads = [];
function drawFrequencyChart(_canvas, payload) {
  chartPayloads.push(payload);
  return (payload.series || []).some((series) => series.draw !== false);
}

globalThis.__h = h;
globalThis.__svg = h;
globalThis.__getJSON = getJSON;
globalThis.__cssColor = (_canvas, _name, fallback) => fallback;
globalThis.__drawFrequencyChart = drawFrequencyChart;
const { FREQUENCY_SLIDER_STEPS, fmtFreq, freqToSlider, sliderToFreq } = await loadEsm(repoPath('deploy/assets/shared/js/frequency-scale.js'));
for (const [lo, hi] of [[20, 20000], [100, 1000]]) {
  for (const step of [0, 1, 250, 500, 750, 999, FREQUENCY_SLIDER_STEPS]) {
    assert.equal(freqToSlider(sliderToFreq(step, lo, hi), lo, hi), step);
  }
  assert.equal(sliderToFreq(-1, lo, hi), lo);
  assert.equal(sliderToFreq(FREQUENCY_SLIDER_STEPS + 1, lo, hi), hi);
}
globalThis.__FREQUENCY_SLIDER_STEPS = FREQUENCY_SLIDER_STEPS;
globalThis.__fmtFreq = fmtFreq;
globalThis.__sliderToFreq = sliderToFreq;
const { frequencyWindow } = await loadEsm(repoPath('deploy/assets/correction/js/measurement-frequency-window.js'), {
  stripImports: true,
  prelude: 'const h = globalThis.__h; const sliderToFreq = globalThis.__sliderToFreq; const FREQUENCY_SLIDER_STEPS = globalThis.__FREQUENCY_SLIDER_STEPS; const fmtFreq = globalThis.__fmtFreq;\n',
});
globalThis.__frequencyWindow = frequencyWindow;

await loadEsm(repoPath("deploy/assets/correction/js/measurements.js"), {
  stripImports: true,
  guardNoImports: true,
  prelude: [
    "const h = globalThis.__h;",
    "const svg = globalThis.__svg;",
    "const getJSON = globalThis.__getJSON;",
    "const cssColor = globalThis.__cssColor;",
    "const drawFrequencyChart = globalThis.__drawFrequencyChart;",
    "const frequencyWindow = globalThis.__frequencyWindow;",
  ].join(" ") + "\n",
});
await new Promise((resolve) => setImmediate(resolve));

check(requests[0] === "data", "initial load uses the local read-only data route");
check(
  elements.get("measurement-run-a").value === "a" &&
  elements.get("measurement-run-b").value === "",
  "initial selection is run A with no run B",
);
check(
  descendants(elements.get("measurement-run-a"), "option")
    .map((option) => option.children[0]).join("|").includes("banked r3"),
  "the picker says which entries are banked rounds",
);
let chart = chartPayloads.at(-1);
assert.deepEqual(chart.frequencyRangeHz, [20, 20000]);
const rangeControls = elements.get('measurement-frequency-window');
const [lower, upper] = descendants(rangeControls, 'input');
const resetRange = descendants(rangeControls, 'button')[0];
const requestCount = requests.length;
for (const [control, value, expected] of [
  [lower, 500, [632.5, 20000]],
  [upper, 900, [632.5, 10023.7]],
  [lower, 1000, [9954.7, 10023.7]],
  [upper, 0, [9954.7, 10023.7]],
]) {
  control.value = value;
  await control.dispatch('input');
  assert.deepEqual(chartPayloads.at(-1).frequencyRangeHz, expected);
}
check(requests.length === requestCount, 'moving the range redraws without fetching measurements');
await resetRange.dispatch('click');
assert.deepEqual(chartPayloads.at(-1).frequencyRangeHz, [20, 20000]);
check(resetRange.disabled, 'reset restores the full frequency range');
check(
  chart.series.map((series) => series.draw).join(",") === "true,false,false",
  "only the curve the run marks visible is drawn by default",
);
check(
  JSON.stringify(chart.series[0].curve.display.untrusted_intervals_hz) === "[[0,200],[900,1100]]",
  "the trusted floor and stored exclusions reach the chart",
);

const inputs = descendants(elements.get("measurement-series"), "input");
inputs[1].checked = true;
await inputs[1].dispatch("change");
chart = chartPayloads.at(-1);
check(
  chart.series[1].draw === true &&
  chart.series[1].curve.display.deviation_db[0] === -1,
  "revealing a position preserves its prepared display values",
);

mode = "comparand";
await elements.get("measurement-run-a").dispatch("change");
await elements.get("measurement-run-a").dispatch("change");
check(
  requests.at(-1) === "data?a=a" &&
  elements.get("measurement-run-b").value === "round:r3" &&
  elements.get("measurement-run-b-source").hidden === false,
  "until one is chosen, run B follows run A and is labelled as the comparand",
);
elements.get("measurement-run-b").value = "";
await elements.get("measurement-run-b").dispatch("change");
await elements.get("measurement-run-a").dispatch("change");
check(
  requests.at(-1) === "data?a=a&b=none" &&
  elements.get("measurement-run-b").value === "" &&
  elements.get("measurement-run-b-source").hidden === true,
  "a chosen None keeps run B empty when run A changes",
);
mode = "normal";

elements.get("measurement-run-b").value = "round:r3";
lower.value = 500;
await lower.dispatch('input');
await elements.get("measurement-run-b").dispatch("change");
chart = chartPayloads.at(-1);
assert.deepEqual(chart.frequencyRangeHz, [632.5, 20000]);
check(
  requests.at(-1) === "data?a=a&b=round%3Ar3" && chart.series.length === 6,
  "selecting a banked round as run B loads and draws the A/B view",
);

mode = "many";
await elements.get("measurement-run-a").dispatch("change");
const styles = chartPayloads.at(-1).series.map(({ dash, lineWidth }) => `${dash.join(" ")}|${lineWidth}`);
check(styles.length === 20 && new Set(styles).size === 20, "each curve of the chart has its own line style, without color");
assert.deepEqual(
  descendants(elements.get("measurement-series"), "line")
    .map((line) => `${line["stroke-dasharray"]}|${line["stroke-width"]}`),
  styles,
  "each control shows the line style of its curve",
);

mode = "unbanked";
await elements.get("measurement-run-a").dispatch("change");
check(
  elements.get("measurement-plot").hidden === true &&
  elements.get("measurement-chart-status").textContent !== "",
  "a measurement whose takes banked no curves says so and shows no empty chart",
);

mode = "hidden-and-unbanked";
await elements.get("measurement-run-a").dispatch("change");
check(
  elements.get("measurement-plot").hidden === false &&
  elements.get("measurement-chart-status").textContent.includes("Select a curve"),
  "a run with hidden curves keeps its chart and its hint beside another run's missing curves",
);

mode = "empty";
await elements.get("measurement-run-a").dispatch("change");
check(
  elements.get("measurement-chart-status").textContent.includes("No saved") &&
  elements.get("measurement-plot").hidden === true,
  "empty results hide the stale chart",
);

mode = "error";
await elements.get("measurement-run-a").dispatch("change");
check(
  elements.get("measurement-chart-status").textContent === "load failed" &&
  elements.get("measurement-plot").hidden === true,
  "load failures hide the stale chart and show the error",
);

mode = "refused";
await elements.get("measurement-run-a").dispatch("change");
check(
  elements.get("measurement-chart-status").textContent.includes("take_curves_not_banked") &&
  elements.get("measurement-chart-status").textContent.includes("pose_kind"),
  "a named refusal shows its code and the field it names",
);

mode = "normal";
for (const end of [
  (resolve) => resolve({ catalog: [], selected: { a: null, b: null }, view: null }),
  (_resolve, reject) => reject(new Error("load failed")),
]) {
  let settle;
  lateAnswer = new Promise((...ends) => { settle = ends; });
  const older = elements.get("measurement-run-a").dispatch("change");
  await elements.get("measurement-run-a").dispatch("change");
  const shown = chartPayloads.length;
  end(...settle);
  await older;
  check(
    chartPayloads.length === shown && elements.get("measurement-plot").hidden === false,
    "a late answer of an older pick does not replace the newer one",
  );
}

console.log(JSON.stringify({ ok: true, passed }));
