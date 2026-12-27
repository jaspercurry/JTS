// SPDX-FileCopyrightText: 2026 Jasper Curry
// SPDX-License-Identifier: Apache-2.0

import { h, holdInput, redraw } from '/assets/shared/js/dom.js';
import { getJSON, postJSON } from '/assets/shared/js/http.js';
import { copyText } from '/assets/shared/js/copy.js';
import { fmtFreq } from '/assets/shared/js/frequency-scale.js';
import { jtsConfirm } from '/assets/shared/js/dialog.js';
import { badge } from '/assets/shared/js/ui.js';

const root = document.getElementById('view-body');
const status = document.getElementById('status');
let view, layout, inputs, manual, driverStyles, geometry, layoutEditor, customEditor, customFrom, loaded, busy = false;
const LAYOUT = 'Save custom layout', OUTPUTS = 'Save layout', RESEARCH = 'Load values', SETTINGS = 'Save custom settings';
const CROSSOVER = 'crossover';
// What a person typed into an editor or chose on the layout card, by the button that stores it. It stays until
// that button did.
const typed = new Map();

// The issues and the notes of an answer show in a card that can be closed.
function adopt(next, keepOpen = view?.stage === next.stage && !next.issues.length && !next.draft.targets.some(target => target.note)) {
  const placement = view ? openEdits(placementKeys()) : {};
  const chosen = typed.has(OUTPUTS) && layout;
  view = next;
  layout = structuredClone(view.layout);
  inputs = structuredClone(view.draft.operator_inputs);
  inputs.target_models = Object.fromEntries(view.draft.targets.map(t => [t.target_id, t.model]));
  driverStyles = Object.fromEntries(view.draft.targets.filter(t => t.role === 'tweeter').map(t => [t.target_id, t.driver_style || '']));
  if (chosen) {
    Object.assign(layout, { choices: chosen.choices, topology: chosen.topology });
    layoutDriverTypes(driverStyles);
  }
  manual = structuredClone(view.draft.manual_settings);
  manual.drivers ||= [];
  manual.crossover_candidates ||= [];
  view.draft.targets.forEach(driverEdits);
  loaded = cardDetails();
  typed.delete(SETTINGS);
  typed.delete(CROSSOVER);
  geometry = { ...shownGeometry(), ...placement };
  render(keepOpen);
}

function message(text, error = false) {
  status.textContent = text;
  status.className = 'status-line' + (error ? ' status-line--err' : '');
}

async function run(operation, success = '') {
  if (busy) return;
  busy = true;
  message('Working…');
  try {
    const response = await holdInput(root, operation);
    if (response.setup) adopt(response.setup);
    const outcome = response.result?.save || response.result?.reset;
    message(outcome?.message || success, outcome?.status === 'needs_attention');
    return response;
  } catch (error) {
    message(error.message || 'The operation failed. Please try again.', true);
  } finally {
    busy = false;
  }
}

function button(label, action, primary = false) {
  return h('button', { type: 'button', className: 'btn' + (primary ? ' btn--primary' : ''), onclick: action }, label);
}

function field(label, value, change, { type = 'text', options, placeholder = '' } = {}) {
  const control = options
    ? h('select', { onchange: e => change(e.target.value) }, options.map(option =>
      h('option', { value: option.value, selected: String(option.value) === String(value) }, option.label)))
    : h('input', { type, value: value ?? '', placeholder, step: type === 'number' ? 'any' : undefined,
      oninput: e => change(type === 'number' && e.target.value !== '' ? Number(e.target.value) : e.target.value) });
  return h('div.field', {}, h('label', {}, label, control));
}

function section(title, open, ...body) {
  return h('details.disclosure', { open },
    h('summary', {}, title), h('div.disclosure__body.speaker-section', {}, ...body));
}

function edit(object, path, value) {
  const keys = path.split('.');
  const key = keys.pop();
  const parent = keys.reduce((record, part) => record[part] ||= {}, object);
  if (value === '') delete parent[key];
  else parent[key] = value;
}

const SAME_AS_FRONT = 'Same as the front woofer';
// The parts of a driver's row that belong to the cabinet and not to the driver in it.
const CABINET = ['target_id', 'role', 'cabinet', 'installation'];

// One entry for each output. A card holds both sides of a pair, and a rear woofer without a model or an
// enclosure gets those of the front woofer.
function cardDetails() {
  const models = { ...inputs.target_models }, styles = { ...driverStyles };
  const rows = Object.fromEntries(structuredClone(manual.drivers).map(row => [row.target_id, row]));
  for (const { target_id: id, same_as: card, front } of view.draft.targets) {
    if (card) {
      models[id] = models[card];
      if (card in styles) styles[id] = styles[card];
      rows[id] = { ...rows[card], target_id: id };
    } else if (front) {
      models[id] ||= models[front];
      const enclosure = rows[id].cabinet?.enclosure_kind || rows[front]?.cabinet?.enclosure_kind;
      if (enclosure) edit(rows[id], 'cabinet.enclosure_kind', enclosure);
    }
  }
  return { operator_inputs: { ...inputs, target_models: models }, manual_settings: { ...manual, drivers: Object.values(rows) }, driver_styles: styles };
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const modelKey = model => (model || '').trim().split(/\s+/).join(' ').toLowerCase();
const place = id => id.slice(id.indexOf(':') + 1);

// The outputs that get another driver than the loaded one. Another layout gives an output another id, so a driver
// without a loaded name is looked up by its role.
function newDrivers() {
  const before = loaded.operator_inputs.target_models, stored = Object.entries(view.draft.operator_inputs.target_models || {});
  return Object.entries(cardDetails().operator_inputs.target_models).filter(([id, now]) => before[id] ? modelKey(now) !== modelKey(before[id]) :
    !stored.some(([other, model]) => place(other) === place(id) && modelKey(model) === modelKey(now))).map(([id]) => id);
}

// What a save posts. A new driver takes no value that this page loaded for the old one. The save drops them too
// (`replaced_driver.py`), but after a lost answer it gets them again, together with a model that it knows by then.
function driverDetails(custom) {
  const details = cardDetails(), fresh = newDrivers(), old = loaded.manual_settings;
  const settings = custom || details.manual_settings;
  if (!fresh.length) return { ...details, manual_settings: settings };
  const drivers = (settings.drivers || []).map(row => {
    if (!fresh.includes(row.target_id)) return row;
    const was = old.drivers.find(other => other.target_id === row.target_id);
    const kept = Object.fromEntries(Object.entries(row).filter(([key, value]) => CABINET.includes(key) || !same(value, was[key])));
    // A resistor pad is refused without the impedance, and a slope or a protective high-pass without the minimum.
    if (kept.pad?.series_ohm) kept.nominal_impedance_ohm = row.nominal_impedance_ohm;
    if ('recommended_highpass_hz' in row && !('recommended_highpass_hz' in kept)) {
      delete kept.recommended_highpass_slope_db_per_octave;
      delete kept.required_protection_filters;
    }
    return kept;
  });
  const crossover_candidates = (settings.crossover_candidates || []).filter(row =>
    !(row.between_roles || []).some(role => fresh.some(id => place(id) === role)) || !old.crossover_candidates.some(other => same(other, row)));
  return { ...details, manual_settings: { ...settings, drivers, crossover_candidates } };
}

function driverEdits(target) {
  let driver = manual.drivers.find(item => item.target_id === target.target_id);
  if (!driver) {
    driver = { target_id: target.target_id, role: target.role };
    manual.drivers.push(driver);
  }
  return driver;
}

async function changeLayout(key, value) {
  const response = await run(() => postJSON('./setup/layout', { ...layout.choices, [key]: value }));
  if (response) {
    layout = response.layout;
    typed.set(OUTPUTS, true);
  }
  render();
}

// “Save layout” posts the driver types too.
function layoutDriverTypes(styles) {
  for (const { id, channels } of layout.topology.speaker_groups) for (const channel of channels) {
    const type = styles[`${id}:tweeter`];
    if (channel.role === 'tweeter' && type !== undefined) channel.driver_style = type || null;
  }
}

function textEditor(name, value, label, rows = 12) {
  return h('textarea', { rows, value: typed.get(name) ?? value, 'aria-label': label,
    oninput: event => { typed.set(name, event.target.value); } });
}

async function storeText(name, path, body) {
  const response = await postJSON(path, body);
  typed.delete(name);
  return response;
}

// These would replace the values that the custom settings were typed from.
function customSettingsWait() {
  if (typed.has(SETTINGS)) message('The custom settings have changes. Press “Save custom settings” first.', true);
  return typed.has(SETTINGS);
}

const detailsChanged = () => !same(cardDetails(), loaded) || edited(view.geometry.cabinet_fields).length > 0;

// An import and an apply use the stored details, so what a person typed is stored first. A page without an edit
// posts nothing: a tune can store a measured crossover while the page is open.
const storeEdits = async () => detailsChanged() ? postDetails() : null;
const needsAttention = response => response?.result?.save?.status === 'needs_attention';

async function saveLayout(label, operation) {
  if (customSettingsWait()) return;
  if (detailsChanged() && !await jtsConfirm('The driver details have changes that are not saved. This save removes them.',
    { title: `${label}?`, confirmLabel: label, danger: true })) return;
  return run(async () => {
    const response = await operation();
    typed.delete(OUTPUTS);
    return response;
  }, 'Layout saved.');
}

const layoutText = () => JSON.stringify(layout.topology, null, 2);

function layoutCard() {
  const choices = layout.choices;
  layoutEditor = textEditor(LAYOUT, layoutText(), 'Custom output layout');
  return section('1. Speaker layout', view.stage === 'layout' || typed.has(OUTPUTS) || typed.has(LAYOUT),
    view.stage === 'layout' && issueLines(),
    field('Speaker type', choices.crossover, value => changeLayout('crossover', value), { options: [
      { value: 'passive', label: 'Normal speaker — a finished speaker, passive or powered. JTS sends it the whole signal.' },
      { value: 'active', label: 'Active speaker — JTS is the crossover. One amplifier channel for each driver.' }] }),
    choices.crossover === 'active' && field('Amplifier channels per speaker', choices.channels,
      value => changeLayout('channels', Number(value)), { options: [
        { value: 2, label: 'Two' }, { value: 3, label: 'Three' }] }),
    choices.crossover === 'active' && choices.channels === 3 && field('Driver arrangement', choices.cardioid,
      value => changeLayout('cardioid', value === 'true'), { options: [
        { value: false, label: 'Woofer, midrange, tweeter — plays on its declared crossover. Tuning is not built yet.' },
        { value: true, label: 'Front woofer, tweeter, rear woofer (cardioid)' }] }),
    field('Speakers', choices.layout, value => changeLayout('layout', value), { options: [
      { value: 'mono', label: 'One mono speaker' }, { value: 'stereo', label: 'Stereo pair on this device' }] }),
    layout.topology.speaker_groups.map(group => h('fieldset', {}, h('legend', {}, group.label),
      group.channels.map(channel => h('div.speaker-driver', {},
        field(channel.output_variant === 'rear' ? 'Rear woofer output' : `${channel.role.replaceAll('_', ' ')} output`,
          channel.physical_output_index, value => {
            channel.physical_output_index = Number(value);
            typed.set(OUTPUTS, true);
          }, { options: layout.outputs }))))),
    h('details', { open: typed.has(LAYOUT) }, h('summary', {}, 'Custom output layout'), layoutEditor,
      button(LAYOUT, () => saveLayout(LAYOUT, () => storeText(LAYOUT, './setup/save-layout', { output_topology: JSON.parse(layoutEditor.value) })))),
    button(OUTPUTS, () => saveLayout(OUTPUTS, async () => {
      if (!layout.topology.speaker_groups.length) {
        const response = await postJSON('./setup/layout', layout.choices);
        layout = response.layout;
      }
      return postJSON('./setup/save-layout', { output_topology: layout.topology });
    }), true));
}

// crossover_preview warns when a proposed crossover sits above this ceiling (#4990).
function usableRange(target, driver) {
  const custom = driver.usable_frequency_range_hz;
  const range = custom || target.values.usable_frequency_range_hz;
  return h('dl.deflist', {}, h('dt', {}, 'Usable range'), h('dd', {}, Array.isArray(range)
    ? `${fmtFreq(range[0])} – ${fmtFreq(range[1])} (${custom ? 'custom' : 'research'})` : 'Not specified'));
}

function driverCard(target) {
  const driver = driverEdits(target);
  const pad = driver.pad || { kind: 'none' }, { labels } = view.draft;
  return h('fieldset', {}, h('legend', {}, target.label), target.note && h('p.form-hint', {}, target.note),
    field(labels.model, inputs.target_models[target.target_id], value => { inputs.target_models[target.target_id] = value; },
      { placeholder: target.front ? SAME_AS_FRONT : '' }),
    target.role === 'tweeter' && field('High-frequency driver type', driverStyles[target.target_id],
      value => { driverStyles[target.target_id] = value; render(); }, { options: [
        { value: '', label: 'Choose a type' }, ...layout.driver_styles] }),
    target.role !== 'tweeter' && field('Enclosure', driver.cabinet?.enclosure_kind || (target.front ? '' : 'unknown'),
      value => { edit(driver, 'cabinet.enclosure_kind', value); render(); },
      { options: [...(target.front ? [{ value: '', label: SAME_AS_FRONT }] : []), ...view.draft.enclosures] }),
    driverStyles[target.target_id] === 'compression_driver' && field('Horn or waveguide (if known)', driver.installation?.horn_model,
      value => edit(driver, 'installation.horn_model', value)),
    field('Resistor or L-pad', pad.kind, value => { driver.pad = { kind: value }; render(); }, { options: view.draft.pads }),
    pad.kind !== 'none' && field(labels.nominal_impedance_ohm, driver.nominal_impedance_ohm,
      value => edit(driver, 'nominal_impedance_ohm', value), { type: 'number' }),
    ['series_resistor', 'l_pad'].includes(pad.kind) && field(labels.series_ohm, pad.series_ohm,
      value => edit(driver, 'pad.series_ohm', value), { type: 'number' }),
    pad.kind === 'l_pad' && field(labels.shunt_ohm, pad.shunt_ohm,
      value => edit(driver, 'pad.shunt_ohm', value), { type: 'number' }),
    pad.kind === 'direct_db' && field(labels.attenuation_db, pad.attenuation_db,
      // A pad only makes a driver quieter: 6 and -6 are one fact.
      value => edit(driver, 'pad.attenuation_db', value === '' ? value : -Math.abs(value)), { type: 'number' }),
    h('details', {}, h('summary', {}, 'More driver details'), usableRange(target, driver),
      Object.entries(view.draft.installation_fields).filter(([key, spec]) => key !== 'horn_model' &&
        (!spec.enclosure || spec.enclosure === driver.cabinet?.enclosure_kind)).map(([key, spec]) =>
        field(spec.label, driver.installation?.[key], value => edit(driver, `installation.${key}`, value), { type: spec.type })),
      Object.entries(view.draft.driver_fields).map(([key, label]) => field(label, driver[key], value => {
        edit(driver, key, value);
        if (key === 'gain_offset_db') delete driver.gain_offset_db_provenance;
      }, { type: 'number', placeholder: target.values[key] == null ? 'Not specified' : `Researched: ${target.values[key]}` }))));
}

const sameRoles = (row, roles) => [...row.between_roles].sort().join() === [...roles].sort().join();

// A typed corner keeps the slope, the type and the polarities of its row. Without one, the researched row applies.
function crossoverFields() {
  const { labels, resolved, researched_crossovers: researched } = view.draft;
  const pairs = new Map(view.base_preview.crossovers.map(crossover => [crossover.between_roles.join(' / '), crossover]));
  return [...pairs].map(([name, { between_roles, filter_type, slope_db_per_octave }]) => {
    const find = rows => rows.find(row => sameRoles(row, between_roles));
    const hz = find(researched)?.frequency_hz;
    return field(`${labels.frequency_hz}: ${name}`, find(manual.crossover_candidates)?.frequency_hz, value => {
      manual.crossover_candidates = [...manual.crossover_candidates.filter(row => !sameRoles(row, between_roles)),
        ...(value === '' ? [] : [{ between_roles, ...find(resolved.crossover_candidates), filter_type, slope_db_per_octave, frequency_hz: value }])];
      typed.set(CROSSOVER, true);
    }, { type: 'number', placeholder: hz == null ? 'Not specified' : `Researched: ${hz}` });
  });
}

const TOE_IN = 'Toe-in is 0 when the speaker faces straight out from the wall.';

// The page shows the cabinet in millimetres; the speaker stores metres.
const inMillimetres = (key, value) => typeof value === 'number' && view.geometry.millimetre_fields.includes(key);
const shown = (key, value) => inMillimetres(key, value) ? Math.round(value * 1e4) / 10 : value;
const shownGeometry = () => Object.fromEntries(Object.entries(view.geometry.values).map(([key, value]) => [key, shown(key, value)]));
const edited = keys => keys.filter(key => geometry[key] !== shown(key, view.geometry.values[key]));
const openEdits = keys => Object.fromEntries(edited(keys).map(key => [key, geometry[key]]));
// The cabinet is stored with the driver details.
const placementKeys = () => Object.keys(view.geometry.fields).filter(key => !view.geometry.cabinet_fields.includes(key));

function geometryFields(keys) {
  return keys.map(key => field(view.geometry.fields[key], geometry[key], value => edit(geometry, key, value), { type: 'number' }));
}

// The fields a person changed; the server keeps the others, which an assistant can store while the page is open.
function geometryEdits(keys) {
  return Object.fromEntries(edited(keys).map(key => [key, inMillimetres(key, geometry[key]) ? geometry[key] / 1000 : geometry[key] ?? null]));
}

const cabinetCard = () => h('fieldset', {}, h('legend', {}, 'Cabinet'),
  view.geometry.issue && h('p.form-hint', {}, view.geometry.issue.message),
  h('p.form-hint', {}, 'JTS computes the cardioid from the outside sizes. No microphone is necessary. ' + TOE_IN),
  geometryFields(view.geometry.cabinet_fields));

const issueLines = () => view.issues.map(issue => h('p.form-hint', {}, issue.message));
// In use, the issues are what a measurement run refuses; its refusal links to this card.
const detailsIssues = () => ['details', 'tune'].includes(view.stage);

async function postDetails(custom) {
  const sizes = geometryEdits(view.geometry.cabinet_fields);
  if (Object.keys(sizes).length) await postJSON('./setup/geometry', sizes);
  const details = driverDetails(custom), settings = details.manual_settings;
  settings.crossover_candidates ||= [];
  // Without the list the speaker keeps its own. A list that was sent goes again until an answer comes.
  if (!same(settings.crossover_candidates, loaded.manual_settings.crossover_candidates)) typed.set(CROSSOVER, true);
  if (!typed.has(CROSSOVER)) delete settings.crossover_candidates;
  return postJSON('./setup/details', details);
}

function detailsCard() {
  const cabinet = view.geometry.cabinet_fields;
  const card = section('2. Driver details',
    globalThis.location?.hash === '#driver-safety-issues' || view.stage === 'details' || (detailsIssues() && view.issues.length > 0) || view.draft.targets.some(target => target.note),
    detailsIssues() && issueLines(),
    view.draft.targets.filter(target => !target.same_as).map(driverCard),
    field(view.draft.labels.driver_spacing_mm, manual.driver_spacing_mm,
      value => edit(manual, 'driver_spacing_mm', value), { type: 'number' }),
    crossoverFields(),
    cabinet.length > 0 && cabinetCard(),
    field(view.draft.labels.notes, inputs.notes, value => { inputs.notes = value; }),
    button('Save details', () => customSettingsWait() || run(postDetails, same(driverDetails(), cardDetails()) ? 'Details saved.' :
      'Details saved. The values of the old driver were removed.'), true));
  card.id = 'driver-safety-issues';
  card.addEventListener('input', () => { if (!typed.has(SETTINGS)) customEditor.value = customFrom = manualText(); });
  return card;
}

function promptCopy(getPrompt) {
  const copy = button('Copy prompt', async () => {
    const response = await run(getPrompt);
    if (!response?.prompt) return;
    const text = h('textarea.sr-only', { value: response.prompt, readOnly: true, 'aria-hidden': 'true' });
    document.body.appendChild(text);
    let ok;
    try {
      ok = await copyText(text);
    } finally {
      text.remove();
      copy.focus({ preventScroll: true });
    }
    holder.replaceChildren(copy);
    if (!ok) {
      text.className = '';
      text.removeAttribute('aria-hidden');
      text.setAttribute('aria-label', 'Prompt');
      holder.appendChild(text);
      text.select();
    }
    message(ok ? 'Prompt copied.' : 'Select and copy the prompt below.', !ok);
  });
  const holder = h('div', {}, copy);
  return holder;
}

function researchForm() {
  const input = Object.assign(textEditor(RESEARCH, '', 'Paste research result', 6), { placeholder: 'Paste the JSON result here' });
  return h('div', {}, h('p', {}, 'Copy the prompt into your research assistant, then paste its result below.'),
    promptCopy(() => ({ prompt: view.draft.prompt })), input,
    button(RESEARCH, async () => {
      if (customSettingsWait()) return;
      const replaced = newDrivers().length > 0;
      let saved;
      const answer = await run(async () => {
        saved = await storeEdits();
        if (needsAttention(saved)) return saved;
        if (saved && !replaced) {
          // Without a new render: a refused import leaves the pasted text where it is.
          const { prompt, resolved, researched_crossovers } = saved.setup.draft;
          Object.assign(view.draft, { prompt, resolved, researched_crossovers });
          view.geometry = saved.setup.geometry;
          view.base_preview = saved.setup.base_preview;
          loaded = cardDetails();
          layoutDriverTypes(loaded.driver_styles);
          if (!typed.has(LAYOUT)) layoutEditor.value = layoutText();
        }
        return storeText(RESEARCH, './setup/research', { text: input.value });
      }, 'Starting values loaded.');
      // The fields must not show the values of a driver that is gone.
      if (saved && replaced && !answer) adopt(saved.setup);
    }, true));
}

function cardioidLine() {
  const { applied, declared } = view.cardioid;
  const typeSizes = `type ${declared.missing.join(', ') || 'the cabinet sizes again'} in “2. Driver details” and press “Save details”.`;
  // “Save to speaker” removes the measured layers (#5925).
  const keep = view.stage === 'tune' && view.programs.some(program => program.applied && program.id !== 'rear') &&
    `Copy the “${view.programs.find(program => program.id === 'rear').title}” prompt: the assistant computes it from the cabinet sizes and keeps your other corrections.`;
  if (view.stage === 'tune' && applied.on) {
    return 'The cardioid is ON.' +
      (applied.source === 'geometry' ? ' JTS computed it from the cabinet sizes. It is not measured.' : '') +
      (applied.source === 'measured' ? ' It uses a measurement of this cabinet.' : '') +
      (!declared.on ? ` “Save to speaker” would turn it off now. To keep it on, first ${typeSizes}` :
        applied.stale ? ` The cabinet sizes changed after that. ${keep || '“Save to speaker” computes it again.'}` : '');
  }
  return 'The cardioid is OFF. The rear woofer is muted. ' + (declared.on
    ? keep || '“Save to speaker” turns it on. JTS computes it from the cabinet sizes. It is not measured.'
    : `To turn it on, ${typeSizes} ${keep || 'Then use “Save to speaker”.'}`);
}

// The two sides of a pair share a crossover: each line shows once.
function crossoverLines() {
  return new Set(view.base_preview.crossovers.flatMap(c => [
    `${(c.between_roles || []).join(' / ')}: ${c.proposed_frequency_hz ?? '—'} Hz`,
    ...c.issues.filter(issue => issue.code !== 'crossover_candidate_low_confidence').map(issue => issue.message)]));
}

function baseSummary() {
  return h('div', {},
    [...crossoverLines()].map(line => h('p', {}, line)),
    view.base_preview.trims.map(trim => h('p', {}, `${trim.role}: ${trim.gain_db} dB · ${trim.source}`)),
    view.stage === 'apply' && view.cardioid && h('p', {}, cardioidLine()));
}

const manualText = () => JSON.stringify(driverDetails().manual_settings, null, 2);

function advancedSettings() {
  customEditor = textEditor(SETTINGS, manualText(), 'Custom driver and crossover settings');
  if (!typed.has(SETTINGS)) customFrom = manualText();
  return h('details', { open: typed.has(SETTINGS) }, h('summary', {}, 'Details and custom settings'),
    h('p.form-hint', {}, 'Blank driver fields use research. Custom values take priority. Remove a custom value to use research again.'),
    h('details', {}, h('summary', {}, 'All resolved values'), h('pre', {}, JSON.stringify(view.draft.resolved, null, 2))),
    customEditor, button(SETTINGS, async () => {
      if (typed.has(SETTINGS) && manualText() !== customFrom && !await jtsConfirm('The driver cards changed after you started to type here. This save removes those changes.',
        { title: `${SETTINGS}?`, confirmLabel: SETTINGS, danger: true })) return;
      return run(() => postDetails(JSON.parse(customEditor.value)), 'Custom settings saved.');
    }));
}

function startingCard() {
  return section('3. Starting configuration', ['research', 'apply'].includes(view.stage) || typed.has(RESEARCH),
    !view.draft.prompt ? h('p', {}, 'Save the driver model names to prepare the research prompt.') :
      view.stage === 'research' ? researchForm() : h('details', { open: typed.has(RESEARCH) }, h('summary', {}, 'Research driver values'), researchForm()),
    ['apply', 'tune'].includes(view.stage) && baseSummary(),
    !detailsIssues() && issueLines(),
    advancedSettings(),
    ['apply', 'tune'].includes(view.stage) && button('Save to speaker', () =>
      applySetup('Save to speaker', 'Base setup is active.', () => ' The speaker then uses the starting values on this page.' + (
        driverDetails().manual_settings.crossover_candidates.some(row => view.base_preview.crossovers.some(shown => sameRoles(row, shown.between_roles)))
        ? ` The crossover in “${view.draft.labels.frequency_hz}” stays. To use a researched one, first clear that field in “2. Driver details”.` : '')), true));
}

async function applySetup(label, done, after = () => '') {
  if (customSettingsWait()) return;
  // An apply plays the stored layout, so the page must not show another one.
  if (typed.has(OUTPUTS)) return message('The speaker layout has changes. Press “Save layout” first, or load this page again to drop them.', true);
  // The question is about what the speaker plays now: a tune can come while the page is open.
  const now = await run(() => getJSON('./setup'));
  if (!now) return;
  if (!detailsChanged()) adopt(now, true);
  // setup/apply rebuilds the declared base without its measured layers (#5925).
  if (now.stage === 'tune' && !await jtsConfirm(`This removes all corrections that came from your measurements.${after()}`,
    { title: `${label}?`, confirmLabel: label, danger: true })) return;
  return run(async () => {
    const saved = await storeEdits();
    if (saved) adopt(saved.setup);
    if (needsAttention(saved)) return saved;
    const response = await postJSON('./setup/apply', {});
    if (response.result?.status !== 'applied') {
      if (response.setup) adopt(response.setup);
      const issue = response.result?.issues?.[0];
      throw new Error(issue ? `${issue.message} (${issue.code})` :
        'The configuration could not be applied. Check the details and try again.');
    }
    return response;
  }, done);
}

function placementForm() {
  const { fields, cabinet_fields: cabinet, placement_fields: placement, values, issue } = view.geometry;
  const keys = placementKeys();
  const missing = placement.filter(key => !(key in values)).map(key => fields[key]);
  return h('details', { open: Boolean(issue) || missing.length > 0 }, h('summary', {}, 'Speaker and microphone placement'),
    h('fieldset', {}, issue && h('p.form-hint', {}, issue.message),
      missing.length > 0 && h('p.form-hint', {}, `Not set: ${missing.join(', ')}. A measurement uses them to separate the speaker’s sound from the first room echo. Without them it uses a fixed time.`),
      h('p.form-hint', {}, [placement.length && 'Heights are from the floor to the speaker centre and to the microphone.', !cabinet.length && TOE_IN].filter(Boolean).join(' ')),
      geometryFields(keys),
      button('Save placement', () => run(async () => {
        const { setup } = await postJSON('./setup/geometry', geometryEdits(keys));
        // Only the placement is stored: the open edits of the other cards stay.
        const open = openEdits(cabinet);
        view.geometry = setup.geometry;
        geometry = { ...shownGeometry(), ...open };
        render();
        return {};
      }, 'Placement saved.'))));
}

function tuningCard() {
  return section(view.kind === 'normal' ? '2. Tuning' : '4. Tuning', view.stage === 'tune', placementForm(),
    h('div', {}, h('h3', {}, 'Tune with an AI assistant'),
      h('p', {}, 'Connect to this Pi from an AI coding assistant such as Claude or Codex. Copy a program’s prompt into that session. The assistant will guide you and provide a link to take measurements.')),
    // The measurement page measures an active crossover: a normal speaker has no speaker program.
    // A button, not a link: `.disclosure__body a` (app.css) sets the text color of an anchor, so a primary anchor shows green on green.
    view.programs.some(program => program.id === 'speaker') && button('Take measurements', () => location.assign('crossover/'), true),
    view.programs.map(program =>
      h('div.speaker-program', {}, h('h3', {}, program.title, program.next && [' ', badge('Next', 'idle')]), h('p', {}, program.description),
        program.applied && h('p.form-hint', {}, 'Correction applied'),
        promptCopy(() => getJSON(`./active-speaker/tuning-handoff?program=${program.id}`)))),
    view.kind === 'normal' && view.applied.has_previous && button('Undo the last tune', () => location.assign('crossover/')),
    view.kind === 'normal' && view.programs.some(program => program.applied) && button('Remove tuning', () => applySetup('Remove tuning', 'Tuning removed.')));
}

function render(keepOpen = true) {
  redraw(root, () => root.replaceChildren(...[
    h('p', {}, view.kind === 'normal' ? 'This is a normal speaker. JTS needs no driver data for it. Tuning is optional.' :
      view.stage === 'tune' ? `Speaker setup is active. ${view.programs.length ? 'Tuning is optional.' : 'The speaker plays on its declared crossover. Tuning is not built yet.'}` : 'Set up the speaker, load starting values, then save.'),
    view.stage === 'tune' && view.cardioid && h('p', {}, cardioidLine()),
    layoutCard(),
    view.draft.targets.length > 0 && detailsCard(),
    view.draft.targets.length > 0 && startingCard(),
    view.stage === 'tune' && view.programs.length > 0 && tuningCard(),
    h('details', {}, h('summary', {}, 'Reset setup'), h('p.form-hint', {}, 'Clear the speaker layout and tune. Audio will stop.'),
      button('Reset speaker setup', async () => {
        if (await jtsConfirm('This clears the layout and tune and stops audio.', { title: 'Reset speaker setup?', confirmLabel: 'Reset setup', danger: true })) {
          await run(() => storeText(OUTPUTS, './setup/reset', {}), 'Speaker setup cleared.');
        }
      }))].filter(Boolean)), { keepOpen });
}

message('Loading speaker setup…');
getJSON('./setup').then(next => { adopt(next); message(''); }).catch(error => message(error.message, true));
