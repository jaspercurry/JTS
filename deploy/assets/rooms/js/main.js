// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

import { getJSON, postJSON, startPolling } from "/assets/shared/js/http.js";
import { jtsConfirm } from "/assets/shared/js/dialog.js";
import { localWebHost } from "/assets/shared/js/local-web-host.js";
import { h, svg, appendChildren } from "/assets/shared/js/dom.js";
import { createPairBalanceController } from "./pair-balance-controller.js";
import {
  BALANCE_MAX_DB,
  BALANCE_MIN_DB,
  airplayLipSyncRow,
  balanceText,
  clampBalanceDb,
  formatBalanceDb,
  snapcastProvisionRow,
  trimsForBalance,
} from "./grouping-view.js";

const POLL_MS = 7000;
const BALANCE_LIVE_COMMIT_MS = 150;
const root = document.getElementById("app");

function chevron(cls) {
  return svg(`svg.ico${cls ? "." + cls : ""}`, { "aria-hidden": "true" },
    svg("use", { href: "#icon-chevron" }));
}

// Only a plain http(s) URL may become an href: a poisoned mDNS address could smuggle a
// javascript:/data: scheme.
function safeHttpUrl(value) {
  if (!value) return "";
  try {
    const u = new URL(value, window.location.origin);
    return (u.protocol === "http:" || u.protocol === "https:") ? u.href : "";
  } catch {
    return "";
  }
}

function defRow(label, value) {
  return [h("dt", null, label), h("dd", null, value)];
}

// `g` is jasper.multiroom.state.read_grouping_state() plus the AirPlay latency fit
// (jasper.multiroom.airplay_latency.with_airplay_latency_fit); `runtime` is present only
// when grouping is on.
function groupingBody(g) {
  if (!g || typeof g !== "object") {
    return h("p.info-card__note", null, "Grouping status unavailable.");
  }
  // Fail-LOUD: an enabled-but-broken config carries an error string.
  if (g.error) {
    const badge = h("span.badge", null, "Misconfigured");
    badge.style.setProperty("--tone", "var(--status-danger)");
    return h("div", null,
      h("div.badge-row", null, badge),
      h("p.info-card__note", null, String(g.error)),
    );
  }
  if (!g.enabled) {
    const badge = h("span.badge", null, "Solo");
    badge.style.setProperty("--tone", "var(--status-idle)");
    return h("div", null,
      h("div.badge-row", null, badge, "Not part of a bond"),
    );
  }
  const rows = [
    defRow("Role", g.role || "—"),
    defRow("Channel", g.channel || "—"),
    defRow("Bond", g.bond_id || "—"),
  ];
  if (g.role === "follower" && g.leader_addr) {
    const leaderHost = localWebHost(g.leader_addr);
    rows.push(defRow("Leader", leaderHost || "leader"));
  }
  if (g.buffer_ms != null) rows.push(defRow("Buffer", g.buffer_ms + " ms"));
  if (g.codec) rows.push(defRow("Codec", g.codec));
  // Bonded-leader AirPlay lip-sync: a row only on an active bonded leader. Amber when the
  // sender's budget can't absorb the bonded round-trip.
  const fitRow = airplayLipSyncRow(g.airplay_latency_fit);
  if (fitRow) {
    const fitBadge = h("span.badge", null, fitRow.label);
    fitBadge.style.setProperty("--tone", fitRow.tone);
    rows.push([h("dt", null, "AirPlay lip-sync"), h("dd", null, fitBadge)]);
  }
  // Snapcast provisioning: a row only while the reconciler installs the binaries on first
  // enable, or on a failed install.
  const provRow = snapcastProvisionRow(g);
  if (provRow) {
    const provBadge = h("span.badge", null, provRow.label);
    provBadge.style.setProperty("--tone", provRow.tone);
    rows.push([h("dt", null, "Snapcast"), h("dd", null, provBadge)]);
  }
  // A degraded bond (a follower that can't reach its leader, or a leader with no FIFO)
  // shows amber + the reason, not a green "Grouped" hiding silent breakage. The detail may
  // contain a leader address, so it is a TEXT node.
  const rt = g.runtime && typeof g.runtime === "object" ? g.runtime : null;
  const degraded = rt && rt.health === "degraded";
  const badge = h("span.badge", null, degraded ? "Degraded" : "Grouped");
  badge.style.setProperty(
    "--tone", degraded ? "var(--status-warn)" : "var(--status-ok)",
  );
  const out = [
    h("div.badge-row", null, badge),
    h("dl.deflist", null, rows.flat()),
  ];
  if (rt && rt.detail) {
    out.push(h("p.info-card__note", null, String(rt.detail)));
  }
  if (fitRow && fitRow.note) {
    out.push(h("p.info-card__note", null, fitRow.note));
  }
  if (provRow && provRow.note) {
    out.push(h("p.info-card__note", null, provRow.note));
  }
  return h("div", null, ...out);
}

// Room is shown here but EDITED in the identity home (/speaker/).
function roomValue(room) {
  return h("span.room-self__room", null,
    room || "—",
    " ",
    h("a.room-self__edit", { href: "/speaker/" }, "Change in Speaker settings"),
  );
}

function selfBody(self) {
  const s = self || {};
  const idRows = [
    defRow("Name", s.name || "—"),
    defRow("Hostname", s.hostname || "—"),
    defRow("Address", s.address || "—"),
    defRow("Room", roomValue(s.room)),
  ];
  return h("div", null,
    h("dl.deflist", null, idRows.flat()),
    h("div.section__head", { style: { "margin-top": "16px", padding: "0" } },
      h("p.eyebrow", null, "Grouping")),
    groupingBody(s.grouping),
  );
}

function peerRow(peer) {
  const p = peer || {};
  const label = p.room || p.name || "(unnamed)";
  const addr = p.address || "?";
  const href = safeHttpUrl(p.system_url);

  const main = h("div.room-row__main", null,
    h("span.room-row__name", null, label),
    h("span.room-row__addr", null, addr),
  );

  if (href) {
    return h("a.room-row", {
      href,
      "attr:aria-label": "Open " + label + " settings",
    }, main, chevron("room-row__go"));
  }
  // No resolvable address: no dead link.
  return h("div.room-row", null, main);
}

function peersBody(peers) {
  const list = Array.isArray(peers) ? peers : [];
  if (list.length === 0) {
    return h("p.room-empty", null,
      "No other JTS speakers found on this network yet.");
  }
  return h("ul.room-list", null, list.map(peerRow));
}

// Wake-response (peering) card. Built ONCE: a per-poll rebuild would stomp an in-flight
// save and the not-yet-saved control positions.
function makeWakeCard() {
  let saving = false;

  const enabledCb = h("input", {
    type: "checkbox",
    "attr:aria-label": "Only one speaker answers the wake word",
  });
  const enabledToggle = h("label.toggle", null, enabledCb, h("span.track"));

  const primaryCb = h("input", {
    type: "checkbox",
    "attr:aria-label": "Prefer this speaker in ties",
  });
  const primaryRow = h("label.wake-row.wake-row--sub", null,
    primaryCb,
    h("span.wake-row__text", null,
      h("span.wake-row__label", null, "Primary"),
      h("span.wake-row__hint", null, "Prefer this speaker in ties.")),
  );

  const status = h("p.wake-status.info-card__note", { "attr:aria-live": "polite" });

  const body = h("div.info-card", null,
    h("p.info-card__note", null,
      "When several JTS speakers hear the wake word at once, only one needs " +
      "to answer. Turn this on so they coordinate; off (the default) means " +
      "each speaker decides on its own."),
    h("label.wake-row", null,
      enabledToggle,
      h("span.wake-row__text", null,
        h("span.wake-row__label", null,
          "When multiple speakers hear the wake word, only one answers")),
    ),
    primaryRow,
    status,
  );

  const card = h("section.section", null,
    h("div.section__head", null, h("h2.section__title", null, "Wake response")),
    body,
  );

  function reflectPrimaryVisibility() {
    primaryRow.style.display = enabledCb.checked ? "" : "none";
  }

  // Skipped while a save is pending, so a mid-flight poll can't yank the toggle back under
  // the user.
  function sync(p) {
    if (saving) return;
    const peering = (p && typeof p === "object") ? p : {};
    enabledCb.checked = !!peering.enabled;
    primaryCb.checked = !!peering.primary;
    reflectPrimaryVisibility();
  }

  async function save() {
    const enabled = enabledCb.checked;
    const primary = primaryCb.checked;
    reflectPrimaryVisibility();
    saving = true;
    enabledCb.disabled = true;
    primaryCb.disabled = true;
    status.textContent = "Saving…";
    try {
      const data = await postJSON("peering", { enabled, primary });
      const ret = (data && data.peering) || {};
      enabledCb.checked = !!ret.enabled;
      primaryCb.checked = !!ret.primary;
      reflectPrimaryVisibility();
      status.textContent = "Saved. Restarting (~5s)…";
    } catch (e) {
      console.error("rooms: wake-response save failed", e);
      // The next poll reverts the optimistic flip.
      status.textContent = "Couldn't save: " + e.message;
    } finally {
      saving = false;
      enabledCb.disabled = false;
      primaryCb.disabled = false;
    }
  }

  enabledCb.addEventListener("change", save);
  primaryCb.addEventListener("change", save);

  return { el: card, sync };
}

// Bond card, two faces: create a stereo pair (THIS speaker is the LEFT/leader), or the
// current bond with its Dissolve button. Built ONCE, because a per-poll rebuild would stomp
// a pending save and the peer selection. Untrusted peer names, addresses and grouping
// fields reach the DOM only as h() text nodes and option values.

// postJSON attaches the server's JSON verdict to err.body: per-member results,
// precondition reasons and the swap rollback outcome, instead of a bare "HTTP 502".
function describeBondFailure(e) {
  const body = e && e.body;
  if (!body) return e && e.message ? e.message : "unknown error";
  const failed = (Array.isArray(body.results) ? body.results : [])
    .filter((r) => r && !r.ok);
  let msg = failed.length
    ? failed.map((r) => (r.addr || "this speaker") + ": " +
        (r.detail || "failed")).join("; ")
    : (body.error || e.message || "unknown error");
  if (body.rolled_back === true) {
    msg += " — the change was rolled back; both speakers kept their channels.";
  } else if (body.rolled_back === false) {
    msg += " — ROLLBACK ALSO FAILED: the pair may be on one channel; " +
      "press Swap again to repair it.";
  }
  return msg;
}

function makeBondCard() {
  let saving = false;
  let selfAddr = "";
  let lastBonded = null;

  const select = h("select.bond-select", {
    "attr:aria-label": "Speaker to pair with",
  });
  const createBtn = h("button.btn.btn--primary",
    { type: "button" }, "Create stereo pair");

  const createIntro = h("p.info-card__note", null,
    "Create a stereo pair with one other speaker. This speaker becomes the " +
    "left channel and the paired speaker becomes the right channel.");
  const pickerLabel = h("span.bond-row__label", null,
    "Pair with");
  const picker = h("div.bond-row", null,
    pickerLabel,
    select,
    createBtn,
  );

  const currentSummary = h("p.bond-current");
  const dissolveBtn = h("button.btn.btn--danger",
    { type: "button" }, "Dissolve group");
  const dissolveIntro = h("p.info-card__note", null,
    "This speaker is grouped with another. Dissolving sends both speakers " +
    "back to playing on their own.");
  const swapBtn = h("button.btn",
    { type: "button" }, "Swap left \u2194 right");
  const dissolveRow = h("div.bond-dissolve", null, swapBtn, dissolveBtn);

  // The server maps the value to the headroom-maximising attenuate-only trims.
  const balanceRange = h("input.balance-slider", {
    type: "range",
    min: String(BALANCE_MIN_DB),
    max: String(BALANCE_MAX_DB),
    step: "0.5",
    value: "0",
    "attr:aria-label": "Left-right balance",
  });
  const balanceValue = h("span.balance-value", null, "Centered");
  const balanceTrims = h("span.balance-trims", null, "L 0.0 dB / R 0.0 dB");
  const balanceReset = h("button.btn", { type: "button" }, "Center");
  const balanceStatus = h("p.balance-status.info-card__note",
    { "attr:aria-live": "polite" });

  function reflectBalance(value) {
    const db = clampBalanceDb(value);
    balanceRange.value = String(db);
    balanceValue.textContent = balanceText(db);
    const trims = trimsForBalance(db);
    balanceTrims.textContent =
      "L " + formatBalanceDb(trims.left) + " / R "
      + formatBalanceDb(trims.right);
  }

  function setBalanceEnabled(on) {
    balanceRange.disabled = !on;
    balanceReset.disabled = !on;
  }

  function balanceApplyMessage(data, balance) {
    const details = Array.isArray(data && data.results)
      ? data.results.map((r) => String(r && r.detail || ""))
      : [];
    if (details.some((d) => d.includes("audio update scheduled"))) {
      return "Saved; audio update scheduled.";
    }
    if (balance && balance.clamped) {
      return "Applied at the trim limit.";
    }
    return "Applied.";
  }

  const balanceController = createPairBalanceController({
    commitDelayMs: BALANCE_LIVE_COMMIT_MS,
    readValue: () => balanceRange.value,
    reflectBalance,
    postTrim: (request) => postJSON("trim", request),
    setStatus: (message) => { balanceStatus.textContent = message; },
    applyMessage: balanceApplyMessage,
    describeFailure: describeBondFailure,
    logError: (error) => console.error("rooms: balance failed", error),
  });

  balanceRange.addEventListener("input", () => {
    balanceController.input(balanceRange.value);
  });
  balanceRange.addEventListener("change", () => {
    void balanceController.change();
  });
  balanceReset.addEventListener("click", () => {
    void balanceController.reset();
  });

  const trimIntro = h("p.info-card__note", null,
    "Balance the pair by ear while keeping the louder side at full trim.");
  const balanceBlock = h("div.balance-block", null,
    trimIntro,
    h("div.balance-control", null,
      h("span.balance-end", null, "Left"),
      balanceRange,
      h("span.balance-end", null, "Right")),
    h("div.balance-readout", null, balanceValue, balanceTrims, balanceReset),
    balanceStatus);

  const status = h("p.bond-status.info-card__note",
    { "attr:aria-live": "polite" });
  const loadingNote = h("p.info-card__note", null, "Loading speaker grouping…");

  const body = h("div.info-card", null,
    loadingNote,
    createIntro,
    picker,
    dissolveIntro,
    currentSummary,
    balanceBlock,
    dissolveRow,
    status,
  );
  const title = h("h2.section__title", null, "Create a stereo pair");
  const card = h("section.section", null,
    h("div.section__head", null, title),
    body,
  );

  function setEnabled(on) {
    select.disabled = !on;
    createBtn.disabled = !on;
  }

  function showLoading() {
    loadingNote.style.display = "";
    createIntro.style.display = "none";
    picker.style.display = "none";
    dissolveIntro.style.display = "none";
    currentSummary.style.display = "none";
    dissolveRow.style.display = "none";
    balanceBlock.style.display = "none";
    title.textContent = "Speaker grouping";
    setEnabled(false);
  }

  function showFace(bonded) {
    loadingNote.style.display = "none";
    createIntro.style.display = bonded ? "none" : "";
    picker.style.display = bonded ? "none" : "";
    dissolveIntro.style.display = bonded ? "" : "none";
    currentSummary.style.display = bonded ? "" : "none";
    dissolveRow.style.display = bonded ? "" : "none";
    balanceBlock.style.display = bonded ? "" : "none";
    title.textContent = bonded ? "Speaker grouping" : "Create a stereo pair";
  }

  function syncBalance(g) {
    const b = g && typeof g.balance === "object" ? g.balance : null;
    if (!b || !b.applicable) {
      balanceBlock.style.display = "none";
      return;
    }
    balanceBlock.style.display = "";
    if (!b.ok) {
      setBalanceEnabled(false);
      balanceStatus.textContent = "Balance unavailable — " + (b.error || "pair not ready");
      return;
    }
    setBalanceEnabled(true);
    if (typeof b.balance_db === "number") {
      balanceController.syncConfirmed(b.balance_db);
    }
  }

  // Raw IP leader handles are intentionally not shown as browser-facing hosts.
  function summarize(g) {
    const channel = g.channel || "";
    if (g.role === "follower") {
      const leaderHost = localWebHost(g.leader_addr);
      const parts = [
        "Paired — this speaker plays the ",
        h("strong", null, channel || "second"),
        " channel.",
      ];
      if (leaderHost) {
        parts.push(" Following ", h("code.bond-current__addr", null, leaderHost), ".");
      } else if (g.leader_addr) {
        parts.push(" Following the leader.");
      }
      return parts;
    }
    if (g.role === "leader") {
      return [
        "Leading this pair — ",
        h("strong", null, channel || "first"),
        " channel.",
      ];
    }
    // Enabled + bonded but an unrecognised role: still legible, no throw.
    return [
      "Paired",
      channel ? [" — ", h("strong", null, channel), " channel."] : ".",
    ];
  }

  // Skipped while saving, so a mid-flight poll can't yank the selection or swap the face
  // under the user.
  function sync(snap) {
    if (saving) return;
    const self = (snap && snap.self) || {};
    selfAddr = self.address || "";
    const g = (self.grouping && typeof self.grouping === "object") ? self.grouping : {};
    const view = (snap && snap.view && typeof snap.view === "object") ? snap.view : {};
    const bonded = typeof view.bonded === "boolean"
      ? view.bonded
      : !!(g.enabled && g.bond_id && !g.error);
    const peers = Array.isArray(snap && snap.peers) ? snap.peers : [];

    showFace(bonded);
    if (lastBonded !== null && bonded !== lastBonded) {
      status.textContent = "";
    }
    lastBonded = bonded;

    if (bonded) {
      currentSummary.textContent = "";
      appendChildren(currentSummary, summarize(g));
      syncBalance(g);
      dissolveBtn.disabled = false;
      // Swap is only well-defined for a left/right pair; the backend re-validates.
      swapBtn.style.display =
        (g.channel === "left" || g.channel === "right") ? "" : "none";
      swapBtn.disabled = false;
      return;
    }

    const reachable = peers.filter((p) => p && p.address);  // need an address to pair
    const prev = select.value;
    select.textContent = "";
    if (!selfAddr || !reachable.length) {
      select.appendChild(h("option", { value: "" },
        !selfAddr
          ? "This speaker has no network address yet"
          : "No other speakers found — add one to pair"));
      setEnabled(false);
      return;
    }
    for (const p of reachable) {
      const label = (p.name || p.address) + " (" + p.address + ")";
      select.appendChild(h("option", { value: p.address }, label));
    }
    if (reachable.some((p) => p.address === prev)) select.value = prev;  // keep selection
    setEnabled(view.can_create_pair !== false);
  }

  async function create() {
    const rightAddr = select.value;
    if (!selfAddr || !rightAddr) return;
    let created = false;
    saving = true;
    setEnabled(false);
    status.textContent = "Creating the pair…";
    try {
      const data = await postJSON("bond", { peer_addr: rightAddr });
      if (data && data.ok) {
        created = true;
        status.textContent = "Stereo pair created — both speakers are configuring (~10s).";
        setTimeout(refresh, 1200);
      }
    } catch (e) {
      console.error("rooms: bond create failed", e);
      status.textContent = "Couldn't pair — " + describeBondFailure(e);
    } finally {
      saving = false;
      if (!created) setEnabled(true);
    }
  }

  async function dissolve() {
    const ok = await jtsConfirm(
      "Dissolve this speaker group? Both speakers go back to playing on their own.",
      { danger: true },
    );
    if (!ok) return;
    saving = true;
    dissolveBtn.disabled = true;
    status.textContent = "Dissolving…";
    try {
      const data = await postJSON("unbond", {});
      if (data && data.ok) {
        status.textContent = data.unconfirmed
          ? "This speaker plays on its own again. " + data.unconfirmed +
            " did not confirm: open its Stereo pair page and dissolve the group there too."
          : "Pair dissolved.";
        setTimeout(refresh, 1200);
      }
    } catch (e) {
      console.error("rooms: bond dissolve failed", e);
      status.textContent = "Couldn't dissolve — " + describeBondFailure(e);
    } finally {
      saving = false;
      dissolveBtn.disabled = false;
    }
  }

  async function swap() {
    const ok = await jtsConfirm(
      "Swap channels? The left and right speakers trade sides — each " +
      "briefly restarts its output (~2s).",
    );
    if (!ok) return;
    saving = true;
    swapBtn.disabled = true;
    dissolveBtn.disabled = true;
    status.textContent = "Swapping channels\u2026";
    try {
      const data = await postJSON("swap", {});
      status.textContent = data && data.repaired
        ? "Pair repaired to left/right — both speakers are reconfiguring (~10s)."
        : "Channels swapped — both speakers are reconfiguring (~10s).";
    } catch (e) {
      console.error("rooms: channel swap failed", e);
      status.textContent = "Couldn't swap — " + describeBondFailure(e);
    } finally {
      saving = false;
      swapBtn.disabled = false;
      dissolveBtn.disabled = false;
    }
  }

  createBtn.addEventListener("click", create);
  swapBtn.addEventListener("click", swap);
  dissolveBtn.addEventListener("click", dissolve);
  // The first /rooms.json decides whether create or paired controls are valid.
  showLoading();
  return { el: card, sync };
}

function buildPage(mount) {
  mount.textContent = "";

  const staleness = h("p.eyebrow", null, "Loading…");

  const selfCard = h("div.info-card.info-card--accent");
  const selfSection = h("section.section", null,
    h("div.section__head", null, h("h2.section__title", null, "This speaker")),
    selfCard,
  );

  const wakeCard = makeWakeCard();
  const bondCard = makeBondCard();

  const peersCard = h("div.info-card");
  const peersSection = h("section.section", null,
    h("div.section__head", null, h("h2.section__title", null, "Speakers on this network")),
    peersCard,
  );

  const note = h("section.section.room-note", null,
    h("div.info-card", null,
      h("p.info-card__hint", null,
        "Creating a pair configures both speakers automatically. Perfect " +
        "sample-lock across the pair is still being validated on hardware, so " +
        "treat stereo pairing as a preview for now.",
      ),
    ),
  );

  const wrap = h("div", { style: { display: "flex", "flex-direction": "column", gap: "20px" } },
    h("div.control-head", null,
      h("p.eyebrow", null, "Speakers"),
      staleness,
    ),
    selfSection,
    bondCard.el,
    peersSection,
    wakeCard.el,
    note,
  );
  mount.appendChild(wrap);

  return { staleness, selfCard, wakeCard, bondCard, peersCard };
}

// A throw in one section must not blank the whole page.
function renderInto(container, label, builder) {
  try {
    const node = builder();
    container.textContent = "";
    if (node) container.appendChild(node);
  } catch (e) {
    console.error("rooms: failed to render " + label, e);
  }
}

function update(refs, snap) {
  renderInto(refs.selfCard, "self", () => selfBody(snap.self));
  // Reconciled, not rebuilt; guarded so a malformed `peering` block can't blank the page.
  try {
    refs.wakeCard.sync((snap.self || {}).peering);
  } catch (e) {
    console.error("rooms: failed to sync wake card", e);
  }
  try {
    refs.bondCard.sync(snap);
  } catch (e) {
    console.error("rooms: failed to sync bond card", e);
  }
  renderInto(refs.peersCard, "peers", () => peersBody(snap.peers));
  const count = Array.isArray(snap.peers) ? snap.peers.length : 0;
  refs.staleness.textContent =
    "Live · " + count + (count === 1 ? " other speaker" : " other speakers");
}

const refs = buildPage(root);

let refreshing = null;

function refresh() {
  if (!refreshing) refreshing = refreshOnce().finally(() => { refreshing = null; });
  return refreshing;
}

async function refreshOnce() {
  let snap;
  try {
    snap = await getJSON("rooms.json");
  } catch (e) {
    document.body.classList.add("stale");
    refs.staleness.textContent = "Disconnected (" + e.message + "). Retrying…";
    return;
  }
  document.body.classList.remove("stale");
  update(refs, snap);
}

startPolling(refresh, { intervalMs: POLL_MS });
