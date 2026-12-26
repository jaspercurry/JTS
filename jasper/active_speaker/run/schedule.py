# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The capture schedule shared by execution, previews, and prices."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Sequence

from jasper.active_speaker.plan.phases import PHASE_CHECK, PHASE_LATERAL, PHASE_MEASURE, PHASE_TIMING
from jasper.active_speaker.plan.programs import BASE_CANDIDATE, PURPOSE_SPEAKER, REGIME_PER_DRIVER, REGIME_SUMMED, Pose
from jasper.active_speaker.plan.spec import CANDIDATE_SCOPES, MeasureSpec
from jasper.active_speaker.plan.vocabulary import MEASURE_KIND_CANDIDATE
from jasper.active_speaker.run.stops import (
    AngleCaptureRequest, AngleStop, ResolvedStop, level_sets, resolve_request, stop_specs,
)
from jasper.audio_measurement.stimulus.program import RoleBand


@dataclass(frozen=True)
class PlanCapture:
    stop: AngleStop
    spec: MeasureSpec

    def resolved(self, request: AngleCaptureRequest) -> ResolvedStop:
        return resolve_request(replace(request, stops=(self.stop,),
            candidates=(self.stop.candidate_id or BASE_CANDIDATE,)))[0]


def prepare_plan_captures(
    request: AngleCaptureRequest, *, roles_bands: Sequence[RoleBand] = (),
) -> tuple[PlanCapture, ...]:
    """Derive preparation and requested captures together (ADR-0297)."""
    prompts = tuple(stop.prompt for stop in resolve_request(request))
    placed = stop_specs(request, prompts=prompts, baseline_id=BASE_CANDIDATE, roles_bands=roles_bands)
    captures: list[PlanCapture] = []
    # CHECK plays every driver; a stop naming its driver plays that one alone and needs none (ADR-0366).
    if any(stop.regime == REGIME_PER_DRIVER and not stop.pose.driver for stop in request.stops):
        captures.append(PlanCapture(
            AngleStop(Pose(0, 0), REGIME_PER_DRIVER, purpose=PURPOSE_SPEAKER),
            MeasureSpec(kind=MEASURE_KIND_CANDIDATE, program_phase=PHASE_CHECK),
        ))
    if request.takes_timing:
        base_request = replace(request, stops=(AngleStop(Pose(0, 0), REGIME_SUMMED, purpose=PURPOSE_SPEAKER),),
                               candidates=())
        base_spec, = stop_specs(base_request,
                                prompts=(resolve_request(base_request)[0].prompt,), baseline_id=BASE_CANDIDATE,
                                roles_bands=roles_bands)
        assert base_spec is not None
        captures.append(PlanCapture(base_request.stops[0], replace(
            base_spec, graph_scope="timing", program_phase=PHASE_TIMING,
        )))
    for stop, prompt, spec in zip(request.stops, prompts, placed):
        if spec is None:
            spec = MeasureSpec(kind=MEASURE_KIND_CANDIDATE, position_deg=stop.pose.azimuth_deg,
                               vertical_deg=stop.pose.elevation_deg, stimulus=stop.stimulus,
                               prompt=prompt.text,
                               branch_target_ids=(stop.pose.driver,) if stop.pose.driver else (),
                               sweeps_per_take=stop.sweeps_per_take, side=stop.pose.side)
        captures.append(PlanCapture(stop, replace(spec, program_phase=(
            PHASE_MEASURE if stop.regime == REGIME_PER_DRIVER and not stop.pose.driver else PHASE_LATERAL
        ))))
    # A driver's takes, and the first take of each close driverless set, branch set or candidate
    # graph's summed set, find their level (ADR-0365, ADR-0403, ADR-0423).
    starts = level_sets([capture.stop for capture in captures], [capture.spec.graph_scope for capture in captures])
    return tuple(replace(capture, spec=replace(capture.spec, level_probe=True))
                 if start is not None and (capture.stop.pose.driver or start == index) else capture
                 for index, (capture, start) in enumerate(zip(captures, starts)))


def run_probe_index(takes: Sequence[tuple[str, bool]]) -> int | None:
    """The take a run probes to find its fader: its first summed take that plays
    at the run's fader, or ``None`` when every take levels itself (ADR-0403 §4).
    Each take is its graph scope and whether it shares a level
    (``angle_capture.level_sets``)."""
    return next((index for index, (scope, levelled) in enumerate(takes)
                 if scope in CANDIDATE_SCOPES and not levelled), None)
