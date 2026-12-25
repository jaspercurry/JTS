// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// audio-sections.js — normalized audio-health model -> DOM.
//
// The backend owns diagnosis, classifications, presentation-ready summaries,
// and incident lifecycle. This module owns only information hierarchy: one
// current-stream snapshot, a session summary over its short incident history,
// compact readiness for the other sources, and raw evidence behind a
// disclosure. Missing optional facts disappear instead of becoming alarming
// "Unknown" rows.

import { h } from "/assets/shared/js/dom.js";
import { badge, defList } from "./components.js";
import { fmtEpochAgo } from "./format.js";

const STATUS_TONE = {
  ok: "ok",
  warn: "warn",
  issue: "danger",
  danger: "danger",
  unknown: "idle",
  idle: "idle",
};

const CLOCK_MODE_LABEL = {
  l0_locked: "Low latency stable",
  l2_fallback: "Stable fallback",
  probing: "Timing check in progress",
  disabled: "Standard buffering",
};

// The one overall status that means "the signal path cannot carry audio right
// now" — a parked graph, a stopped DSP, a dead final-output stage. `warn` and
// `unknown` deliberately do NOT qualify: the speaker is still playing (or the
// monitor merely can't tell), and a front-page alarm for either would train the
// household to ignore the one that matters. Kept as a named constant because
// two surfaces key off it and they must not drift; the sentences themselves
// have exactly one writer (jasper/control/audio_health.py) and are never
// composed here.
const OUTPUT_ALERT_STATUS = "issue";

// The "no stream to describe" states that must NOT render as confident idle.
// `unknown` is "we could not read activity"; OUTPUT_ALERT_STATUS is "nothing
// can reach the drivers". Saying "No active stream" for either is the silence
// this card exists to end.
const EMPTY_STREAM_OVERALL = [OUTPUT_ALERT_STATUS, "unknown"];

function tone(status) {
  return STATUS_TONE[status] || "idle";
}

function text(value) {
  if (value == null) return "";
  const out = String(value).trim();
  return out === "—" ? "" : out;
}

function detailRows(value) {
  return ((value && value.details) || [])
    .filter((row) => text(row.label) && text(row.value))
    .map((row) => [text(row.label), text(row.value)]);
}

function relativeTime(at, prefix = "") {
  if (!Number.isFinite(at)) return null;
  return h("time.relative-time", {
    dateTime: new Date(at * 1000).toISOString(),
    dataset: { relativeEpoch: String(at), relativePrefix: prefix },
  }, prefix + fmtEpochAgo(at));
}

// Relative time is presentation state, not new health telemetry. One tiny
// browser-side tick updates at most the visible incident/session timestamps;
// it never causes a fetch or a backend sample.
export function refreshRelativeTimes(container) {
  if (!container || typeof container.querySelectorAll !== "function") return;
  container.querySelectorAll("[data-relative-epoch]").forEach((node) => {
    const at = Number(node.dataset.relativeEpoch);
    if (!Number.isFinite(at)) return;
    node.textContent = (node.dataset.relativePrefix || "") + fmtEpochAgo(at);
  });
}

function sourceFor(health, sourceId) {
  return (health.sources || []).find((item) => item && item.id === sourceId) || null;
}

// "off" is emitted only for household intent Off with nothing left running;
// "unavailable" (running while Off) is a live drift incident and must stay
// visible. See jasper/control/audio_source_cards.py::_source_service_summary.
export function usbSourceOff(health) {
  const card = health ? sourceFor(health, "usbsink") : null;
  return !!card && card.state === "off";
}

function sourceName(health, sourceId) {
  const source = sourceFor(health, sourceId);
  return source && text(source.label) ? text(source.label) : text(sourceId);
}

function factBlock(label, value) {
  if (!value) return null;
  const headline = text(value.summary);
  const note = text(value.detail);
  const rows = detailRows(value);
  if (!headline && !note && !rows.length) return null;
  return h("section.stream-fact", null,
    h("h3.eyebrow", null, label),
    headline ? h("p.stream-fact__value", null, headline) : null,
    note ? h("p.stream-fact__detail", null, note) : null,
    rows.length ? defList(rows) : null,
  );
}

function sessionRollup(session) {
  if (!session) return null;
  const headline = text(session.summary);
  const note = text(session.detail);
  const rows = detailRows(session);
  const since = relativeTime(session.started_at, "Started ");
  if (!headline && !note && !rows.length && !since) return null;
  return h("section.session-rollup", null,
    h("div.session-rollup__head", null,
      h("h3.eyebrow", null, "This session"),
      since),
    headline ? h("p.session-rollup__summary", null, headline) : null,
    note ? h("p.session-rollup__detail", null, note) : null,
    rows.length ? defList(rows) : null,
  );
}

export function unavailableBody() {
  return h("div.stream-empty", null,
    h("p.stream-empty__title", null, "Waiting for audio diagnostics"),
    h("p.info-card__note", null,
      "The audio monitor is unavailable right now. This view will retry automatically."),
  );
}

export function currentStreamBody(health) {
  const stream = health.current_stream;
  if (!stream) {
    const overall = health.overall;
    if (overall && EMPTY_STREAM_OVERALL.includes(overall.status)) {
      return h("div.stream-empty", null,
        h("p.stream-empty__title", null,
          text(overall.headline) || "Playback activity unavailable"),
        h("p.info-card__note", null,
          text(overall.detail) || "Waiting for a fresh audio-health sample."),
      );
    }
    return h("div.stream-empty", null,
      h("p.stream-empty__title", null, "No active stream"),
      h("p.info-card__note", null,
        "Stream quality and route diagnostics will appear when a source is active."),
    );
  }

  const groups = [
    ["Latency", stream.latency],
    ["Audio quality", stream.media],
    ["Processing", stream.processing],
    ["Output", stream.output],
    ["Signal", stream.signal],
    ["Reliability", stream.reliability],
  ].map(([label, value]) => factBlock(label, value)).filter(Boolean);

  return h("div.current-stream", null,
    h("div.current-stream__head", null,
      h("div", null,
        h("p.eyebrow", null, "Current source"),
        h("p.current-stream__source", null, text(stream.label)))),
    groups.length
      ? h("div.stream-facts", null, groups)
      : h("p.audio-empty", null, "Stream diagnostics are still warming up."),
  );
}

// The System view's audio alert: the household's only front-page signal that
// the speaker cannot play at all. Returns the alert (also the render memo key)
// or null while the path is fine, so the caller can hide the whole card rather
// than showing a permanently-green one nobody reads.
export function outputAlert(health) {
  const overall = health && typeof health === "object" ? health.overall : null;
  if (!overall || overall.status !== OUTPUT_ALERT_STATUS) return null;
  const headline = text(overall.headline);
  // No headline means the backend has diagnosed nothing to say; an empty red
  // card would be worse than none.
  if (!headline) return null;
  return { headline, detail: text(overall.detail) };
}

export function outputAlertBody(alert) {
  return h("article.current-incident", {
    style: { "--tone": "var(--status-danger)" },
  },
    h("div.current-incident__head", null,
      h("p.current-incident__title", null, alert.headline),
      badge("Needs attention", "danger")),
    alert.detail ? h("p.current-incident__detail", null, alert.detail) : null,
  );
}

function incidentRecurrence(issue) {
  if (issue.recurrence) return text(issue.recurrence.summary);
  return issue.count > 1 ? `${issue.count} occurrences` : "";
}

function incidentEvidence(issue) {
  const rows = [];
  const prose = text(issue.detail);
  const push = (label, value) => {
    const out = text(value);
    if (out && out !== prose) rows.push([label, out]);
  };
  push("Impact", issue.impact);
  push("Observed", issue.observed);
  push("Likely area", issue.likely_area);
  rows.push(...detailRows({ details: issue.evidence }).map(([label, value]) => [
    label,
    label.toLowerCase() === "clock mode" && Object.hasOwn(CLOCK_MODE_LABEL, value)
      ? CLOCK_MODE_LABEL[value] : value,
  ]));
  return rows;
}

function incidentTime(issue) {
  if (issue.status === "ongoing") return relativeTime(issue.started_at, "Started ");
  return relativeTime(issue.recovered_at || issue.last_seen_at || issue.started_at);
}

function incidentBody(issue, health) {
  const rows = incidentEvidence(issue);
  const recurrence = incidentRecurrence(issue);
  if (recurrence) rows.unshift(["Recurrence", recurrence]);
  if (issue.source_id) rows.unshift(["Source", sourceName(health, issue.source_id)]);
  const children = [];
  if (text(issue.detail)) children.push(h("p.incident-row__detail", null, text(issue.detail)));
  if (rows.length) children.push(defList(rows));
  return children;
}

function incidentRow(issue, health) {
  const when = incidentTime(issue) || h("span", null, "Recently");
  const recurrence = incidentRecurrence(issue);
  const duration = text(issue.duration_label);
  const ongoing = issue.status === "ongoing";
  const body = incidentBody(issue, health);
  const rowTone = tone(issue.severity || (ongoing ? "warn" : "idle"));
  // <summary> accepts phrasing content only, so this wrapper and every child
  // stay inline-level even though CSS lays them out as a grid.
  const summaryRow = h("span.incident-row__summary", null,
    h("span.incident-row__when", null, when),
    h("span.incident-row__title", null, text(issue.title) || "Audio issue"),
    h("span.incident-row__state", null,
      recurrence ? h("span.incident-row__recurrence", null, recurrence) : null,
      duration && !ongoing
        ? h("span.incident-row__duration", null, `Lasted ${duration}`) : null,
      ongoing ? badge("Ongoing", rowTone) : h("span.incident-row__recovered", null, "Recovered")),
    body.length ? h("span.incident-row__chevron", { "attr:aria-hidden": "true" }, "›") : null,
  );

  if (!body.length) {
    return h("article.incident-row", {
      style: { "--tone": `var(--status-${rowTone})` },
    }, summaryRow);
  }
  return h("details.incident-row", {
    style: { "--tone": `var(--status-${rowTone})` },
  },
    h("summary", null, summaryRow),
    h("div.incident-row__body", null, body),
  );
}

// The backend keeps the current incident out of `recent_incidents`.
export function recentIncidents(health) {
  return [health.current_incident, ...(health.recent_incidents || [])]
    .filter(Boolean).slice(0, 5);
}

export function issuesBody(health) {
  const issues = recentIncidents(health);
  const session = sessionRollup(health.current_stream && health.current_stream.session);
  const history = issues.length
    ? h("div.incident-list", null, issues.map((issue) => incidentRow(issue, health)))
    : h("p.audio-empty", null, "No audio-path incidents observed recently.");
  return h("div.issue-history", null, session, history);
}

export function otherSources(health) {
  const activeId = health.current_stream && health.current_stream.source_id;
  return (health.sources || []).filter((source) => source.id !== activeId);
}

export function sourcesBody(health) {
  const sources = otherSources(health);
  if (!sources.length) return h("p.audio-empty", null, "No other playback sources reported.");
  return h("div.source-readiness", null, sources.map((source) => {
    const state = text(source.headline) || text(source.state) || "Status unavailable";
    const noteworthy = source.status === "issue" || source.status === "warn";
    return h("div.source-readiness__row", null,
      h("p.source-readiness__name", null, text(source.label) || text(source.id) || "Source"),
      h("p.source-readiness__state", null, state),
      noteworthy ? badge("Attention", tone(source.status)) : null,
    );
  }));
}

function technicalLabel(key) {
  if (key === "airplay") return "AirPlay";
  if (key === "fanin") return "Fan-in";
  if (key === "outputd") return "Output";
  return key.replaceAll("_", " ");
}

export function technicalBody(health) {
  const technical = health.technical && typeof health.technical === "object"
    ? health.technical : {};
  const entries = Object.entries(technical).filter(([, value]) => value != null);
  if (!entries.length) {
    return h("p.audio-empty", null, "No technical evidence available.");
  }
  return h("div.technical-stack", null, entries.map(([key, value]) =>
    h("section.technical-block", null,
      h("h3.eyebrow", null, technicalLabel(key)),
      h("pre.technical-json", null, JSON.stringify(value, null, 2)),
    ),
  ));
}
