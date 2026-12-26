# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Ring v2 R7b — the ACTIVE ring's citizenship contracts."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import struct
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from jasper.active_speaker import applied_tune, baseline_profile, measured_crossover_candidate
from jasper.active_speaker import camilla_yaml as active_camilla_yaml
from jasper.active_speaker.camilla_yaml import active_emit_devices
from jasper.active_speaker.camilla_yaml.devices import (
    FORBIDDEN_ACTIVE_PLAYBACK_TOKENS,
    _assert_ring_playback_width,
)
from jasper.active_speaker.crossover_section import sections_by_role
from jasper.active_speaker.graph.bass_extension import classify_bass_extension_graph
from jasper.active_speaker.graph_types import GRAPH_APPROVED_ACTIVE_RUNTIME, GraphSafety
from jasper.active_speaker.measurement_emit import MeasurementGraphProfile, emit_measurement_graph
from jasper.active_speaker.output_contract import active_ring_channels_for_topology, ring_channels_for_topology
from jasper.active_speaker.playback_route import resolve_output_layout
from jasper.active_speaker.profile import ActiveSpeakerConfigError, ActiveSpeakerPreset
from jasper.audio_hardware import reconcile as audio_hardware_reconcile
from jasper.audio_hardware import reconcile_outputd_lane
from jasper.camilla.config_contract import (
    ACTIVE_OUTPUTD_PLAYBACK_DEVICE,
    DEFAULT_CAPTURE_DEVICE,
    DEFAULT_CAPTURE_FORMAT,
    parse_camilla_devices_config,
)
from jasper.cli.active_speaker import _baseline_reemit_endpoint, main
from jasper.control.fanin_converge import _ring_gates
from jasper.fanin import ring_conf, ring_header
from jasper.fanin.coupling import (
    COUPLING_SHM_RING,
    DAC_CONTENT_LANE_ENV,
    DEFAULT_FANIN_RING_SLOTS,
    DEFAULT_OUTPUTD_ACTIVE_RING_PATH,
    DEFAULT_OUTPUTD_RING_PATH,
    OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR,
    OUTPUTD_RING_PATH_ENV_VAR,
    RING_ACTIVE_PLAYBACK_DEVICE,
    RING_CAMILLA_CHUNKSIZE,
    RING_CAMILLA_QUEUELIMIT,
    RING_CAMILLA_TARGET_LEVEL,
    RING_CAPTURE_DEVICE,
    RING_PLAYBACK_DEVICE,
    RING_SLOT_FRAMES,
    TRANSPORT_SHAPES,
    TRANSPORT_SHM_RING_ACTIVE,
    RingWire,
    ring_active_endpoint_armed,
)
from jasper.multiroom.active_profile import build_grouped_profile
from jasper.output import topology_store
from jasper.output.topology import OutputTopologyError
from jasper.output.topology_store import save_output_topology
from jasper.platform import atomic_io
from jasper.platform.env_file import read_env_file
from jasper.platform.json_fields import sha256_text
from jasper.route import coupling, ring_assets, ring_readiness
from jasper.route.observe import output_endpoint_evidence_from_statefiles, validate_outputd_env
from jasper.route.outputd_lane import (
    OUTPUTD_LEGAL_ENDPOINT_DEVICES,
    OutputdActiveLaneDecision,
    _outputd_endpoint_width,
)
from jasper.route.ring_wire import capture_kwargs_for_coupling, resolve_ring_wire
from jasper.route.transport_coherence import transport_coherence_errors, transport_topology_for_coupling
from jasper.sound.flat_verifier import FLAT_PROGRAM_GRAPH_PROTECTED_TWEETER, flat_program_graph_block
from jasper.web.correction_crossover_v2_apply import apply_candidate
from tests.active_speaker_fixtures import (
    _active_topology,
    _full_range_stereo,
    _subwoofer_topology,
    bank_applied_fixture,
    compile_applied_fixture,
    declare_applied_fixture,
    mono_output_topology,
    valid_camilla_config,
)
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_topology
from tests.test_active_speaker_audition import _applied_profile
from tests.test_active_speaker_profile import _two_way_preset
from tests.test_correction_crossover_v2_endpoints import _FakeApplyCam, _seed_baseline_apply_environment

from .transport_camilla_fixtures import (
    RETIRED_ALOOP_CAPTURE_DEVICE,
    RETIRED_ALOOP_PLAYBACK_DEVICE,
)


REPO = Path(__file__).resolve().parent.parent
RING_CONF = REPO / "deploy/alsa/conf.d/60-jts-ring.conf"
OUTPUTD_CONFIG_RS = REPO / "rust/jasper-outputd/src/config.rs"


def _apple_dongle_shipped_default(*groups):
    """The shipped Apple sink with its ONE recorded child device; no groups
    until the household declares a layout."""
    return saved_topology(*groups, hardware=saved_hardware("apple_usb_c_dongle", card_id="A", child_devices=[{
        "child_id": "a",
        "device_id": "apple_usb_c_dongle",
        "device_label": "Apple A",
        "physical_output_indexes": [0, 1],
    }]))


def _ring_file(path, *, sample_format, channels=2, period=128, n_slots=2):
    """Write a VALID ring header at a chosen geometry (the attach-compared axes)."""
    header = bytearray(ring_header._RING_HEADER_BYTES)
    for offset, value in (
        (ring_header._RING_OFF_MAGIC, 0x4A52_494E),
        (ring_header._RING_OFF_VERSION, 1),
        (ring_header._RING_OFF_RATE, 48000),
        (ring_header._RING_OFF_CHANNELS, channels),
        (ring_header._RING_OFF_SAMPLE_FORMAT, sample_format),
        (ring_header._RING_OFF_PERIOD_FRAMES, period),
        (ring_header._RING_OFF_N_SLOTS, n_slots),
    ):
        struct.pack_into("<I", header, offset, value)
    path.write_bytes(bytes(header) + b"\x00" * 256)


def _mono_two_way_preset():
    """The jts3 shape: woofer + horn tweeter on one side."""
    return ActiveSpeakerPreset.from_mapping(_two_way_preset())


# --------------------------------------------------------------------------
# 1. The name is the role carrier — and the SPELLING is load-bearing.
# --------------------------------------------------------------------------


def test_the_active_ring_name_does_not_contain_the_stereo_rings_name():
    """The spelling that makes the whole design work, pinned in both directions."""
    assert RING_PLAYBACK_DEVICE not in RING_ACTIVE_PLAYBACK_DEVICE
    # And the near-miss that WOULD have self-blocked, so the reason is visible.
    assert RING_PLAYBACK_DEVICE in "jts_ring_playback_active"
    assert active_camilla_yaml.forbidden_playback_token(
        RING_ACTIVE_PLAYBACK_DEVICE
    ) is None
    assert active_camilla_yaml.forbidden_playback_token(RING_PLAYBACK_DEVICE) == (
        RING_PLAYBACK_DEVICE
    )
    assert (
        active_camilla_yaml.forbidden_playback_token("jts_ring_playback_active")
        == RING_PLAYBACK_DEVICE
    )


def test_no_legal_active_endpoint_holds_a_forbidden_token():
    """An active graph carries post-crossover per-driver channels, so the
    full-range stereo ring is a forbidden target, and the ACTIVE ring is the
    one legal endpoint."""
    assert OUTPUTD_LEGAL_ENDPOINT_DEVICES == {RING_ACTIVE_PLAYBACK_DEVICE}
    assert RING_PLAYBACK_DEVICE in FORBIDDEN_ACTIVE_PLAYBACK_TOKENS
    assert not [token for token in FORBIDDEN_ACTIVE_PLAYBACK_TOKENS
                if token.lower() in RING_ACTIVE_PLAYBACK_DEVICE.lower()]


# --------------------------------------------------------------------------
# 2. Cross-language literals — four declarers, one spelling each.
# --------------------------------------------------------------------------


def test_the_active_ring_is_spelled_identically_everywhere():
    """outputd names the PATH, not the PCM: it never resolves ALSA names."""
    conf = RING_CONF.read_text(encoding="utf-8")
    assert f"pcm.{RING_ACTIVE_PLAYBACK_DEVICE} {{" in conf
    assert ring_conf.RING_ACTIVE_CONF_PCM == RING_ACTIVE_PLAYBACK_DEVICE
    assert f'path "{DEFAULT_OUTPUTD_ACTIVE_RING_PATH}"' in conf
    assert (
        f'DEFAULT_ACTIVE_SHM_RING_PATH: &str = "{DEFAULT_OUTPUTD_ACTIVE_RING_PATH}"'
        in OUTPUTD_CONFIG_RS.read_text(encoding="utf-8")
    )
    assert ring_assets.RING_ACTIVE_CONTENT_FILE == DEFAULT_OUTPUTD_ACTIVE_RING_PATH != DEFAULT_OUTPUTD_RING_PATH


@pytest.mark.parametrize(("armed", "values"), [
    (True, ["1", "true", "TRUE", "  yes  ", "on", "Enabled"]),
    (False, [None, "", "0", "false", "no", "disabled", "maybe"]),
])
def test_armed_vocabulary_is_the_daemons_switch_vocabulary(armed, values):
    """"Armed" means what ``jasper_env::env_switch`` arms."""
    for raw in values:
        env = {} if raw is None else {OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR: raw}
        assert ring_active_endpoint_armed(env) is armed, raw


# --------------------------------------------------------------------------
# 3. The width SPLIT (C-B1) — one field per ring end.
# --------------------------------------------------------------------------


ROLEFUL_CASES = [
    ("mono", "active_2_way", 2),
    ("mono", "active_3_way", 3),
    ("stereo", "active_2_way", 4),
    ("stereo", "active_3_way", 6),
]


@pytest.mark.parametrize(("topology", "ring_b", "active"), [
    *((_active_topology(layout, mode), None, width) for layout, mode, width in ROLEFUL_CASES),
    (_full_range_stereo(), 2, None),
    (_apple_dongle_shipped_default(saved_group("left"), saved_group("right", first=1)), 2, None),
    # Not configured yet, and one output below the ring floor.
    (_apple_dongle_shipped_default(), None, None),
    (_subwoofer_topology(), None, None),
], ids=[*(f"{layout}-{mode}" for layout, mode, _ in ROLEFUL_CASES),
        "full-range-stereo", "apple-passive-stereo", "apple-unconfigured", "subwoofer-only"])
def test_a_topology_has_ring_b_or_an_active_ring_never_both(topology, ring_b, active):
    assert (ring_channels_for_topology(topology), active_ring_channels_for_topology(topology)) == (ring_b, active)


def test_the_resolved_wire_carries_the_active_width_as_its_own_field():
    """Ring A and Ring B do not move with it."""
    widths = [(wire.ring_a_channels, wire.ring_b_channels, wire.ring_active_channels) for wire in map(
        resolve_ring_wire, (_active_topology("stereo", "active_3_way"), _full_range_stereo()))]
    assert widths == [(2, 2, 6), (2, 2, None)]


# --------------------------------------------------------------------------
# 4. The endpoint accept-set (and the dangerous near-miss).
# --------------------------------------------------------------------------


@pytest.mark.parametrize(("device", "channels", "cap", "answer"), [
    (RING_ACTIVE_PLAYBACK_DEVICE, 2, 8, (2, None, RING_ACTIVE_PLAYBACK_DEVICE)),
    (RING_ACTIVE_PLAYBACK_DEVICE, 6, 2, (None, "active_graph_width_out_of_range got=6 cap=2", None)),
    # The one wrong device a real box could be pointed at: its full-range
    # stereo program would open a per-driver DAC lane.
    (RING_PLAYBACK_DEVICE, 2, 8, (None, "active_outputd_lane_missing", None)),
    # The graph every box commissioned before ADR-0100 still has on disk.
    (ACTIVE_OUTPUTD_PLAYBACK_DEVICE, 2, 8, (None, "active_outputd_lane_missing", None)),
], ids=["active-ring", "wider-than-the-dac", "stereo-ring", "retired-aloop-lane"])
def test_outputd_accepts_only_the_active_ring_within_the_dacs_width(device, channels, cap, answer):
    graph = GraphSafety(classification=GRAPH_APPROVED_ACTIVE_RUNTIME, allowed=True,
                        playback_device=device, playback_channels=channels)
    assert _outputd_endpoint_width(graph, cap) == answer


def test_the_accepted_device_rides_the_decision_so_the_marker_derives_from_it():
    """One classification, two answers — never two classifications."""
    decision = OutputdActiveLaneDecision(ok=True, width=2, reason="x", endpoint_device=RING_ACTIVE_PLAYBACK_DEVICE)
    assert decision.to_dict()["endpoint_device"] == RING_ACTIVE_PLAYBACK_DEVICE
    assert OutputdActiveLaneDecision(ok=False, width=None, reason="x").endpoint_device is None


@pytest.mark.parametrize(
    "recognized,endpoint,lane,marker",
    [
        pytest.param(True, RING_ACTIVE_PLAYBACK_DEVICE, "1", "1", id="single-active"),
        pytest.param(True, None, "", "", id="single-passive"),
        pytest.param(False, None, "", "", id="parked"),
        pytest.param(True, "unknown", "1", "", id="single-unknown"),
        pytest.param(True, "", "1", "", id="single-empty"),
        pytest.param(True, RING_PLAYBACK_DEVICE, "1", "", id="single-stereo-ring"),
    ],
)
def test_runtime_env_writes_both_lane_keys_from_the_accepted_endpoint(
    tmp_path, monkeypatch, recognized, endpoint, lane, marker,
):
    target = tmp_path / "outputd.env"
    expected_path = DEFAULT_OUTPUTD_ACTIVE_RING_PATH if marker else DEFAULT_OUTPUTD_RING_PATH
    stale_path = DEFAULT_OUTPUTD_RING_PATH if marker else DEFAULT_OUTPUTD_ACTIVE_RING_PATH
    target.write_text(
        f"JASPER_OUTPUTD_ACTIVE_LANE={'0' if lane else '1'}\n"
        f"JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT={'0' if marker else '1'}\n"
        f"{OUTPUTD_RING_PATH_ENV_VAR}={stale_path}\n"
    )
    monkeypatch.setenv("JASPER_OUTPUTD_ENV_FILE", str(target))
    run = audio_hardware_reconcile.Pass(reason="test", print_env=False)
    run.output_dac_recognized = recognized
    run.output_dac_id = "hifiberry_dac8x"
    monkeypatch.setattr(
        run, "active_graph_status",
        lambda cap: (False, "active_graph_missing") if endpoint is None
        else (True, ("2", endpoint)),
    )
    assert reconcile_outputd_lane.apply_audio_runtime_env(run)
    values = read_env_file(target)
    assert values["JASPER_OUTPUTD_ACTIVE_LANE"] == lane
    assert values[OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR] == marker
    # The ring path moves in the SAME write: outputd refuses a marker whose
    # path has not followed it (exit 78), and this pass restarts outputd
    # before the coupling pass runs.
    assert values[OUTPUTD_RING_PATH_ENV_VAR] == expected_path
    assert not reconcile_outputd_lane.apply_audio_runtime_env(run)


# --------------------------------------------------------------------------
# 6. The transport SHAPE (E4).
# --------------------------------------------------------------------------


def test_the_marker_selects_the_transport_shape():
    """The observed Camilla device is not an input, so no comparison derives its
    expectation from the value it checks. Every declared shape is reachable;
    the third is a DUMB bonded member's."""
    shapes = {
        marker: transport_topology_for_coupling(outputd_env={marker: "1"} if marker else {})
        for marker in (None, OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR, DAC_CONTENT_LANE_ENV)
    }
    assert {shape.name for shape in shapes.values()} == set(TRANSPORT_SHAPES)
    assert [(shapes[marker].name, shapes[marker].camilla_to_outputd["camilla_playback_device"])
            for marker in (None, OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR)] == [
        (COUPLING_SHM_RING, RING_PLAYBACK_DEVICE), (TRANSPORT_SHM_RING_ACTIVE, RING_ACTIVE_PLAYBACK_DEVICE)]


def test_the_active_ring_is_a_recognized_output_endpoint(tmp_path):
    """An unrecognized endpoint degrades every consumer to "coherence unknown"."""
    graph, statefile = tmp_path / "active.yml", tmp_path / "statefile.yml"
    graph.write_text(
        "devices:\n  playback:\n    type: Alsa\n"
        f'    device: "{RING_ACTIVE_PLAYBACK_DEVICE}"\n    channels: 2\n', encoding="utf-8")
    statefile.write_text(f"config_path: {graph}\n", encoding="utf-8")

    evidence = output_endpoint_evidence_from_statefiles(statefile)

    assert evidence.endpoint_recognized is True, evidence
    assert evidence.devices["playback_device"] == RING_ACTIVE_PLAYBACK_DEVICE


# --------------------------------------------------------------------------
# 7. Arming stays EXPLICIT (C-B2 / R-SF4 / E2).
# --------------------------------------------------------------------------


def test_the_unattended_pass_asks_the_roleful_gate_first():
    """The coarser refusal is the one an operator of a crossover box must read."""
    assert _ring_gates()[0][0] == "ring_roleful_unattended"


def _corrupt_topology(*_args, **_kwargs):
    raise OutputTopologyError("corrupt")


@pytest.mark.parametrize(("applied", "ready", "reason"), [
    (lambda topology: _applied(topology), True, ""),
    (lambda _topology: None, False, "no applied active-speaker profile"),
    (lambda topology: _applied(topology, topology_id="another-dac"), False, "ValueError"),
    # A real DAC swap: the record is applied, the hardware moved under it.
    (lambda topology: _applied(topology, woofer="a-different-box"), False, "measurement_candidate_speaker_mismatch"),
    (None, False, "no applied active-speaker profile"),
], ids=["proven", "none-applied", "other-topology", "other-driver", "corrupt-record"])
def test_the_unattended_arm_of_a_roleful_box_needs_a_baseline_for_these_drivers(
    monkeypatch, tmp_path, applied, ready, reason
):
    """Whether the applied tune still matches the live graph is phase 0c's
    question (``applied_profile_displacement``), not this gate's."""
    topology = _active_topology("mono", "active_2_way")
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(tmp_path / "absent.yml"))
    monkeypatch.setattr(topology_store, "load_output_topology_strict", lambda *a, **k: topology)
    declare_applied_fixture(monkeypatch, topology, _applied(topology))
    monkeypatch.setattr(baseline_profile, "applied_profile_displacement", _never)
    if applied is None:
        _corrupt_record(monkeypatch, tmp_path)
    else:
        monkeypatch.setattr(baseline_profile, "load_applied_baseline_profile_state", lambda *a, **k: applied(topology))

    ok, detail = ring_readiness.ring_roleful_unattended_ready()

    assert ok is ready, detail
    assert reason in detail
    assert ready or "jasper-fanin-coupling-reconcile shm_ring" in detail


@pytest.mark.parametrize(("load", "ready"), [(lambda *a, **k: _full_range_stereo(), True), (_corrupt_topology, False)],
                         ids=["passive-box", "unreadable-topology"])
def test_the_roleful_gate_admits_a_passive_box_and_no_box_it_cannot_read(monkeypatch, load, ready):
    monkeypatch.setattr(topology_store, "load_output_topology_strict", load)
    assert ring_readiness.ring_roleful_unattended_ready()[0] is ready


# --- the proven arm (§4.7, owner ruling §12 decision 1) ----------------------


def _applied(topology, *, woofer: str | None = None, topology_id: str | None = None):
    applied = _applied_profile(topology)
    snapshot = applied["recomposition_snapshot"]
    if woofer:
        snapshot["preset"]["drivers"]["woofer"]["model"] = woofer
    bank_applied_fixture(applied)
    if topology_id:
        snapshot["topology_id"] = topology_id
    return applied


def _corrupt_record(monkeypatch, tmp_path):
    """Bytes that no UTF-8 reader accepts, for the real loader."""
    record = tmp_path / "baseline_profile.json"
    record.write_bytes(b'{"status": "applied", "x": "\xff\xfe not utf-8"}')
    monkeypatch.setattr(baseline_profile, "baseline_profile_state_path", lambda *a, **k: record)


# --------------------------------------------------------------------------
# 8. The stale-file guard covers the third ring.
# --------------------------------------------------------------------------


def test_the_stale_active_ring_file_is_deleted_like_the_other_two(tmp_path, monkeypatch):
    """The writer's create-or-attach would fail against a file of another width."""
    program, content, active = (tmp_path / name for name in ("program.ring", "content.ring", "active-content.ring"))
    for name, path in (("RING_A_PROGRAM_FILE", program), ("RING_B_CONTENT_FILE", content),
                       ("RING_ACTIVE_CONTENT_FILE", active), ("RING_CONF_D", RING_CONF)):
        monkeypatch.setattr(ring_assets, name, str(path))
    wide = {"sample_format": ring_header.RING_SAMPLE_FORMAT_S32LE}
    _ring_file(program, **wide, n_slots=DEFAULT_FANIN_RING_SLOTS)
    _ring_file(content, **wide)
    _ring_file(active, **wide, channels=6)  # the conf.d declares the ioplug default, 2

    coupling._delete_stale_ring_files("t", "")

    assert (program.exists(), content.exists(), active.exists()) == (True, True, False)


# --------------------------------------------------------------------------
# 9. INERTNESS — nothing moves until an operator arms.
# --------------------------------------------------------------------------


def test_the_shipped_conf_d_leaves_the_active_width_to_the_renderer():
    """The block ships STATIC at the ioplug's default width, with no key for it."""
    body = RING_CONF.read_text(encoding="utf-8").split(f"pcm.{RING_ACTIVE_PLAYBACK_DEVICE} {{", 1)[1].split("}", 1)[0]
    assert "channels" not in body
    assert "period_frames 128" in body
    assert "n_slots 2" in body
    active = ring_conf.RING_ACTIVE_CONF_PCM, str(RING_CONF)
    assert (ring_conf.ring_conf_channels(*active), ring_conf.ring_conf_format(*active)) == (
        ring_conf.RING_CONF_DEFAULT_CHANNELS, "S32_LE")


def test_a_fourth_ring_block_must_render_or_fail_loud(monkeypatch, tmp_path):
    """The renderer WALKS ``RING_CONF_PCMS``; the shipped three render as a no-op."""
    conf = tmp_path / "60-jts-ring.conf"
    conf.write_text(RING_CONF.read_text(encoding="utf-8"), encoding="utf-8")
    wire = RingWire(period_frames=RING_SLOT_FRAMES, sample_format="S32_LE", ring_a_channels=2, ring_b_channels=2,
                    ring_active_channels=None)
    assert ring_conf.render_ring_conf_wire(wire, conf_d=str(conf)).changed is False

    monkeypatch.setattr(ring_conf, "RING_CONF_PCMS", (*ring_conf.RING_CONF_PCMS, "jts_ring_fourth_playback"))
    with pytest.raises(ValueError, match="jts_ring_fourth_playback"):
        ring_conf.render_ring_conf_wire(wire, conf_d=str(conf))


_TWO_WAY_ROLES = {"woofer": 0, "tweeter": 1}


def _active_emitters(preset):
    """(name, emit) for the two emitters that take the ring queue pair."""
    return {
        "program": partial(active_camilla_yaml.emit_active_speaker_program_config, preset,
                           role_channels=_TWO_WAY_ROLES,
                           protection_sections_by_role=sections_by_role(preset.crossover_regions)),
        "baseline": partial(active_camilla_yaml.emit_active_speaker_baseline_config, preset),
    }


def test_the_emitters_default_to_the_aloop_queue_and_carry_the_rings_when_asked():
    """Every emitter that TAKES the pair is checked."""
    emitters = _active_emitters(_mono_two_way_preset())
    assert len(emitters) == sum(
        "queuelimit" in inspect.signature(emit).parameters
        for name, emit in vars(active_camilla_yaml).items() if name.startswith("emit_active_speaker_"))
    for name, emit in emitters.items():
        default = emit(playback_device=ACTIVE_OUTPUTD_PLAYBACK_DEVICE)
        assert default == emit(
            playback_device=ACTIVE_OUTPUTD_PLAYBACK_DEVICE, queuelimit=4, enable_rate_adjust=True), name
        ring = emit(playback_device=RING_ACTIVE_PLAYBACK_DEVICE, queuelimit=1, enable_rate_adjust=False)
        seen = [(devices["queuelimit"], devices["enable_rate_adjust"], devices["playback"]["device"])
                for devices in (yaml.safe_load(graph)["devices"] for graph in (default, ring))]
        assert seen == [(4, True, ACTIVE_OUTPUTD_PLAYBACK_DEVICE), (1, False, RING_ACTIVE_PLAYBACK_DEVICE)], name


def test_the_parked_emitter_takes_its_queue_from_its_governing_device():
    """Its capture-rate window is an hour, see #6148."""
    parked = active_camilla_yaml.emit_active_speaker_parked_config
    assert "queuelimit" not in inspect.signature(parked).parameters
    devices = yaml.safe_load(parked(output_count=2))["devices"]
    assert (devices["queuelimit"], devices["enable_rate_adjust"], devices["rate_measure_interval"]) == (
        RING_CAMILLA_QUEUELIMIT, False, 3600.0)


@pytest.mark.parametrize(("device", "width", "carried"), [
    (RING_ACTIVE_PLAYBACK_DEVICE, 1, False), (RING_ACTIVE_PLAYBACK_DEVICE, 2, True),
    (RING_ACTIVE_PLAYBACK_DEVICE, 8, True), (RING_ACTIVE_PLAYBACK_DEVICE, 9, False),
    # Another device is never judged.
    (ACTIVE_OUTPUTD_PLAYBACK_DEVICE, 99, True),
])
def test_the_active_ring_carries_two_to_eight_channels(device, width, carried):
    with contextlib.nullcontext() if carried else pytest.raises(ActiveSpeakerConfigError):
        _assert_ring_playback_width(device, width)


def test_every_active_emitter_refuses_a_width_the_ring_cannot_carry(monkeypatch):
    emitters = _active_emitters(_mono_two_way_preset()).values()
    monkeypatch.setattr("jasper.active_speaker.camilla_yaml.devices.MAX_RING_CHANNELS", 1)
    for emit in emitters:
        emit(playback_device=ACTIVE_OUTPUTD_PLAYBACK_DEVICE)
        with pytest.raises(ActiveSpeakerConfigError):
            emit(playback_device=RING_ACTIVE_PLAYBACK_DEVICE)


def test_the_flat_lane_is_refused_on_a_roleful_box_so_its_ring_kwargs_cannot_stomp():
    """``capture_kwargs_for_coupling`` answers STEREO-only, so every topology
    with an active ring must refuse the lane those kwargs serve."""
    assert capture_kwargs_for_coupling()["playback_device"] == RING_PLAYBACK_DEVICE
    blocks = [flat_program_graph_block(_active_topology(layout, mode)) for layout, mode, _width in ROLEFUL_CASES]
    assert {block and block[0] for block in blocks} == {FLAT_PROGRAM_GRAPH_PROTECTED_TWEETER}
    assert flat_program_graph_block(_full_range_stereo()) is None


# --------------------------------------------------------------------------
# 11. THE ARM SEQUENCE, END TO END (R7b panel round 2, B1 + B2).
#
# The panel's finding was not that a step was wrong — it was that the sequence
# did not EXIST. The marker derives from the graph and the graph's device
# derived from the marker: a fixed point that held in BOTH directions, so a box
# could neither arm nor release, and every test pinned a state no writer
# produced. These walk the REAL functions, in order, from the states a box is
# actually in.
#
#   ARM:      baseline-reemit --endpoint ring
#          -> jasper-audio-hardware-reconcile   (marker derives 1)
#          -> jasper-fanin-coupling-reconcile shm_ring
#
# There is no ROLLBACK ordering: recovery is forward only, by re-arming, and a
# roleful box on `loopback` is parked, not rolled back.
# --------------------------------------------------------------------------


def _never(*_args, **_kwargs):
    raise AssertionError("must not be asked")


def _emit_active_baseline(preset, device, *, topology=None):
    """Emit the complete device contract for this fixture."""
    flat = {"gain_db": 0.0, "delay_ms": 0.0}
    return active_camilla_yaml.emit_active_speaker_baseline_config(
        preset, playback_device=device, **vars(active_emit_devices(device, topology=topology)),
        corrections={"woofer": flat, "tweeter": flat},
    )


def _ring_composer_box(monkeypatch, tmp_path):
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_DIR", str(tmp_path / "sessions"))
    topology, _ = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    monkeypatch.setattr("jasper.sound.settings.saved_sound_layers", lambda: ([], 0.0))
    return topology, _FakeApplyCam()


def _recorded_emit_kwargs(monkeypatch, call_site, emitter):
    seen: list[dict] = []
    real = getattr(active_camilla_yaml, emitter)

    def recorder(preset, **kwargs):
        seen.append(kwargs)
        return real(preset, **kwargs)

    for module in (active_camilla_yaml, measured_crossover_candidate):
        if hasattr(module, emitter):
            monkeypatch.setattr(module, emitter, recorder)
    call_site()
    return seen


def _commissioning_apply_site(cam):
    def call_site():
        reviewed = applied_tune.compile_commissioning_profile(
            applied_profile=baseline_profile.load_applied_baseline_profile_state())
        assert reviewed["status"] == "ready_to_compile", reviewed["issues"]
        result = asyncio.run(apply_candidate(camilla_factory=lambda: cam))
        assert result["status"] == "applied", result["issues"]
        assert cam.path == result["profile"]["config"]["path"]
        assert sha256_text(Path(cam.path).read_text()) == reviewed["config"]["sha256"]

    return call_site


def _grouping_site(topology, tmp_path, *, applied=False):
    def call_site():
        if applied:
            assert baseline_profile.load_applied_baseline_profile_state() is not None
        result = build_grouped_profile(
            topology, state_path=str(tmp_path / "grouped.json"),
            config_path=str(tmp_path / "grouped.yml"),
            program_channel="left", trim_db=-3.0, validate=valid_camilla_config,
        )
        assert result["status"] == "ready_to_apply", result["issues"]
        assert (tmp_path / "grouped.yml").exists()

    return call_site


def _measurement_graph(topology, *, playback_device=RING_ACTIVE_PLAYBACK_DEVICE) -> str:
    """The graph a session's CHECK and MEASURE run on (#2450)."""
    preset = _mono_two_way_preset()
    return emit_measurement_graph(MeasurementGraphProfile(
        preset=preset,
        topology=topology,
        role_channels=_TWO_WAY_ROLES,
        playback_device=playback_device,
        protection_sections_by_role=sections_by_role(preset.crossover_regions),
    ))


def _assert_ring_contract(graph: str, topology) -> None:
    """Both ends of the ring, one wire, and its queue handshake: under shm_ring
    fan-in writes Ring A alone, so a graph that moved only its sink captures a
    device nobody writes, silent with every daemon healthy."""
    wire = resolve_ring_wire(topology)
    devices = yaml.safe_load(graph)["devices"]
    assert (devices["queuelimit"], devices["enable_rate_adjust"]) == (1, False)
    assert {
        "playback_device": RING_ACTIVE_PLAYBACK_DEVICE, "playback_format": wire.sample_format,
        "capture_device": RING_CAPTURE_DEVICE, "capture_format": wire.sample_format,
        "chunksize": RING_CAMILLA_CHUNKSIZE, "target_level": RING_CAMILLA_TARGET_LEVEL,
    }.items() <= parse_camilla_devices_config(graph).items()


def test_the_measurement_graph_names_both_ends_of_the_transport_it_rides():
    topology = mono_output_topology()
    _assert_ring_contract(_measurement_graph(topology), topology)

    # A caller that names a non-ring sink gets the emitter's own answer, byte
    # for byte.
    aloop_graph = _measurement_graph(topology, playback_device=ACTIVE_OUTPUTD_PLAYBACK_DEVICE)
    aloop = parse_camilla_devices_config(aloop_graph)
    assert (aloop["playback_device"], aloop["capture_device"], aloop["capture_format"]) == (
        ACTIVE_OUTPUTD_PLAYBACK_DEVICE, DEFAULT_CAPTURE_DEVICE, DEFAULT_CAPTURE_FORMAT)
    assert aloop_graph == _active_emitters(_mono_two_way_preset())["program"](
        playback_device=ACTIVE_OUTPUTD_PLAYBACK_DEVICE)


def test_every_emit_devices_field_reaches_the_emitter(tmp_path, monkeypatch):
    """See #2338: forwarding a device-contract subset can silently change the wire."""
    topology, cam = _ring_composer_box(monkeypatch, tmp_path)
    expected = vars(active_emit_devices(RING_ACTIVE_PLAYBACK_DEVICE, topology=topology))
    assert expected
    # In order: the applied-profile sites read what apply_candidate wrote.
    baseline, program = "emit_active_speaker_baseline_config", "emit_active_speaker_program_config"
    for label, call_site, emitter in (
        ("build_grouped_profile(declared)", _grouping_site(topology, tmp_path), baseline),
        ("apply_candidate", _commissioning_apply_site(cam), baseline),
        ("build_grouped_profile(applied)", _grouping_site(topology, tmp_path, applied=True), baseline),
        ("compile_tuning_graph", lambda: compile_applied_fixture(
            topology, applied_profile=baseline_profile.load_applied_baseline_profile_state(),
            playback_device=RING_ACTIVE_PLAYBACK_DEVICE), baseline),
        ("emit_measurement_graph", lambda: _measurement_graph(topology), program),
    ):
        with monkeypatch.context() as patch:
            records = _recorded_emit_kwargs(patch, call_site, emitter)
        assert records, label
        for seen in records:
            assert expected.items() <= seen.items(), label


def _derived_marker(graph_yaml, topology, *, cap=8):
    """Run the REAL marker derivation: graph bytes -> classification -> device."""
    graph = classify_bass_extension_graph(
        topology, evidence_source="desired", graph_text=graph_yaml, applied_baseline_state={})
    return _outputd_endpoint_width(graph, cap)[2]


def test_the_arm_sequence_completes_from_an_unarmed_roleful_box(tmp_path, monkeypatch):
    """ARM, walked from the state a real box is in: marker ABSENT."""
    topology, preset = _active_topology("mono", "active_2_way"), _mono_two_way_preset()
    with monkeypatch.context() as patch:
        # The marker is unreadable throughout: a re-emit that resolves its own
        # endpoint still reaches the ring, else the roleful path is manual.
        patch.setattr("jasper.fanin.coupling.ring_active_endpoint_armed", _never)
        assert resolve_output_layout(topology, env={}).playback_device == RING_ACTIVE_PLAYBACK_DEVICE

        # Step 1: baseline-reemit --endpoint ring declares the wire.
        armed_device, _source = _baseline_reemit_endpoint(topology, "ring")
        ring_graph = _emit_active_baseline(preset, armed_device, topology=topology)
        _assert_ring_contract(ring_graph, topology)

        # Step 2: the hardware reconciler derives the marker FROM that graph.
        assert _derived_marker(ring_graph, topology) == RING_ACTIVE_PLAYBACK_DEVICE

    # The marker set, the validator that reconciler runs accepts the candidate.
    ok, lines = _validate_outputd_env(tmp_path, graph_yaml=ring_graph, topology=topology)
    assert ok, lines

    # Step 3, preflight: the width gate COUNTS the graph step 1 wrote.
    monkeypatch.setattr(ring_readiness, "load_topology_for_wire", lambda: topology)
    monkeypatch.setattr(ring_assets, "RING_CONF_D", str(RING_CONF))
    ok, detail = ring_readiness.ring_edge_width_ready(
        outputd_text="",
        graph=ring_readiness.LoadedCamillaGraph(
            path="step1-artifact.yml", devices=parse_camilla_devices_config(ring_graph)),
    )
    assert ok is True, detail
    assert f"loaded CamillaDSP graph (playback {RING_ACTIVE_PLAYBACK_DEVICE})" in detail
    assert "was NOT one of them" not in detail


@pytest.mark.parametrize(("armed", "capture", "playback", "named"), [
    (True, RING_CAPTURE_DEVICE, RING_ACTIVE_PLAYBACK_DEVICE, set()),
    # The quiet trap: a ring plan whose graph still sources the snd-aloop tap.
    (True, RETIRED_ALOOP_CAPTURE_DEVICE, RING_ACTIVE_PLAYBACK_DEVICE, {RETIRED_ALOOP_CAPTURE_DEVICE}),
    # Fan-in serves Ring A on every box (ADR-0100), so this capture is right.
    (False, RING_CAPTURE_DEVICE, RETIRED_ALOOP_PLAYBACK_DEVICE, {RETIRED_ALOOP_PLAYBACK_DEVICE}),
], ids=["armed-pair", "retired-capture", "retired-playback"])
def test_coherence_names_only_the_end_that_is_off_the_ring(armed, capture, playback, named):
    errors = transport_coherence_errors(
        outputd_env={"JASPER_OUTPUTD_ACTIVE_LANE": "1", "JASPER_OUTPUTD_CONTENT_PCM": "outputd_active_content_capture"}
        | ({OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR: "1", OUTPUTD_RING_PATH_ENV_VAR: DEFAULT_OUTPUTD_ACTIVE_RING_PATH}
           if armed else {}),
        camilla_devices={"capture_device": capture, "capture_channels": 2,
                         "playback_device": playback, "playback_channels": 2},
    )
    assert {device for device in (capture, playback) if any(repr(device) in error or device in error.split()
                                                            for error in errors)} == named, errors
    assert bool(errors) is bool(named)


def _validate_outputd_env(tmp_path, *, graph_yaml: str, topology) -> tuple[bool, str]:
    """Run the REAL validator the audio-hardware reconciler runs, marker armed."""
    paths = {}
    for name, text in (
        ("graph", graph_yaml),
        ("camilla_statefile", f"config_path: {tmp_path / 'graph'}\n"),
        ("base_env", "JASPER_AUDIO_DAC_ID=hifiberry_dac8x\n"),
        ("outputd_env", f"JASPER_OUTPUTD_ACTIVE_LANE=1\n{OUTPUTD_RING_ACTIVE_ENDPOINT_ENV_VAR}=1\n"),
    ):
        (tmp_path / name).write_text(text, encoding="utf-8")
        paths[name] = str(tmp_path / name)
    del paths["graph"]
    save_output_topology(topology, path=tmp_path / "output_topology.json")
    ok, lines = validate_outputd_env(
        **paths, camilla2_statefile=str(tmp_path / "absent"), output_topology=str(tmp_path / "output_topology.json"))
    return ok, "\n".join(lines)


def test_an_armed_marker_over_a_graph_off_the_active_ring_fails(tmp_path, monkeypatch):
    topology = _active_topology("mono", "active_2_way")
    monkeypatch.setattr(ring_readiness, "load_topology_for_wire", lambda: topology)

    ok, lines = _validate_outputd_env(tmp_path, topology=topology, graph_yaml=(
        "devices:\n  samplerate: 48000\n  channels: 2\n"
        "  capture:\n    type: Alsa\n    device: jts_ring_capture\n"
        f"  playback:\n    type: Alsa\n    device: {RING_PLAYBACK_DEVICE}\n"
    ))

    assert not ok
    assert RING_PLAYBACK_DEVICE in lines and RING_ACTIVE_PLAYBACK_DEVICE in lines


def _reemit(monkeypatch, tmp_path, *args: str, applied: bool = True, allowed: bool = True):
    """Run ``baseline-reemit --endpoint ring`` over a real artifact and statefile;
    (its status, artifact text, statefile text, the durable writes, the device)."""
    artifact, statefile = tmp_path / "baseline_candidate.yml", tmp_path / "outputd-statefile.yml"
    artifact.write_text("stale: true\n", encoding="utf-8")
    statefile.write_text("config_path: /somewhere/else.yml\n", encoding="utf-8")
    devices, writes = [], []
    real_write = atomic_io.atomic_write_text

    def write(path, text, **kwargs):
        writes.append((str(path), kwargs.get("durable")))
        return real_write(path, text, **kwargs)

    def compile_graph(declaration, **_kwargs):
        devices.append(declaration.playback_device)
        return "graph: 1\n"

    record = {"status": "applied", "config": {"path": str(artifact)}} if applied else None
    issues = () if allowed else ({"severity": "blocker", "code": "x", "message": "nope"},)
    for target, replacement in {
        "jasper.cli.active_speaker.load_output_topology_strict":
            lambda *a, **k: _active_topology("mono", "active_2_way"),
        "jasper.active_speaker.baseline_profile.load_applied_baseline_profile_state": lambda *a, **k: record,
        "jasper.active_speaker.baseline_apply.promote_applied_baseline_candidate": lambda *a, **k: None,
        "jasper.active_speaker.measurement_emit.load_tuning_declaration":
            lambda topology, *, playback_device: SimpleNamespace(playback_device=playback_device),
        "jasper.active_speaker.candidate_parts.candidate_from_applied_profile": lambda *args: object(),
        "jasper.active_speaker.measurement_emit.compile_tuning_graph": compile_graph,
        "jasper.active_speaker.graph.bass_extension.classify_bass_extension_graph": lambda *a, **k: GraphSafety(
            classification=GRAPH_APPROVED_ACTIVE_RUNTIME if allowed else "unsafe", allowed=allowed, issues=issues),
        "jasper.platform.atomic_io.atomic_write_text": write,
    }.items():
        monkeypatch.setattr(target, replacement)
    code = main(["baseline-reemit", "--endpoint", "ring", "--statefile", str(statefile), *args])
    return SimpleNamespace(
        code=code, artifact=artifact, graph=artifact.read_text(encoding="utf-8"), writes=writes, devices=devices,
        boots=statefile.read_text(encoding="utf-8").split("config_path: ", 1)[1].splitlines()[0])


def test_the_retired_aloop_endpoint_is_refused_by_the_parser_itself():
    with pytest.raises(SystemExit) as excinfo:
        main(["baseline-reemit", "--endpoint", "aloop"])
    assert excinfo.value.code == 2


def test_an_unrecognised_explicit_endpoint_raises_rather_than_auto_resolving():
    """Omitting the endpoint is the auto answer and says so: a fall-through
    would erase that split."""
    topology = _active_topology("mono", "active_2_way")
    for endpoint in ("bogus", "aloop"):
        with pytest.raises(ValueError):
            _baseline_reemit_endpoint(topology, endpoint)
    explicit, auto = (_baseline_reemit_endpoint(topology, endpoint) for endpoint in ("ring", None))
    assert explicit == (RING_ACTIVE_PLAYBACK_DEVICE, "explicit_endpoint_ring")
    assert auto[0] == RING_ACTIVE_PLAYBACK_DEVICE
    assert auto[1] != explicit[1]


def test_baseline_reemit_writes_the_live_artifact_and_repoints_the_statefile(monkeypatch, tmp_path):
    done = _reemit(monkeypatch, tmp_path)
    assert (done.code, done.devices, done.graph, done.boots) == (
        0, [RING_ACTIVE_PLAYBACK_DEVICE], "graph: 1\n", str(done.artifact))
    # Durable, because these bytes are the box's next boot graph.
    assert done.writes[0] == (str(done.artifact), True)


@pytest.mark.parametrize(("box", "code"), [({"allowed": False}, 1), ({"applied": False}, 1), ({}, 0)],
                         ids=["graph-fails-the-proof", "no-applied-baseline", "preview"])
def test_a_reemit_that_does_not_publish_leaves_the_boot_graph_alone(monkeypatch, tmp_path, box, code):
    """``--out`` is a preview: it writes the file it was given and nothing else."""
    preview = tmp_path / "preview.yml"
    done = _reemit(monkeypatch, tmp_path, *([] if box else ["--out", str(preview)]), **box)
    assert (done.code, done.graph, done.boots) == (code, "stale: true\n", "/somewhere/else.yml")
    assert not box or done.writes == []
    assert preview.exists() is not bool(box)
    assert box or preview.read_text(encoding="utf-8") == "graph: 1\n"


