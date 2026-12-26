# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""ActivePlaybackRouteCapability is a thin reader of the resolved OutputLayout."""

from __future__ import annotations

from jasper.active_speaker.graph.output_route import (
    EXPLICIT_SOURCE,
    MISSING_SOURCE,
    OUTPUTD_ACTIVE_LANE_SOURCE,
    ActiveLaneCapabilityGap,
    UnrecognizedDacProfile,
    active_lane_capability_gap,
    active_playback_route_capability,
    resolve_active_playback_device,
)
from jasper.output import dac
from jasper.output.dac import (
    APPLE_USB_C_DONGLE,
    HIFIBERRY_DAC8X,
    INNOMAKER_HIFI_AMP_PRO,
)
from jasper.fanin.coupling import RING_ACTIVE_PLAYBACK_DEVICE
from jasper.active_speaker.graph.output_route import resolve_output_layout
from jasper.output.topology import (
    OutputTopology,
)
from tests.active_speaker_fixtures import register_passive_only_dac
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_topology


def _topology(
    device_id: str,
    count: int,
    *,
    card_id: str | None = None,
    children: list[dict] | None = None,
    groups: list[dict] | None = None,
    routing: dict | None = None,
) -> OutputTopology:
    hardware: dict = {
        "device_id": device_id,
        "device_label": "Test device",
        "physical_output_count": count,
    }
    if card_id:
        hardware["card_id"] = card_id
    if children:
        hardware["child_devices"] = children
    return saved_topology(*(groups or []), routing=routing or {}, hardware=hardware)


GENERIC_SINGLE_DAC = "generic_single_dac"


_TWO_WAY_GROUP = [saved_group("mono", "active_2_way")]


def test_capability_mirrors_missing_layout_without_direct_dac_fallback() -> None:
    topo = _topology(
        GENERIC_SINGLE_DAC,
        8,
        card_id="DAC8",
        groups=_TWO_WAY_GROUP,
        routing={"mono_group_id": "mono"},
    )
    layout = resolve_output_layout(topo)
    cap = active_playback_route_capability(topo)

    assert layout.playback_device is None
    assert cap.playback_device is None
    assert cap.playback_device_source == layout.playback_device_source == MISSING_SOURCE
    assert cap.transport_channel_count == 0
    assert cap.required_active_output_count == 2
    assert cap.active_group_count == 1
    assert cap.fits_required_outputs is False
    assert cap.ready is False
    assert any(i["code"] == "active_playback_route_unavailable" for i in cap.issues)


def test_dac8x_capability_reads_active_outputd_lane() -> None:
    topo = _topology(
        HIFIBERRY_DAC8X.id,
        8,
        card_id="DAC8",
        groups=_TWO_WAY_GROUP,
        routing={"mono_group_id": "mono"},
    )
    cap = active_playback_route_capability(topo)

    assert cap.playback_device_source == OUTPUTD_ACTIVE_LANE_SOURCE
    assert cap.transport_channel_count == 8
    assert cap.required_active_output_count == 2
    assert cap.fits_required_outputs is True
    assert cap.ready is True


def test_apple_dongle_capability_reads_width_two_outputd_active_lane() -> None:
    topo = _topology(
        APPLE_USB_C_DONGLE.id,
        2,
        card_id="Apple",
        groups=_TWO_WAY_GROUP,
        routing={"mono_group_id": "mono"},
    )
    cap = active_playback_route_capability(topo)

    assert cap.playback_device_source == OUTPUTD_ACTIVE_LANE_SOURCE
    assert cap.transport_channel_count == 2
    assert cap.required_active_output_count == 2
    assert cap.fits_required_outputs is True
    assert cap.ready is True
    assert cap.issues == ()


def test_innomaker_capability_reads_the_width_two_active_ring() -> None:
    """The InnoMaker resolves the SAME width-2 active lane as the Apple dongle."""
    topo = _topology(
        INNOMAKER_HIFI_AMP_PRO.id,
        2,
        card_id="sndrpimerusamp",
        groups=_TWO_WAY_GROUP,
        routing={"mono_group_id": "mono"},
    )
    cap = active_playback_route_capability(topo)

    assert cap.playback_device == RING_ACTIVE_PLAYBACK_DEVICE
    assert cap.playback_device_source == OUTPUTD_ACTIVE_LANE_SOURCE
    assert cap.transport_channel_count == 2
    assert cap.required_active_output_count == 2
    assert cap.fits_required_outputs is True
    assert cap.subwoofer_supported is True
    # No blockers: this is the whole point of the flip.
    assert cap.issues == ()
    assert cap.ready is True


def test_explicit_lab_pcm_is_the_only_non_outputd_route() -> None:
    topo = _topology(GENERIC_SINGLE_DAC, 8, card_id="DAC8")

    assert resolve_active_playback_device(topo) == (None, MISSING_SOURCE)
    assert resolve_active_playback_device(topo, playback_device="hw:Lab") == (
        "hw:Lab",
        EXPLICIT_SOURCE,
    )


# ---- active-lane capability gap -------------------------------------------
#
# The permanently-undrivable pairing: a roleful layout on a DAC that declares
# no active outputd lane. CamillaDSP then plays the roleful graph into the
# active loopback lane while outputd captures the passive one, and the speaker
# emits digital silence. One predicate, read by /state, doctor, and the
# /sound/speaker/ save guard.


def test_roleful_layout_on_a_dac_without_an_active_lane_is_a_gap(monkeypatch) -> None:
    profile = register_passive_only_dac(monkeypatch)
    topo = _topology(
        profile.id,
        2,
        groups=_TWO_WAY_GROUP,
        routing={"mono_group_id": "mono"},
    )

    gap = active_lane_capability_gap(topo)

    assert gap is not None
    assert gap.device_id == profile.id
    # The registry owns the name, not the topology's saved "Test device" label.
    assert gap.device_label == profile.label


def test_innomaker_roleful_layout_is_no_longer_a_gap() -> None:
    """The InnoMaker declares the width-2 active lane, so the one predicate
    that would refuse this layout at save time stops firing for it.
    """
    topo = _topology(
        INNOMAKER_HIFI_AMP_PRO.id,
        2,
        groups=_TWO_WAY_GROUP,
        routing={"mono_group_id": "mono"},
    )

    assert active_lane_capability_gap(topo) is None


def test_passive_layout_on_a_no_lane_dac_is_not_a_gap(monkeypatch) -> None:
    profile = register_passive_only_dac(monkeypatch)
    topo = _topology(profile.id, 2, groups=[saved_group("left")])

    assert active_lane_capability_gap(topo) is None


def test_active_capable_dac_is_not_a_gap() -> None:
    topo = _topology(
        HIFIBERRY_DAC8X.id,
        8,
        card_id="DAC8",
        groups=_TWO_WAY_GROUP,
        routing={"mono_group_id": "mono"},
    )

    assert active_lane_capability_gap(topo) is None


def test_unrecognized_dac_is_not_reported_as_a_gap() -> None:
    """Strict on purpose: with no profile there is no capability to read, so
    the predicate returns the distinct unrecognized-profile type rather than
    either ActiveLaneCapabilityGap (which would block a save on hardware the
    registry has simply not met) or None (which would claim the DAC is
    known-capable)."""
    topo = _topology(
        GENERIC_SINGLE_DAC,
        8,
        card_id="DAC8",
        groups=_TWO_WAY_GROUP,
        routing={"mono_group_id": "mono"},
    )

    gap = active_lane_capability_gap(topo)

    assert isinstance(gap, UnrecognizedDacProfile)
    assert not isinstance(gap, ActiveLaneCapabilityGap)
    assert gap.device_id == GENERIC_SINGLE_DAC


HIFIBERRY_PHYSICAL_OUTPUTS = 8
DAC8X_ACTIVE_ROUTE_CHANNELS = dac.active_outputd_lane_channels_for(
    dac.HIFIBERRY_DAC8X_ID
)


def _left_topology() -> OutputTopology:
    return saved_topology(
        saved_group("left", "active_2_way"), hardware=saved_hardware(card_id="DAC8"))


def test_active_playback_route_capability_resolves_dac8x_to_the_active_ring() -> None:
    """#2285 P2 renamed this off ``..._resolves_dac8x_active_lane``."""
    topology = _left_topology()

    capability = active_playback_route_capability(topology)

    assert capability.playback_device == RING_ACTIVE_PLAYBACK_DEVICE
    assert capability.playback_device_source == "outputd_active_lane"
    assert capability.transport_channel_count == HIFIBERRY_PHYSICAL_OUTPUTS
    assert capability.required_active_output_count == 2
    assert capability.fits_required_outputs is True
    assert capability.ready is True
    assert capability.issues == ()


def test_active_playback_route_capability_counts_subwoofer_output_lane() -> None:
    raw = _left_topology().to_dict()
    raw["speaker_groups"].append(saved_group("subwoofer", first=HIFIBERRY_PHYSICAL_OUTPUTS - 1))
    raw["routing"]["subwoofer_group_ids"] = ["sub"]

    capability = active_playback_route_capability(
        OutputTopology.from_mapping(raw)
    )

    assert capability.required_active_output_count == HIFIBERRY_PHYSICAL_OUTPUTS
    assert capability.subwoofer_group_count == 1
    assert capability.subwoofer_supported is True
    assert capability.fits_required_outputs is True
    assert capability.ready is True


def test_active_playback_route_capability_uses_actual_outputd_active_lane() -> None:
    raw = _left_topology().to_dict()
    raw["hardware"] = {
        "device_id": "hifiberry_dac8x",
        "device_label": "HiFiBerry DAC8x",
        "physical_output_count": HIFIBERRY_PHYSICAL_OUTPUTS,
    }

    capability = active_playback_route_capability(
        OutputTopology.from_mapping(raw)
    )

    assert capability.transport_channel_count == DAC8X_ACTIVE_ROUTE_CHANNELS
    assert capability.ready is True


def test_active_playback_route_accepts_four_lane_layout() -> None:
    raw = _left_topology().to_dict()
    raw["hardware"] = {
        "device_id": "hifiberry_dac8x",
        "device_label": "HiFiBerry DAC8x",
        "physical_output_count": HIFIBERRY_PHYSICAL_OUTPUTS,
    }
    right = dict(raw["speaker_groups"][0])
    right["id"] = "right"
    right["label"] = "Right speaker"
    right["kind"] = "right"
    right["channels"] = [
        dict(right["channels"][0], physical_output_index=2),
        dict(right["channels"][1], physical_output_index=3),
    ]
    raw["speaker_groups"].append(right)
    raw["routing"]["main_right_group_id"] = "right"

    capability = active_playback_route_capability(
        OutputTopology.from_mapping(raw)
    )

    assert capability.transport_channel_count == DAC8X_ACTIVE_ROUTE_CHANNELS
    assert capability.required_active_output_count == 4
    assert capability.fits_required_outputs is True
    assert capability.ready is True
