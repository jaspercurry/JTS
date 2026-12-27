# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What the measurement page shows: its HTML, and the status and the screen it polls."""

from __future__ import annotations

import logging
from typing import Any

from jasper.active_speaker.crossover.applied_verdict import crossover_snapshot_state
from jasper.active_speaker.crossover.timing_status import timing_status_lines
from jasper.active_speaker.declaration.draft import load_design_draft
from jasper.active_speaker.refusals import FAILURE_SCOPE_DAEMON
from jasper.active_speaker.run import state as run_state
from jasper.active_speaker.run.capture_source import SESSION_ENDED_STATUSES
from jasper.active_speaker.takes.round_inputs import latest_banked_rounds
from jasper.active_speaker.tune.applied import (
    applied_previous, load_applied_baseline_profile_state, load_baseline_profile_state,
)
from jasper.active_speaker.tune.applied_identity import applied_identity
from jasper.active_speaker.tune.apply.status import conductor_status
from jasper.output.topology import topology_config_fingerprint
from jasper.output.topology_store import load_output_topology
from jasper.platform.log_event import log_event

from . import measurement_volume
from .chrome import canonical_page

logger = logging.getLogger(__name__)


def render_page(csrf_token: str = "") -> bytes:
    body = """  <section class="info-card info-card--accent">
    <p class="eyebrow" data-active-only hidden>Speaker layer</p>
    <h2 class="section__title" data-active-only hidden>Calibrate the active crossover</h2>
    <p id="crossover-verdict" class="form-hint">Checking the speaker…</p>
    <span id="crossover-applied" class="badge badge--idle" hidden></span>
    <div class="crossover-card__footer">
      <p class="form-hint">
        <a href="/sound/speaker/">Back to the speaker page</a>
      </p>
    </div>
  </section>

  <section class="info-card" aria-label="Crossover calibration progress" data-active-only hidden>
    <ol id="crossover-steps" class="wizard-steps"></ol>
    <div id="crossover-nudges" aria-live="polite"></div>
  </section>

  <section id="crossover-run" class="info-card" aria-live="polite">
    <dl class="deflist" data-active-only hidden><dt>Round</dt><dd id="crossover-round-lines"></dd></dl>
    <div id="crossover-round-choice" hidden>
      <details><summary>Measurement options</summary><div class="field"><label for="crossover-round-select">Measurement plan</label><select id="crossover-round-select"></select></div></details>
      <div id="crossover-round-summary"></div>
      <div id="crossover-round-start" class="form-actions"></div>
    </div>
    <div id="crossover-walk" class="capture-walk" hidden>
      <!-- Page-local metric/imperial preference (#3629, #1941). Every
           prompt below already carries both units in one string
           (run.walk's format_position_distance); the toggle only
           reorders which one leads -- see units.js. -->
      <div class="segmented" role="group" aria-label="Distance units">
        <button type="button" class="segmented__btn" id="crossover-units-imperial" aria-pressed="true">in</button>
        <button type="button" class="segmented__btn" id="crossover-units-metric" aria-pressed="false">cm</button>
      </div>
      <p id="crossover-walk-progress" class="eyebrow"></p>
      <!-- The per-position picture (#3629, #1941): speaker, the mark,
           and an arrow to this prompt's spot -- see position-diagram.js.
           Hidden whenever the prompt carries no bearing to draw. -->
      <div id="crossover-walk-diagram" class="position-diagram-wrap" hidden></div>
      <p id="crossover-walk-caption" class="form-hint position-diagram-caption" hidden></p>
      <!-- A paragraph, not a heading: this block appears and disappears
           inside the section's own `aria-live="polite"`, which announces
           the instruction already, and a transient h3 under a section with
           no h2 would put a hole in the page's heading outline. -->
      <p id="crossover-walk-headline" class="section__title"></p>
      <p id="crossover-walk-detail" class="form-hint"></p>
      <div id="crossover-walk-action" class="measurement-row__actions"></div>
    </div>
    <div id="crossover-action" class="measurement-row__actions"></div>
    <div id="crossover-capture" hidden>
      <p id="crossover-capture-status" class="form-hint"></p>
      <button id="crossover-capture-stop" class="btn btn--danger" type="button" hidden>Stop measurement</button>
    </div>
    <p id="capture-status" class="capture-status" role="status" aria-live="polite"></p>
  </section>"""
    # The page script shows the `data-active-only` parts once the envelope
    # says the speaker has an active crossover.
    return canonical_page(
        "Measurement",
        body,
        csrf_token=csrf_token,
        page_css_href="/assets/correction/crossover.css",
        back_href="/sound/speaker/",
        back_label="Speaker setup",
        main_class="page correction-measurement",
        module="/assets/correction/js/crossover/main.js",
    )


def speaker_status() -> dict[str, Any]:
    """The crossover targets, the applied tune and the stored run failure."""
    applied = load_applied_baseline_profile_state()
    identity = applied_identity(applied)
    payload = conductor_status()
    if payload["active"]:
        topology = load_output_topology()
        payload["setup"]["applied_crossover"] = crossover_snapshot_state(
            applied, expected_topology_id=topology.topology_id,
            expected_topology_fingerprint=topology_config_fingerprint(topology),
        )
        try:
            payload["driver_safety_profile"] = load_design_draft(topology=topology).get("driver_safety_profile")
        except (OSError, RuntimeError, TypeError, ValueError):
            payload["driver_safety_profile"] = None
    payload["applied_profile"] = applied
    payload["previous_tune"] = applied_previous(load_baseline_profile_state())
    recent = latest_banked_rounds(identity, programs=("speaker",)) if identity is not None else {}
    payload["timing"] = timing_status_lines(applied, recent.get("speaker"))
    payload["crossover_v2"] = {
        "failure": (run_state.load() or {}).get("failure"),
        "needs_recovery": measurement_volume.needs_recovery(),
    }
    return payload


def status(capture: dict[str, Any] | None, daemon_fault: str | None = None) -> dict[str, Any]:
    """GET /crossover/status. ``daemon_fault`` outranks the stored run failure."""
    payload = speaker_status()
    payload["capture"] = capture
    if daemon_fault:
        payload["crossover_v2"]["failure"] = {"code": daemon_fault, "scope": FAILURE_SCOPE_DAEMON}
    return payload


def screen(payload: dict[str, Any]) -> dict[str, Any]:
    from jasper.active_speaker.run.mover_screens import build_crossover_envelope_v2  # lazy: import cost

    envelope = build_crossover_envelope_v2(payload)
    log_event(
        logger,
        "correction.crossover_envelope_serve",
        level=logging.DEBUG,
        screen=envelope["screen"],
        active=envelope["active"],
        step_count=len(envelope["steps"]),
        nudge_count=len(envelope["nudges"]),
        action=(envelope.get("next_action") or {}).get("id"),
        alternate_action_count=len(envelope.get("alternate_actions") or []),
        applied=(envelope.get("applied") or {}).get("state"),
    )
    return envelope


def envelope(payload: dict[str, Any], selected_program: str) -> dict[str, Any]:
    """GET /crossover/envelope: the screen, and the rounds a person can start from it."""
    answer = screen(payload)
    live = payload["capture"] or {}
    if answer["screen"] in {"awaiting_plan", "finished"} and (not live or live.get("status") in SESSION_ENDED_STATUSES):
        from jasper.active_speaker.run.plan_choices import round_choices  # lazy: import cost

        answer["round_choices"] = round_choices(payload, selected_program)
    return answer
