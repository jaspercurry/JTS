# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Relative linear response between two complete CamillaDSP graphs."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np

from jasper.active_speaker.graph_transfer import (
    GraphTransferError,
    complex_channel_transfer,
)


#: A source below this carries no response that a target can be read against.
MINIMUM_SOURCE_MAGNITUDE = 1e-8


class GraphPredictionError(ValueError):
    """The two graphs cannot support an exact relative-response claim."""


@dataclass(frozen=True)
class RelativeGraphResponse:
    """Target/source complex response, with unusable bins left as NaN."""

    responses_by_role: Mapping[str, np.ndarray]
    usable_by_role: Mapping[str, np.ndarray]
    valid_band_hz: tuple[float, float]
    excluded_bins_by_role: Mapping[str, Mapping[str, int]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid_band_hz_by_role": {role: list(self.valid_band_hz) for role in self.usable_by_role},
            "usable_bins_by_role": {
                role: int(np.count_nonzero(mask))
                for role, mask in self.usable_by_role.items()
            },
            "excluded_bins_by_role": {
                role: dict(counts)
                for role, counts in self.excluded_bins_by_role.items()
            },
            "limiter": {
                "model": "unchanged_pass_through",
                "nonlinear_response_modelled": False,
            },
        }


def _graph_shape(config: Mapping[str, Any]) -> tuple[int, int, int]:
    try:
        devices = config["devices"]
        rate = devices["samplerate"]
        capture = devices["capture"]["channels"]
        playback = devices["playback"]["channels"]
    except (KeyError, TypeError) as exc:
        raise GraphPredictionError("graph devices do not declare channel widths") from exc
    values = (rate, capture, playback)
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in values):
        raise GraphPredictionError("graph sample rate and channel widths must be positive integers")
    return int(rate), int(capture), int(playback)


def _channels(step: Mapping[str, Any]) -> tuple[int, ...] | None:
    raw = step.get("channels")
    if isinstance(raw, list):
        return tuple(int(channel) for channel in raw)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return (int(raw),)
    raw = step.get("channel")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return (int(raw),)
    return None


def _limiter_signature(config: Mapping[str, Any]) -> tuple[tuple[Any, ...], ...]:
    filters = config.get("filters")
    pipeline = config.get("pipeline")
    if not isinstance(filters, Mapping) or not isinstance(pipeline, list):
        raise GraphPredictionError("graph filters or pipeline are unreadable")
    found: list[tuple[Any, ...]] = []
    mixers_seen: list[str] = []
    for step in pipeline:
        if not isinstance(step, Mapping):
            continue
        if step.get("type") == "Mixer":
            mixers_seen.append(str(step.get("name") or ""))
            continue
        if step.get("type") != "Filter":
            continue
        for name in step.get("names") or ():
            spec = filters.get(name)
            if not isinstance(spec, Mapping) or spec.get("type") != "Limiter":
                continue
            params = spec.get("parameters")
            if not isinstance(params, Mapping):
                raise GraphPredictionError(f"limiter {name!r} has no parameters")
            clip_limit = params.get("clip_limit")
            if (
                isinstance(clip_limit, bool)
                or not isinstance(clip_limit, (int, float))
                or not math.isfinite(float(clip_limit))
            ):
                raise GraphPredictionError(f"limiter {name!r} has no finite clip limit")
            found.append((
                tuple(mixers_seen),
                str(name),
                _channels(step),
                bool(step.get("bypassed") or False),
                bool(params.get("soft_clip") or False),
                float(clip_limit),
            ))
    return tuple(found)


def relative_branch_response(
    source_graph: Mapping[str, Any],
    target_graph: Mapping[str, Any],
    freqs_hz: Any,
    *,
    role_output_channels: Mapping[str, int],
    valid_band_hz: tuple[float, float],
) -> RelativeGraphResponse:
    """Return the target/source transfer for each measured acoustic branch.

    Two coherent unity channels drive each graph, as a mono programme does, so
    the graph's mixer coefficients stay in the calculation.
    """
    source_shape = _graph_shape(source_graph)
    target_shape = _graph_shape(target_graph)
    if source_shape != target_shape:
        raise GraphPredictionError(
            f"graph sample rate/channel topology changed: {source_shape} != {target_shape}"
        )
    if _limiter_signature(source_graph) != _limiter_signature(target_graph):
        raise GraphPredictionError("graph limiter semantics or placement changed")

    freqs = np.asarray(freqs_hz, dtype=np.float64)
    in_band = (freqs >= valid_band_hz[0]) & (freqs <= valid_band_hz[1])
    try:
        source_by_role, target_by_role = (
            complex_channel_transfer(graph, freqs, input_weights={0: 1.0, 1: 1.0},
                                     output_channels=role_output_channels, allow_limiter_passthrough=True)
            for graph in (source_graph, target_graph)
        )
    except GraphTransferError as exc:
        raise GraphPredictionError(str(exc)) from exc
    responses: dict[str, np.ndarray] = {}
    usable: dict[str, np.ndarray] = {}
    excluded: dict[str, dict[str, int]] = {}
    for role in sorted(role_output_channels):
        source, target = source_by_role[role], target_by_role[role]
        finite = np.isfinite(source) & np.isfinite(target)
        near_zero = np.abs(source) < MINIMUM_SOURCE_MAGNITUDE
        mask = in_band & finite & ~near_zero
        ratio = np.full(freqs.shape, complex(np.nan, np.nan), dtype=np.complex128)
        np.divide(target, source, out=ratio, where=mask)
        responses[role] = ratio
        usable[role] = mask
        excluded[role] = {
            "outside_valid_band": int(np.count_nonzero(~in_band)),
            "non_finite": int(np.count_nonzero(in_band & ~finite)),
            "source_near_zero": int(np.count_nonzero(in_band & finite & near_zero)),
        }
    return RelativeGraphResponse(responses, usable, valid_band_hz, excluded)
