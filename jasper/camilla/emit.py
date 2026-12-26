# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared CamillaDSP YAML *emission* primitives: the leaf helpers that spell a
gain, biquad, crossover, mixer or ``devices:`` block as CamillaDSP YAML.

Changing how a value is spelled re-formats every generated config. Config
assembly stays in each subsystem's emitter. Stdlib only, so socket-activated
web surfaces stay import-cheap.
"""
from __future__ import annotations

import json
import math
from collections.abc import Sequence

# CamillaDSP defaults the main fader's maximum to +50 dB when it is omitted.
# 0 dB is the hard software ceiling: source and headroom logic attenuates below
# it and never boosts above full scale.
DEFAULT_VOLUME_LIMIT_DB = 0.0


def fmt(value: float) -> str:
    """Format a float for CamillaDSP YAML: 4 decimal places."""
    return f"{value:.4f}"


def _bool(value: bool) -> str:
    return "true" if value else "false"


def emit_devices_block(
    *,
    samplerate: int,
    chunksize: int,
    queuelimit: int,
    target_level: int,
    enable_rate_adjust: bool,
    capture_channels: int,
    capture_device: str,
    capture_format: str,
    playback_channels: int,
    playback_target: str,
    playback_format: str,
    file_sink: bool = False,
    rate_measure_interval_s: float | None = None,
) -> str:
    """The ``devices:`` block every JTS CamillaDSP config carries.

    ``volume_limit`` is always :data:`DEFAULT_VOLUME_LIMIT_DB` (0.0): no caller
    can spell another, which is AGENTS.md non-negotiable 1 by construction.
    ``playback_target`` is an ALSA device, or with ``file_sink`` the file a
    File sink writes (a snapserver pipe, the parked sink). CamillaDSP's own
    ``rate_measure_interval`` default is 1 s.
    """
    sink_type, target_key = ("File", "filename") if file_sink else ("Alsa", "device")
    rate_measure_line = (
        ""
        if rate_measure_interval_s is None
        else f"  rate_measure_interval: {float(rate_measure_interval_s)!r}\n"
    )
    return (
        "devices:\n"
        f"  samplerate: {samplerate}\n"
        f"  chunksize: {chunksize}\n"
        f"  queuelimit: {queuelimit}\n"
        f"  target_level: {target_level}\n"
        f"  volume_limit: {DEFAULT_VOLUME_LIMIT_DB!r}\n"
        f"  enable_rate_adjust: {_bool(enable_rate_adjust)}\n"
        f"{rate_measure_line}"
        "  capture:\n"
        "    type: Alsa\n"
        f"    channels: {capture_channels}\n"
        f"    device: \"{capture_device}\"\n"
        f"    format: {capture_format}\n"
        "  playback:\n"
        f"    type: {sink_type}\n"
        f"    channels: {playback_channels}\n"
        f"    {target_key}: \"{playback_target}\"\n"
        f"    format: {playback_format}"
    )


def emit_gain_filter(
    name: str,
    gain_db: float,
    *,
    inverted: bool = False,
    mute: bool = False,
) -> list[str]:
    """A CamillaDSP ``Gain`` filter (one inline-flow params line)."""
    return [
        f"  {name}:",
        "    type: Gain",
        (
            "    parameters: "
            f"{{ gain: {fmt(gain_db)}, inverted: {_bool(inverted)}, "
            f"mute: {_bool(mute)} }}"
        ),
    ]


def emit_delay_filter(name: str, *, delay_ms: float) -> list[str]:
    """A CamillaDSP ``Delay`` filter in milliseconds."""
    return [
        f"  {name}:",
        "    type: Delay",
        "    parameters:",
        f"      delay: {fmt(delay_ms)}",
        "      unit: ms",
    ]


def emit_peaking_biquad(name: str, *, freq: float, q: float, gain: float) -> list[str]:
    """A CamillaDSP ``Biquad`` / ``Peaking`` filter (parametric EQ band)."""
    return [
        f"  {name}:",
        "    type: Biquad",
        "    parameters:",
        "      type: Peaking",
        f"      freq: {fmt(freq)}",
        f"      q: {fmt(q)}",
        f"      gain: {fmt(gain)}",
    ]


def emit_linkwitz_riley(
    name: str,
    *,
    highpass: bool,
    freq_hz: float,
    order: int,
) -> list[str]:
    """CamillaDSP's native Linkwitz-Riley crossover section
    (``BiquadCombo``); ``order=4`` is an LR4."""
    kind = "LinkwitzRileyHighpass" if highpass else "LinkwitzRileyLowpass"
    return [
        f"  {name}:",
        "    type: BiquadCombo",
        "    parameters:",
        f"      type: {kind}",
        f"      freq: {fmt(freq_hz)}",
        f"      order: {order}",
    ]


# One mixer source: (input_channel, gain_db, inverted).
MixerSource = tuple[int, float, bool]
# One output: (dest_channel_index, sources mixed onto it).
MixerDest = tuple[int, Sequence[MixerSource]]


def emit_mixer(
    name: str,
    *,
    channels_in: int,
    channels_out: int,
    mapping: Sequence[MixerDest],
    description: str | None = None,
    labels: Sequence[str] | None = None,
) -> str:
    """A CamillaDSP ``Mixer`` block, joined for a top-level ``mixers:`` map.

    ``mapping`` is ``[(dest_index, [(src_channel, gain_db, inverted), …]), …]``.
    """
    lines = [f"  {name}:"]
    if description is not None:
        lines.append(f'    description: "{description}"')
    if labels is not None:
        lines.append(f"    labels: {json.dumps(list(labels))}")
    lines.append(f"    channels: {{ in: {channels_in}, out: {channels_out} }}")
    lines.append("    mapping:")
    for dest, sources in mapping:
        lines.append(f"      - dest: {dest}")
        # A dest with no sources is silence; it must round-trip as an empty
        # list, not as a bare key (YAML null).
        lines.append("        sources:" if sources else "        sources: []")
        for channel, gain_db, inverted in sources:
            lines.append(
                f"          - {{ channel: {channel}, gain: {fmt(gain_db)}, "
                f"inverted: {_bool(inverted)} }}"
            )
    return "\n".join(lines)


# The 2->2 mixer that picks WHICH channel of the stereo program a whole bonded
# speaker plays (left / right / a clip-safe mono sum). It comes before any
# driver split. `jasper.multiroom.active_profile` inserts it into a member's
# crossover graph; a passive member's pick is outputd's Rust `ChannelPick`.
CHANNEL_SELECT_MIXER = "channel_select"

# Per-source gain for a 2-channel L+R mono sum. 20*log10(0.5) = -6.0206 dB:
# identical L==R inputs (a mono track) sum to EXACTLY 0 dBFS, so they cannot clip
# under ``volume_limit: 0.0``. Uncorrelated content comes out quieter. A rounded
# -6.0 dB (0.50119 linear) would add +0.02 dB toward the ceiling.
MONO_SUM_GAIN_DB = 20.0 * math.log10(0.5)  # -6.020599913…

_CHANNEL_ROUTE_GAIN_DB = 0.0


def mono_sum_sources() -> list[tuple[int, float, bool]]:
    """The clip-safe L+R mono sum: identical L==R sums to exactly 0 dBFS.

    Both the channel-select mixer (a whole box plays mono) and the active
    driver split (a mono cabinet) compose it.
    """
    return [(0, MONO_SUM_GAIN_DB, False), (1, MONO_SUM_GAIN_DB, False)]


def channel_select_sources(channel: str) -> list[tuple[int, float, bool]]:
    """The ``(input_channel, gain_db, inverted)`` sources mixed onto EACH of the
    two output channels for one channel assignment.

    Both outputs get the SAME content, so the assigned channel reaches the
    driver however the speaker taps the stereo bus. ``stereo`` is passthrough
    with no mixer, so it raises ``ValueError`` like an unknown channel: fail
    loud rather than emit a silent mis-route.
    """
    if channel == "left":
        return [(0, _CHANNEL_ROUTE_GAIN_DB, False)]
    if channel == "right":
        return [(1, _CHANNEL_ROUTE_GAIN_DB, False)]
    if channel == "mono":
        return mono_sum_sources()
    raise ValueError(
        f"channel {channel!r} has no channel-select mixer "
        "(expected one of left, right, mono)"
    )


def emit_channel_select_mixer(
    channel: str,
    *,
    name: str = CHANNEL_SELECT_MIXER,
) -> str:
    """The 2->2 ``channel_select`` Mixer block, joined for a top-level
    ``mixers:`` map. ``stereo`` raises (:func:`channel_select_sources`)."""
    sources = channel_select_sources(channel)
    return emit_mixer(
        name,
        channels_in=2,
        channels_out=2,
        mapping=[(0, sources), (1, sources)],
    )


# The PROGRAM's width: capture channels, the `master_gain` mixer's `in`, and the
# channels `mono_sum_sources()` sums. The config contract is stereo-pinned.
FLAT_PROGRAM_WIDTH = 2


def emit_master_gain_pipeline(
    left_names: Sequence[str],
    right_names: Sequence[str] | None = None,
) -> str:
    """The standard 2-channel ``pipeline:`` block, joined for a top-level
    ``pipeline:`` map: the ``master_gain`` Mixer step, then one ``Filter`` step
    per channel.

    The ``master_gain`` step name is part of the config contract. Its mapping
    is an identity placeholder on every shape but one: a mono passive topology
    folds both program channels onto its single declared output there
    (``jasper.active_speaker.graph.emit.flat._master_gain_mixer_yaml``). Active-speaker
    configs have no ``master_gain``.

    ``right_names=None`` duplicates ``left_names`` onto channel 1; a distinct
    list carries per-seat correction for each channel.
    """
    left = "[" + ", ".join(left_names) + "]"
    right = left if right_names is None else "[" + ", ".join(right_names) + "]"
    return (
        "  - type: Mixer\n"
        "    name: master_gain\n"
        "  - type: Filter\n"
        "    channels: [0]\n"
        f"    names: {left}\n"
        "  - type: Filter\n"
        "    channels: [1]\n"
        f"    names: {right}"
    )
