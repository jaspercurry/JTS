# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""P8b item 1 (sub-items 1b-1f): the composite becomes ring-ARMABLE.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from jasper.dsp_control.fanin_coupling import resolve_ring_wire
from jasper.audio_control.ring_assets import ring_conf_wire_report
from jasper.dsp_control.ring_conf import (
    RING_ACTIVE_CONF_PCM,
    render_ring_conf_wire,
    ring_conf_channels,
)
from jasper.active_speaker.camilla_names import STARTUP_MUTE_GAIN_DB
from jasper.platform.biquad import PeqFilter
from jasper.active_speaker.output_contract import (
    active_ring_channels_for_topology,
    classify_output_contract,
    ring_channels_for_topology,
    topology_sink_is_composite,
)
from jasper.active_speaker.output_contract import flat_graph_program_dest_map
from jasper.active_speaker.runtime_contract import classify_camilla_graph
from jasper.sound.flat_verifier import _flat_hard_muted_outputs
from jasper.audio_routes.output_topology import OUTPUT_TOPOLOGY_KIND, OutputTopology
from jasper.sound.camilla_yaml import (
    FlatChannelPlan,
    emit_flat_outputd_cutover_config,
    emit_sound_config,
    flat_graph_channel_plan,
)
from jasper.sound.profile import SoundProfile

REPO_ROOT = Path(__file__).resolve().parents[1]


# --- fixtures ----------------------------------------------------------------


def _active_group(kind: str, start: int) -> dict:
    """A 2-way speaker group owning outputs ``start`` and ``start + 1``."""
    channels = []
    for offset, role in enumerate(("woofer", "tweeter")):
        channel = {
            "role": role,
            "physical_output_index": start + offset,
            "identity_verified": True,
        }
        if role == "tweeter":
            channel.update({
                "startup_muted": True,
                "protection_required": True,
            })
        channels.append(channel)
    return {
        "id": kind,
        "label": f"{kind.title()} speaker",
        "kind": kind,
        "mode": "active_2_way",
        "channels": channels,
    }


def _composite_topology(groups: list[dict], *, routing: dict | None = None) -> OutputTopology:
    """A saved dual-Apple composite: 4 outputs, child A owns 0/1, child B 2/3.
    """
    return OutputTopology.from_mapping({
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": "dual-active",
        "name": "Dual Apple active 2-way",
        "status": "draft",
        "hardware": {
            "device_id": "dual_apple_usb_c_dac_4ch",
            "device_label": "Dual Apple",
            # HARD-PINNED at 4 by ``OutputHardware.validate`` — the composite
            # profile requires exactly four physical outputs, so every fixture
            # here indexes the same 0..3 space a real box would.
            "physical_output_count": 4,
            "child_devices": [
                {
                    "child_id": "apple_dac_1",
                    "device_id": "apple_usb_c_dongle",
                    "device_label": "Apple A",
                    "serial": "AAA",
                    "physical_output_indexes": [0, 1],
                },
                {
                    "child_id": "apple_dac_2",
                    "device_id": "apple_usb_c_dongle",
                    "device_label": "Apple B",
                    "serial": "BBB",
                    "physical_output_indexes": [2, 3],
                },
            ],
        },
        "speaker_groups": groups,
        "routing": routing
        or {"main_left_group_id": "left", "main_right_group_id": "right"},
    })


def _composite_active_2way() -> OutputTopology:
    """The real shape: left = woofer 0 / tweeter 1, right = woofer 2 / tweeter 3.
    """
    return _composite_topology([_active_group("left", 0), _active_group("right", 2)])


# --- 1b: the Python gate chain ----------------------------------------------


def test_composite_active_2way_resolves_a_four_channel_active_ring():
    """THE arm-enabling assertion. Was ``None`` before P8b item 1b."""
    topology = _composite_active_2way()
    assert topology_sink_is_composite(topology) is True, (
        "fixture must actually be composite or this test proves nothing"
    )
    assert active_ring_channels_for_topology(topology) == 4


def test_the_composite_width_comes_from_flat_contiguous_indices():
    """The design deferred ONE datum to implementation time: are a composite's
    ``physical_output_index`` values flat ``0..3`` or child-relative ``0..1``
    twice?
    """
    topology = _composite_active_2way()
    owned = sorted(
        index
        for child in topology.hardware.child_devices
        for index in child.physical_output_indexes
    )
    assigned = sorted(
        channel.physical_output_index
        for group in topology.speaker_groups
        for channel in group.channels
        if channel.physical_output_index is not None
    )
    assert owned == [0, 1, 2, 3]
    assert assigned == owned, (
        "children and speaker groups must index the SAME flat output space; if "
        "this ever diverges the composite arm needs child-ordinal composition"
    )


def test_composite_still_refuses_duplicate_indices():
    """The duplicate refusal is REUSED by the composite arm, not relaxed.
    """
    left = _active_group("left", 0)
    right = _active_group("right", 0)  # collides with left on 0 and 1
    right["id"] = "right"
    right["kind"] = "right"
    topology = _composite_topology([left, right])
    assert topology_sink_is_composite(topology) is True
    assert active_ring_channels_for_topology(topology) is None


def test_composite_still_refuses_non_contiguous_indices():
    """The contiguity refusal is likewise reused.
    """
    mono = {
        "id": "mono",
        "label": "Mono speaker",
        "kind": "mono",
        "mode": "active_3_way",
        "channels": [
            {"role": "woofer", "physical_output_index": 0, "identity_verified": True},
            {"role": "mid", "physical_output_index": 1, "identity_verified": True},
            {
                "role": "tweeter",
                "physical_output_index": 3,
                "identity_verified": True,
                "startup_muted": True,
                "protection_required": True,
            },
        ],
    }
    topology = _composite_topology([mono], routing={"mono_group_id": "mono"})
    assert topology_sink_is_composite(topology) is True
    assert active_ring_channels_for_topology(topology) is None


def test_the_ring_b_boundary_is_asserted_not_assumed():
    """THE BOUNDARY the design names as the forbidden one-liner.
    """
    topology = _composite_active_2way()
    assert active_ring_channels_for_topology(topology) == 4
    assert ring_channels_for_topology(topology) is None


def _stereo_topology() -> OutputTopology:
    """An ordinary single-DAC passive stereo box: outputs 0 and 1, one child."""
    return OutputTopology.from_mapping({
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": "stereo",
        "name": "Plain stereo",
        "status": "draft",
        "hardware": {
            "device_id": "apple_usb_c_dongle",
            "device_label": "Apple",
            "physical_output_count": 2,
            "child_devices": [{
                "child_id": "apple_dac_1",
                "device_id": "apple_usb_c_dongle",
                "device_label": "Apple",
                "serial": "AAA",
                "physical_output_indexes": [0, 1],
            }],
        },
        "speaker_groups": [
            {
                "id": "left", "label": "Left", "kind": "left",
                "mode": "full_range_passive",
                "channels": [{"role": "full_range", "physical_output_index": 0}],
            },
            {
                "id": "right", "label": "Right", "kind": "right",
                "mode": "full_range_passive",
                "channels": [{"role": "full_range", "physical_output_index": 1}],
            },
        ],
        "routing": {"main_left_group_id": "left", "main_right_group_id": "right"},
    })


def _composite_passive_stereo() -> OutputTopology:
    """A PASSIVE stereo composite: L on child A's output 0, R on child B's 2.
    """
    return _composite_topology([
        {
            "id": "left",
            "label": "Left",
            "kind": "left",
            "mode": "full_range_passive",
            "channels": [{"role": "full_range", "physical_output_index": 0}],
        },
        {
            "id": "right",
            "label": "Right",
            "kind": "right",
            "mode": "full_range_passive",
            "channels": [{"role": "full_range", "physical_output_index": 2}],
        },
    ])


def test_a_passive_composite_still_resolves_no_ring_at_all():
    """Widening the ACTIVE function must not give a PASSIVE composite a ring.
    """
    passive = _composite_passive_stereo()
    assert active_ring_channels_for_topology(passive) is None
    assert ring_channels_for_topology(passive) is None


# --- 1c: the composite LatencyFloor -----------------------------------------


def test_composite_floor_period_equals_ring_slot_with_its_reason():
    """The period pin, WITH the reason, so it fails if either number moves.
    """
    from jasper.audio_hardware.dac import latency_floor_for
    from jasper.dsp_control.fanin_coupling import RING_SLOT_FRAMES

    floor = latency_floor_for("dual_apple_usb_c_dac_4ch")
    assert floor is not None, "the composite must DECLARE a floor or nothing renders"
    assert floor.outputd_period_frames == RING_SLOT_FRAMES
    assert RING_SLOT_FRAMES == 128, (
        "the reason this equality matters is that the ring slot is 128; if the "
        "slot moved, re-derive the composite floor rather than re-pinning this"
    )


def test_composite_floor_equals_its_children():
    """Both children ARE the Apple dongle, so the composite's floor is the
    measured Apple floor — the same silicon at the same rate, twice. A different
    number here would claim a timing property no dongle was measured at."""
    from jasper.audio_hardware.dac import (
        DUAL_APPLE_USB_C_DAC_4CH,
        latency_floor_for,
    )

    child_ids = set(DUAL_APPLE_USB_C_DAC_4CH.child_profile_ids)
    assert child_ids == {"apple_usb_c_dongle"}, (
        "this contract holds because every child is the same profile; a "
        "heterogeneous composite needs a re-derived floor, not this assertion"
    )
    child_floor = latency_floor_for("apple_usb_c_dongle")
    assert child_floor is not None
    assert DUAL_APPLE_USB_C_DAC_4CH.latency_floor == child_floor


def test_declaring_the_floor_is_what_unlocks_the_conf_d_render(tmp_path):
    """The floor's real payoff, pinned at the command that consumes it: an
    absent floor short-circuits to ``no_declared_floor`` BEFORE the wire is
    resolved, so the ACTIVE block would keep the ioplug default forever."""

    conf = tmp_path / "60-jts-ring.conf"
    conf.write_text(Path(RING_CONF_D_SOURCE).read_text(encoding="utf-8"), "utf-8")
    before = conf.read_text(encoding="utf-8")

    report = ring_conf_wire_report(profile_id="", conf_d=str(conf))

    assert report["result"] == "skipped"
    assert report["reason"] == "no_declared_floor"
    assert conf.read_text(encoding="utf-8") == before


# --- 1d: the conf.d ACTIVE block renders channels 4 -------------------------


def test_conf_d_active_block_renders_four_channels_for_the_composite(tmp_path):
    """END TO END through the real renderer: topology -> wire -> conf.d text."""

    conf = tmp_path / "60-jts-ring.conf"
    conf.write_text(Path(RING_CONF_D_SOURCE).read_text(encoding="utf-8"), "utf-8")
    # The shipped block starts at the ioplug default, or the test proves nothing.
    assert ring_conf_channels(RING_ACTIVE_CONF_PCM, conf_d=str(conf)) in (None, 2)

    wire = resolve_ring_wire(_composite_active_2way())
    assert wire.ring_active_channels == 4
    render_ring_conf_wire(wire, conf_d=str(conf))
    assert ring_conf_channels(RING_ACTIVE_CONF_PCM, conf_d=str(conf)) == 4


# The shipped conf.d, read from the repo rather than /etc (this is a
# hardware-free test).
RING_CONF_D_SOURCE = REPO_ROOT / "deploy" / "alsa" / "conf.d" / "60-jts-ring.conf"


# --- 1f: the emitter walk ---------------------------------------------------
#
# The reconciler's own half is pinned behaviourally in
# tests/test_audio_hardware_reconcile.py, over a real composite pass.


def test_active_emit_devices_needs_no_composite_change():
    """The design named this as the function to walk. THE WALK'S VERDICT IS
    'NO CHANGE': it branches on ring PCM NAME membership and carries no channel
    axis at all, so it is already 4-channel-safe.
    """
    import dataclasses

    from jasper.active_speaker.camilla_yaml import active_emit_devices
    from jasper.active_speaker.camilla_yaml.devices import ActiveEmitDevices

    assert "channels" not in {f.name for f in dataclasses.fields(ActiveEmitDevices)}
    from jasper.dsp_control.fanin_coupling import RING_ACTIVE_PLAYBACK_DEVICE

    for device in (RING_ACTIVE_PLAYBACK_DEVICE, "hw:CARD=Lab,DEV=0"):
        assert active_emit_devices(
            device, topology=_composite_active_2way()
        ) == active_emit_devices(device, topology=_stereo_topology())


# --- the enable != arm rule --------------------------------------------------


def test_the_unattended_pass_refuses_a_composite_carrying_neither_proven_arm(
    monkeypatch, tmp_path
):
    """D5's rule, mechanically: landing 1b-1e ENABLES arming and ARMS NOTHING.
    """
    from jasper.fanin import converge, ring_readiness

    gate_names = [name for name, _ in converge._ring_gates()]
    assert "ring_roleful_unattended" in gate_names

    monkeypatch.setattr(
        "jasper.active_speaker.baseline_profile.load_applied_baseline_profile_state",
        lambda *a, **k: None,
    )
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(tmp_path / "absent.yml"))
    monkeypatch.setattr(
        "jasper.audio_routes.output_topology_store.load_output_topology_strict", _composite_active_2way
    )
    ok, detail = ring_readiness.ring_roleful_unattended_ready()
    assert ok is False
    assert "jasper-fanin-coupling-reconcile shm_ring" in detail


# --- the composite's flat program-to-output mapping --------------------------
#
# #3219 gave the flat emitter a width and recorded that a composite sink still
# needed "the mixer's dest-to-output mapping decided before a wide graph means
# anything there". This is that decision, and the refusal that lands with it.


def _flat_program_dests(yaml_text: str) -> dict[int, int]:
    """Which PROGRAM channel each mixer dest carries, off the emitted YAML.
    """
    payload = yaml.safe_load(yaml_text)
    carried: dict[int, int] = {}
    for entry in payload["mixers"]["master_gain"]["mapping"]:
        live = [
            source for source in entry["sources"]
            if float(source["gain"]) > STARTUP_MUTE_GAIN_DB
        ]
        if len(live) == 1:
            carried[int(entry["dest"])] = int(live[0]["channel"])
    return carried


def test_a_wide_composite_graph_puts_one_program_channel_on_each_child():
    """THE headline pin: L on child A's output, R on child B's — not 0 and 1.
    """
    topology = _composite_passive_stereo()
    text = emit_flat_outputd_cutover_config(topology=topology, width=4)

    assert _flat_program_dests(text) == {0: 0, 2: 1}


def test_a_wide_composite_graph_terminally_mutes_the_outputs_between():
    """The dead dests are 1 and 3 — BETWEEN the program's two, not after them.
    """
    topology = _composite_passive_stereo()
    text = emit_flat_outputd_cutover_config(topology=topology, width=4)

    assert _flat_hard_muted_outputs(text, 4) == frozenset({1, 3})


def test_the_wide_composite_graph_corrects_both_program_channels():
    """Each program-carrying dest keeps its OWN chain, in the right ORIENTATION.
    """
    topology = _composite_passive_stereo()
    # Through the PLAN, not hand-written kwargs: the routing under test is the
    # topology's own answer. Only the asymmetric profile is supplied here, which
    # the cutover emitter (a fixed flat profile) has no way to take.
    plan = flat_graph_channel_plan(topology, width=4)
    payload = yaml.safe_load(emit_sound_config(
        SoundProfile(enabled=False),
        width=4,
        muted_outputs=plan.muted_outputs,
        program_dest_map=plan.program_dest_map,
        room_peqs=[PeqFilter(freq=111.0, q=2.0, gain=-3.0)],
        room_peqs_right=[PeqFilter(freq=777.0, q=2.0, gain=-3.0)],
        channel_delays_ms=(0.0, 1.25),
    ))
    chains = {
        int(step["channels"][0]): step["names"]
        for step in payload["pipeline"]
        if step["type"] == "Filter"
    }
    # ROOM filters only. Every graph also carries the preference frame — 5
    # simple bands and an 8-slot advanced pool, idle at 0 dB — and this test is
    # about which SEAT's correction lands on which speaker, not about the frame.
    peq_freq = {
        name: spec["parameters"]["freq"]
        for name, spec in payload["filters"].items()
        if spec["parameters"].get("freq") is not None
        and not name.startswith("sound_")
    }

    assert set(chains) == {0, 1, 2, 3}
    # Child A's declared output carries the LEFT room segment, child B's the
    # RIGHT — a swap lands each seat's correction on the other speaker.
    assert [peq_freq[name] for name in chains[0] if name in peq_freq] == [111.0]
    assert [peq_freq[name] for name in chains[2] if name in peq_freq] == [777.0]
    assert all(name.endswith("_commission_mute") for name in chains[1] + chains[3])


def test_the_checker_refuses_the_identity_shape_on_a_composite():
    """The pre-PR shape — program on 0 and 1, mutes on 2 and 3 — is REFUSED.
    """
    topology = _composite_passive_stereo()
    wrong = emit_sound_config(
        SoundProfile(enabled=False), width=4, muted_outputs=(2, 3)
    )

    assert _flat_program_dests(wrong) == {0: 0, 1: 1}
    graph = classify_camilla_graph(topology=topology, text=wrong)
    assert graph.allowed is False
    assert "flat_full_range_graph_wider_than_topology" in {
        issue["code"] for issue in graph.issues
    }


def test_the_checker_admits_the_mapped_shape_on_a_composite():
    """The BOUNDARY for the test above: the mapped graph is allowed.
    """
    topology = _composite_passive_stereo()
    text = emit_flat_outputd_cutover_config(topology=topology, width=4)

    assert classify_camilla_graph(topology=topology, text=text).allowed is True


def test_a_wide_graph_whose_mapping_is_undecided_is_refused_by_name():
    """An UNDECIDED mapping plus a wide graph is a typed refusal, not a count.
    """
    lopsided = _composite_topology([
        {
            "id": "left", "label": "Left", "kind": "left",
            "mode": "full_range_passive",
            "channels": [{"role": "full_range", "physical_output_index": 0}],
        },
        {
            "id": "right", "label": "Right", "kind": "right",
            "mode": "full_range_passive",
            "channels": [{"role": "full_range", "physical_output_index": 1}],
        },
    ])
    contract = classify_output_contract(lopsided)
    assert flat_graph_program_dest_map(lopsided, contract, width=4) is None

    graph = classify_camilla_graph(
        topology=lopsided,
        text=emit_sound_config(
            SoundProfile(enabled=False), width=4, muted_outputs=(2, 3)
        ),
    )
    assert graph.allowed is False
    assert "flat_full_range_graph_mapping_undecided" in {
        issue["code"] for issue in graph.issues
    }


def test_a_declared_output_that_receives_no_program_is_refused():
    """#3219's inherited hole: a wide graph that renders CLEAN and plays SILENT.
    """
    mono_past_program = OutputTopology.from_mapping({
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": "mono-past-program",
        "name": "Mono on output 2",
        "status": "draft",
        "hardware": {
            "device_id": "hifiberry_dac8x",
            "device_label": "DAC8x",
            "physical_output_count": 8,
            "child_devices": [{
                "child_id": "dac8x", "device_id": "hifiberry_dac8x",
                "device_label": "DAC8x", "serial": "AAA",
                "physical_output_indexes": [0, 1, 2, 3, 4, 5, 6, 7],
            }],
        },
        "speaker_groups": [{
            "id": "mono", "label": "Mono", "kind": "mono",
            "mode": "full_range_passive",
            "channels": [{"role": "full_range", "physical_output_index": 2}],
        }],
        "routing": {"main_left_group_id": "mono", "main_right_group_id": "mono"},
    })
    text = emit_flat_outputd_cutover_config(topology=mono_past_program, width=4)

    # The render completes and output 2 is the ONLY live channel — the exact
    # shape #3219 described, reproduced rather than asserted from its prose.
    assert _flat_hard_muted_outputs(text, 4) == frozenset({0, 1, 3})
    assert 2 not in _flat_program_dests(text)

    graph = classify_camilla_graph(topology=mono_past_program, text=text)
    assert graph.allowed is False
    assert "flat_full_range_graph_declared_output_unfed" in {
        issue["code"] for issue in graph.issues
    }


@pytest.mark.parametrize("width", [2, 4])
def test_the_narrow_composite_answer_is_unchanged(width: int):
    """At the PROGRAM's own width nothing moves — the pre-existing rule stands.
    """
    topology = _composite_passive_stereo()
    contract = classify_output_contract(topology)
    resolved = flat_graph_program_dest_map(topology, contract, width=width)

    assert (resolved is None) is (width == 2)
    assert flat_graph_channel_plan(topology, width=2) == FlatChannelPlan()


def test_a_non_composite_box_still_maps_by_index():
    """The identity answer is reported as ABSENCE, so stereo emits unchanged.
    """
    stereo = _stereo_topology()
    contract = classify_output_contract(stereo)

    assert flat_graph_program_dest_map(stereo, contract, width=2) == (0, 1)
    assert flat_graph_channel_plan(stereo, width=2).program_dest_map is None


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
