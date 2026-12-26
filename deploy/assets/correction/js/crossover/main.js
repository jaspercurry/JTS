// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import { jtsConfirm } from '/assets/shared/js/dialog.js';
import { getJSON, postJSON } from '/assets/shared/js/http.js';
import { positionDiagram, positionCaption } from './position-diagram.js';
import { UNIT_IMPERIAL, UNIT_METRIC, currentUnits, formatDistances, setUnits } from './units.js';

const els = {
  roundLines: document.getElementById('crossover-round-lines'),
  roundChoice: document.getElementById('crossover-round-choice'),
  roundSelect: document.getElementById('crossover-round-select'),
  roundSummary: document.getElementById('crossover-round-summary'),
  roundStart: document.getElementById('crossover-round-start'),
  verdict: document.getElementById('crossover-verdict'),
  applied: document.getElementById('crossover-applied'),
  steps: document.getElementById('crossover-steps'),
  nudges: document.getElementById('crossover-nudges'),
  action: document.getElementById('crossover-action'),
  capture: document.getElementById('crossover-capture'),
  walk: document.getElementById('crossover-walk'),
  walkUnitsImperial: document.getElementById('crossover-units-imperial'),
  walkUnitsMetric: document.getElementById('crossover-units-metric'),
  walkProgress: document.getElementById('crossover-walk-progress'),
  walkDiagram: document.getElementById('crossover-walk-diagram'),
  walkCaption: document.getElementById('crossover-walk-caption'),
  walkHeadline: document.getElementById('crossover-walk-headline'),
  walkDetail: document.getElementById('crossover-walk-detail'),
  walkAction: document.getElementById('crossover-walk-action'),
  captureStatus: document.getElementById('crossover-capture-status'),
  captureStop: document.getElementById('crossover-capture-stop'),
  status: document.getElementById('capture-status'),
  runCard: document.getElementById('crossover-run'),
  activeOnly: document.querySelectorAll('[data-active-only]'),
};

let envelope = null;
// True from the moment a start answers until the next envelope renders: `envelope` then predates the
// capture it started.
let envelopeStale = false;
let busy = false;
// The status line acknowledges a take ('Measurement started.'): stale once the
// page waits for a person again or nothing is live (#5632 F9).
let takeAcknowledged = false;
let stopInFlight = false;
let refreshInFlight = null;
let refreshQueued = false;
let renderEpoch = 0;
let pollTimer = null;
let lastPollDelayMs = null;
// The last envelope rendered, as JSON: a fetch that returns it again renders nothing.
let renderedKey = null;
// The last envelope rendered waits at the idle cadence: no fetch while hidden, a failed fetch stays quiet.
let renderedIdle = false;
let statusShown = ['', '', null];
let fetchErrorCovered = null;

const POLL_MS = 1500;
const RETRY_MS = 5000;
// ms between fetches on any other screen with no run in flight, only while visible: a run an
// agent starts reaches an open page, and a stale page offers no old action.
const IDLE_POLL_MS = 5000;
// While the tab is hidden (screen off), poll far less often instead of
// stopping outright — a stopped poller can't auto-advance the wizard when the
// measurement finishes. Normal cadence resumes on visibilitychange (and on
// the next render() call after that).
const HIDDEN_POLL_MS = 10000;
const CAPTURE_STOPPABLE = new Set(['awaiting_join', 'starting', 'awaiting_capture']);
// Wind-down: in flight, but the captures are over and the session is draining
// its own work. A walkthrough has nothing to say here — the status line
// narrates it instead.
const CAPTURE_WINDING_DOWN = new Set(['stopping']);
const CAPTURE_IN_FLIGHT = new Set([...CAPTURE_STOPPABLE, ...CAPTURE_WINDING_DOWN]);

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === 'class') node.className = value;
    else if (key === 'text') node.textContent = String(value);
    else if (key === 'disabled') node.disabled = Boolean(value);
    else node.setAttribute(key, String(value));
  }
  for (const child of children) node.append(child);
  return node;
}

// `action` (optional, issue #1820/#1821) renders the refusal's own resolution
// control beside the message. It exists because a SESSION-OPEN refusal never
// reaches the envelope: the envelope renders from a persisted `failure`, and the
// pre-flight refuses before any state is written, on purpose. Without this the
// household read "review the limits in speaker setup" as flat text and
// had to go find the control themselves — one navigation plus one click, for a
// refusal whose exact remedy the server already named. The server sends it in
// the 400 body (`next_action`), from the same registry entry the hard-stop
// screen would have read. `render()` clears only a take's acknowledgement, so
// the control survives the refresh that follows a failed action.
function setStatus(message, tone = '', action = null) {
  takeAcknowledged = false;
  fetchErrorCovered = null;
  statusShown = [message, tone, action];
  els.status.dataset.tone = tone;
  const href = action?.href || '';
  // A link to this page only reloads it and loses the message.
  if (!href || href === '/sound/speaker/crossover/') {
    els.status.textContent = message || '';
    return;
  }
  els.status.replaceChildren(
    document.createTextNode(message || ''),
    el('a', {
      class: 'btn btn--primary capture-status__action',
      href,
      text: action.label || 'Continue',
    }),
  );
}

// A failed envelope fetch's text holds only until the next good fetch puts back the line it covered.
function showFetchError(error) {
  const covered = fetchErrorCovered || {status: statusShown, acknowledged: takeAcknowledged};
  setStatus(error.message, 'bad');
  fetchErrorCovered = covered;
}

function clearFetchError() {
  if (!fetchErrorCovered) return;
  const {status, acknowledged} = fetchErrorCovered;
  setStatus(...status);
  takeAcknowledged = acknowledged;
}

function renderRoundChoice() {
  const choice = (envelope?.round_choices || []).find(row => row.id === els.roundSelect.value);
  els.roundSummary.replaceChildren(...(choice?.lines || []).map(text => el('p', {class: 'form-hint', text})));
  els.roundStart.replaceChildren();
  if (choice?.action) {
    const button = el('button', {class: 'btn btn--primary', type: 'button', text: choice.action.label, disabled: busy});
    button.addEventListener('click', () => runAction(choice.action, button));
    els.roundStart.append(button);
  }
}

function renderRound(env) {
  els.roundLines?.replaceChildren(...(env.round_lines || []).map(text => el('p', {class: 'form-hint', text})));
  if (!els.roundChoice) return;
  const choices = env.round_choices || [];
  els.roundChoice.hidden = !choices.length;
  const key = JSON.stringify({choices, busy});
  if (els.roundChoice.dataset.key === key) return;
  els.roundChoice.dataset.key = key;
  if (!choices.length) return;
  const selected = els.roundSelect.value || choices.find(row => row.default)?.id;
  els.roundSelect.replaceChildren(...choices.map(row => el('option', {value: row.id, text: row.label})));
  els.roundSelect.value = selected;
  els.roundSelect.disabled = busy;
  renderRoundChoice();
}

// The active-only parts are served hidden. A speaker
// with no active crossover (`screen: not_applicable`) keeps them hidden and
// shows the run card only for a run or an action.
function renderKind(env) {
  const active = env.active !== false;
  for (const node of els.activeOnly) node.hidden = !active;
  els.runCard.hidden = !active && !env.capture && !env.next_action && !env.alternate_actions?.length;
}

function renderSteps(steps) {
  const rows = (Array.isArray(steps) ? steps : []).map((step) => {
    const item = el('li', {class: `wizard-step ${step.status || 'pending'}`});
    item.append(
      el('span', {class: 'wizard-step__dot', 'aria-hidden': 'true'}),
      el('span', {class: 'wizard-step__label', text: step.label || step.id || 'Step'}),
    );
    return item;
  });
  els.steps.replaceChildren(...rows);
}

// Durable "a crossover is applied" signal, separate from the per-run step
// stepper above (crossover_envelope.py's `_applied_chip` / `applied` field):
// a manual/automatic crossover can be applied while the CURRENT measurement
// run is still mid-way, or hasn't started at all. `state === "none"` keeps
// the chip hidden via the native `hidden` attribute (app.css's
// `[hidden] { display: none !important; }`).
function renderApplied(applied) {
  const state = applied && applied.state ? String(applied.state) : 'none';
  els.applied.hidden = state === 'none';
  els.applied.textContent = state === 'none' ? '' : (applied.label || '');
  els.applied.dataset.state = state;
  const isApplied = state === 'manual' || state === 'automatic' || state === 'applied';
  els.applied.className = isApplied ? 'badge badge--ok' : 'badge badge--idle';
}

function renderNudges(nudges) {
  const rows = (Array.isArray(nudges) ? nudges : []).map((nudge) =>
    el('p', {
      class: `wizard-nudge ${nudge.severity === 'warn' ? 'warn' : 'info'}`,
      text: nudge.text || '',
    }),
  );
  els.nudges.replaceChildren(...rows);
}

function renderActions(primary, alternates = [], note = '', timing = {}) {
  els.action.replaceChildren();
  const actions = [primary, ...(Array.isArray(alternates) ? alternates : [])]
    .filter(Boolean);
  actions.forEach((action, index) => {
    const className = action === primary ? 'btn btn--primary' : 'btn btn--ghost';
    let control;
    if (action.href && !action.endpoint) {
      control = el('a', {
        class: className,
        href: action.href,
        text: action.label || 'Continue',
      });
    } else {
      const fields = Array.isArray(action.fields) ? action.fields : [];
      if (!fields.length) {
        const button = el('button', {
          class: className,
          type: 'button',
          disabled: busy || action.enabled === false,
          text: action.label || 'Continue',
        });
        button.addEventListener('click', () => runAction(action, button));
        control = button;
      } else {
        const form = el('form', {class: 'action-form'});
        const inputs = [];
        fields.forEach((field, fieldIndex) => {
          const inputId = `crossover-action-${index}-${fieldIndex}`;
          const inputAttrs = {
            id: inputId,
            type: field.type || 'text',
            name: field.name || '',
            step: field.step || 'any',
          };
          if (field.required) inputAttrs.required = '';
          const input = el('input', inputAttrs);
          inputs.push({field, input});
          form.append(el('div', {class: 'field'}, [
            el('label', {
              for: inputId,
              text: field.label || field.name || 'Value',
            }),
            input,
          ]));
        });
        const button = el('button', {
          class: className,
          type: 'submit',
          disabled: busy || action.enabled === false,
          text: action.label || 'Continue',
        });
        form.append(button);
        form.addEventListener('submit', (event) => {
          event.preventDefault();
          if (!form.reportValidity()) return;
          const body = {...(action.body || {})};
          inputs.forEach(({field, input}) => {
            body[field.name] = field.type === 'number'
              ? Number(input.value) : input.value;
          });
          runAction({...action, body}, button);
        });
        control = form;
      }
    }
    els.action.append(control);
  });
  for (const text of [timing.saved, timing.verification, note]) {
    if (text) els.action.append(el('p', {class: 'form-hint', text}));
  }
}

// The prompt the walk is standing on, kept across the poll that follows a
// release. The gate clears `position_pending` the moment the capture is
// admitted, so without this the panel would drop from "Measurement 3 of 9 —
// turn the microphone to +7°" to a bare status line for the whole 25 s the
// tone plays, and the household would lose their place mid-round. Cleared
// once neither a live capture nor a round's hold describes a spot, so it can
// never describe a session that is over.
let walkPrompt = null;
let walkGeometry = null;
let lastWalkKey = null;

// A stable serialization of exactly what renderWalk builds — the same
// tap-preserving discipline as actionRowKey. renderWalk runs on every 1.5 s
// poll, and rebuilding the release button under a finger that is already
// down is how hardware round 4 lost taps on the action row.
function walkKey(prompt, pending, yielded, progress) {
  return JSON.stringify({prompt, pending: pending || null, yielded, busy, progress});
}

// See ADR-0296: the server owns each mover’s actions.
function renderWalkDiagram(pending) {
  const degrees = pending ? pending.degrees : 0;
  const verticalDeg = pending ? pending.vertical_deg : 0;
  const show = Boolean(pending) && (degrees || verticalDeg);
  els.walkDiagram.hidden = !show;
  els.walkCaption.hidden = !show;
  if (!show) {
    els.walkDiagram.replaceChildren();
    return;
  }
  els.walkDiagram.replaceChildren(positionDiagram(degrees, verticalDeg));
  els.walkCaption.textContent = positionCaption(degrees, verticalDeg);
}

// Re-applies the units preference to the currently displayed prompt without
// waiting for the next 1.5 s poll -- the diagram itself is unit-agnostic
// (degrees/vertical_deg, not text), so only the two prose lines need it.
function refreshUnitsDisplay() {
  if (!walkPrompt) return;
  els.walkHeadline.textContent = formatDistances(walkPrompt.title || '');
  els.walkDetail.textContent = formatDistances(walkPrompt.body || '');
}

function setUnitsButtons(unit) {
  const metric = unit === UNIT_METRIC;
  els.walkUnitsMetric.setAttribute('aria-pressed', String(metric));
  els.walkUnitsImperial.setAttribute('aria-pressed', String(!metric));
}

function walkingCapture(capture) {
  return captureIsActive(capture) && !CAPTURE_WINDING_DOWN.has(capture.status);
}

// The hold a person releases on this page: the capture's own, else a
// measurement round's (`round`, the envelope's `pending`).
function humanHold(capture, round) {
  const held = walkingCapture(capture) ? (capture.join || capture.position_pending) : round;
  return held && held.mover === 'human' ? held : null;
}

function renderWalk(capture, {yielded, round = null}) {
  const walking = walkingCapture(capture);
  const pending = humanHold(capture, round);
  // The entry the gate is EXECUTING, and the only thing that moves during a
  // pose batch: configs 2..N are granted under the first config's release, so
  // no second hold is published and the retained prompt would otherwise freeze
  // the progress line for the whole batch. An open hold outranks it: the gate
  // never publishes both, so a `current` beside one is a stale leftover.
  const current = walking && !pending ? capture.position_current : null;
  if (pending && pending.prompt) walkPrompt = pending.prompt;
  if (pending) walkGeometry = {degrees: pending.degrees, vertical_deg: pending.vertical_deg};
  if (!walking && !pending) { walkPrompt = null; walkGeometry = null; }
  const show = Boolean((walking || pending) && walkPrompt && !yielded);
  const progress = show
    ? ((current && current.prompt.progress) || walkPrompt.progress || '')
    : '';
  const key = walkKey(show ? walkPrompt : null, show ? pending : null, yielded, progress);
  if (key === lastWalkKey) return;
  lastWalkKey = key;
  els.walk.hidden = !show;
  if (!show) {
    els.walkAction.replaceChildren();
    return;
  }
  els.walkProgress.textContent = progress;
  els.walkHeadline.textContent = formatDistances(walkPrompt.title || '');
  els.walkDetail.textContent = formatDistances(walkPrompt.body || '');
  els.walkDetail.hidden = !walkPrompt.body;
  renderWalkDiagram(walkGeometry);
  if (!walking) {
    // A round's hold: renderActionRow carries its buttons.
    els.walkAction.replaceChildren();
  } else if (pending && pending.actions?.length) {
    els.walkAction.replaceChildren(...pending.actions.map((action, index) => {
      const button = el('button', {
        class: index === 0 ? 'btn btn--primary' : 'btn btn--ghost',
        type: 'button',
        disabled: busy,
        text: action.label,
      });
      button.addEventListener('click', () => runAction(action, button));
      return button;
    }));
  } else {
    els.walkAction.replaceChildren(
      el('p', {
        class: 'measurement-row__meta',
        text: 'Recording this spot — keep still until the tone stops.',
      }),
    );
  }
}

function renderCapture(capture, {suppressConnectAffordance = false, round = null} = {}) {
  const active = capture && CAPTURE_IN_FLIGHT.has(capture.status);
  const stoppable = capture && CAPTURE_STOPPABLE.has(capture.status);
  els.capture.hidden = !active;
  els.captureStop.hidden = !stoppable;
  els.captureStop.disabled = stopInFlight;
  // Ahead of the status branches below, all of which return early: the walk is
  // a property of the SESSION, not of the branch that happens to be describing
  // it, and it has to be torn down on the terminal ones too.
  renderWalk(capture, {yielded: suppressConnectAffordance, round});
  if (!active) {
    if (capture && capture.status === 'failed') {
      setStatus(capture.error || 'Capture failed. Retry this step.', 'bad');
    } else if (capture && capture.status === 'stopped') {
      setStatus(capture.error || 'Measurement stopped safely.', 'ok');
    } else if (capture && capture.status === 'complete') {
      setStatus('Capture complete.', 'ok');
    }
    return;
  }
  if (capture.status === 'stopping') {
    els.captureStatus.textContent = 'Stopping playback and restoring the speaker safely…';
    return;
  }
  const awaitingReader = Boolean(
    !suppressConnectAffordance &&
    (capture.join || capture.position_pending)?.mover === 'human',
  );
  els.captureStatus.textContent = awaitingReader
    ? 'The tone plays as soon as you confirm the microphone is in place.'
    : 'Measuring on the microphone plugged into the speaker.';
}

function captureIsActive(capture) {
  return Boolean(capture && CAPTURE_IN_FLIGHT.has(capture.status));
}

function sessionBusy(env) {
  return captureIsActive(env.capture) || Boolean(env.busy);
}

function idle(env) {
  return !sessionBusy(env) && env.screen !== 'awaiting_plan' && env.screen !== 'finished';
}

function pollDelay(env) {
  return idle(env) ? IDLE_POLL_MS : POLL_MS;
}

// Keep the action row stable across polls so a tap cannot lose its target.
let lastActionRowKey = null;

// A stable, order-preserving serialization of exactly what the action-row
// builder below would build from these inputs — the fields the DOM
// actually depends on, nothing else (no envelope fields like verdict_text/
// steps that render() already updates through their own, non-destructive
// setters).
function actionRowKey(primary, alternates, note, timing) {
  return JSON.stringify({primary: primary || null, alternates, note, timing, busy});
}

// One gate for every render and action completion prevents competing capture controls.
function renderActionRow(env) {
  if (!env) return;
  const captureActive = sessionBusy(env);
  // A live capture suppresses new actions unless the envelope marks them
  // show_during_capture; the same rule applies to primary and alternate actions.
  const showPrimary = !captureActive
    || (env.next_action && env.next_action.show_during_capture);
  const alternates = Array.isArray(env.alternate_actions) ? env.alternate_actions : [];
  const shownAlternates = captureActive
    ? alternates.filter((action) => action && action.show_during_capture)
    : alternates;
  const primary = showPrimary ? env.next_action : null;
  // W6.12: the row builder below unconditionally tears down and rebuilds
  // the row (els.action.replaceChildren()), which every ~1.5s poll
  // (render()'s own call, below) ran through even when NOTHING about the
  // row had changed — hardware round 4 lost 4 taps this way, the classic
  // "the poll fired between pointerdown and click and replaced the button
  // out from under the tap" failure mode. Skip the rebuild when the row
  // would come out byte-identical to what is already on screen; busy is
  // included in the key because it changes each button's baked-in
  // `disabled` without otherwise touching primary/alternates (see
  // stopCapture/runAction's finally blocks, which rely on THIS
  // function re-rendering once busy flips back to false).
  const actions = env.pending?.actions;
  const shownPrimary = actions ? actions[0] : primary;
  const shownActions = actions ? actions.slice(1) : shownAlternates;
  const key = actionRowKey(shownPrimary, shownActions, env.action_note, env.timing);
  if (key === lastActionRowKey) return;
  lastActionRowKey = key;
  renderActions(shownPrimary, shownActions, env.action_note, env.timing || {});
}

// One primary control at a time: closing's Save/Record-again actions make the
// capture block and walkthrough yield, so they cannot compete for the next step.
// A round's own actions (`pending`) take the action row instead, so a round's
// hold keeps its placement card even beside a live failure's retake.
function screenOwnsLiveControl(env) {
  return Boolean(env && !env.pending && env.next_action && env.next_action.show_during_capture);
}

function render(env, key = JSON.stringify(env)) {
  renderedKey = key;
  renderedIdle = idle(env);
  envelope = env;
  envelopeStale = false;
  if (takeAcknowledged && (humanHold(env.capture, env.pending) || !sessionBusy(env))) setStatus('');
  els.verdict.textContent = env.verdict_text || '';
  renderKind(env);
  renderRound(env);
  renderApplied(env.applied);
  renderSteps(env.steps);
  renderNudges(env.nudges);
  renderCapture(env.capture, {
    suppressConnectAffordance: screenOwnsLiveControl(env),
    round: env.pending,
  });
  renderActionRow(env);
  schedulePoll(pollDelay(env));
}

async function stopCapture() {
  if (stopInFlight) return;
  busy = true;
  stopInFlight = true;
  renderEpoch += 1;
  renderedKey = null;
  els.captureStop.disabled = true;
  setStatus('Stopping safely…');
  try {
    const response = await postJSON('/sound/speaker/crossover/capture-cancel', {});
    renderCapture(response.capture);
    schedulePoll(POLL_MS);
    await refresh();
  } catch (error) {
    setStatus(error && error.message ? error.message : String(error), 'bad');
  } finally {
    busy = false;
    stopInFlight = false;
    renderActionRow(envelope);
  }
}

async function runAction(action, button) {
  if (busy || !action.endpoint) return;
  let body = action.body || {};
  // An arm plan starts only on the operator's word that the arm's path is clear; a cancel posts nothing.
  if (action.confirm) {
    const {title, message, confirm_label: confirmLabel, attest} = action.confirm;
    if (!await jtsConfirm(message, {title, confirmLabel}) || busy) return;
    body = {...body, [attest]: true};
  }
  busy = true;
  // An older envelope fetch may already be in flight. Invalidate its render;
  // the serialized refresh queued after this mutation is the new authority.
  renderEpoch += 1;
  renderedKey = null;
  button.disabled = true;
  setStatus('Working…');
  let captureStarted = false;
  try {
    const response = await postJSON(action.endpoint, body);
    captureStarted = CAPTURE_STOPPABLE.has(response?.capture?.status);
    if (captureStarted) {
      envelopeStale = true;
      if (els.roundChoice) els.roundChoice.hidden = true;
      renderCapture(response.capture);
      // The response's capture hasn't landed in `envelope` yet (that happens
      // inside refresh() below) — hide the action row immediately against
      // the capture we just started rather than waiting a round trip.
      renderActionRow({capture: response.capture, next_action: null, alternate_actions: []});
      schedulePoll(POLL_MS);
    }
    // A join answers before any sound: the tone waits for the placement.
    const released = Boolean(response?.released);
    const takeStarted = (captureStarted && response.capture.status !== 'awaiting_join') || released;
    if (response?.status === 'needs_attention') setStatus(response.issues[0].message, 'bad');
    else setStatus(takeStarted ? 'Measurement started.' : 'Updated.', 'ok');
    takeAcknowledged = captureStarted || released || sessionBusy(envelope);
    await refresh();
  } catch (error) {
    // An apply that did not load answers with `issue`, not with `error`.
    const failureMessage = error?.body?.issue?.message || error?.message || String(error);
    const refusalAction = error && error.body && error.body.next_action
      ? error.body.next_action : null;
    setStatus(failureMessage, 'bad', refusalAction);
    try {
      await refresh();
      setStatus(failureMessage, 'bad', refusalAction);
    } catch (refreshError) {
      const refreshMessage = refreshError && refreshError.message
        ? refreshError.message : String(refreshError);
      setStatus(
        `${failureMessage} Latest state could not be refreshed: ${refreshMessage}`,
        'bad',
        refusalAction,
      );
    }
  } finally {
    busy = false;
    // render() ran inside the refresh above while `busy` was still true, so the
    // controls it built carry a baked-in `disabled` that nothing else clears
    // before the next poll. Rebuild them from the latest envelope, unless it
    // predates a capture this action started: it would offer a second Start,
    // which opens a second bundle before the server refuses it.
    if (envelope && !envelopeStale) {
      renderRound(envelope);
      renderActionRow(envelope);
      renderWalk(envelope.capture, {
        yielded: screenOwnsLiveControl(envelope),
        round: envelope.pending,
      });
    }
  }
}

function schedulePoll(delayMs) {
  lastPollDelayMs = delayMs;
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  const hidden = typeof document !== 'undefined' && document.visibilityState === 'hidden';
  if (delayMs === null || (hidden && renderedIdle)) return;
  const effectiveDelay = hidden ? Math.max(delayMs, HIDDEN_POLL_MS) : delayMs;
  pollTimer = setTimeout(() => {
    pollTimer = null;
    refresh().catch((error) => {
      // Idle: keep the page as it is and try again at the next cadence.
      if (renderedIdle) return schedulePoll(IDLE_POLL_MS);
      showFetchError(error);
      schedulePoll(RETRY_MS);
    });
  }, effectiveDelay);
}

async function runRefreshQueue() {
  do {
    refreshQueued = false;
    const epoch = renderEpoch;
    const env = await getJSON('/sound/speaker/crossover/envelope?program=' + encodeURIComponent(els.roundSelect?.value || new URLSearchParams(window.location.search).get('program') || ''));
    clearFetchError();
    const key = JSON.stringify(env);
    if (epoch !== renderEpoch) continue;
    if (key === renderedKey) schedulePoll(pollDelay(env));
    else render(env, key);
  } while (refreshQueued);
}

function refresh() {
  if (refreshInFlight) {
    refreshQueued = true;
    return refreshInFlight;
  }
  refreshInFlight = runRefreshQueue().finally(() => {
    refreshInFlight = null;
  });
  return refreshInFlight;
}

if (typeof document !== 'undefined') {
  els.captureStop.addEventListener('click', stopCapture);
  els.roundSelect?.addEventListener('change', () => {
    renderRoundChoice();
    renderEpoch += 1;
    renderedKey = null;
    refresh().catch(showFetchError);
  });
  // Page-local units preference (#3629, #1941 Q2): a static toggle, wired
  // once here like Stop above -- unlike the walk's own action
  // button, it is never rebuilt by a render pass.
  setUnitsButtons(currentUnits());
  els.walkUnitsImperial.addEventListener('click', () => {
    setUnits(UNIT_IMPERIAL);
    setUnitsButtons(UNIT_IMPERIAL);
    refreshUnitsDisplay();
  });
  els.walkUnitsMetric.addEventListener('click', () => {
    setUnits(UNIT_METRIC);
    setUnitsButtons(UNIT_METRIC);
    refreshUnitsDisplay();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') {
      // Re-apply whichever cadence is already in effect — schedulePoll()
      // stretches it to HIDDEN_POLL_MS itself; a null intent (no active
      // reason to poll) stays null.
      schedulePoll(lastPollDelayMs);
      return;
    }
    refresh().catch((error) => {
      showFetchError(error);
      schedulePoll(RETRY_MS);
    });
  });
}

refresh().catch((error) => {
  showFetchError(error);
  schedulePoll(RETRY_MS);
});
