// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// /wifi/ — the live half of the page; the server renders the static shell.
//
// SSIDs and NM profile names are UNTRUSTED. Every value reaches the DOM only as an h() text
// child or a DOM property, never innerHTML; per-row targets ride in data-ssid / data-name
// attributes, never in an inline onclick.
//
// Lockout safety: toggleRadio() blocks turning Wi-Fi off behind a stark jtsConfirm when the
// Pi has no Ethernet fallback (window.confirm can be suppressed by the browser), and connect
// flows show the rollback warning; the server rolls the previous profile back up on a failed
// connect.

import { getJSON, jsonHeaders, postJSON, startPolling } from "/assets/shared/js/http.js";
import { jtsConfirm, jtsAlert } from "/assets/shared/js/dialog.js";
import { cssIdSafe } from "/assets/shared/js/escape.js";
import { h, appendChildren } from "/assets/shared/js/dom.js";

let state = { adapterPresent: true, radioOn: false, hasEthernet: false,
              lockoutRisk: "high", current: null, saved: [] };
let scanResults = [];
let scanHealth = null;
let scanning = false;
let hasScanned = false;
let autoScanned = false;
let openSsid = null;     // available-list inline panel currently open
let openSavedName = null;// saved-list inline panel currently open
let savedKey = null;     // what the saved list was last built from
function signalBars(sig) {
  if (sig == null) return '';
  if (sig >= 70) return '●●●●';
  if (sig >= 50) return '●●●○';
  if (sig >= 30) return '●●○○';
  if (sig >= 10) return '●○○○';
  return '○○○○';
}

async function fetchState() {
  try {
    state = await getJSON('./state');
    renderCurrent();
    renderScanHealth();
    renderSaved();
    maybeAutoScan();
  } catch (e) {
    document.getElementById('current').replaceChildren(
      h("div.current-card.disconnected", null,
        h("div.ssid", null, "Status unavailable"),
        h("div.meta", null, e.status ? e.message : "Could not reach the Wi-Fi backend.")));
  }
}

function maybeAutoScan() {
  if (autoScanned || scanning || !state.adapterPresent || !state.radioOn) return;
  autoScanned = true;
  rescan();
}

function renderCurrent() {
  const wrap = document.getElementById('current');
  if (!state.adapterPresent) {
    wrap.replaceChildren(h("div.current-card.disconnected", null,
      h("div.ssid", null, "No Wi-Fi adapter detected"),
      h("div.meta", null,
        "This Pi has no wireless interface NetworkManager can drive.")));
    return;
  }

  const cur = state.current;
  const cardTag = cur ? "div.current-card" : "div.current-card.disconnected";

  const inner = [];
  if (cur) {
    const bars = cur.signal != null ? signalBars(cur.signal) : '';
    inner.push(h("div.ssid", null, cur.ssid, "  ", h("span.bars", null, bars)));
    const metaRows = [];
    if (cur.ip) {
      metaRows.push(h("div.row", null,
        h("span.key", null, "IP"), h("span.val", null, cur.ip)));
    }
    metaRows.push(h("div.row", null,
      h("span.key", null, "Security"), h("span.val", null, cur.security)));
    if (cur.signal != null) {
      metaRows.push(h("div.row", null,
        h("span.key", null, "Signal"), h("span.val", null, `${cur.signal} / 100`)));
    }
    inner.push(h("div.meta", null, ...metaRows));
  } else if (!state.radioOn) {
    inner.push(h("div.ssid", null, "Wi-Fi is off"));
    inner.push(h("div.meta", null, "Turn Wi-Fi on to scan and connect."));
  } else {
    inner.push(h("div.ssid", null, "Not connected"));
    inner.push(h("div.meta", null, "No active Wi-Fi connection."));
  }

  // No lockout warning here: it appears only in the dialog that fires when the user turns the
  // radio off.
  inner.push(h("div.radio-row", null,
    h("div.label", null, "Wi-Fi radio"),
    h("label.toggle", null,
      h("input#radio-toggle", {
        type: "checkbox", "attr:aria-label": "Wi-Fi radio", checked: state.radioOn,
      }),
      h("span.track"))));

  wrap.className = '';
  wrap.replaceChildren(h(cardTag, null, ...inner));
  const radioToggle = document.getElementById('radio-toggle');
  if (radioToggle) radioToggle.addEventListener('change', toggleRadio);
}

function renderSaved() {
  const list = document.getElementById('saved-list');
  const countEl = document.getElementById('saved-count');
  const saved = state.saved || [];
  const curName = state.current ? state.current.profileName : null;
  const key = JSON.stringify([saved, curName, state.hasEthernet]);
  // A rebuild would replace the panel of a running or refused Forget.
  if (key === savedKey || list.querySelector('[data-locked="1"]')) return;
  savedKey = key;
  countEl.textContent = saved.length ? `(${saved.length})` : '(none)';
  if (!saved.length) {
    list.replaceChildren(h("div.empty", null, "No saved networks yet."));
    return;
  }
  list.replaceChildren(...saved.map(p => savedRow(p, curName)));
  if (openSavedName) {
    openForget(openSavedName, /*keepOpen*/true);
  }
}

function savedRow(p, curName) {
  const isCurrent = p.name === curName;
  const idsafe = cssIdSafe(p.name);
  // The SSID is what the user knows; the profile NAME is the API's key.
  return h(`div.net-row#sv-${idsafe}`, null,
    h("div.head", null,
      h("div.info", null,
        h("div.ssid", null, p.ssid || p.name,
          isCurrent ? h("span.badge.badge--ok", null, "In use") : null)),
      h("div.actions", null,
        h("button.btn.btn--danger", {
          "data-action": "open-forget", "data-name": p.name,
        }, "Forget"))),
    h(`div#sv-panel-${idsafe}`));
}

function renderScanHealth() {
  const box = document.getElementById('scan-health');
  if (!box) return;
  box.replaceChildren();
  if (!scanHealth) return;
  const debug = scanHealth.debug || {};
  if (scanHealth.degraded) {
    let msg = 'Wi-Fi scanning looks degraded. ';
    if (scanHealth.reason === 'driver_scan_suppressed') {
      msg += 'The Pi radio is reporting scan suppression, so nearby networks may not appear.';
    } else {
      msg += 'The scan command did not complete cleanly.';
    }
    msg += ' Join by name still works and keeps rollback enabled.';
    box.replaceChildren(h("div.scan-note.warn", null, msg));
    return;
  }
  if (scanHealth.suspect || debug.onlyCurrentNetwork) {
    box.replaceChildren(h("div.scan-note", null,
      "Scan only found the current network. Join by name is available below."));
  }
}

function renderAvail() {
  const list = document.getElementById('avail-list');
  if (!scanResults.length) {
    let msg = 'Tap Scan to look for nearby networks.';
    if (scanning) {
      msg = 'Scanning…';
    } else if (hasScanned && scanHealth && scanHealth.degraded) {
      msg = 'Scan degraded. Join by name is available below.';
    } else if (hasScanned) {
      msg = 'No other networks found.';
    }
    list.replaceChildren(h("div.empty", null, msg));
    return;
  }
  list.replaceChildren(...scanResults.map(availRow));
  if (openSsid) {
    openConnect(openSsid, /*keepOpen*/true);
  }
}

function availRow(n) {
  const idsafe = cssIdSafe(n.ssid);
  return h(`div.net-row#av-${idsafe}`, null,
    h(`button.head#av-head-${idsafe}`, {
      type: "button", "data-action": "open-connect", "data-ssid": n.ssid,
      "attr:aria-expanded": String(n.ssid === openSsid),
    },
      h("span.info", null,
        h("span.ssid", null, n.ssid, n.secured ? ' 🔒' : '',
          n.inUse ? h("span.badge.badge--ok", null, "Connected") : null),
        h("span.meta", null, n.security, ` · ch ${n.channel}`)),
      h("span.signal", null, signalBars(n.signal))),
    h(`div#av-panel-${idsafe}`));
}

function setOpenSsid(ssid) {
  for (const [name, open] of [[openSsid, false], [ssid, true]]) {
    const head = name && document.getElementById('av-head-' + cssIdSafe(name));
    if (head) head.setAttribute('aria-expanded', String(open));
  }
  openSsid = ssid;
}

async function rescan() {
  if (scanning) return;
  if (!state.radioOn) {
    jtsAlert('Turn Wi-Fi on first.');
    return;
  }
  scanning = true;
  const btn = document.getElementById('scan-btn');
  btn.classList.add('scanning');
  btn.replaceChildren();
  appendChildren(btn, [h("span.spinner.spinner--button"), "Scanning"]);
  btn.disabled = true;
  renderAvail();
  try {
    const data = await postJSON('./scan');
    scanResults = data.networks || [];
    scanHealth = data.scan || null;
  } catch (e) {
    scanResults = [];
    scanHealth = {
      degraded: true,
      reason: 'request_failed',
      debug: {},
    };
  } finally {
    hasScanned = true;
    scanning = false;
    btn.classList.remove('scanning');
    btn.textContent = 'Scan';
    btn.disabled = false;
    renderScanHealth();
    renderAvail();
  }
}

function connectRiskWarningEl() {
  if (state.lockoutRisk === 'high' && state.current) {
    return h("div.warn", null,
      h("span.lead", null, "⚠ Lockout risk:"),
      ` You're reaching this page over Wi-Fi and the Pi has no Ethernet fallback. If the new network fails, the Pi will try to reconnect to ${state.current.ssid} automatically. The full switch and recovery attempt can take up to 3 minutes. If that also fails you'll need physical access to recover.`);
  }
  if (state.current) {
    return h("div.warn", null,
      `Switching from ${state.current.ssid}. Connection will drop briefly — page will reload.`);
  }
  return null;
}

function errorPanel(message, action, dataAttr, dataValue) {
  return h("div.panel", null,
    h("div.result.err", null, message),
    h("div.btns", null,
      h("button.btn.btn--ghost", { "data-action": action, [dataAttr]: dataValue },
        "Dismiss")));
}

function connectingSpinner(ssid) {
  return h("div", null,
    h("span.spinner"), ` Connecting to ${ssid}… `,
    h("span.hint", null, "(up to 3 minutes including rollback)"));
}

async function confirmManualLockoutRisk(ssid) {
  if (!(state.lockoutRisk === 'high' && state.current)) return true;
  return await jtsConfirm(
    'You are reaching this page over Wi-Fi and the Pi has no Ethernet fallback.\n\n' +
    'It will try to connect to "' + ssid + '". If that fails, it will roll back to "' +
    state.current.ssid + '". If rollback also fails, you may need physical access.\n\n' +
    'Continue?',
    {danger: true},
  );
}

function openConnect(ssid, keepOpen) {
  if (openSsid && openSsid !== ssid && !keepOpen) {
    const prev = document.getElementById('av-panel-' + cssIdSafe(openSsid));
    if (prev) prev.replaceChildren();
  }
  setOpenSsid(ssid);
  const slot = document.getElementById('av-panel-' + cssIdSafe(ssid));
  if (!slot) return;
  // Mid-flight: the panel shows a spinner or a result.
  if (slot.dataset.locked === '1') return;

  const net = scanResults.find(n => n.ssid === ssid);
  if (!net) { slot.replaceChildren(); return; }

  const idsafe = cssIdSafe(ssid);

  const pwBlock = net.secured
    ? [
        h("label", { for: `pw-${idsafe}` }, "Password"),
        h(`input#pw-${idsafe}`, {
          type: "password", autocomplete: "off",
          "attr:autocapitalize": "off", "attr:spellcheck": "false",
        }),
        h("button.show-pw", {
          type: "button", "data-action": "toggle-pw",
          "attr:aria-controls": `pw-${idsafe}`, "attr:aria-pressed": "false",
        }, "Show password"),
      ]
    : [h("div.meta.open-note", null, "Open network — no password required.")];

  slot.replaceChildren(h(`div.panel#panel-${idsafe}`, null,
    connectRiskWarningEl(),
    ...pwBlock,
    h("div.btns", null,
      h("button.btn.btn--primary", {
        "data-action": "submit-connect", "data-ssid": ssid,
        "data-secured": net.secured ? "true" : "false",
      }, "Connect"),
      h("button.btn.btn--ghost", { "data-action": "close-connect", "data-ssid": ssid },
        "Cancel"))));
}

function togglePw(button) {
  const input = document.getElementById(button.getAttribute('aria-controls'));
  const show = input.type === 'password';
  input.type = show ? 'text' : 'password';
  button.setAttribute('aria-pressed', String(show));
}

function closeConnect(ssid) {
  const slot = document.getElementById('av-panel-' + cssIdSafe(ssid));
  if (slot && slot.dataset.locked === '1') return;
  if (openSsid === ssid) setOpenSsid(null);
  if (slot) slot.replaceChildren();
}

async function submitConnect(ssid, secured) {
  const slot = document.getElementById('av-panel-' + cssIdSafe(ssid));
  if (!slot) return;
  let password = null;
  if (secured) {
    const input = document.getElementById('pw-' + cssIdSafe(ssid));
    password = input ? input.value : '';
    if (!password) {
      jtsAlert('Enter the password first.');
      return;
    }
  }
  slot.dataset.locked = '1';
  slot.replaceChildren(h("div.panel", null, connectingSpinner(ssid)));
  try {
    const r = await fetch('./connect', {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify(password === null ? {ssid: ssid} : {ssid: ssid, password: password}),
    });
    const data = await r.json();
    if (r.ok && data.ok) {
      slot.replaceChildren(h("div.panel", null,
        h("div.result.ok", null, `✓ ${data.message || 'Connected'}`)));
      setTimeout(fetchState, 500);
      setTimeout(function() {
        slot.dataset.locked = '';
        closeConnect(ssid);
        rescan();
      }, 3000);
    } else {
      slot.replaceChildren(errorPanel(
        data.message || data.error || 'Connection failed', 'dismiss-connect', 'data-ssid', ssid));
      slot.dataset.locked = '1';
      setTimeout(fetchState, 500);
    }
  } catch (e) {
    slot.replaceChildren(errorPanel(
      'Network error talking to the Wi-Fi backend.', 'dismiss-connect', 'data-ssid', ssid));
    slot.dataset.locked = '1';
  }
}

function dismissPanel(ssid) {
  const slot = document.getElementById('av-panel-' + cssIdSafe(ssid));
  if (slot) slot.dataset.locked = '';
  closeConnect(ssid);
}

async function submitManualConnect() {
  if (!state.radioOn) {
    jtsAlert('Turn Wi-Fi on first.');
    return;
  }
  const ssidEl = document.getElementById('manual-ssid');
  const pwEl = document.getElementById('manual-password');
  const hiddenEl = document.getElementById('manual-hidden');
  const result = document.getElementById('manual-result');
  const btn = document.getElementById('manual-connect-btn');
  const ssid = (ssidEl ? ssidEl.value : '').trim();
  const password = pwEl ? pwEl.value : '';
  const hidden = hiddenEl ? hiddenEl.checked : false;
  if (!ssid) {
    jtsAlert('Enter the network name first.');
    return;
  }
  if (!await confirmManualLockoutRisk(ssid)) return;

  const payload = {ssid: ssid, hidden: hidden};
  if (password) payload.password = password;
  if (btn) btn.disabled = true;
  result.replaceChildren(connectingSpinner(ssid));
  try {
    const r = await fetch('./connect', {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify(payload),
    });
    const data = await r.json();
    if (r.ok && data.ok) {
      result.replaceChildren(h("div.result.ok", null, `✓ ${data.message || 'Connected'}`));
      setTimeout(fetchState, 500);
      rescan();
    } else {
      result.replaceChildren(h("div.result.err", null,
        data.message || data.error || 'Connection failed'));
      setTimeout(fetchState, 500);
    }
  } catch (e) {
    result.replaceChildren(h("div.result.err", null,
      "Network error talking to the Wi-Fi backend."));
  } finally {
    if (btn) btn.disabled = false;
  }
}

function openForget(name, keepOpen) {
  if (openSavedName && openSavedName !== name && !keepOpen) {
    const prev = document.getElementById('sv-panel-' + cssIdSafe(openSavedName));
    if (prev) prev.replaceChildren();
  }
  openSavedName = name;
  const slot = document.getElementById('sv-panel-' + cssIdSafe(name));
  if (!slot) return;
  if (slot.dataset.locked === '1') return;

  const isCurrent = state.current && state.current.profileName === name;
  // A netplan-seeded profile name can be a hostile string, so the panel shows the SSID.
  const profile = (state.saved || []).find(p => p.name === name);
  const displayName = (profile && profile.ssid) || name;
  const extra = isCurrent
    ? h("div.warn.kill", null,
        "⚠ This is the network the Pi is currently using. Forgetting it will disconnect Wi-Fi."
        + (state.hasEthernet
          ? " (Ethernet is connected so the Pi stays reachable.)"
          : " Pi has no Ethernet fallback — you may lose access."))
    : null;

  slot.replaceChildren(h("div.panel", null,
    extra,
    h("div", null, "Forget ", h("strong", null, displayName),
      "? You'll need the password again to reconnect."),
    h("div.btns", null,
      h("button.btn.btn--danger", { "data-action": "submit-forget", "data-name": name },
        "Forget"),
      h("button.btn.btn--ghost", { "data-action": "close-forget", "data-name": name },
        "Cancel"))));
}

function closeForget(name) {
  if (openSavedName === name) openSavedName = null;
  const slot = document.getElementById('sv-panel-' + cssIdSafe(name));
  if (slot && slot.dataset.locked !== '1') slot.replaceChildren();
}

async function submitForget(name) {
  const slot = document.getElementById('sv-panel-' + cssIdSafe(name));
  if (!slot) return;
  slot.dataset.locked = '1';
  slot.replaceChildren(h("div.panel", null,
    h("div", null, h("span.spinner"), " Forgetting…")));
  try {
    const r = await fetch('./forget', {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify({name: name}),
    });
    const data = await r.json();
    if (r.ok && data.ok) {
      slot.replaceChildren(h("div.panel", null,
        h("div.result.ok", null, `✓ ${data.message || 'Forgotten'}`)));
      setTimeout(function() {
        dismissForget(name);
        fetchState();
      }, 800);
    } else {
      slot.replaceChildren(errorPanel(
        data.message || data.error || 'Failed', 'dismiss-forget', 'data-name', name));
    }
  } catch (e) {
    slot.replaceChildren(errorPanel(
      'Network error talking to the Wi-Fi backend.', 'dismiss-forget', 'data-name', name));
  }
}

function dismissForget(name) {
  const slot = document.getElementById('sv-panel-' + cssIdSafe(name));
  if (slot) { slot.dataset.locked = ''; slot.replaceChildren(); }
  if (openSavedName === name) openSavedName = null;
}

async function toggleRadio() {
  const input = document.getElementById('radio-toggle');
  const previous = !!state.radioOn;
  const target = input ? !!input.checked : !previous;
  function restoreToggle() {
    if (input) input.checked = previous;
  }
  if (target === previous) return;
  // Without ethernet the user loses access; with it, the loss is recoverable.
  if (!target) {
    if (!state.hasEthernet) {
      const ok = await jtsConfirm(
        '⚠ TURNING WI-FI OFF WILL DISCONNECT THIS PI.\n\n' +
        'You are reaching this page over Wi-Fi and the Pi has no ' +
        'Ethernet plugged in. As soon as Wi-Fi turns off, this page ' +
        'will stop responding and the ONLY way to turn it back on ' +
        'will be to physically access the Pi (plug in Ethernet or ' +
        'use a keyboard and monitor).\n\n' +
        'Continue?',
        {danger: true},
      );
      if (!ok) {
        restoreToggle();
        return;
      }
    } else {
      const ok = await jtsConfirm(
        'Turn Wi-Fi off? The Pi will stay reachable on Ethernet, ' +
        'but any Wi-Fi-only renderers (AirPlay from a phone, etc.) ' +
        'will disconnect.',
        {danger: true},
      );
      if (!ok) {
        restoreToggle();
        return;
      }
    }
  }
  try {
    const r = await fetch('./radio', {
      method: 'POST',
      headers: jsonHeaders(),
      body: JSON.stringify({on: target}),
    });
    if (!r.ok) {
      const data = await r.json().catch(() => ({}));
      restoreToggle();
      jtsAlert('Radio toggle failed: ' + (data.message || data.error || r.status));
    }
  } catch (e) {
    // Expected when Wi-Fi just went off without ethernet: the fetch never returns.
    if (target || state.hasEthernet) {
      restoreToggle();
      jtsAlert('Network error talking to the Wi-Fi backend.');
    }
  }
  setTimeout(fetchState, 600);
}

// Bootstrap (tests/js/wifi_render_harness.mjs cuts the module here): one delegated click
// handler for every data-action control.
document.addEventListener('click', function(e) {
  const el = e.target.closest('[data-action]');
  if (!el) return;
  const action = el.dataset.action;
  if (action === 'rescan') rescan();
  if (action === 'submit-manual') submitManualConnect();
  if (action === 'open-connect') {
    const ssid = el.dataset.ssid || '';
    if (openSsid === ssid) closeConnect(ssid); else openConnect(ssid);
  }
  if (action === 'toggle-pw') togglePw(el);
  if (action === 'submit-connect') {
    submitConnect(el.dataset.ssid || '', el.dataset.secured === 'true');
  }
  if (action === 'close-connect') closeConnect(el.dataset.ssid || '');
  if (action === 'dismiss-connect') dismissPanel(el.dataset.ssid || '');
  if (action === 'open-forget') openForget(el.dataset.name || '');
  if (action === 'submit-forget') submitForget(el.dataset.name || '');
  if (action === 'close-forget') closeForget(el.dataset.name || '');
  if (action === 'dismiss-forget') dismissForget(el.dataset.name || '');
});
startPolling(fetchState, { intervalMs: 7000 });
