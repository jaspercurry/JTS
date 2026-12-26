# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The stereo program bus's filter chain: room correction, headroom, preamp and
preference EQ, in that order.

It takes filter data, never a ``SoundProfile``, and imports nothing from
``jasper.sound`` or ``jasper.active_speaker``, so both emitters can use it.
"""

from __future__ import annotations

import logging
from typing import Iterable, Sequence

from jasper.platform.biquad import (
    GAINLESS_BIQUAD_TYPES,
    SHELF_BIQUAD_TYPES,
    SHELF_Q,
    SHELF_Q_EMIT_DECIMALS,
    FilterSpec,
    PeqFilter,
    headroom_charge_db,
    peaking_cascade_peak_db,
)
from jasper.camilla.emit import (
    emit_delay_filter,
    emit_gain_filter,
    emit_peaking_biquad,
    fmt,
)

logger = logging.getLogger(__name__)


def emit_filter_spec(spec: FilterSpec) -> list[str]:
    """One :class:`FilterSpec` as a CamillaDSP ``Biquad`` block.

    A shelf's own ``q`` is dropped: it is spelled at
    :data:`~jasper.platform.biquad.SHELF_Q`, the steepness that the evaluators
    model. Never add ``slope``: CamillaDSP accepts a shelf that carries both and
    silently ignores ``slope``.
    """
    lines = [
        f"  {spec.name}:",
        "    type: Biquad",
        "    parameters:",
        f"      type: {spec.biquad_type}",
        f"      freq: {fmt(spec.freq)}",
    ]
    if spec.biquad_type in SHELF_BIQUAD_TYPES:
        lines.append(f"      q: {SHELF_Q:.{SHELF_Q_EMIT_DECIMALS}f}")
        lines.append(f"      gain: {fmt(spec.gain)}")
    elif spec.biquad_type in GAINLESS_BIQUAD_TYPES:
        # Highpass/Lowpass/Notch shape the response without a gain term.
        lines.append(f"      q: {fmt(spec.q or 1.0)}")
    else:
        lines.append(f"      q: {fmt(spec.q or 1.0)}")
        lines.append(f"      gain: {fmt(spec.gain)}")
    return lines


def build_stereo_prefix(
    sound_filters: Sequence[FilterSpec],
    room_peqs: Iterable[PeqFilter],
    *,
    room_peqs_right: Iterable[PeqFilter] | None = None,
    output_trim_db: float = 0.0,
    channel_delays_ms: tuple[float, float] | None = None,
) -> tuple[str, list[str], list[str] | None, float]:
    """Room PEQs, room headroom, preamp, then preference filters.

    Returns ``(filters_yaml, chain_names, chain_names_right, trim_db)``: the
    filter definitions and the per-channel name lists that the caller wires into
    its pipeline.

    ``sound_filters`` holds one slot per declared band, the neutral ones included,
    so that the graph's shape follows the profile's declaration and never its
    values.

    ``chain_names_right`` is ``None`` without ``room_peqs_right``: channel 1 then
    repeats channel 0. With it, only the room segment differs per channel; both
    chains name the same preamp and preference filters.
    """
    sound_filters = tuple(sound_filters)
    lines: list[str] = []
    room_names: list[str] = []
    room_names_right: list[str] | None = None
    left_delay_ms, right_delay_ms = (
        (0.0, 0.0) if channel_delays_ms is None else channel_delays_ms
    )

    lines.extend(emit_gain_filter("flat", 0.0))

    if left_delay_ms > 0.0:
        lines.extend(emit_delay_filter("room_delay_l", delay_ms=left_delay_ms))
        room_names.append("room_delay_l")

    room_list = list(room_peqs)
    for i, peq in enumerate(room_list, start=1):
        name = f"room_peq_{i}"
        lines.extend(emit_peaking_biquad(name, freq=peq.freq, q=peq.q, gain=peq.gain))
        room_names.append(name)

    room_list_right = None if room_peqs_right is None else list(room_peqs_right)
    if room_list_right is not None:
        room_names_right = []
        if right_delay_ms > 0.0:
            lines.extend(emit_delay_filter("room_delay_r", delay_ms=right_delay_ms))
            room_names_right.append("room_delay_r")
        for i, peq in enumerate(room_list_right, start=1):
            name = f"room_peq_r{i}"
            lines.extend(
                emit_peaking_biquad(name, freq=peq.freq, q=peq.q, gain=peq.gain)
            )
            room_names_right.append(name)

    tail_names: list[str] = []

    # Audio safety: `volume_limit` caps the fader, not a filter upstream of it. So
    # a room boost pulls the whole signal down by the room chain's netted peak
    # plus the margin (ADR-0399). Both room chains share the trim, so it pays for
    # the louder one. A chain that never exceeds unity emits no filter.
    room_headroom_db = headroom_charge_db(max(
        peaking_cascade_peak_db(room_list),
        peaking_cascade_peak_db(room_list_right or []),
    ))
    if room_headroom_db > 0.0:
        lines.extend(emit_gain_filter("room_headroom", -room_headroom_db))
        tail_names.append("room_headroom")
        # DEBUG: this runs on every /sound live-draft slider move.
        logger.debug(
            "room-correction boost headroom: -%.2f dB preamp "
            "(netted room peak plus margin)",
            room_headroom_db,
        )

    # Preference boosts apply at unity: +N dB raises only its own band, like a
    # consumer EQ. The one global attenuation is the caller's output trim.
    #
    # sound_preamp is emitted at 0 dB too: adding or removing a filter makes
    # CamillaDSP rebuild its group and reset filter state, a gain change does not.
    trim_db = max(0.0, float(output_trim_db))
    # -0.0 formats as "-0.0000", which makes two equal graphs differ in bytes.
    lines.extend(emit_gain_filter("sound_preamp", -trim_db if trim_db else 0.0))
    tail_names.append("sound_preamp")
    for spec in sound_filters:
        lines.extend(emit_filter_spec(spec))
        tail_names.append(spec.name)
    tail_names.append("flat")

    chain_names = room_names + tail_names
    chain_names_right = (
        None if room_names_right is None else room_names_right + tail_names
    )
    return "\n".join(lines), chain_names, chain_names_right, round(trim_db, 3)
