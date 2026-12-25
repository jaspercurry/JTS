# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Resolve a box's transport shape from its env, and report the contradictions
across CamillaDSP and outputd that shape implies."""

from __future__ import annotations

from typing import Any, Callable, Mapping

from jasper.camilla.config_contract import DEFAULT_SAMPLE_RATE
from jasper.route.ring_readiness import load_topology_for_wire
from jasper.fanin.coupling import (
    COUPLING_SHM_RING,
    OUTPUTD_RING_PATH_ENV_VAR,
    RING_ACTIVE_PLAYBACK_DEVICE,
    RING_CAPTURE_DEVICE,
    RING_PATH_ENV_VAR,
    RING_PLAYBACK_DEVICE,
    RING_TRANSPORT_SHAPES,
    TRANSPORT_DAC_CONTENT_RING,
    TRANSPORT_SHM_RING_ACTIVE,
    TransportTopology,
    dac_content_lane_marker_armed,
    resolve_outputd_ring_path,
    resolve_ring_path,
    ring_active_endpoint_armed,
)
from jasper.route.ring_wire import resolve_ring_wire
from jasper.route.dac_content_ring import (
    DAC_CONTENT_RING_CHANNELS,
    DAC_CONTENT_RING_FILE,
    DAC_CONTENT_RING_FORMAT,
    DAC_CONTENT_RING_PCM,
)
from jasper.route.grouping_ring import GROUPING_RING_PCM


def transport_topology_for_coupling(
    *,
    fanin_env: Mapping[str, str] | None = None,
    outputd_env: Mapping[str, str] | None = None,
    read_saved_topology: Callable[[], Any] | None = None,
) -> TransportTopology:
    """Return the concrete transport topology this box's env implies.

    The three shapes and what each is: see
    :data:`jasper.fanin.coupling.TRANSPORT_SHAPES`' constants.
    They are told apart by the two markers in ``outputd_env`` — see those
    constants for why the observed playback device is not the discriminator.

    THE FAN-IN -> CAMILLADSP HOP DOES NOT BRANCH: it is Ring A on every box
    (ADR-0100).

    ``read_saved_topology`` replaces the saved-topology read the ACTIVE width
    needs, so one pass's consumers can share a single memoized read.
    """

    fanin_values: Mapping[str, str] = fanin_env or {}
    outputd_values: Mapping[str, str] = outputd_env or {}
    # The MARKER, not the observed device, selects the post-DSP shape. On an
    # armed active endpoint the post-DSP hop is the ACTIVE ring: a different
    # device, a different file, and a per-driver width the topology decides,
    # where Ring B is a full-range stereo program.
    active_endpoint = ring_active_endpoint_armed(outputd_values)
    dac_content_lane = dac_content_lane_marker_armed(outputd_values)
    # Read the saved topology ONLY where an axis actually depends on it: the
    # ACTIVE ring's width, which only the ring arm publishes. Every other axis —
    # the format, Ring A's width, Ring B's — is topology-free, so the other
    # arms answer for the shipped geometry without touching the disk.
    read = read_saved_topology or load_topology_for_wire
    wire = resolve_ring_wire(
        read() if active_endpoint and not dac_content_lane else None
    )
    wire_format = wire.sample_format
    # Ring A (fan-in -> CamillaDSP, jts_ring_capture). Its wire comes from the
    # one resolver every declaring end reads, so /state reports the geometry the
    # ring is actually built to rather than a literal that can disagree with it.
    fanin_to_camilla: dict[str, Any] = {
        "transport": "shm_ring",
        "path": resolve_ring_path(fanin_values.get(RING_PATH_ENV_VAR)),
        "writer": "jasper-fanin",
        "camilla_capture_device": RING_CAPTURE_DEVICE,
        "format": wire_format,
        "channels": wire.ring_a_channels,
        "sample_rate": DEFAULT_SAMPLE_RATE,
    }
    if dac_content_lane:
        return TransportTopology(
            name=TRANSPORT_DAC_CONTENT_RING,
            fanin_to_camilla=fanin_to_camilla,
            camilla_to_outputd={
                # `camilla_playback_device` is deliberately ABSENT: CamillaDSP
                # does not drive this hop, and a guessed one would let a
                # consumer compare an endpoint against a lane it never writes.
                "transport": "shm_ring",
                "path": DAC_CONTENT_RING_FILE,
                "outputd_capture_pcm": DAC_CONTENT_RING_PCM,
                "writer": "snapclient",
                "reader": "jasper-outputd",
                "format": DAC_CONTENT_RING_FORMAT,
                "channels": DAC_CONTENT_RING_CHANNELS,
                "sample_rate": DEFAULT_SAMPLE_RATE,
            },
            camilla={"capture_resampler": None},
            # outputd's own STATUS spelling (`rust/jasper-outputd/src/snapshot.rs`).
            outputd_content_source="dac_content_ring",
        )
    # Ring B (CamillaDSP -> outputd, jts_ring_playback), or the ACTIVE ring
    # on an armed roleful box.
    post_dsp_path = resolve_outputd_ring_path(
        outputd_values.get(OUTPUTD_RING_PATH_ENV_VAR)
    )
    if active_endpoint:
        post_dsp_device = RING_ACTIVE_PLAYBACK_DEVICE
        post_dsp_channels: int | None = wire.ring_active_channels
    else:
        post_dsp_device = RING_PLAYBACK_DEVICE
        post_dsp_channels = wire.ring_b_channels
    return TransportTopology(
        name=TRANSPORT_SHM_RING_ACTIVE if active_endpoint else COUPLING_SHM_RING,
        fanin_to_camilla=fanin_to_camilla,
        camilla_to_outputd={
            "transport": "shm_ring",
            "path": post_dsp_path,
            "camilla_playback_device": post_dsp_device,
            "reader": "jasper-outputd",
            "format": wire_format,
            "channels": post_dsp_channels,
            "sample_rate": DEFAULT_SAMPLE_RATE,
        },
        # NO latency geometry here. A transport shape is one answer for
        # every ring box, and the graphs on those boxes carry different
        # chunk/target (a floor clamped to the ring's capacity, or the
        # certified pair on an end-to-end ring graph). The plan answers
        # that axis twice, per box: `settings` for policy and
        # `camilla_emitted` for what the loaded config declares.
        camilla={"capture_resampler": None},
        outputd_content_source="shm_ring",
    )


def transport_coherence_errors(
    *,
    outputd_env: Mapping[str, str] | None = None,
    camilla_devices: Mapping[str, Any] | None = None,
    read_saved_topology: Callable[[], Any] | None = None,
    allow_grouping_capture: bool = False,
) -> tuple[str, ...]:
    """Return contradictions across the complete Camilla/outputd transport.

    ``TransportTopology`` is the policy source. This function compares its two
    runtime consumers without re-deriving endpoint strings in reconcilers or
    doctor checks. Missing Camilla evidence is not itself an error; a concrete
    contradiction is.

    ``allow_grouping_capture`` admits the paired crossover's Snapcast input.
    Other capture devices must still match the fan-in program ring.

    Both ring SHAPES take the same branch: :data:`COUPLING_SHM_RING` and
    :data:`TRANSPORT_SHM_RING_ACTIVE` differ in WHICH post-DSP endpoint they
    expect, and the endpoint comparison reads that from the resolved topology
    rather than re-deriving it.
    """

    outputd_values: Mapping[str, str] = outputd_env or {}
    devices: Mapping[str, Any] = camilla_devices or {}
    playback_device = str(devices.get("playback_device") or "") or None
    capture_device = str(devices.get("capture_device") or "") or None
    topology = transport_topology_for_coupling(
        outputd_env=outputd_values,
        read_saved_topology=read_saved_topology,
    )
    errors: list[str] = []

    def _compare_lane_channels(lane: Mapping[str, Any], hop: str) -> None:
        """Compare one hop's declared channel count against Camilla's loaded one."""
        expected_channels = lane.get("channels")
        observed = devices.get(f"{hop}_channels")
        if not isinstance(expected_channels, int) or not isinstance(observed, int):
            return
        if observed != expected_channels:
            errors.append(
                f"transport plan is shm_ring with "
                f"{hop} channels={expected_channels}, "
                f"but Camilla's loaded config declares {observed} — the ring "
                "header's channel count is compared field-by-field at attach, "
                "so the ioplug open fails"
            )

    if not (allow_grouping_capture and capture_device == GROUPING_RING_PCM):
        expected_capture = str(
            topology.fanin_to_camilla.get("camilla_capture_device") or ""
        )
        if capture_device and capture_device != expected_capture:
            errors.append(
                f"transport plan is shm_ring but Camilla capture={capture_device!r}; "
                f"expected {expected_capture!r}"
            )
        _compare_lane_channels(topology.fanin_to_camilla, "capture")

    # A DUMB BONDED MEMBER (:data:`TRANSPORT_DAC_CONTENT_RING`) contributes only
    # the Ring A pair above. CamillaDSP does not drive its post-DSP hop — its
    # snapclient does — so the comparisons below have no subject.
    if topology.name in RING_TRANSPORT_SHAPES:
        expected_playback = str(
            topology.camilla_to_outputd.get("camilla_playback_device") or ""
        )
        if playback_device and playback_device != expected_playback:
            errors.append(
                f"transport plan is shm_ring but Camilla playback={playback_device!r}; "
                f"expected {expected_playback!r}"
            )
        _compare_lane_channels(topology.camilla_to_outputd, "playback")
    return tuple(errors)
