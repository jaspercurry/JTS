# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""One run request, resolved to the plan it runs, for the CLI, the page and the daemon (#5737)."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, fields, replace
from typing import Any, Callable, Iterable, Mapping, Sequence

from jasper.active_speaker.plan.movers import MOVER_HUMAN
from jasper.active_speaker.plan.programs import PURPOSE_SPEAKER, Preset, run_preset
from jasper.active_speaker.refusals import REASON_WALK_LEVEL_POLICY_INVALID
from jasper.active_speaker.run.stops import AngleCaptureRequest, LateralWalkRefused, LevelPolicy, request_for_preset


@dataclass(frozen=True)
class RunRequest:
    """What a run asks for, keyed by the ``jts-tune measure`` flags' names. ``program`` is a preset id, or a program
    name for its first preset. ``layout`` names a layout the preset offers; ``poses`` is instead an inline list of
    pose objects or whole-degree bearings, or its flag text. ``candidates`` are fingerprints or ``base``, as a list
    or the flag text.
    """

    program: str = PURPOSE_SPEAKER
    layout: str | None = None
    poses: str | tuple[Any, ...] | None = None
    driver: str = ""
    side: str = ""
    candidates: tuple[str, ...] = ()
    repeats: int | None = None
    mover: str | None = None
    level_db: float | None = None

    @classmethod
    def from_mapping(cls, doc: Any) -> RunRequest:
        if not isinstance(doc, Mapping) or set(doc) - set(REQUEST_KEYS):
            raise ValueError(f"a run request is an object of {', '.join(REQUEST_KEYS)}")
        values = {key: value for key, value in doc.items() if value is not None}
        if not all(isinstance(values.get(key, ""), str) for key in ("program", "layout", "driver", "side", "mover")):
            raise ValueError("program, layout, driver, side and mover are text")
        if "layout" in values and "poses" in values:
            raise ValueError("a request names a layout or its own poses, not both")
        poses = values.get("poses")
        if poses is not None and not isinstance(poses, (str, list)):
            raise ValueError("poses is a list, or its flag text")
        candidates = values.get("candidates", [])
        if isinstance(candidates, str):
            candidates = [value.strip() for value in candidates.split(",")]
        if not isinstance(candidates, list) or not all(isinstance(value, str) and value for value in candidates):
            raise ValueError("candidates must name a fingerprint or base")
        return cls(**{**values, "poses": tuple(poses) if isinstance(poses, list) else poses,
                      "candidates": tuple(candidates)})


REQUEST_KEYS = tuple(field.name for field in fields(RunRequest))


def run_mover(source: RunRequest, preset: Preset | None = None) -> str:
    """Who moves the microphone for a request's run: the mover it states, else its layout's, else a person."""
    return source.mover or (preset or run_preset(source.program, source.layout, source.poses)).mover or MOVER_HUMAN


def resolve_plan(source: RunRequest, *, targets: Callable[[str], Sequence[str]]) -> AngleCaptureRequest:
    """The plan a request runs: its preset's poses with each driver role expanded to ``targets``, the outputs this
    speaker plays alone on the request's side, its candidates (a rear pair's parent is the applied base, ADR-0386),
    at its stated level or the level its run finds (ADR-0403 §4).
    """
    preset = run_preset(source.program, source.layout, source.poses)
    if source.repeats is not None:
        try:
            preset = replace(preset, poses=tuple(replace(pose, repeats=source.repeats) for pose in preset.poses))
        except ValueError as exc:
            raise LateralWalkRefused(REASON_WALK_LEVEL_POLICY_INVALID, str(exc)) from exc
    level, level_source = ((LevelPolicy(level_db=source.level_db), "operator") if source.level_db is not None
                           else (LevelPolicy(), "program_default"))
    return request_for_preset(preset, candidates=source.candidates, level=level, level_source=level_source,
                              mover=run_mover(source, preset), targets=targets(source.side), driver=source.driver,
                              side=source.side)


def _shared(values: Iterable[Any]) -> Any:
    """The one value a plan's stops share, their sorted distinct values when they differ, or None (ADR-0389)."""
    distinct = sorted(set(values))
    return distinct[0] if len(distinct) == 1 else distinct or None


def run_envelope(plan: AngleCaptureRequest) -> tuple[dict[str, Any], dict[str, Any]]:
    """A run's subject and parameters, from its resolved plan; a staged run has no round yet (ADR-0389).
    A preset spreads its repeats over duplicate stops, so takes per pose and configuration are counted."""
    takes = Counter((stop.pose.place, stop.candidate_id, stop.regime) for stop in plan.stops)
    return ({"candidate_ids": list(plan.candidates)} if plan.candidates else {},
            {"program": plan.program, "layout": plan.layout, "mover": plan.mover, "level_db": plan.level.level_db,
             "repeats": _shared(takes.values()),
             "driver": _shared(stop.pose.driver for stop in plan.stops if stop.pose.driver),
             **({"side": side} if (side := _shared(stop.pose.side for stop in plan.stops if stop.pose.side)) else {})})
