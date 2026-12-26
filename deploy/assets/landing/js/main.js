// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// The landing page's hero controls: volume, the stereo-pair banner, the source selector and
// the assistant pause. Capability gating and the status-* sublabels are shared with the area
// hubs, in shared/js/settings-status.js.

import { jsonHeaders, startPolling } from "/assets/shared/js/http.js";
import { localWebHost } from "/assets/shared/js/local-web-host.js";
import {
  bakedCaps,
  initSettingsStatus,
  setStatusText,
} from "/assets/shared/js/settings-status.js";

// Volume slider. Optimistic: the fill follows local gestures immediately, and local intent
// owns the slider while a write is pending.
function initVolume() {
  var hit = document.getElementById('vol-control');
  var fill = document.getElementById('vol-fill');
  var percentEl = document.getElementById('vol-percent');
  var safetyNote = document.getElementById('volume-safety-note');
  var dragging = false;
  var pending = null;
  var inFlight = false;
  var flushing = false;
  var safetyMuted = false;
  // The owner of a measurement hold (jasper-control refuses the write with 409; see
  // measurement_window/hold.py). Set by that 409 or by poll(); only poll(), from /volume's
  // own `measurement` field, clears it, never a local deadline.
  var heldOwner = null;
  var desiredPct = null;
  var ignorePollUntil = 0;
  var pollInFlight = false;
  var lastSentAt = 0;
  var THROTTLE_MS = 150;
  // External controls (Mac USB slider, paired remote, voice) converge through the same
  // /volume snapshot. Every IDLE_MS is enough to notice that one of them moved the level;
  // for FOLLOW_MS after that, POLL_MS keeps up with a knob that is still turning.
  var POLL_MS = 500;
  var IDLE_MS = 2000;
  var FOLLOW_MS = 5000;
  var followUntil = 0;
  var nextAskAt = 0;
  var SETTLE_MS = 1500;
  // Last level the server CONFIRMED: what the UI falls back to when a write fails, so the
  // fill never keeps displaying a drag the speaker rejected (on a bonded follower with its
  // leader down, every write 502s).
  var lastServerPct = null;
  var pollFails = 0;

  function markWriteFailed() {
    if (dragging || pending !== null) return;
    if (lastServerPct !== null) setUI(lastServerPct);
    percentEl.textContent = '\u2014';
  }

  function clampPct(pct) {
    return Math.max(0, Math.min(100, Math.round(pct)));
  }

  function setUI(pct) {
    pct = clampPct(pct);
    fill.style.width = pct + '%';
    percentEl.textContent = pct + '%';
    hit.setAttribute('aria-valuenow', String(pct));
    hit.setAttribute('aria-valuetext', pct + '%');
  }

  // Two independent flags, so clearing one never re-enables a fader the other still owns.
  function controlLocked() {
    return safetyMuted || heldOwner !== null;
  }

  function refreshControlDisabled() {
    var disabled = controlLocked();
    hit.classList.toggle('safety-muted', disabled);
    if (disabled) {
      hit.setAttribute('aria-disabled', 'true');
    } else {
      hit.removeAttribute('aria-disabled');
    }
  }

  function setSafetyMuted(muted) {
    safetyMuted = !!muted;
    if (safetyNote) safetyNote.hidden = !safetyMuted;
    if (safetyMuted) {
      dragging = false;
      pending = null;
      desiredPct = null;
      ignorePollUntil = 0;
      hit.setAttribute('aria-describedby', 'volume-safety-note');
    } else {
      hit.removeAttribute('aria-describedby');
    }
    refreshControlDisabled();
  }

  // poll() clears it when the SERVER reports the hold gone.
  function applyMeasurementHold(owner) {
    heldOwner = owner;
    dragging = false;
    pending = null;
    desiredPct = null;
    ignorePollUntil = 0;
    percentEl.textContent = 'Held by ' + owner + ' for measurement';
    refreshControlDisabled();
  }

  function clearMeasurementHold() {
    if (heldOwner === null) return;
    heldOwner = null;
    refreshControlDisabled();
  }

  function xToPercent(clientX) {
    var rect = hit.getBoundingClientRect();
    if (!rect.width) return 0;
    return ((clientX - rect.left) / rect.width) * 100;
  }

  function setFromPointer(e) {
    if (controlLocked()) return;
    var pct = clampPct(xToPercent(e.clientX));
    setUI(pct);
    sendThrottled(pct);
  }

  function localVolumeDirty() {
    return dragging || flushing || inFlight || pending !== null ||
           Date.now() < ignorePollUntil;
  }

  function sendThrottled(pct) {
    if (controlLocked()) return;
    desiredPct = clampPct(pct);
    pending = desiredPct;
    ignorePollUntil = Date.now() + SETTLE_MS;
    if (flushing) return;
    flush();
  }

  async function flush() {
    if (flushing) return;
    flushing = true;
    try {
      while (pending !== null) {
        var wait = Math.max(0, lastSentAt + THROTTLE_MS - Date.now());
        if (wait > 0) await new Promise(function(r) { setTimeout(r, wait); });
        var toSend = pending;
        pending = null;
        inFlight = true;
        lastSentAt = Date.now();
        try {
          var resp = await fetch('/volume/set', {
            method: 'POST',
            headers: jsonHeaders(),
            body: JSON.stringify({percent: toSend}),
          });
          if (resp.ok) {
            var data = await resp.json();
            if (typeof data.percent === 'number') {
              lastServerPct = data.percent;
            }
            if (!dragging && pending === null && toSend === desiredPct &&
                typeof data.percent === 'number') {
              setUI(data.percent);
            }
          } else if (resp.status === 409) {
            var holdBody = null;
            try { holdBody = await resp.json(); } catch (_) {}
            var measurement = holdBody && holdBody.measurement;
            var owner = holdBody && typeof holdBody.owner === 'string'
              ? holdBody.owner
              : (measurement && typeof measurement.owner === 'string'
                ? measurement.owner : null);
            if (owner) {
              applyMeasurementHold(owner);
            } else if (holdBody && holdBody.active_speaker_setup) {
              setSafetyMuted(true);
            } else {
              markWriteFailed();
            }
          } else {
            markWriteFailed();
          }
        } catch (_) {
          markWriteFailed();
        } finally {
          inFlight = false;
        }
      }
    } finally {
      flushing = false;
    }
  }

  hit.addEventListener('pointerdown', function(e) {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    if (controlLocked()) {
      e.preventDefault();
      return;
    }
    dragging = true;
    try { hit.focus({preventScroll: true}); } catch (_) { hit.focus(); }
    try { hit.setPointerCapture(e.pointerId); } catch (_) {}
    setFromPointer(e);
    e.preventDefault();
  });
  hit.addEventListener('pointermove', function(e) {
    if (!dragging) return;
    setFromPointer(e);
    e.preventDefault();
  });
  function endDrag(e) {
    if (!dragging) return;
    dragging = false;
    try { hit.releasePointerCapture(e.pointerId); } catch (_) {}
    setFromPointer(e);
  }
  hit.addEventListener('pointerup', endDrag);
  hit.addEventListener('pointercancel', endDrag);
  hit.addEventListener('lostpointercapture', function() {
    dragging = false;
  });

  hit.addEventListener('keydown', function(e) {
    var current = parseInt(hit.getAttribute('aria-valuenow') || '0', 10);
    var next = current;
    switch (e.key) {
      case 'ArrowLeft':
      case 'ArrowDown':  next = current - 5;  break;
      case 'ArrowRight':
      case 'ArrowUp':    next = current + 5;  break;
      case 'PageDown':   next = current - 10; break;
      case 'PageUp':     next = current + 10; break;
      case 'Home':       next = 0;            break;
      case 'End':        next = 100;          break;
      default: return;
    }
    e.preventDefault();
    if (controlLocked()) return;
    next = clampPct(next);
    setUI(next);
    sendThrottled(next);
  });

  // Decided by the SERVER in every answer: a short measurement can release its hold well
  // before any deadline a client could guess.
  function holdOwnerFrom(data) {
    var measurement = data && data.measurement;
    return measurement && measurement.active &&
      typeof measurement.owner === 'string' ? measurement.owner : null;
  }

  async function poll() {
    if (localVolumeDirty() || Date.now() < nextAskAt) return;
    if (document.visibilityState === 'hidden') return;
    if (pollInFlight) return;
    pollInFlight = true;
    try {
      var resp = await fetch('/volume');
      if (resp.ok) {
        var data = await resp.json();
        pollFails = 0;
        var holdOwner = holdOwnerFrom(data);
        if (holdOwner !== null) {
          if (heldOwner !== holdOwner) applyMeasurementHold(holdOwner);
        } else if (heldOwner !== null) {
          clearMeasurementHold();
        }
        if (typeof data.percent === 'number') {
          if (data.percent !== lastServerPct) followUntil = Date.now() + FOLLOW_MS;
          lastServerPct = data.percent;
          if (holdOwner === null) setUI(data.percent);
        }
        if (Date.now() >= followUntil) nextAskAt = Date.now() + IDLE_MS;
        return;
      }
    } catch (_) {
    } finally {
      pollInFlight = false;
    }
    // Volume truth unavailable (e.g. a bonded follower whose pair leader is down: the
    // forward 502s). After three misses show a dash instead of a stale number.
    pollFails += 1;
    if (pollFails >= 3) {
      percentEl.textContent = '\u2014';
      nextAskAt = Date.now() + IDLE_MS;
    }
  }

  startPolling(poll, { intervalMs: POLL_MS });
  // The server refuses an unsafe write (409) and flush() locks on that
  // refusal, so the shared 20 s snapshot is soon enough here.
  return function handleSystemSnapshot(data) {
    var safety = data && data.active_speaker_output_safety;
    setSafetyMuted(safety && safety.safety_muted);
  };
}

// Stereo-pair banner. On a FOLLOWER the source selector hides (sources play through the
// leader) and the volume slider is relabeled: jasper-control forwards its volume requests, so
// it controls the PAIR volume. Untrusted grouping fields reach the DOM as text nodes only; the
// leader link is built only for a stable .local web host.
function initPairBanner() {
  var banner = document.getElementById('pair-banner');
  var text = document.getElementById('pair-text');
  var channelEl = document.getElementById('pair-channel');
  var leaderLink = document.getElementById('pair-leader-link');
  var sourceSection = document.getElementById('source-section');
  var volumeEyebrow = document.getElementById('volume-eyebrow');
  if (!banner || !sourceSection) return;
  var POLL_MS = 10000;
  function apply(g) {
    var bonded = !!(g && g.enabled && g.bond_id && !g.error);
    var follower = bonded && g.role === 'follower';
    banner.hidden = !bonded;
    sourceSection.style.display = follower ? 'none' : '';
    // Voice + mic are parked while paired: the leader owns the assistant. initMic's own poll
    // repaints this line when un-parked.
    var micSub = document.getElementById('mic-sub');
    if (micSub) {
      if (follower) {
        micSub.textContent =
          'Paired — the assistant listens on the pair leader';
      } else if (micSub.textContent.indexOf('Paired') === 0) {
        micSub.textContent = 'Voice control status';
      }
    }
    if (volumeEyebrow) {
      volumeEyebrow.textContent = follower ? 'Pair volume' : 'Volume';
    }
    if (!bonded) return;
    var ch = (g.channel === 'left' || g.channel === 'right') ? g.channel : '';
    var leaderHost = localWebHost(g.leader_addr);
    channelEl.textContent = ch ? ch + ' channel' : 'paired';
    if (follower) {
      text.textContent = 'This speaker plays the ' + (ch || 'second') +
        ' channel of a stereo pair. Music is controlled on the pair ' +
        'leader' +
        (leaderHost ? ' (' + leaderHost + ')' : '') +
        '; voice answers on the leader, and the slider below sets the ' +
        'pair volume.';
      if (leaderHost) {
        leaderLink.href = 'http://' + leaderHost + '/';
        leaderLink.hidden = false;
      } else {
        leaderLink.hidden = true;
      }
    } else {
      text.textContent = 'This speaker leads a stereo pair and plays ' +
        'the ' + (ch || 'first') + ' channel. Sources and volume here ' +
        'control the pair.';
      leaderLink.hidden = true;
    }
  }

  async function poll() {
    if (document.visibilityState === 'hidden') return;
    try {
      var resp = await fetch('/grouping');
      if (!resp.ok) return;
      var data = await resp.json();
      apply(data && data.grouping);
    } catch (_) {}
  }
  startPolling(poll, { intervalMs: POLL_MS });
}

// Source selector: optimistic on taps, then reconciled from mux state. A green dot marks the
// source that is actually reporting audio/connection activity.
function initSources() {
  var buttons = Array.prototype.slice.call(
    document.querySelectorAll('.source-button[data-source]')
  );
  var statusEl = document.getElementById('source-status');
  var POLL_MS = 3000;
  var dirtyUntil = 0;
  var pendingSource = null;
  var requestSeq = 0;
  var names = {
    auto: 'Auto',
    airplay: 'AirPlay',
    bluetooth: 'Bluetooth',
    spotify: 'Spotify',
    usbsink: 'USB',
    idle: 'Idle',
  };

  function label(source) {
    return names[source] || source || 'Idle';
  }

  function sourceSummary(mode, selected, active) {
    if (mode === 'manual') return label(selected) + ' manual';
    if (!active || active === 'idle') return 'Auto · idle';
    return 'Auto · ' + label(active) + ' active';
  }

  function applyState(state) {
    var mode = state && state.mode === 'manual' ? 'manual' : 'auto';
    var selected = mode === 'manual' ? state.selected_source : 'auto';
    var active = state && state.active_source ? state.active_source : 'idle';
    var sources = (state && state.sources) || {};
    if (pendingSource && Date.now() < dirtyUntil) {
      selected = pendingSource;
    } else {
      pendingSource = null;
    }
    buttons.forEach(function(btn) {
      var source = btn.dataset.source;
      var info = sources[source] || {};
      var isSelected = source === selected;
      var isCurrent = source !== 'auto' && source === active && active !== 'idle';
      var unavailable = source !== 'auto' && info.available === false;
      var off = source !== 'auto' && info.enabled === false;
      btn.classList.toggle('active', isSelected);
      btn.classList.toggle('current', isCurrent);
      btn.classList.toggle('playing', isCurrent);
      btn.disabled = unavailable || off;
      btn.title = (unavailable || off) ?
        label(source) + ' is off or unavailable' : label(source);
      btn.setAttribute('aria-pressed', String(isSelected));
    });
    statusEl.textContent = mode === 'manual' ? label(selected) :
      'Auto · ' + label(active);
    setStatusText('status-playback-source', sourceSummary(mode, selected, active));
  }

  function offline() {
    buttons.forEach(function(btn) {
      btn.disabled = true;
      btn.classList.remove('active', 'playing');
      btn.setAttribute('aria-pressed', 'false');
    });
    statusEl.textContent = 'Offline';
    setStatusText('status-playback-source', 'Unavailable');
  }

  async function fetchState() {
    if (document.visibilityState === 'hidden') return;
    try {
      var resp = await fetch('/source/state', {cache: 'no-store'});
      if (resp.ok) {
        applyState(await resp.json());
      } else {
        offline();
      }
    } catch (_) { offline(); }
  }

  async function selectSource(source) {
    var requestId = ++requestSeq;
    pendingSource = source;
    dirtyUntil = Date.now() + 1500;
    applyState({mode: source === 'auto' ? 'auto' : 'manual',
                selected_source: source === 'auto' ? null : source,
                active_source: source, sources: {}});
    try {
      var resp = await fetch('/source/select', {
        method: 'POST',
        headers: jsonHeaders(),
        body: JSON.stringify({source: source}),
      });
      if (resp.ok) {
        if (requestId !== requestSeq) return;
        pendingSource = null;
        applyState(await resp.json());
      } else {
        if (requestId !== requestSeq) return;
        pendingSource = null;
        await fetchState();
      }
    } catch (_) {
      if (requestId !== requestSeq) return;
      pendingSource = null;
      await fetchState();
    }
  }

  buttons.forEach(function(btn) {
    btn.addEventListener('click', function() {
      selectSource(btn.dataset.source);
    });
  });
  startPolling(fetchState, { intervalMs: POLL_MS });
}

// Voice-assistant pause. It governs wake detection and JTS voice capture only; the USB
// microphone export is unaffected.
function initMic() {
  var button = document.getElementById('mic-toggle');
  // initSettingsStatus() ran first: a tier without wake_detection has this card hidden and no
  // /mic route to poll.
  var card = button && button.closest('.control-section');
  if (!button || (card && card.hidden)) return;
  var stateEl = document.getElementById('mic-state');
  var dot = document.getElementById('mic-dot');
  var title = document.getElementById('mic-title');
  var sub = document.getElementById('mic-sub');
  var muted = false;
  var available = false;
  var POLL_MS = 3000;
  var dirty = false;
  var ignorePollUntil = 0;

  function setMicState(text) {
    if (stateEl) stateEl.textContent = text;
  }

  // A pause POST that did not take effect must NEVER leave the UI showing
  // "Paused": revert to the real (unchanged) state AND surface why.
  function failMute(prevMuted, message) {
    dirty = false;
    renderMic(prevMuted, available);
    setMicState(message);
    if (sub) sub.textContent = message;
    // Hold off the 3 s poll so the failure message stays readable; the UI already shows the
    // real mic state.
    ignorePollUntil = Date.now() + 5000;
  }

  function renderMic(wantMuted, isAvailable, info) {
    var parkedByPair = !!(
      info && info.status === 'parked' &&
      info.reason === 'bonded_follower'
    );
    var starting = !!(info && info.status === 'starting');
    muted = !!wantMuted;
    available = !parkedByPair && !starting && isAvailable !== false;
    button.disabled = !available;
    button.textContent = parkedByPair ? 'Parked' :
      (starting ? 'Reloading' : (muted ? 'Resume' : 'Pause'));
    button.setAttribute('aria-pressed', String(!muted && available));
    button.setAttribute('aria-label',
      parkedByPair ? 'Voice assistant parked while paired' :
      (starting ? 'Voice control reloading' :
        (muted ? 'Resume voice assistant' : 'Pause voice assistant')));
    dot.classList.toggle('on', !muted && available);
    if (parkedByPair) {
      title.textContent = 'Paired';
      sub.textContent = info.message ||
        'Paired — the assistant listens on the pair leader';
      setMicState('Paired');
      return;
    }
    if (starting) {
      title.textContent = 'Reloading';
      sub.textContent = info.message || 'Voice control is restarting';
      setMicState('Reloading');
      return;
    }
    title.textContent = available ?
      (muted ? 'Voice assistant paused' : 'Voice assistant active') :
      'Unavailable';
    sub.textContent = available ?
      (muted ? 'JTS will not respond to the wake word' : 'Say "Jarvis" to wake') :
      'Voice control offline';
    setMicState(available ? (muted ? 'Paused' : 'Active') : 'Unavailable');
  }

  function applyMuted(nextMuted, isAvailable, info) {
    if (dirty) return;
    renderMic(nextMuted, isAvailable, info);
  }

  async function responseJson(resp) {
    try {
      return await resp.json();
    } catch (_) {
      return {};
    }
  }

  async function fetchState() {
    if (document.visibilityState === 'hidden') return;
    if (Date.now() < ignorePollUntil) return;
    try {
      var resp = await fetch('/mic', {cache: 'no-store'});
      var data = await responseJson(resp);
      if (resp.ok) {
        applyMuted(!!data.muted, data.available !== false, data);
      } else if (resp.status === 503) {
        applyMuted(false, false, data);
      }
    } catch (_) {}
  }

  async function postMute(want_muted) {
    dirty = true;
    ignorePollUntil = Date.now() + 1500;
    renderMic(want_muted, available);
    setMicState(want_muted ? 'Pausing' : 'Resuming');
    try {
      var resp = await fetch('/mic/mute', {
        method: 'POST',
        headers: jsonHeaders(),
        body: JSON.stringify({muted: want_muted}),
      });
      if (resp.ok) {
        var data = await resp.json();
        dirty = false;
        applyMuted(!!data.muted, true);
      } else if (resp.status === 403) {
        failMute(!want_muted, 'Pause blocked — reload to refresh access');
      } else {
        failMute(!want_muted, 'Pause failed (HTTP ' + resp.status + ')');
      }
    } catch (_) {
      failMute(!want_muted, 'Pause failed — network error');
    }
  }

  button.addEventListener('click', function() {
    if (!available) return;
    postMute(!muted);
  });

  startPolling(fetchState, { intervalMs: POLL_MS });
}

// Gating before initMic(): the mic card short-circuits on its section being
// hidden.
initSettingsStatus({
  caps: bakedCaps(), titleFollowsSpeakerName: true, onSnapshot: initVolume(),
});
initPairBanner();
initSources();
initMic();
