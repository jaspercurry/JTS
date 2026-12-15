# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The per-box SHM ring wire and the CamillaDSP device kwargs it implies.

Above the ring vocabulary because the ring widths come from
:mod:`jasper.active_speaker.output_contract` (ADR-0100).
"""

from __future__ import annotations

from typing import Any

from jasper.dsp_control.fanin_coupling import (
    DEFAULT_PLAYBACK_FORMAT,
    RING_A_CHANNELS,
    RING_CAPTURE_DEVICE,
    RING_PLAYBACK_DEVICE,
    RING_SLOT_FRAMES,
    RING_WIRE_FORMAT_WIDE,
    RingWire,
)


def resolve_ring_wire(topology: Any = None) -> RingWire:
    """Resolve the per-box SHM ring wire.

    ``topology`` is an :class:`~jasper.audio_routes.output_topology.OutputTopology` (typed
    loosely because this module stays import-cheap for the socket-activated web
    surfaces, so the topology layer is imported lazily). Pass the box's saved
    topology where it is in hand; ``None`` answers for the shipped conf.d
    geometry, which is what a caller with no topology to consult — the ioplug
    open-probe, a conf.d render on a box whose topology is not the question —
    must use.

    Each axis and who decides it:

    - ``sample_format`` — fixed S32_LE, matching the Rust writer. The conf.d
      must spell it because the C ioplug defaults to S16_LE when omitted.
    - ``ring_a_channels`` — :data:`RING_A_CHANNELS` on every box.
    - ``ring_b_channels`` — from
      :func:`~jasper.active_speaker.output_contract.ring_channels_for_topology`.
      A topology with no ring width (roleful, composite, explicit mono) falls
      back to the shipped stereo declaration, which is what that box's conf.d
      says and what an open-probe of it must ask for.
    - ``period_frames`` — :data:`RING_SLOT_FRAMES`, fan-in's compile-time slot
      size.
    - ``ring_active_channels`` — from
      :func:`~jasper.active_speaker.output_contract.active_ring_channels_for_topology`,
      and ``None`` on every box that is not roleful. A different question from
      ``ring_b_channels``: the two rings coexist on a roleful box and carry
      different programs, and a single answer would stamp the active width into
      Ring B's conf block invisibly on a 2-way box.
    """
    ring_b_channels = RING_A_CHANNELS
    ring_active_channels: int | None = None
    if topology is not None:
        from jasper.active_speaker.output_contract import (  # lazy: import cost, this module is imported by the socket-activated wizards
            active_ring_channels_for_topology,
            ring_channels_for_topology,
        )

        resolved = ring_channels_for_topology(topology)
        if resolved is not None:
            ring_b_channels = resolved
        ring_active_channels = active_ring_channels_for_topology(topology)
    return RingWire(
        sample_format=RING_WIRE_FORMAT_WIDE,
        ring_a_channels=RING_A_CHANNELS,
        ring_b_channels=ring_b_channels,
        period_frames=RING_SLOT_FRAMES,
        ring_active_channels=ring_active_channels,
    )


def capture_kwargs_for_coupling() -> dict[str, object]:
    """Return the ``emit_sound_config`` capture kwargs for the ring.

    UNCONDITIONAL: a ``{}`` here would emit a graph whose capture names a lane
    nothing writes — a dead-lane CamillaDSP config on a healthy box.

    Both ends at the format :func:`resolve_ring_wire` resolves for this box,
    which is what makes the emitted config and the ring's other declaring ends
    one answer. Resolved with NO topology: the devices are fixed and the format
    is one per box.

    THE DEVICE AXIS ONLY. CamillaDSP's latency geometry is resolved per graph
    by ``camilla_latency.resolve_camilla_latency_for_devices`` (a ring end
    takes :data:`RING_CAMILLA_GEOMETRY`); the two graphs built end-to-end on
    the ring pass it explicitly.

    **THE TWO HALVES ARE NOT INTERCHANGEABLE**, which is why :func:`capture_half`
    exists. CAPTURE is topology-invariant and safe anywhere. PLAYBACK must never
    cross into an emit whose sink is already owned: ``jts_ring_playback`` is the
    STEREO Ring B, and pointing a ``File``/SNAPFIFO pipe (the leader's bake) or a
    roleful box's ACTIVE ring at it strands the bond or sends a full-range
    program to a per-driver ring. ``resolve_output_layout`` owns that device.
    """
    wire = resolve_ring_wire()
    return {
        "capture_device": RING_CAPTURE_DEVICE,
        "capture_format": wire.sample_format,
        "playback_device": RING_PLAYBACK_DEVICE,
        "playback_format": wire.sample_format,
    }


def content_lane_format_for_coupling() -> str:
    """The CamillaDSP→outputd content-hop sample format the ring carries.

    ONE definition of that hop's width, for both of its ends: CamillaDSP's
    emitted ``playback: format:`` and outputd's requested
    ``JASPER_OUTPUTD_CONTENT_FORMAT``. Read back OUT of the emit kwargs rather
    than from the resolver directly, so an emit that stopped forcing the ring's
    own width shows up here instead of being papered over by a second read of
    the same resolver.

    NOT a sink-type axis: a bonded leader's File/pipe sink is pinned to
    ``DEFAULT_PIPE_SINK_FORMAT`` and does not write this hop at all. Callers that
    need the format for an arbitrary sink want
    ``jasper.dsp_control.camilla_config_contract`` instead.
    """
    value = capture_kwargs_for_coupling().get("playback_format")
    if isinstance(value, str) and value:
        return value
    return DEFAULT_PLAYBACK_FORMAT
