// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// Builds the dashboard once, then refreshes its live sections each poll, so interaction state
// survives a poll: an open collapsible, an action button's in-flight label.

import { h } from "/assets/shared/js/dom.js";
import {
  livePill, titledCard, actionButton, collapsible, renderSection,
} from "./components.js";
import {
  vitalsCards, softwareList, haBody, networkList, servicesTable, waitingNote,
  transportParkCard, transportParkBody,
} from "./sections.js";
import { outputAlert, outputAlertBody } from "./audio-sections.js";
import { buildDebugCard } from "./debug-card.js";

export function buildSystemPanel(handlers) {
  const live = livePill();

  // Hidden while the signal path is healthy. First, because a silent speaker outranks every
  // metric below it.
  const audioAlert = titledCard("Audio");
  audioAlert.section.hidden = true;

  // Hidden while the ring serves this box. A park is the reason a box emits nothing.
  const parks = titledCard("Audio transport parks");
  parks.section.hidden = true;

  const vitals = h("section.stat-grid");
  const software = titledCard("Software");
  const softwareDetails = h("div");
  software.body.append(softwareDetails);
  const ha = titledCard("Home Assistant");
  const network = titledCard("Network");

  // actionsStatus is an aria-live region for post-action feedback: reboot and power-off take
  // the page offline, so the button label alone isn't enough.
  const actionsStatus = h("p.info-card__note", { "attr:aria-live": "polite" });
  const restartVoice = actionButton("Restart voice", {
    variant: "default", onClick: handlers.restartVoice,
  });
  const restartAudio = actionButton("Restart audio", {
    variant: "default", onClick: handlers.restartAudio,
  });
  const actions = titledCard("Actions");
  actions.section.classList.add("system-actions");
  actions.body.append(
    h("p.info-card__note", null,
      "Restart services or shut down the Pi. Anyone on this Wi-Fi can run these actions."),
    h("div.form-actions", null,
      restartVoice,
      restartAudio,
      actionButton("Reboot speaker", { variant: "danger", onClick: handlers.reboot }),
      actionButton("Power off", { variant: "danger", onClick: handlers.poweroff })),
    actionsStatus,
    h("p.info-card__note", null,
      "Power off before unplugging or changing cables; it stays off until power is re-plugged."),
  );

  const diagOutput = h("div.diag-output", { style: { display: "none" } });
  const diagButton = actionButton("Run diagnostics now", {
    variant: "default", onClick: () => handlers.runDiagnostics(diagButton, diagOutput),
  });
  const diag = titledCard("Run diagnostics", { accent: true });
  diag.body.append(
    h("p.info-card__note", null,
      "Shows the latest ", h("code", null, "jasper-doctor"),
      " snapshot and refreshes stale results in the background."),
    h("div", null, diagButton),
    diagOutput,
  );

  const svcBody = h("div");
  const services = collapsible({
    title: "Per-service usage", open: true,
    body: h("div.info-card", null,
      h("p.info-card__note", null,
        "Cgroup CPU and memory by service; totals show unlisted system work."),
      svcBody),
  });

  // Fetches its own /debug state; not poll-driven.
  const debugCard = buildDebugCard();

  const panel = h("main.app-main", { "attr:data-status-view": "system" },
    live.el, audioAlert.section, parks.section, vitals, software.section,
    ha.section, network.section, actions.section,
    diag.section, debugCard, services,
  );

  const refs = {
    staleness: live.label,
    audioAlertSection: audioAlert.section, audioAlert: audioAlert.body,
    parksSection: parks.section, parks: parks.body,
    vitals, software: softwareDetails, ha: ha.body,
    network: network.body, svc: svcBody,
    actionsStatus,
    _memo: {},
  };
  return { panel, refs };
}

export function update(refs, snap) {
  snap = snap || {};
  const hasMetrics = !!snap.metrics;
  const m = snap.metrics || {};
  const cur = m.current || {};
  const hist = m.history || {};
  const services = m.services || [];
  const cores = cur.per_core_cpu_pct || [];

  if (!hasMetrics) {
    refs.staleness.textContent = "No metrics yet (sampler warming up?).";
  } else {
    const lastSampled = m.last_sample_at;
    const stale = lastSampled ? Math.max(0, Date.now() / 1000 - lastSampled) : null;
    refs.staleness.textContent = lastSampled
      ? "Live · sampler " + (stale < 12 ? "OK" : "stale " + Math.round(stale) + "s")
      : "Sampler not running.";
  }

  // From the audio-health sampler, so it renders while metrics are warming up: a box that
  // cannot play must not wait on a sparkline to say so.
  const alert = outputAlert(snap.audio_health);
  refs.audioAlertSection.hidden = !alert;
  if (alert) {
    renderSection(refs, "audioAlert", refs.audioAlert, alert,
      () => outputAlertBody(alert));
  }

  // Independent of the audio alert: a box can be parked on a shape the ring cannot serve
  // while the live signal path reads healthy.
  const parks = transportParkCard(snap.transport_park);
  refs.parksSection.hidden = !parks;
  if (parks) {
    renderSection(refs, "parks", refs.parks, parks, () => transportParkBody(parks));
  }

  if (hasMetrics) {
    renderSection(refs, "vitals", refs.vitals, { cur, hist, cores }, () => vitalsCards(cur, hist, cores));
    renderSection(refs, "network", refs.network, cur, () => networkList(cur));
    renderSection(refs, "services", refs.svc, m, () => servicesTable(m, services));
  } else {
    renderSection(refs, "vitals", refs.vitals, "warmup", () => waitingNote(true));
    renderSection(refs, "network", refs.network, "warmup", () => waitingNote());
    renderSection(refs, "services", refs.svc, "warmup", () => waitingNote());
  }

  renderSection(refs, "software", refs.software,
    { b: snap.build, u: cur.uptime_sec, p: snap.voice_provider_label }, () => softwareList(snap, cur));
  renderSection(refs, "ha", refs.ha, snap.home_assistant, () => haBody(snap.home_assistant));
}
