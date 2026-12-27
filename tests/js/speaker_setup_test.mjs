// SPDX-FileCopyrightText: 2026 Jasper Curry
// SPDX-License-Identifier: Apache-2.0

import assert from 'node:assert/strict';
import { test } from 'node:test';
import { buildFunction, repoPath } from './_loader.mjs';
import { element } from './_dom.mjs';

const nodes = node => [node, ...(node.children || []).flatMap(nodes)];
const text = node => nodes(node).map(n => n.textContent || '').join('');
const visible = node => (node.tag === 'details' && !node.open
  ? (node.children || []).filter(n => n.tag === 'summary') : node.children || []).map(visible).join('') + (node.textContent || '');
let focused, scrolled;
globalThis.window = {scrollBy: (_x, y) => { scrolled = y; }, scrollTo: (_x, y) => { scrolled = y; }};
const make = tag => {
  const node = element(tag), listen = node.addEventListener;
  Object.defineProperties(node, {firstChild: {get: () => node.children[0]},
    labels: {get: () => node.parent?.tag === 'label' ? [node.parent] : []}});
  return Object.assign(node, {
    value: '', open: false, selected: false, on: {},
    addEventListener(event, fn) { this.on[event] = fn; listen(event, fn); },
    appendChild(node) { this.children.push(node); node.parent = this; },
    remove() { this.parent.children = this.parent.children.filter(node => node !== this); },
    focus() { focused = this; },
    querySelectorAll(selector) { return nodes(this).filter(n => selector.split(', ').includes(n.tag)); },
    querySelector(selector) { return this.querySelectorAll(selector)[0]; },
    getBoundingClientRect: () => ({top: 0}),
    select() { this.selected = true; },
    replaceChildren(...children) { this.children = children.map(child => typeof child === 'object' ? child : {textContent: String(child)}); },
    removeAttribute(key) { delete this[key]; },
  });
};
globalThis.Node = class { static [Symbol.hasInstance](value) { return !!value?.appendChild; } };
const navigations = [];
globalThis.location = {hash: '', assign: url => navigations.push(url)};
const start = buildFunction([
  repoPath('deploy/assets/shared/js/dom.js'), repoPath('deploy/assets/shared/js/frequency-scale.js'),
  repoPath('deploy/assets/shared/js/ui.js'), repoPath('deploy/assets/sound-profile/js/speaker.js'),
], { stripImports: true, stripExports: true,
  params: ['document', 'getJSON', 'postJSON', 'copyText', 'jtsConfirm'] });
const flush = () => new Promise(resolve => setImmediate(resolve));
const control = (ui, label, tag = 'input') => nodes(nodes(ui.root).find(n => n.tag === 'label' && text(n).startsWith(label))).find(n => n.tag === tag);
const editor = (ui, label) => nodes(ui.root).find(n => n['aria-label'] === label);
const enter = (node, value) => { node.value = value; node.on.input({target: node}); };
const type = (ui, label, value) => enter(control(ui, label), value);
const typeText = (ui, label, value) => enter(editor(ui, label), value);
const state = stage => ({
  stage, issues: [],
  layout: {choices: {layout: 'mono', crossover: 'active', channels: 2, cardioid: false},
    topology: {speaker_groups: []}, outputs: [], driver_styles: []},
  draft: {operator_inputs: {}, manual_settings: {}, targets: [{target_id: 'main:woofer', role: 'woofer', label: 'Woofer', model: 'W6', values: {}}],
    prompt: 'Research the W6', enclosures: [], pads: [{value: 'none', label: 'No resistor or L-pad'}],
    installation_fields: {}, driver_fields: {}, resolved: {crossover_candidates: []}, researched_crossovers: [],
    labels: {model: 'Manufacturer and model', frequency_hz: 'Crossover (Hz)', driver_spacing_mm: 'Distance between', notes: 'Build notes', attenuation_db: 'Attenuation (dB)'}},
  base_preview: {crossovers: [{between_roles: ['woofer', 'tweeter'], proposed_frequency_hz: 2500, issues: []}], trims: [{role: 'tweeter', gain_db: -23, source: 'Estimated'}]},
  applied: {config_path: '/var/lib/camilladsp/private-config.yml', candidate_fingerprint: 'opaque-identity'},
  programs: [{id: 'speaker', title: 'Driver linearization', description: 'Fit the drivers.'}, {id: 'room', title: 'Room', description: 'Fit the room.'}],
  geometry: {fields: {speaker_height_m: 'Speaker height (m)', cabinet_back_wall_m: 'Cabinet back to wall (mm)', cabinet_depth_m: 'Cabinet depth (mm)'},
    cabinet_fields: [], millimetre_fields: ['cabinet_back_wall_m', 'cabinet_depth_m'], placement_fields: ['speaker_height_m'], values: {speaker_height_m: 1}},
});
function setup(initial = state('research'), handler = async () => ({setup: state('apply')}), clipboard = {ok: true}, confirm = async () => true) {
  const root = make('view-body'), status = make('status'), requests = [], copies = [];
  const document = {body: make('body'), get activeElement() { return focused; }, getElementById: id => id === 'view-body' ? root : status, createElement: make,
    createTextNode: textContent => ({textContent})};
  start(document, async path => path === './setup' ? (await null, structuredClone(initial)) : {prompt: 'Tune this speaker using /opt/jasper'},
    async (path, body) => { requests.push({path, body: structuredClone(body)}); return handler(path, body); },
    async input => { assert.ok(document.body.children.includes(input)); copies.push(input.value); return clipboard.ok; }, confirm);
  const button = label => nodes(root).find(n => n.tag === 'button' && text(n) === label);
  return {root, status, requests, copies, button, document};
}

test('pasting and applying use server state and reveal the tuning menu without reload', async () => {
  const ui = setup(undefined, async path => path.endsWith('/apply')
    ? {result: {status: 'applied'}, setup: state('tune')} : {setup: state('apply')});
  await flush();
  assert.doesNotMatch(visible(ui.root), /private-config|opaque-identity|\/var\/lib|false/);
  assert.equal(ui.button('Save to speaker'), undefined);
  const copyStyle = ui.button('Copy prompt').className;
  await ui.button('Copy prompt').click();
  assert.deepEqual(ui.copies, ['Research the W6']);
  assert.equal(ui.document.body.children.length, 0);
  const input = nodes(ui.root).find(n => n['aria-label'] === 'Paste research result');
  input.value = '```json\n{"driver": "raw result"}\n```';
  await ui.button('Load values').click();
  assert.equal(ui.requests[0].body.text, input.value);
  assert.match(visible(ui.root), /2500 Hz/);
  assert.match(visible(ui.root), /-23 dB · Estimated/);
  await ui.button('Save to speaker').click();
  assert.match(visible(ui.root), /Driver linearization/);
  assert.match(visible(ui.root), /Room/);
  assert.doesNotMatch(visible(ui.root), /measured|private-config|opaque-identity/);
  const tuning = nodes(ui.root).find(n => n.className === 'speaker-program');
  for (const program of nodes(ui.root).filter(n => n.className === 'speaker-program')) {
    assert.deepEqual(nodes(program).filter(n => n.tag === 'button').map(text), ['Copy prompt']);
    assert.equal(nodes(program).find(n => n.tag === 'button').className, copyStyle);
    assert.equal(nodes(program).filter(n => n.tag === 'a').length, 0);
  }
  await nodes(tuning).find(n => n.tag === 'button').click();
  assert.deepEqual(ui.copies, ['Research the W6', 'Tune this speaker using /opt/jasper']);
  assert.equal(ui.document.body.children.length, 0);
  assert.equal(nodes(ui.root).filter(n => n.tag === 'summary' && text(n) === 'View prompt').length, 0);
  assert.doesNotMatch(visible(ui.root), /\/opt\/jasper/);
  const reloaded = setup(state('tune')); await flush();
  assert.match(visible(reloaded.root), /Driver linearization/);
});

test('a crossover shows its own issues but not its confidence, once for a pair', async () => {
  const initial = state('apply');
  const [crossover] = initial.base_preview.crossovers;
  crossover.issues = [{code: 'low_limit_below_style_default', message: 'Confirm the published figure.'},
    {code: 'crossover_candidate_low_confidence', message: 'The confidence is unknown.'}];
  initial.base_preview.crossovers = [crossover, crossover];
  const ui = setup(initial);
  await flush();
  const lines = nodes(ui.root).filter(n => n.tag === 'p').map(text);
  assert.equal(lines.filter(line => line === 'woofer / tweeter: 2500 Hz').length, 1);
  assert.equal(lines.filter(line => line === 'Confirm the published figure.').length, 1);
  assert.equal(lines.includes('The confidence is unknown.'), false);
});

test('a note on a driver card is visible without a tap', async () => {
  const initial = state('apply');
  initial.draft.targets[0].note = 'The two speakers differ.';
  const ui = setup(initial);
  await flush();
  assert.match(visible(ui.root), /The two speakers differ\./);
});

for (const [source, values, drivers, shown] of [
  ['research', {usable_frequency_range_hz: [40, 3000]}, [], '40 Hz – 3.0 kHz (research)'],
  ['custom', {usable_frequency_range_hz: [45.4, 2800]},
    [{target_id: 'main:woofer', role: 'woofer', usable_frequency_range_hz: [45.4, 2800]}], '45 Hz – 2.8 kHz (custom)'],
  ['nowhere', {usable_frequency_range_hz: null}, [], 'Not specified'],
]) test(`a driver card names its usable range from ${source}`, async () => {
  const initial = state('details');
  initial.draft.targets[0].values = values;
  initial.draft.manual_settings = {drivers};
  const ui = setup(initial);
  await flush();
  const row = nodes(ui.root).find(n => n.tag === 'dl');
  assert.deepEqual(row.children.map(text), ['Usable range', shown]);
});

for (const save of ['Save details', 'Save custom settings']) test(`one card stores both sides of a pair, and an empty rear woofer gets the model and enclosure of the front one: ${save}`, async () => {
  const initial = state('details'), woofer = (target_id, model, card) => ({target_id, role: 'woofer', label: target_id, model, values: {}, ...card});
  Object.assign(initial.draft, {
    targets: [woofer('left:woofer', 'W5'), woofer('left:woofer:rear', '', {front: 'left:woofer'}),
      woofer('right:woofer', 'W5', {same_as: 'left:woofer'}), woofer('right:woofer:rear', '', {same_as: 'left:woofer:rear'}),
      woofer('left:tweeter', 'T1', {role: 'tweeter'}), woofer('right:tweeter', 'T1', {role: 'tweeter', same_as: 'left:tweeter'})],
    manual_settings: {drivers: ['left:woofer', 'right:woofer'].map(target_id => ({target_id, role: 'woofer', gain_offset_db: -2}))},
    enclosures: [{value: 'sealed', label: 'Sealed'}, {value: 'unknown', label: 'Unknown'}], driver_fields: {gain_offset_db: 'Trim'},
  });
  const ui = setup(initial, async () => ({setup: initial}));
  await flush();
  const front = () => nodes(ui.root).filter(n => n.tag === 'legend').map(text);
  assert.deepEqual(front().filter(label => label.includes(':')), ['left:woofer', 'left:woofer:rear', 'left:tweeter']);
  // As in a browser, an event also reaches the elements around the control.
  const type = (label, event, value) => {
    const control = nodes(nodes(ui.root).find(n => n.tag === 'label' && text(n).startsWith(label))).find(n => ['input', 'select'].includes(n.tag));
    for (let node = control; node; node = node.parent) node.on[event]?.({target: {value}});
  };
  type('High-frequency driver type', 'change', 'dome_tweeter');
  type('Enclosure', 'change', 'sealed');
  const custom = JSON.parse(nodes(ui.root).find(n => n['aria-label'] === 'Custom driver and crossover settings').value);
  assert.equal(custom.drivers.filter(row => row.cabinet?.enclosure_kind === 'sealed').length, 4);
  type('Manufacturer and model', 'input', 'W6');
  type('Trim', 'input', '');
  await ui.button(save).click();
  const {operator_inputs: {target_models}, manual_settings: {drivers}, driver_styles} = ui.requests[0].body;
  const woofers = ['left:woofer', 'left:woofer:rear', 'right:woofer', 'right:woofer:rear'], tweeters = ['left:tweeter', 'right:tweeter'];
  const each = (ids, value) => Object.fromEntries(ids.map(id => [id, value]));
  assert.deepEqual(target_models, {...each(woofers, 'W6'), ...each(tweeters, 'T1')});
  assert.deepEqual(driver_styles, each(tweeters, 'dome_tweeter'));
  assert.deepEqual(Object.fromEntries(drivers.map(({target_id, ...row}) => [target_id, row])),
    {...each(woofers, {role: 'woofer', cabinet: {enclosure_kind: 'sealed'}}), ...each(tweeters, {role: 'tweeter'})});
});

test('a pad typed as 6 dB or as -6 dB is stored as an attenuation, and a blank clears it', async () => {
  const initial = state('details');
  initial.draft.manual_settings = {drivers: [{target_id: 'main:woofer', role: 'woofer', pad: {kind: 'direct_db'}}]};
  const ui = setup(initial, async () => ({setup: initial}));
  await flush();
  for (const [typed, stored] of [['6', -6], ['-6', -6], ['', undefined]]) {
    type(ui, 'Attenuation (dB)', typed);
    await ui.button('Save details').click();
    assert.equal(ui.requests.at(-1).body.manual_settings.drivers[0].pad.attenuation_db, stored);
  }
});

const off = {on: false, source: null, stale: false}, on = {on: true, source: 'geometry', stale: false};
for (const [name, stage, applied, declared, shows, hides] of [
  ['a save turns it on', 'apply', off, {on: true, missing: []}, [/is OFF/, /turns it on/, /not measured/], [/is ON/]],
  ['a size is missing', 'apply', off, {on: false, missing: ['Cabinet depth (mm)']}, [/is OFF/, /type Cabinet depth \(mm\).*press “Save details”/], [/is ON/, /turns it on/]],
  ['the sizes cannot be read', 'apply', off, {on: false, missing: []}, [/is OFF/, /sizes again/], [/is ON/]],
  ['it plays the computed one', 'tune', on, {on: true, missing: []}, [/is ON/, /not measured/], [/is OFF/, /changed/]],
  ['it plays the one of an older size', 'tune', {...on, stale: true}, {on: true, missing: []}, [/is ON/, /changed/], [/is OFF/]],
  ['it plays, and a size was cleared', 'tune', {...on, stale: true}, {on: false, missing: ['Cabinet depth (mm)']},
    [/is ON/, /turn it off/, /type Cabinet depth \(mm\)/], [/is OFF/, /computes it again/]],
  ['it plays the measured one', 'tune', {...on, source: 'measured'}, {on: true, missing: []}, [/is ON/], [/not measured/]],
  ['the applied tune mutes it', 'tune', off, {on: true, missing: []}, [/is OFF/, /turns it on/], [/is ON/]],
]) test(`the page says if the cardioid plays: ${name}`, async () => {
  const ui = setup({...state(stage), cardioid: {applied, declared}});
  await flush();
  const page = visible(ui.root);
  shows.forEach(words => assert.match(page, words));
  hides.forEach(words => assert.doesNotMatch(page, words));
});

for (const [name, applied, declared] of [
  ['changed', {...on, stale: true}, {on: true, missing: []}], ['given after the tune', off, {on: true, missing: []}],
  ['missing', off, {on: false, missing: ['Cabinet depth (mm)']}],
]) test(`cabinet sizes that are ${name} send a tuned speaker to the rear prompt, which keeps its measured layers`, async () => {
  for (const measured of [true, false]) {
    const initial = {...state('tune'), cardioid: {applied, declared}};
    initial.programs = [{id: 'speaker', title: 'Driver linearization', description: '', applied: measured},
      {id: 'rear', title: 'Rear program', description: '', applied: true}];
    const ui = setup(initial);
    await flush();
    const line = nodes(ui.root).filter(n => n.tag === 'p').map(text).find(words => words.startsWith('The cardioid is'));
    assert.deepEqual([line.includes('“Rear program”'), line.includes('“Save to speaker”')], [measured, !measured]);
  }
});

test('the driver spacing has one number field, and a blank clears it', async () => {
  const saved = manual_settings => { const next = state('details'); next.draft.manual_settings = manual_settings; return next; };
  const ui = setup(state('details'), async (path, body) => ({setup: saved(body.manual_settings)}));
  await flush();
  for (const [typed, stored] of [['150', 150], ['', undefined]]) {
    const card = nodes(ui.root).find(n => n.id === 'driver-safety-issues');
    const [input] = nodes(nodes(card).find(n => n.tag === 'label' && text(n).startsWith('Distance between')))
      .filter(n => n.tag === 'input');
    input.on.input({target: {value: typed}});
    await ui.button('Save details').click();
    assert.equal(ui.requests.at(-1).body.manual_settings.driver_spacing_mm, stored);
  }
});

for (const [name, rows, stored] of [
  ['a researched row', [{between_roles: ['tweeter', 'woofer'], frequency_hz: 2200, filter_type: 'LR', slope_db_per_octave: 48, lower_polarity: 'inverted'}],
    {between_roles: ['tweeter', 'woofer'], frequency_hz: 3000, filter_type: 'LR', slope_db_per_octave: 48, lower_polarity: 'inverted'}],
  ['no row', [], {between_roles: ['woofer', 'tweeter'], filter_type: 'LR', slope_db_per_octave: 48, frequency_hz: 3000}],
]) test(`a typed crossover over ${name} is stored complete, and a blank removes it`, async () => {
  const initial = state('details');
  Object.assign(initial.draft, {resolved: {crossover_candidates: rows}, researched_crossovers: rows});
  const crossover = {between_roles: ['woofer', 'tweeter'], filter_type: 'LR', slope_db_per_octave: 48, issues: []};
  initial.base_preview.crossovers = [crossover, crossover];
  const ui = setup(initial, async () => { throw new Error('No answer'); });
  await flush();
  const inputs = nodes(ui.root).filter(n => n.tag === 'label' && text(n).startsWith('Crossover (Hz)')).flatMap(n => n.children.filter(c => c.tag === 'input'));
  assert.deepEqual(inputs.map(input => input.placeholder), [rows.length ? 'Researched: 2200' : 'Not specified']);
  for (const [typed, expected] of [['', []], ['30', [{...stored, frequency_hz: 30}]], ['3000', [stored]], ['', []]]) {
    enter(inputs[0], typed);
    await ui.button('Save details').click();
    assert.deepEqual(ui.requests.at(-1).body.manual_settings.crossover_candidates, expected);
  }
});

test('a cardioid speaker types its cabinet once, with its drivers, and each form posts only the fields it changed', async () => {
  const initial = state('tune');
  initial.geometry.cabinet_fields = ['cabinet_depth_m'];
  initial.geometry.values.cabinet_depth_m = 0.21594;
  const ui = setup(initial, async () => ({setup: initial}));
  await flush();
  const inputs = label => nodes(ui.root).filter(n => n.tag === 'label' && text(n) === label)
    .flatMap(n => n.children.filter(child => child.tag === 'input'));
  const type = (label, value) => { const [input, ...more] = inputs(label); assert.equal(more.length, 0); input.on.input({target: {value}}); };
  const card = nodes(ui.root).find(n => n.id === 'driver-safety-issues');
  assert.ok(nodes(card).includes(inputs('Cabinet depth (mm)')[0]));
  await ui.button('Save details').click();
  assert.deepEqual(ui.requests.splice(0).map(request => request.path), ['./setup/details']);
  assert.equal(inputs('Cabinet depth (mm)')[0].value, 215.9);
  type('Cabinet depth (mm)', '220');
  await ui.button('Save details').click();
  assert.deepEqual(ui.requests.map(request => request.path), ['./setup/geometry', './setup/details']);
  assert.deepEqual(ui.requests[0].body, {cabinet_depth_m: 0.22});
  type('Speaker height (m)', '');
  type('Cabinet back to wall (mm)', '200');
  type('Cabinet depth (mm)', '230');
  await ui.button('Save placement').click();
  assert.equal(inputs('Cabinet depth (mm)')[0].value, 230);
  assert.deepEqual(ui.requests[2], {path: './setup/geometry', body: {speaker_height_m: null, cabinet_back_wall_m: 0.2}});
  await ui.button('Save to speaker').click();
  assert.deepEqual(ui.requests.slice(3).map(request => request.path), ['./setup/geometry', './setup/details', './setup/apply']);
});

for (const [values, open] of [[{}, true], [{cabinet_depth_m: 0.22}, true], [{speaker_height_m: 1}, false]]) test(
  `the placement form with ${JSON.stringify(values)} ${open ? 'opens and names what is missing' : 'stays closed'}`, async () => {
    const initial = state('tune');
    initial.geometry.values = values;
    const ui = setup(initial);
    await flush();
    const form = nodes(ui.root).find(n => n.tag === 'details' && n.children.some(child => text(child) === 'Speaker and microphone placement'));
    assert.equal(form.open, open);
    assert.equal(nodes(form).some(n => n.className === 'form-hint' && text(n).includes('Speaker height (m)')), open);
  });

test('a layout that cannot be read shows its issue in the open layout card', async () => {
  const initial = state('layout');
  initial.draft.targets = [];
  initial.issues = [{severity: 'blocker', code: 'output_topology_unreadable', message: 'Choose the outputs again.'}];
  const ui = setup(initial);
  await flush();
  assert.equal(nodes(ui.root).filter(n => n.tag === 'p' && text(n) === initial.issues[0].message).length, 1);
  assert.ok(visible(ui.root).includes(initial.issues[0].message));
});

for (const [stage, issue, ...open] of [
  ['details', {code: 'manual_target_unknown', card: 'details'}, 'details'],
  ['tune', {code: 'driver_sensitivity_undeclared', card: 'details'}, 'details'],
  ['tune', {code: 'tweeter:frequency_limits_missing', card: 'research'}, 'starting', 'research'],
  ['tune', {code: 'earlier_setup_plays', card: 'starting'}, 'starting'],
  ['apply', {code: 'crossover_candidate_missing', card: 'details'}, 'details', 'starting'],
  ['tune', {code: 'output_device_changed', card: 'reset'}, 'reset'],
  ['apply', {code: 'crossover_preview_outputs_gap', card: 'layout'}, 'layout', 'starting'],
  ['tune', {code: 'output_device_changed', card: 'reset', severity: 'warning'}, 'tuning'],
]) test(`the ${stage} stage says the first step once, at the top, and opens its card: ${issue.severity ?? 'blocker'} ${issue.code}`, async () => {
  const initial = state(stage);
  initial.programs = [{id: 'room', title: 'Room', description: ''}];
  initial.issues = [issue, {code: 'other', card: 'layout'}].map((each, index) => ({severity: 'blocker', message: `Step ${index + 1}.`, ...each}));
  initial.base_preview.crossovers[0].issues = initial.issues.slice(0, 1);
  const ui = setup(initial);
  await flush();
  assert.equal(text(ui.root.children[0]), 'Step 1.');
  assert.equal(nodes(ui.root).filter(n => n.tag === 'p' && text(n).includes('Step ')).length, 1);
  const cards = {layout: '1. Speaker layout', details: '2. Driver details', starting: '3. Starting configuration',
    research: 'Research driver values', tuning: '4. Tuning', reset: 'Reset setup'};
  const isOpen = title => nodes(ui.root).find(n => n.tag === 'details' && text(n.children[0]) === title)?.open ?? false;
  assert.deepEqual(Object.keys(cards).filter(card => isOpen(cards[card])), open);
});

test('a save that brings a new step scrolls to the line that says it and shows its card; the same step leaves the page as it is', async () => {
  const answers = ['First.', 'First.', 'Second.'].map(message => ({setup: {...state('tune'), issues: [{severity: 'blocker', code: 'a', card: 'research', message}]}}));
  const ui = setup(state('tune'), async () => answers.shift());
  await flush();
  const details = () => nodes(ui.root).find(n => n.id === 'driver-safety-issues');
  for (const [scroll, open] of [[0, false], [undefined, true], [0, false]]) {
    scrolled = undefined;
    details().open = true;
    await ui.button('Save details').on.click();
    assert.deepEqual([scrolled, details().open], [scroll, open]);
  }
});

for (const [stage, programs, offered] of [
  ['tune', ['speaker', 'room'], true],
  ['tune', ['bass', 'room'], false],
  ['tune', [], false],
  ['apply', ['speaker', 'room'], false],
]) test(`the ${stage} stage with ${programs.join(' and ')} ${offered ? 'offers' : 'omits'} the measurement page as an active primary button`, async () => {
  const initial = state(stage);
  initial.programs = programs.map(id => ({id, title: id, description: '', next: id === 'room'}));
  const ui = setup(initial);
  await flush();
  assert.deepEqual(nodes(ui.root).filter(n => n.className === 'speaker-program' && visible(n).includes('Next')).map(n => text(n.children[0])),
    stage === 'tune' && programs.length ? ['room Next'] : []);
  assert.equal(visible(ui.root).includes('Tune with an AI assistant'), stage === 'tune' && programs.length > 0);
  const control = ui.button('Take measurements');
  assert.equal(control !== undefined, offered);
  if (!offered) return;
  assert.ok(control.className.split(' ').includes('btn--primary'));
  assert.equal(control.disabled, false);
  await control.click();
  assert.deepEqual(navigations.splice(0), ['crossover/']);
});

for (const [kind, tuned, cards, applies, links] of [
  ['active', false, 4, 1, 1], ['normal', false, 2, 0, 0], ['normal', true, 2, 1, 1],
]) test(`a ${kind} speaker${tuned ? ' with a tune' : ''} draws ${cards} cards, ${applies} apply action(s) and ${links} link(s) to the measurement page`, async () => {
  const initial = state('tune');
  if (kind === 'normal') Object.assign(initial, {kind, draft: {operator_inputs: {}, manual_settings: {}, targets: []}, base_preview: {},
    applied: {layers: {}, has_previous: tuned}, programs: [{id: 'room', title: '', description: '', applied: tuned}]});
  const asked = [];
  const ui = setup(initial, async () => ({result: {status: 'applied'}, setup: initial}), undefined,
    async (_message, options) => { asked.push(options.confirmLabel); return true; });
  await flush();
  const drawn = nodes(ui.root).filter(n => n.tag === 'details' && n.className === 'disclosure');
  assert.equal(drawn.length, cards);
  assert.equal(nodes(ui.root).some(n => n.id === 'driver-safety-issues'), kind === 'active');
  for (const control of nodes(ui.root).filter(n => n.tag === 'button')) await control.click();
  assert.equal(ui.requests.filter(request => request.path === './setup/apply').length, applies);
  assert.deepEqual(asked, [...Array(applies).fill(kind === 'normal' ? 'Remove tuning' : 'Save to speaker'), 'Reset setup']);
  assert.deepEqual(navigations.splice(0), Array(links).fill('crossover/'));
});

for (const [stage, answer, asked, applied] of [['tune', false, 1, 0], ['tune', true, 1, 1], ['apply', false, 0, 1]]) test(
  `save to speaker in the ${stage} stage asks ${asked} time(s) and applies ${applied} time(s)`, async () => {
    let asks = 0;
    const initial = state(stage), stored = answer ? [{between_roles: ['woofer', 'tweeter'], frequency_hz: 2750}] : [];
    initial.draft.manual_settings.crossover_candidates = stored;
    const ui = setup(initial, async () => ({result: {status: 'applied'}, setup: state('tune')}), undefined,
      async message => {
        asks += 1;
        assert.equal(message.includes(initial.draft.labels.frequency_hz), stored.length > 0);
        return answer;
      });
    await flush();
    await ui.button('Save to speaker').click();
    assert.equal(asks, asked);
    assert.deepEqual(ui.requests.map(request => request.path), applied ? ['./setup/apply'] : []);
  });

test('a layout that another window saved is not applied from this page', async () => {
  const initial = state('tune');
  const ui = setup(initial);
  await flush();
  initial.stage = 'apply';
  initial.layout.topology = {...initial.layout.topology, speaker_groups: [{id: 'left', label: 'Left speaker', channels: []}]};
  await ui.button('Save to speaker').click();
  assert.deepEqual([ui.requests, ui.status.textContent !== ''], [[], true]);
});

for (const edit of [false, true]) test(`“Save to speaker” asks about the measured tune that was applied while the page was open, and ${edit ? 'keeps an edit' : 'shows it'}`, async () => {
  const initial = state('apply'), asked = [];
  const ui = setup(initial, undefined, undefined, async (_message, {title}) => { asked.push(title); return false; });
  await flush();
  if (edit) type(ui, 'Build notes', 'a sealed box');
  initial.stage = 'tune';
  initial.draft.manual_settings.crossover_candidates = [{between_roles: ['woofer', 'tweeter'], frequency_hz: 3200}];
  await ui.button('Save to speaker').click();
  assert.deepEqual([asked, ui.requests], [['Save to speaker?'], []]);
  assert.deepEqual([control(ui, 'Build notes').value, control(ui, 'Crossover (Hz)').value], edit ? ['a sealed box', ''] : ['', 3200]);
});

for (const [upper, stays] of [['tweeter', [true, false, true]], ['mid', [false, false, false]]]) test(
  `the question before “Save to speaker” says that a woofer / ${upper} crossover stays only while a two-way speaker keeps its two drivers`, async () => {
  const initial = state('tune'), asked = [];
  initial.draft.manual_settings.crossover_candidates = [{between_roles: ['woofer', upper], frequency_hz: 2750}];
  initial.draft.targets.push({target_id: 'main:woofer:rear', role: 'woofer', label: 'Rear woofer', front: 'main:woofer', model: 'W6', values: {}});
  const ui = setup(initial, undefined, undefined, async message => {
    asked.push(message.includes(initial.draft.labels.frequency_hz));
    return false;
  });
  await flush();
  const [front, rear] = nodes(ui.root).filter(n => n.tag === 'label' && text(n).startsWith('Manufacturer and model')).map(n => n.children[1]);
  for (const [model, name] of [[rear, 'W8'], [front, 'W7'], [front, 'W6']]) {
    enter(model, name);
    await ui.button('Save to speaker').click();
  }
  assert.deepEqual(asked, stays);
});

test('a change on a driver card and a save keep the focus, the place and the open sections, and a note opens its card', async () => {
  const initial = state('tune'), tweeter = side => ({target_id: `${side}:tweeter`, role: 'tweeter', label: side, model: 'T1', values: {}});
  initial.draft.targets = [tweeter('left'), tweeter('right')];
  initial.layout.driver_styles = [{value: 'dome_tweeter', label: 'Dome tweeter'}];
  const answer = structuredClone(initial);
  const ui = setup(initial, async () => ({setup: structuredClone(answer)}));
  await flush();
  const folds = () => nodes(ui.root).filter(n => n.tag === 'details');
  const types = () => nodes(ui.root).filter(n => n.tag === 'select' && text(n).startsWith('Choose a type'));
  folds().forEach(fold => { fold.open = true; });
  const before = types()[1];
  before.getBoundingClientRect = () => ({top: -40});
  before.focus();
  before.on.change({target: {value: 'dome_tweeter'}});
  assert.notEqual(types()[1], before);
  assert.deepEqual([focused === types()[1], scrolled, folds().every(fold => fold.open)], [true, 40, true]);
  await ui.button('Save details').click();
  assert.equal(folds().every(fold => fold.open), true);
  const details = () => nodes(ui.root).find(n => n.id === 'driver-safety-issues');
  details().open = false;
  answer.draft.targets[0].note = 'The two sides differ.';
  await ui.button('Save details').click();
  assert.equal(details().open, true);
});

for (const [name, moved] of [['gives the focus back', false], ['leaves the focus that a person moved', true]]) {
  test(`a save takes no input, and a refusal ${name}`, async () => {
    let answer;
    const ui = setup(state('details'), () => new Promise((_resolve, reject) => { answer = reject; }));
    await flush();
    const save = ui.button('Save details');
    save.focus();
    const saved = save.click();
    assert.equal(ui.root.inert, true);
    focused = moved ? make('a') : ui.document.body;
    const expected = moved ? focused : save;
    answer(new Error('refused'));
    await saved;
    assert.deepEqual([ui.root.inert, focused], [false, expected]);
  });
}

test('a value that a person typed stays through a placement save and is stored before the apply', async () => {
  const stored = state('tune');
  const ui = setup(state('tune'), async () => ({result: {status: 'applied'}, setup: stored}));
  await flush();
  const custom = 'Custom driver and crossover settings';
  type(ui, 'Manufacturer and model', 'W7');
  type(ui, 'Speaker height (m)', '1.2');
  typeText(ui, custom, '{"crossover_candidates": []}');
  nodes(ui.root).find(n => n.id === 'driver-safety-issues').on.input({target: {}});
  assert.equal(editor(ui, custom).value, '{"crossover_candidates": []}');
  stored.geometry.values = {speaker_height_m: 1.2};
  await ui.button('Save placement').click();
  assert.deepEqual([control(ui, 'Speaker height (m)').value, control(ui, 'Manufacturer and model').value, editor(ui, custom).value],
    [1.2, 'W7', '{"crossover_candidates": []}']);
  await ui.button('Save to speaker').click();
  assert.deepEqual(ui.requests.splice(0).map(request => request.path), ['./setup/geometry']);
  await ui.button('Save custom settings').click();
  type(ui, 'Manufacturer and model', 'W8');
  await ui.button('Save to speaker').click();
  assert.deepEqual(ui.requests.map(request => [request.path, request.body.operator_inputs?.target_models]),
    [['./setup/details', {'main:woofer': 'W7'}], ['./setup/details', {'main:woofer': 'W8'}], ['./setup/apply', undefined]]);
});

for (const label of ['Save to speaker', 'Load values']) test(`a details save that leaves the audio off stops “${label}”`, async () => {
  const save = {status: 'needs_attention', message: 'Audio remains off.'};
  const ui = setup(state('apply'), async () => ({result: {save}, setup: state('apply')}));
  await flush();
  type(ui, 'Manufacturer and model', 'W7');
  await ui.button(label).click();
  assert.deepEqual(ui.requests.map(request => request.path), ['./setup/details']);
  assert.equal(ui.status.textContent, save.message);
});

for (const stage of ['research', 'apply', 'tune']) test(`in the ${stage} stage an import stores the typed details first, and a refused one keeps them and the pasted text`, async () => {
  const stored = state(stage);
  stored.draft.targets.push({target_id: 'main:tweeter', role: 'tweeter', label: 'Tweeter', model: 'T1', values: {}});
  stored.layout.driver_styles = [{value: 'dome_tweeter', label: 'Dome tweeter'}];
  stored.layout.topology.speaker_groups = [{id: 'main', label: 'Speaker', channels: [
    {role: 'woofer', physical_output_index: 0}, {role: 'tweeter', driver_style: null, physical_output_index: 1}]}];
  let refuse = true;
  const ui = setup(structuredClone(stored), async (path, body) => {
    if (path === './setup/research' && refuse) throw new Error('Wrong driver target');
    if (path === './setup/details') {
      stored.draft.operator_inputs = body.operator_inputs;
      stored.draft.prompt = `Research with ${body.operator_inputs.notes}`;
      stored.layout.topology.speaker_groups[0].channels[1].driver_style = body.driver_styles['main:tweeter'];
    }
    return {setup: structuredClone(stored)};
  });
  await flush();
  const pasted = 'Paste research result';
  type(ui, 'Build notes', 'a sealed box');
  control(ui, 'High-frequency driver type', 'select').on.change({target: {value: 'dome_tweeter'}});
  typeText(ui, pasted, 'the complete reply');
  ui.button('Load values').focus();
  await ui.button('Load values').click();
  assert.equal(ui.status.textContent, 'Wrong driver target');
  assert.deepEqual([control(ui, 'Build notes').value, editor(ui, pasted).value], ['a sealed box', 'the complete reply']);
  assert.equal(focused, ui.button('Load values'));
  const customLayout = JSON.parse(editor(ui, 'Custom output layout').value);
  await ui.button('Copy prompt').click();
  assert.deepEqual(ui.copies, ['Research with a sealed box']);
  await ui.button('Save layout').click();
  for (const saved of [ui.requests.pop().body.output_topology, customLayout]) {
    assert.equal(saved.speaker_groups[0].channels[1].driver_style, 'dome_tweeter');
  }
  refuse = false;
  await ui.button('Load values').click();
  assert.deepEqual([control(ui, 'Build notes').value, editor(ui, pasted).value], ['a sealed box', '']);
  assert.deepEqual(ui.requests.map(request => request.path), ['./setup/details', './setup/research', './setup/research']);
});

test('after a refused import the page neither shows nor posts the crossover that the save before it dropped', async () => {
  const initial = state('tune'), row = {between_roles: ['woofer', 'tweeter'], frequency_hz: 2200}, pasted = 'Paste research result';
  initial.draft.manual_settings.crossover_candidates = [row];
  initial.draft.researched_crossovers = [{...row, frequency_hz: 2500}];
  initial.draft.resolved.crossover_candidates = [row];
  initial.base_preview.crossovers[0].proposed_frequency_hz = row.frequency_hz;
  const ui = setup(initial, async path => {
    if (path === './setup/research') throw new Error('Wrong model');
    return {setup: state('tune')};
  });
  await flush();
  typeText(ui, pasted, 'the complete reply');
  for (const model of ['W7', 'W8']) {
    type(ui, 'Manufacturer and model', model);
    ui.button('Load values').focus();
    await ui.button('Load values').click();
    const crossover = control(ui, 'Crossover (Hz)');
    assert.deepEqual([crossover.value, crossover.placeholder, editor(ui, pasted).value, focused],
      ['', 'Not specified', 'the complete reply', ui.button('Load values')]);
    assert.doesNotMatch(text(ui.root), /2200/);
  }
  assert.deepEqual(JSON.parse(editor(ui, 'Custom driver and crossover settings').value).crossover_candidates, []);
  assert.deepEqual(ui.requests.map(request => request.body.manual_settings?.crossover_candidates), [[], undefined, undefined, undefined]);
});

const OLD_VALUES = {recommended_highpass_hz: 2000, recommended_highpass_slope_db_per_octave: 24, sensitivity_db_2v83_1m: 95, nominal_impedance_ohm: 8,
  pad: {kind: 'series_resistor', series_ohm: 4}, required_protection_filters: [{kind: 'highpass', cutoff_hz: 2000}]};
const OF_THE_CABINET = {cabinet: {enclosure_kind: 'sealed'}, installation: {horn_model: 'H1'}};
const FIELDS = {recommended_highpass_hz: 'Minimum crossover (Hz)', recommended_highpass_slope_db_per_octave: 'Minimum slope'};
function storedTwoWay() {
  const initial = state('apply'), row = role => structuredClone({target_id: `main:${role}`, role, ...OF_THE_CABINET, ...OLD_VALUES});
  initial.draft.targets.push({target_id: 'main:tweeter', role: 'tweeter', label: 'Tweeter', model: 'T1', values: {}});
  initial.draft.driver_fields = FIELDS;
  initial.draft.labels.series_ohm = 'Series resistor (ohms)';
  initial.draft.manual_settings = {drivers: [row('woofer'), row('tweeter')], crossover_candidates: [{between_roles: ['woofer', 'tweeter'], frequency_hz: 2200}]};
  return initial;
}
const onTweeterCard = (ui, label) => nodes(ui.root).filter(n => n.tag === 'label' && text(n).startsWith(label)).at(-1).children[1];
// The values of the woofer that stay, those of the tweeter, and how many crossovers. No list: the speaker keeps its own.
const postedValues = ui => {
  const {drivers, crossover_candidates} = ui.requests.pop().body.manual_settings;
  for (const row of drivers) assert.deepEqual({cabinet: row.cabinet, installation: row.installation}, OF_THE_CABINET);
  return [...drivers.map(row => Object.fromEntries(Object.entries(row).filter(([key]) => key in OLD_VALUES))), crossover_candidates?.length];
};

test('a save that is sent again after a lost answer posts no loaded value of the driver that it replaced', async () => {
  const ui = setup(storedTwoWay(), async () => { throw new Error('The speaker did not answer. Try again.'); });
  await flush();
  const posted = async () => { await ui.button('Save details').click(); return postedValues(ui); };
  type(ui, 'Build notes', 'a sealed box');
  assert.deepEqual(await posted(), [OLD_VALUES, OLD_VALUES, undefined]);
  enter(onTweeterCard(ui, 'Manufacturer and model'), 'T2');
  for (let sent = 0; sent < 2; sent += 1) assert.deepEqual(await posted(), [OLD_VALUES, {}, 0]);
  enter(onTweeterCard(ui, FIELDS.recommended_highpass_hz), 3500);
  assert.deepEqual(await posted(), [OLD_VALUES, {recommended_highpass_hz: 3500}, 0]);
});

test('a save posts the crossovers only when a person changed them: a tune can store one while the page is open', async () => {
  const initial = storedTwoWay(), custom = 'Custom driver and crossover settings', loaded = initial.draft.manual_settings;
  let lost = false;
  const ui = setup(initial, async () => { if (lost) throw new Error('No answer'); return {setup: structuredClone(initial)}; });
  await flush();
  const posted = async label => { await ui.button(label).click(); return ui.requests.pop().body.manual_settings.crossover_candidates; };
  type(ui, 'Build notes', 'a sealed box');
  assert.equal(await posted('Save details'), undefined);
  typeText(ui, custom, JSON.stringify({...loaded, driver_spacing_mm: 90}));
  assert.equal(await posted('Save custom settings'), undefined);
  lost = true;
  typeText(ui, custom, JSON.stringify({drivers: loaded.drivers}));
  assert.deepEqual(await posted('Save custom settings'), []);
  typeText(ui, custom, JSON.stringify(loaded));
  assert.deepEqual(await posted('Save custom settings'), loaded.crossover_candidates);
});

for (const [name, model, change, kept] of [
  ['another spelling keeps all', '  t1 ', () => {}, OLD_VALUES],
  ['a typed slope goes with the old minimum', 'T2', ui => enter(onTweeterCard(ui, FIELDS.recommended_highpass_slope_db_per_octave), 48), {}],
  ['a typed resistor keeps the impedance that it needs', 'T2', ui => enter(onTweeterCard(ui, 'Series resistor'), 5),
    {pad: {kind: 'series_resistor', series_ohm: 5}, nominal_impedance_ohm: 8}],
]) test(`what a save posts for a new driver: ${name}`, async () => {
  const initial = storedTwoWay(), ui = setup(initial, async () => ({setup: initial}));
  await flush();
  enter(onTweeterCard(ui, 'Manufacturer and model'), model);
  change(ui);
  await ui.button('Save details').click();
  assert.deepEqual(postedValues(ui), [OLD_VALUES, kept, kept === OLD_VALUES ? undefined : 0]);
  assert.equal(ui.status.textContent === 'Details saved.', kept === OLD_VALUES);
});

test('the custom settings post no loaded value of a replaced driver', async () => {
  const initial = storedTwoWay(), ui = setup(initial, async () => ({setup: initial}));
  await flush();
  enter(onTweeterCard(ui, 'Manufacturer and model'), 'T2');
  const settings = structuredClone(initial.draft.manual_settings);
  settings.drivers[1].required_protection_filters[0].cutoff_hz = 1800;
  typeText(ui, 'Custom driver and crossover settings', JSON.stringify(settings));
  await ui.button('Save custom settings').click();
  assert.deepEqual(postedValues(ui), [OLD_VALUES, {}, 0]);
});

for (const [model, crossovers] of [['T1', undefined], ['T2', []]]) test(`the crossover of another layout stays with its drivers: ${model}`, async () => {
  const initial = storedTwoWay(), ui = setup(initial);
  initial.draft.operator_inputs.target_models = {'main:woofer': 'W6', 'main:tweeter': 'T1'};
  initial.draft.targets = ['woofer', 'tweeter'].map(role => ({target_id: `left:${role}`, role, label: role, model: '', values: {}}));
  initial.draft.manual_settings.drivers = [];
  await flush();
  enter(control(ui, 'Manufacturer and model'), 'W6');
  enter(onTweeterCard(ui, 'Manufacturer and model'), model);
  await ui.button('Save details').click();
  assert.deepEqual(ui.requests.pop().body.manual_settings.crossover_candidates, crossovers);
});

test('a failed layout choice shows the stored choice, and the next one posts it', async () => {
  let fail = true;
  const ui = setup(undefined, async (path, choices) => {
    if (fail) throw new Error('No answer');
    return {layout: {...state('layout').layout, choices}};
  });
  await flush();
  const choose = (label, value) => control(ui, label, 'select').on.change({target: {value}});
  await choose('Amplifier channels', 3);
  assert.equal(nodes(control(ui, 'Amplifier channels', 'select')).find(n => n.selected).value, 2);
  fail = false;
  await choose('Speakers', 'stereo');
  assert.deepEqual(ui.requests.at(-1).body, {layout: 'stereo', crossover: 'active', channels: 2, cardioid: false});
});

test('a save of one card keeps or asks about the text that a person typed in another', async () => {
  const asked = [], custom = 'Custom driver and crossover settings', topology = 'Custom output layout';
  let answer = false;
  const ui = setup(state('tune'), async () => ({setup: state('tune')}), undefined, async (_message, {title}) => { asked.push(title); return answer; });
  await flush();
  const paths = () => ui.requests.splice(0).map(request => request.path);
  type(ui, 'Speaker height (m)', 1.2);
  typeText(ui, topology, '{"speaker_groups": []}');
  type(ui, 'Manufacturer and model', 'W7');
  await ui.button('Save details').click();
  assert.deepEqual([control(ui, 'Speaker height (m)').value, editor(ui, topology).value], [1.2, '{"speaker_groups": []}']);
  assert.deepEqual(paths(), ['./setup/details']);

  type(ui, 'Manufacturer and model', 'W8');
  await ui.button('Save custom layout').click();
  assert.deepEqual([paths(), asked.splice(0)], [[], ['Save custom layout?']]);

  typeText(ui, custom, '{}');
  for (const label of ['Save details', 'Load values', 'Save custom layout', 'Save to speaker']) await ui.button(label).click();
  assert.deepEqual([paths(), asked, editor(ui, custom).value], [[], [], '{}']);
  type(ui, 'Distance between', 90);
  await ui.button('Save custom settings').click();
  assert.deepEqual([paths(), asked.splice(0)], [[], ['Save custom settings?']]);
  answer = true;
  await ui.button('Save custom settings').click();
  await ui.button('Save custom layout').click();
  assert.deepEqual([paths(), asked], [['./setup/details', './setup/save-layout'], ['Save custom settings?']]);
  assert.notEqual(editor(ui, topology).value, '{"speaker_groups": []}');
});

test('a custom box with text that is no JSON object posts nothing, keeps the text and gives one answer', async () => {
  const answers = new Set();
  for (const [box, save] of [['Custom output layout', 'Save custom layout'], ['Custom driver and crossover settings', 'Save custom settings']]) {
    for (const words of ['{x', '5', 'null']) {
      const ui = setup(state('apply'));
      await flush();
      typeText(ui, box, words);
      await ui.button(save).click();
      assert.deepEqual([ui.requests, editor(ui, box).value], [[], words]);
      answers.add(ui.status.textContent);
    }
  }
  assert.equal(answers.size, 1);
});

test('failed apply never reports an active setup', async () => {
  const failed = setup(state('apply'), async () => ({result: {status: 'blocked'}, setup: state('apply')}));
  await flush();
  await failed.button('Save to speaker').click();
  assert.doesNotMatch(visible(failed.root), /setup is active/);
  assert.match(failed.status.textContent, /could not be applied/);
});

test('failed apply with a server issue shows its message and code', async () => {
  const ui = setup(state('apply'), async () => ({
    result: {status: 'needs_attention', issues: [
      {code: 'output_route_not_ready', message: 'The audio output is not ready.'},
    ]},
    setup: state('apply'),
  }));
  await flush();
  await ui.button('Save to speaker').click();
  assert.equal(ui.status.textContent, 'The audio output is not ready. (output_route_not_ready)');
});

for (const stage of ['research', 'tune']) test(`${stage} prompt can be copied manually if clipboard access fails`, async () => {
  const clipboard = {ok: false};
  const ui = setup(state(stage), undefined, clipboard);
  await flush();
  const card = stage === 'tune' ? nodes(ui.root).find(n => n.className === 'speaker-program') : ui.root;
  const copy = nodes(card).find(n => n.tag === 'button' && text(n) === 'Copy prompt');
  await copy.click();
  const prompt = nodes(card).find(n => n['aria-label'] === 'Prompt');
  assert.equal(prompt.value, ui.copies[0]);
  assert.equal(prompt.selected, true);
  assert.equal(prompt['aria-hidden'], undefined);
  assert.equal(ui.document.body.children.length, 0);
  clipboard.ok = true;
  await copy.click();
  assert.equal(nodes(card).find(n => n['aria-label'] === 'Prompt'), undefined);
});

test('an output that a person chose stays through a save of another card until “Save layout” stores it', async () => {
  const stored = state('apply');
  stored.draft.targets = [{target_id: 'main:tweeter', role: 'tweeter', label: 'Tweeter', model: 'T1', values: {}}];
  stored.layout.driver_styles = [{value: 'dome_tweeter', label: 'Dome tweeter'}];
  stored.layout.outputs = [0, 1].map(value => ({value, label: `Output ${value + 1}`}));
  stored.layout.topology.speaker_groups = [{id: 'main', label: 'Speaker', channels: [{role: 'tweeter', driver_style: null, physical_output_index: 1}]}];
  const ui = setup(stored, async (path, body) => {
    if (path === './setup/details') stored.draft.targets[0].driver_style = body.driver_styles['main:tweeter'];
    if (path === './setup/save-layout') stored.layout.topology = body.output_topology;
    return {setup: structuredClone(stored)};
  });
  await flush();
  const choose = (label, value) => control(ui, label, 'select').on.change({target: {value}});
  const shown = () => nodes(control(ui, 'tweeter output', 'select')).find(n => n.selected).value;
  choose('tweeter output', '0');
  assert.equal(JSON.parse(editor(ui, 'Custom output layout').value).speaker_groups[0].channels[0].physical_output_index, 0);
  choose('High-frequency driver type', 'dome_tweeter');
  await ui.button('Save details').click();
  await ui.button('Save to speaker').click();
  assert.equal(shown(), 0);
  await ui.button('Save layout').click();
  assert.deepEqual(ui.requests.map(request => request.path), ['./setup/details', './setup/save-layout']);
  assert.deepEqual(ui.requests[1].body.output_topology.speaker_groups[0].channels,
    [{role: 'tweeter', driver_style: 'dome_tweeter', physical_output_index: 0}]);
  await ui.button('Save to speaker').click();
  assert.equal(ui.requests.at(-1).path, './setup/apply');
});
