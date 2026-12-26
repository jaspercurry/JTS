# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
from typing import Any, Collection

from jasper.active_speaker.declaration.driver_protection import (
    format_protection_hz, protection_highpass_floor_satisfied,
)
from jasper.active_speaker.declaration.preset import (
    ActiveSpeakerConfigError, ActiveSpeakerPreset, required_driver_roles,
)
from jasper.active_speaker.declaration.sweep_bounds import declared_protection_floor_hz, strictest_crossover_highpass_hz
from jasper.active_speaker.graph.emit.document import logger
from jasper.active_speaker.graph.emit.filters import STARTUP_LIMITER_CLIP_LIMIT_DB
from jasper.active_speaker.graph.emit.topology import _channels_for_role
from jasper.active_speaker.graph.names import STARTUP_MUTE_GAIN_DB, driver_limiter_name, output_commission_mute_name
from jasper.active_speaker.graph.predicates import (
    output_hard_muted_and_wired, output_highpass_protected, pipeline_reference_closure_errors, tweeter_guard_present,
    unprotected_tweeter_outputs, view_from_yaml_dict,
)
from jasper.output.speaker_layout import measurement_target_id
from jasper.platform.log_event import log_event

EMIT_GATE_TWEETER_CROSSOVER_BELOW_DECLARED_FLOOR = (
    "blocked_tweeter_crossover_below_declared_floor"
)


def _assert_tweeter_crossover_honours_declared_floor(
    preset: ActiveSpeakerPreset,
) -> None:
    """Refuse a crossover below the tweeter's own declared floor, before any YAML is built.

    The *bound* half of tweeter protection; :func:`_assert_tweeter_outputs_protected` is the *structural* half. A
    graph can carry a textbook-correct high-pass whose corner the driver's manufacturer forbids. *At* the floor is
    legal, a declared floor with no readable crossover corner is refused, and a driver declaring NO floor is honoured
    unchanged. The apply path asks the same rule (``crossover_declaration.assert_crossover_honours_declared_floor``).
    """
    floor_hz = declared_protection_floor_hz(preset, "tweeter")
    crossover_hz = strictest_crossover_highpass_hz(preset, "tweeter")
    if protection_highpass_floor_satisfied(
        highpass_hz=crossover_hz,
        floor_hz=floor_hz,
    ):
        return
    # Unreachable with floor_hz None: the predicate honours an absent floor.
    assert floor_hz is not None
    floor = format_protection_hz(floor_hz)
    if crossover_hz is None:
        detail = (
            "the preset declares no crossover corner that high-passes the "
            "tweeter, so it cannot be proven to honour that driver's own "
            f"declared protective high-pass floor of {floor}"
        )
    else:
        detail = (
            f"tweeter crossover is {format_protection_hz(crossover_hz)}, below "
            f"that driver's own declared protective high-pass floor of {floor}; "
            f"raise the crossover to at least {floor} (or correct the driver's "
            "declared required_protection_filters)"
        )
    log_event(
        logger,
        "active_speaker.emit_gate",
        level=logging.ERROR,
        result=EMIT_GATE_TWEETER_CROSSOVER_BELOW_DECLARED_FLOOR,
        preset_id=preset.preset_id,
        tweeter_crossover_highpass_hz=crossover_hz,
        tweeter_protection_floor_hz=floor_hz,
    )
    raise ActiveSpeakerConfigError(
        "refusing to emit an active-speaker graph whose crossover is below the "
        "tweeter's declared protection floor: " + detail
    )


def _assert_tweeter_outputs_protected(graph: Any, preset: ActiveSpeakerPreset) -> None:
    """Refuse an emitted graph with an unprotected tweeter output. A compression driver is ~25 dB more sensitive than
    the woofer, so full-range program on such an output is a hearing hazard (AGENTS.md #1). Structure only: whether
    the corner clears the driver's declared floor is :func:`_assert_tweeter_crossover_honours_declared_floor`'s
    question.
    """
    tweeter_channels = _channels_for_role(preset, "tweeter")
    if not tweeter_channels:
        return
    unprotected = unprotected_tweeter_outputs(
        view_from_yaml_dict(graph), tweeter_channels=set(tweeter_channels),
    )
    if not unprotected:
        return
    log_event(
        logger,
        "active_speaker.emit_gate",
        level=logging.ERROR,
        result="blocked_unprotected_tweeter",
        preset_id=preset.preset_id,
        outputs=",".join(str(index + 1) for index in unprotected),
    )
    raise ActiveSpeakerConfigError(
        "refusing to emit an active-speaker graph that sends full-range program "
        "to a tweeter/compression-driver output without a protective high-pass on "
        "DAC output(s) " + ", ".join(str(index + 1) for index in unprotected)
    )


def _assert_parked_outputs_muted(graph: Any, output_count: int) -> None:
    view = view_from_yaml_dict(graph)
    unmuted = [
        index
        for index in range(output_count)
        if not output_hard_muted_and_wired(
            view,
            index,
            mute_name=output_commission_mute_name(index),
            mute_gain_db=STARTUP_MUTE_GAIN_DB,
        )
    ]
    if not unmuted:
        return
    log_event(
        logger,
        "active_speaker.emit_gate",
        gate="parked_outputs_muted",
        outputs=output_count,
        unmuted=",".join(str(index) for index in unmuted),
        level=logging.ERROR,
    )
    raise ActiveSpeakerConfigError(
        "parked active-speaker graph left outputs unmuted: "
        + ", ".join(str(index) for index in unmuted)
    )


def preset_target_ids(preset: ActiveSpeakerPreset) -> frozenset[str]:
    return frozenset(
        measurement_target_id(output.driver_role, output.output_variant)
        for output in preset.channel_map.outputs
    )


def _validate_program_role_channels(
    preset: ActiveSpeakerPreset,
    role_channels: dict[str, int],
    parked_target_ids: Collection[str] = (),
) -> dict[str, int]:
    """Check that every driver role owns one distinct program channel. A take may PARK a role, which then plays
    silence, but only by NAMING its targets in ``parked_target_ids``: silence must be a decision, never an
    omission.
    """

    if preset.local_subwoofer is not None:
        raise ActiveSpeakerConfigError(
            "program graph does not support a local subwoofer (2-way crossover "
            "measurement is out of scope for bass management)"
        )
    normalized: dict[str, int] = {}
    for role, channel in role_channels.items():
        if type(channel) is not int or channel < 0:
            raise ActiveSpeakerConfigError(
                f"program channel for role {role!r} must be a non-negative integer"
            )
        normalized[role] = channel
    declared: dict[str, set[str]] = {
        role: set() for role in required_driver_roles(preset.way_count)
    }
    for output in preset.channel_map.outputs:
        declared.setdefault(output.driver_role, set()).add(
            measurement_target_id(output.driver_role, output.output_variant)
        )
    every_id = set(declared).union(*declared.values())
    unknown = (set(normalized) | set(parked_target_ids)) - every_id
    if unknown or not normalized:
        raise ActiveSpeakerConfigError(
            "program role_channels names no declared driver: "
            + (", ".join(sorted(unknown)) or "(empty)")
        )
    parked = set(parked_target_ids)
    missing = sorted(
        role for role, target_ids in declared.items()
        if role not in normalized and not (target_ids and target_ids <= parked | set(normalized))
    )
    if missing:
        raise ActiveSpeakerConfigError(
            "program role_channels is missing a channel for role(s) "
            + ", ".join(missing)
        )
    if len(set(normalized.values())) != len(normalized):
        raise ActiveSpeakerConfigError(
            "each driver role must own a distinct program channel"
        )
    channels = sorted(normalized.values())
    if channels != list(range(len(channels))):
        raise ActiveSpeakerConfigError(
            "program channels must be contiguous from 0"
        )
    return normalized


def _assert_pipeline_references_closed(graph: Any, preset: ActiveSpeakerPreset) -> None:
    """Refuse a graph whose pipeline points at an undefined mixer or filter name. The definitions, the mixer and the
    pipeline come from independent helpers, and CamillaDSP catches a dangling reference only at LOAD time, and only
    the first one.
    """
    errors = pipeline_reference_closure_errors(graph)
    if not errors:
        return
    log_event(
        logger,
        "active_speaker.emit_gate",
        level=logging.ERROR,
        result="blocked_dangling_pipeline_reference",
        preset_id=preset.preset_id,
        detail="; ".join(errors),
    )
    raise ActiveSpeakerConfigError(
        "refusing to emit an active-speaker config whose pipeline references "
        "undefined mixer/filter name(s): " + "; ".join(errors)
    )


def _assert_program_graph_proven(
    graph: Any,
    preset: ActiveSpeakerPreset,
    *,
    min_corner_hz: float,
    tweeter_hp_name: str | None,
) -> None:
    """Prove the emitted program graph: closed references, every tweeter output high-pass protected at
    ``min_corner_hz``, and wrapped by ``tweeter_hp_name`` + limiter in one post-mixer step.

    That pairing rejects a pre-split per-channel high-pass, which ``output_highpass_protected`` alone could false-PASS
    on the 2-way preset: program ch1 has the same number as tweeter output 1.
    """
    _assert_pipeline_references_closed(graph, preset)
    tweeter_channels = _channels_for_role(preset, "tweeter")
    if not tweeter_channels:
        return
    view = view_from_yaml_dict(graph)
    tweeter_set = set(tweeter_channels)
    unprotected = unprotected_tweeter_outputs(
        view, tweeter_channels=tweeter_set, min_corner_hz=min_corner_hz
    )
    highpass_ok = all(
        output_highpass_protected(
            view,
            channel=channel,
            allowed_channels=tweeter_set,
            min_corner_hz=min_corner_hz,
        )
        for channel in tweeter_channels
    )
    guard_ok = tweeter_hp_name is not None and tweeter_guard_present(
        view,
        channels=tweeter_set,
        hp_name=tweeter_hp_name,
        limiter_name=driver_limiter_name("tweeter"),
        limiter_clip_ceiling_db=STARTUP_LIMITER_CLIP_LIMIT_DB,
    )
    if unprotected or not highpass_ok or not guard_ok:
        log_event(
            logger,
            "active_speaker.program_emit_gate",
            level=logging.ERROR,
            result="blocked_unproven_program_graph",
            preset_id=preset.preset_id,
            unprotected=",".join(str(index + 1) for index in unprotected),
            highpass_ok=highpass_ok,
            guard_ok=guard_ok,
        )
        raise ActiveSpeakerConfigError(
            "refusing to emit a program graph whose tweeter output(s) are not "
            "provably high-pass protected and limiter-wrapped on the physical "
            "output channels"
        )
