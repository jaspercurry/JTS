# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read-only browser for saved speaker measurements and analyses."""

from __future__ import annotations

import html
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from jasper.active_speaker.takes.round_inputs import (
    COMPARAND_EARLIER_ROUND,
    ROUND_INPUT_ERRORS,
    RoundViewsError,
    SetTakes,
    comparands,
    read_banked_round,
    read_run_manifest,
    round_inputs,
)
from jasper.audio_measurement.charts.frequency_view import FrequencyRun, build_frequency_view
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable
from jasper.active_speaker.rounds.measurement_archive import (
    ArchivedMeasurement,
    list_measurements,
    load_measurement,
)
from jasper.active_speaker.takes.manifest import view_sets

from .chrome import canonical_page

CATALOG_SCHEMA = "jts_frequency_catalog/1"

#: Namespaces a banked round's catalog id against a live session id of the
#: same name. The id is opaque to the page, which hands it back verbatim.
BANKED_ID_PREFIX = "round:"

#: The ``run_b_id`` of a viewer who chose no run B. Like a chosen run, it wins
#: over run A's comparand.
NO_RUN_B = "none"


class MeasurementViewRequestError(ValueError):
    """A requested retained measurement is unavailable."""


def render_page(hostname: str, csrf_token: str = "") -> bytes:
    body = """  <section class="info-card info-card--accent">
    <p class="eyebrow">Saved measurements</p>
    <h2 class="section__title">Frequency response</h2>
    <p class="info-card__note">Choose one measurement, or add a second for an A/B view.</p>
  </section>

  <section class="info-card measurement-run-pickers" aria-label="Measurements">
    <label>Measurement A<select id="measurement-run-a"></select></label>
    <label><span>Measurement B<span id="measurement-run-b-source" hidden> · the earlier round to compare with</span></span><select id="measurement-run-b"><option value="">None</option></select></label>
  </section>

  <section class="info-card">
    <div id="measurement-plot">
      <div class="measurement-chart-wrap">
        <canvas id="measurement-chart" aria-label="Saved frequency response measurements"></canvas>
      </div>
      <div id="measurement-frequency-window"></div>
    </div>
    <p id="measurement-chart-status" class="info-card__note" role="status" aria-live="polite">Loading measurements…</p>
    <div id="measurement-series" class="measurement-series"></div>
  </section>

  <section id="measurement-metadata" class="measurement-metadata" aria-label="Measurement details"></section>"""
    return canonical_page(
        "Measurements",
        body,
        csrf_token=csrf_token,
        page_css_href="/assets/correction/measurements.css",
        back_href=f"http://{html.escape(hostname, quote=True)}/sound/",
        back_label="Sound",
        main_class="page measurements-page",
        module="/assets/correction/js/measurements.js",
    )


def _banked_rounds(campaign_root: Path) -> tuple[ArchivedMeasurement, ...]:
    """The campaign home's rounds, read as archive entries: a banked round keeps its
    session bundle under the ``bundle/`` root that ``round_inputs`` owns."""

    root = Path(campaign_root)
    if not root.is_dir():
        return ()
    entries: list[ArchivedMeasurement] = []
    for round_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        try:
            inputs = round_inputs(round_dir)
        except RoundViewsError:
            continue
        # Only the banked shape: the live one resolves its own directory, whose
        # parent is the campaign root — every round at once, under one id.
        if not inputs.banked:
            continue
        entries.extend(
            replace(run, id=f"{BANKED_ID_PREFIX}{round_dir.name}")
            for run in list_measurements(inputs.session_dir.parent)
        )
    return tuple(entries)


def _banked_at(round_dir: Path) -> tuple[float, str]:
    """A banked round's place in the comparand rule's newest-first walk (ADR-0391 §3)."""

    _packet, banked_at = read_banked_round(round_dir, round_dir.stat().st_mtime) or ({}, 0.0)
    return banked_at, str(round_dir)


def _comparand_id(run: ArchivedMeasurement) -> str | None:
    """The newest round banked before ``run`` that holds the comparand of any of
    its selected takes (ADR-0391; #5737 P6). A take whose comparand is
    ``run``'s own base is drawn in ``run`` already."""

    try:
        groups = [SetTakes.from_row(row) for row in view_sets(read_run_manifest(round_inputs(run.bundle_dir)))]
        found = comparands(run.bundle_dir, [
            (group.set_id, take_id, group.role) for group in groups for take_id in group.selected_ids])
        newest = max({match.round_dir for match in found if match and match.source == COMPARAND_EARLIER_ROUND},
                     key=_banked_at, default=None)
    except ROUND_INPUT_ERRORS:
        # A run without a finalized manifest, or one the rule cannot read, still
        # draws alone: a default is a convenience, never a refusal (ADR-0101).
        return None
    return None if newest is None else f"{BANKED_ID_PREFIX}{newest.name}"


def _newest_with_curves(runs: Sequence[ArchivedMeasurement]) -> tuple[str, FrequencyRun | None]:
    """The first of ``runs`` that has curves to draw, by its id and loaded; else the first, by its id alone."""

    for run in runs:
        try:
            loaded = load_measurement(run)
        except (EvidenceUnavailable, *ROUND_INPUT_ERRORS):
            continue
        if loaded.series:
            return run.id, loaded
    return runs[0].id, None


def _newest_first(run: ArchivedMeasurement) -> float:
    """An unreadable time sorts last."""

    try:
        return -float(run.started_at)
    except (TypeError, ValueError):
        return 0.0


def _catalog_entry(run: ArchivedMeasurement) -> dict[str, Any]:
    return {
        **run.to_dict(),
        "name": run.id.removeprefix(BANKED_ID_PREFIX),
        "origin": "banked" if run.id.startswith(BANKED_ID_PREFIX) else "live",
    }


def build_data(
    *,
    sessions_dir: Path,
    campaign_root: Path,
    run_a_id: str | None = None,
    run_b_id: str | None = None,
) -> dict[str, Any]:
    """Return the archive catalog and neutral A/B frequency view.

    A live bundle that a bank holds lists once, as its round. With no ``run_a_id``, run A is the
    newest measurement that has curves. With no ``run_b_id``, run B is run A's comparand round,
    and ``selected.b_source`` says ``"comparand"``.
    """

    banked = _banked_rounds(campaign_root)
    # A bank keeps its bundle under the live session's directory name.
    banked_sessions = {run.bundle_dir.name for run in banked}
    live = (run for run in list_measurements(sessions_dir) if run.bundle_dir.name not in banked_sessions)
    runs = sorted((*live, *banked), key=_newest_first)
    if not runs:
        return {
            "catalog_schema": CATALOG_SCHEMA,
            "catalog": [],
            "selected": {"a": None, "b": None, "b_source": None},
            "view": None,
        }
    catalog = [_catalog_entry(run) for run in runs]

    by_id = {run.id: run for run in runs}
    selected_a, run_a = (run_a_id, None) if run_a_id else _newest_with_curves(runs)
    selected_b = None if run_b_id == NO_RUN_B else (run_b_id or None)
    for run_id in (selected_a, selected_b):
        if run_id and run_id not in by_id:
            raise MeasurementViewRequestError(f"measurement not found: {run_id}")
    b_source: str | None = None
    if not run_b_id and (comparand_id := _comparand_id(by_id[selected_a])) in by_id:
        selected_b, b_source = comparand_id, "comparand"
    run_a = run_a or load_measurement(by_id[selected_a])
    run_b = load_measurement(by_id[selected_b]) if selected_b is not None else None

    return {
        "catalog_schema": CATALOG_SCHEMA,
        "catalog": catalog,
        "selected": {"a": selected_a, "b": selected_b, "b_source": b_source},
        "view": build_frequency_view(run_a, run_b),
    }
